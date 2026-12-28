import copy
import datetime
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from types import SimpleNamespace
from urllib.parse import unquote, urldefrag, urlparse
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import feedparser
import httpx
import yaml

# パス設定
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, 'config.yaml')
STATE_PATH = os.path.join(BASE_DIR, 'state.json')

JST = ZoneInfo('Asia/Tokyo')
# ノートブックの日付や月次判定に使うタイムゾーン。settings.timezone で上書きできる。
# runner は UTC なので、ここを経由しないと朝の回のノートブックが前日名になる。
LOCAL_TZ = JST
UTC = datetime.UTC
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=UTC)

# 1回の実行で1フィードから処理する記事数の上限（settings.limits.per_feed で上書き可）
MAX_ARTICLES_PER_FEED = 3
# 1回の実行で処理する記事数の全体上限（settings.limits.total で上書き可）。
# 番組ごとにソースの取り込みを待つため、上げすぎるとバッチの制限時間（ワークフローで 50 分）を圧迫する。
MAX_ARTICLES_TOTAL = 15
# 1回の実行で作る「1 記事 1 本」（feeds[].episode: solo）の上限（settings.limits.solo で上書き可）。
# 普段は届かない。サイトの作り替えや障害明けで記事が一度に現れたときに、音声の利用枠を使い切らないための歯止め
MAX_SOLO_EPISODES = 6
# 処理済みとして覚えておく ID の数（透かしだけでは既読を判定できない記事の分は、これを超えても消さない）
MAX_RECENT_IDS = 200
# 透かしより前の日付で「後から」差し込まれる記事を拾うための振り返り幅。
# フィードは公開順に並ぶとは限らず、前日付の記事が数時間〜数日遅れて現れる
# （2026-09 の実測: OpenAI・Cloudflare Changelog・Vercel・GitHub で 7 日間に 14 件。
# 遅れは最大 2 日強）。透かしだけだと、現れた時点で既読扱いになり一度も放送されない。
LOOKBACK = datetime.timedelta(days=7)
# sitemap の記事はフィードから押し出されない（毎回全 URL が返る）。全体上限の並べ替えで最後に回す
NEVER_SCROLLS_OUT = 10**9
# 鮮度の足切り（settings.max_age_hours で指定。既定は無効）。公開からこの時間を過ぎた記事は流さずに既読にし、
# Slack に一覧だけ出す。朝に整理された最新情報を聞くためのラジオで、障害明けに 2 週間前のニュースを流して
# いた（2026-09 前半、公開から放送まで中央値 14.5 日）ことへの対策。
MAX_AGE_HOURS = None
# 見送った記事・次の回にまわした記事を通知に並べる件数（障害明けは多くなるので先頭だけ）
LIST_MAX = 10
# sitemap で一度にこの件数（かつ全 URL の半分）を超えて未読になったら、記事が増えたのではなく
# URL の形式が変わったとみなす（antigravity.google が 2026-09 に末尾の / を付け、全記事が新着に見えた）
SITEMAP_REBASELINE_MIN = 5
# sitemap から記事が全部消えたとき、置き場所が移っていないかを確かめるために開いてみる既読の記事の数
MOVE_SAMPLES = 3
NO_MATCHING_URL = 'prefix に一致するURLが0件'
# フィードに見えている記事がこの件数以上あって全部未読なら、表示範囲から押し出された記事があるかもしれないと警告する
# （2026-09 前半、GitHub Changelog は 10 件すべて未読のまま 30 回続き、152 件中 101 件を失っていた）
WINDOW_WARN_MIN = 5
# state.json に残す直近の実行記録の数。週 1 回の点検（scripts/weekly_check.py）が「何を流したか」を知るために使う
RUNS_KEY = '_runs'
MAX_RUN_HISTORY = 30
# 週 1 回の取りこぼし検査（Deep Research）用のノートブックのトピック名。古くなったら掃除の対象にする
RECALL_TOPIC = 'Recall'
# feed に topic が指定されていない場合の行き先ノートブック（settings.default_topic で上書き可）
DEFAULT_TOPIC = 'AI'
# 音声の完成を見届ける時間（settings.audio_wait_minutes）。0 なら「生成を開始した」ところで通知して終わる
AUDIO_WAIT_MINUTES = 0
AUDIO_POLL_SECONDS = 45
# ソースとして取り込めなかった記事を、次の回以降に試し直す回数（この回数で諦めて通知する）
MAX_SOURCE_TRIES = 3
RETRIES_KEY = '_retries'
# 完成を確かめられなかった番組。次の回の最初に状態を見て、失敗していれば作り直す
OPEN_KEY = '_open_audio'
OPEN_AUDIO_MAX_AGE = datetime.timedelta(hours=48)
# 記事ページを自分で読みに行く上限（1 フィードあたり）。普段は 0〜7 件で、障害明けの歯止め。
# まとめに入れる read_page の記事には掛けない（本文が原稿の材料なので、読まずに流すと題名だけになる）
MAX_PAGE_FETCHES = 30
# 記事ページから読めた本文がこれより短ければ、中身を読めていない（JavaScript で出すページなど）とみなす
RESCUE_MIN_CHARS = 500
# 通知に載せる要点（settings.solo_summary の答え）の行数。長く答えてきても、ここで切る
SUMMARY_MAX_LINES = 3

# feed の source_mode。既定は 'url'（記事URLを渡して NotebookLM に取得させる）。
# 'text' は記事URLを渡さず、RSSの配信内容をこちら側でMarkdown化して投入するモード。
# 記事URLをそのまま渡すと中身が正しく入らないフィード向けで、理由は2種類ある:
# - openai.com のように Cloudflare のボット判定で記事ページが 403 (cf-mitigated: challenge)
#   を返すホスト。相手側の判定なのでリトライでは通らず、フェッチャーを迂回するしかない。
# - 変更履歴の RSS のように、リンクが 1 枚の長いページの #アンカーになっているフィード。
#   NotebookLM は # 以降を無視してページ全体を取り込むので、1 項目のつもりが全履歴になり、
#   同じページが項目数だけ重複して入る（Codex changelog で 1 冊に 3 重）。
TEXT_SOURCE_MODE = 'text'

# ボット対策ページを掴まされたソースのタイトル (Cloudflare "Just a moment..." 等)。
# source add は成功するのに中身は検証ページ、という検知しづらい失敗を拾うための判定。
JUNK_TITLE_RE = re.compile(
    r'just a moment|attention required|access denied|verify you are human|enable javascript|are you a robot',
    re.IGNORECASE,
)

FEED_TIMEOUT = 30.0
NOTEBOOKLM_TIMEOUT = 300
SOURCE_WAIT_TIMEOUT = 600
# フィード取得時に名乗る User-Agent（settings.user_agent で上書き可）。
# 既定はこのソフトウェアのホームページを指す。fork 運用なら自分のリポジトリを名乗るとよい。
USER_AGENT = 'notebooklm-radio/1.0 (+https://github.com/inoueUJ/notebooklm-radio)'


def load_config():
    with open(CONFIG_PATH, encoding='utf-8') as f:
        return yaml.safe_load(f)


def apply_settings_overrides(config):
    """config の settings でモジュール既定値を上書きする。main() の冒頭で一度だけ呼ぶ。

    テストは各関数を直接呼ぶ（main を通らない）ので、既定値がそのまま使われる。
    上書き対象を増やしたら config.schema.json と config.yaml のコメントも更新すること。
    """
    global LOCAL_TZ, DEFAULT_TOPIC, MAX_ARTICLES_PER_FEED, MAX_ARTICLES_TOTAL, MAX_SOLO_EPISODES
    global USER_AGENT, MAX_AGE_HOURS, AUDIO_WAIT_MINUTES
    settings = (config or {}).get('settings') or {}
    if settings.get('timezone'):
        LOCAL_TZ = ZoneInfo(settings['timezone'])
    DEFAULT_TOPIC = settings.get('default_topic', DEFAULT_TOPIC)
    limits = settings.get('limits') or {}
    MAX_ARTICLES_PER_FEED = int(limits.get('per_feed', MAX_ARTICLES_PER_FEED))
    MAX_ARTICLES_TOTAL = int(limits.get('total', MAX_ARTICLES_TOTAL))
    MAX_SOLO_EPISODES = int(limits.get('solo', MAX_SOLO_EPISODES))
    USER_AGENT = settings.get('user_agent', USER_AGENT)
    MAX_AGE_HOURS = settings.get('max_age_hours', MAX_AGE_HOURS)
    AUDIO_WAIT_MINUTES = settings.get('audio_wait_minutes', AUDIO_WAIT_MINUTES)


class ConfigError(ValueError):
    """config.yaml の内容が不正。実行前に止めて、何が悪いかを通知に載せる。"""


# config.yaml で受け付けるキー。config.schema.json（ビルダー用の型定義）と同じ規則。
TOP_KEYS = {'feeds', 'topics', 'watch', 'settings', 'weekly_check'}
WEEKLY_CHECK_KEYS = {'recall', 'recall_query'}
FEED_KEYS = {
    'name',
    'url',
    'type',
    'prefix',
    'topic',
    'episode',
    'priority',
    'source_mode',
    'full_text',
    'read_page',
    'mode',
    'categories',
    'exclude',
}
TOPIC_KEYS = {'audio'}
WATCH_KEYS = {'name', 'url', 'prefix', 'keywords'}
SETTINGS_KEYS = {
    'notebook_title_format',
    'language',
    'timezone',
    'default_topic',
    'limits',
    'user_agent',
    'audio',
    'solo_audio',
    'solo_summary',
    'audio_wait_minutes',
    'cleanup',
    'stale_feed_days',
    'max_age_hours',
}
LIMITS_KEYS = {'per_feed', 'total', 'solo'}
AUDIO_KEYS = {'length', 'format', 'prompt', 'scope', 'language', 'min_chars'}
CLEANUP_KEYS = {'enabled', 'retention_days', 'dry_run', 'legacy_title_formats'}
FEED_TYPES = {'rss', 'sitemap'}
SOURCE_MODES = {'url', TEXT_SOURCE_MODE}
FEED_MODES = {'backlog', 'latest'}
EPISODE_KINDS = {'digest', 'solo'}
CLI_AUDIO_LENGTHS = {'short', 'default', 'long'}
# auto は材料の量から CLI の 3 つのどれかを選ぶ（audio_length_for）
AUDIO_LENGTHS = CLI_AUDIO_LENGTHS | {'auto'}
AUDIO_FORMATS = {'deep-dive', 'brief', 'critique', 'debate'}
AUDIO_SCOPES = {'run', 'notebook'}


def _validate_audio(audio, where, errors):
    if audio is None:
        return
    if not isinstance(audio, dict):
        errors.append(f"{where}: マッピング（{' / '.join(sorted(AUDIO_KEYS))}）である必要がある")
        return
    for key in sorted(set(audio) - AUDIO_KEYS):
        errors.append(f"{where}: 不明なキー `{key}`")
    for key, allowed in (('length', AUDIO_LENGTHS), ('format', AUDIO_FORMATS), ('scope', AUDIO_SCOPES)):
        if key in audio and audio[key] not in allowed:
            errors.append(f"{where}.{key}: {sorted(allowed)} のいずれか（実際: {audio[key]!r}）")
    for key in ('prompt', 'language'):
        if key in audio and not isinstance(audio[key], str):
            errors.append(f"{where}.{key}: 文字列である必要がある")
    if 'min_chars' in audio and not _non_negative_int(audio['min_chars']):
        errors.append(f"{where}.min_chars: 0 以上の整数（文字数）")


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _non_negative_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_config(config):
    """config.yaml を実行前に検査する。致命的な問題は ConfigError にまとめて投げ、注意点は文字列の一覧で返す。

    typo が黙って既定値に落ちるのが一番怖い（`feed:` と書くと全件消えて「新着なし」に見える、
    `topics:` をフィード内に書くと既定トピックに流れる）ので、未知のキーはエラーにする。
    ネットワークにも NotebookLM にも触れない。`--check-config` と CI の検査ステップから呼ばれる。
    """
    errors, warnings = [], []
    if not isinstance(config, dict):
        raise ConfigError('config.yaml のトップレベルはマッピング（feeds: / settings: ...）である必要がある')

    def unknown(keys, allowed, where):
        for key in sorted(set(keys) - allowed):
            errors.append(f"{where}: 不明なキー `{key}`")

    unknown(config.keys(), TOP_KEYS, 'トップレベル')
    settings = config.get('settings') or {}
    if not isinstance(settings, dict):
        errors.append('`settings:` はマッピングである必要がある')
        settings = {}
    default_topic = settings.get('default_topic', DEFAULT_TOPIC)

    feeds = config.get('feeds')
    if not isinstance(feeds, list) or not feeds:
        errors.append('`feeds:` にフィードを 1 つ以上書く必要がある')
        feeds = []
    feed_topics = set()
    seen_keys = {}
    for i, feed in enumerate(feeds, 1):
        where = f"feeds[{i}]"
        if not isinstance(feed, dict):
            errors.append(f"{where}: マッピング（name: / url: ...）である必要がある")
            continue
        if isinstance(feed.get('name'), str) and feed['name']:
            where += f" ({feed['name']})"
        unknown(feed.keys(), FEED_KEYS, where)
        for required in ('name', 'url'):
            if not isinstance(feed.get(required), str) or not feed[required]:
                errors.append(f"{where}: `{required}` が必要")
        ftype = feed.get('type', 'rss')
        if ftype not in FEED_TYPES:
            errors.append(f"{where}: `type` は {sorted(FEED_TYPES)} のいずれか（実際: {ftype!r}）")
        if ftype == 'sitemap' and not isinstance(feed.get('prefix'), str):
            errors.append(f"{where}: `type: sitemap` には `prefix`（記事 URL の先頭）が必要")
        if ftype != 'sitemap' and 'prefix' in feed:
            warnings.append(f"{where}: `prefix` は sitemap 型でしか使われない")
        if 'topic' in feed and not isinstance(feed['topic'], str):
            errors.append(f"{where}: `topic` は文字列 1 つ（1 フィード = 1 トピック。複数指定は未対応）")
        if feed.get('source_mode', 'url') not in SOURCE_MODES:
            errors.append(f"{where}: `source_mode` は {sorted(SOURCE_MODES)} のいずれか")
        mode = feed.get('mode', 'backlog')
        if mode not in FEED_MODES:
            errors.append(f"{where}: `mode` は {sorted(FEED_MODES)} のいずれか（実際: {mode!r}）")
        elif mode == 'latest' and ftype == 'sitemap':
            warnings.append(f"{where}: `mode: latest` は sitemap 型では無視される（seen-set は毎回全件を見る）")
        if 'categories' in feed:
            cats = feed['categories']
            if not isinstance(cats, list) or not cats or not all(isinstance(c, str) and c.strip() for c in cats):
                errors.append(f"{where}: `categories` は RSS のカテゴリ名（文字列）のリスト")
            elif ftype == 'sitemap':
                warnings.append(f"{where}: `categories` は sitemap 型では無視される（sitemap にカテゴリは無い）")
        if 'exclude' in feed:
            words = feed['exclude']
            if not isinstance(words, list) or not words or not all(isinstance(w, str) and w.strip() for w in words):
                errors.append(f"{where}: `exclude` は、題名か URL に含まれていたら外す語（文字列）のリスト")
        if feed.get('episode', 'digest') not in EPISODE_KINDS:
            errors.append(f"{where}: `episode` は {sorted(EPISODE_KINDS)} のいずれか（実際: {feed['episode']!r}）")
        for key in ('priority', 'full_text', 'read_page'):
            if key in feed and not isinstance(feed[key], bool):
                errors.append(f"{where}: `{key}` は true / false")
        for key in ('full_text', 'read_page'):
            if feed.get(key) and feed.get('source_mode') != TEXT_SOURCE_MODE:
                warnings.append(f"{where}: `{key}` は `source_mode: text` のときしか使われない")
        if isinstance(feed.get('url'), str):
            key = f"sitemap:{feed['url']}:{feed.get('prefix')}" if ftype == 'sitemap' else feed['url']
            if key in seen_keys:
                errors.append(
                    f"{where}: `url` が {seen_keys[key]} と重複（同じフィードを 2 回購読すると既読状態を奪い合う）"
                )
            seen_keys.setdefault(key, where)
        topic = feed.get('topic', default_topic)
        if isinstance(topic, str):
            feed_topics.add(topic)

    weekly = config.get('weekly_check')
    if weekly is not None:
        if not isinstance(weekly, dict):
            errors.append('`weekly_check:` はマッピング（recall / recall_query）である必要がある')
        else:
            unknown(weekly.keys(), WEEKLY_CHECK_KEYS, 'weekly_check')
            if 'recall' in weekly and not isinstance(weekly['recall'], bool):
                errors.append('weekly_check.recall: true / false')
            query = weekly.get('recall_query')
            if 'recall_query' in weekly and not (isinstance(query, str) and query.strip()):
                errors.append('weekly_check.recall_query: 空でない文字列')

    topics = config.get('topics')
    if topics is None:
        topics = {}
    if not isinstance(topics, dict):
        errors.append('`topics:` はトピック名をキーにしたマッピングである必要がある')
        topics = {}
    for name, topic_cfg in topics.items():
        where = f"topics.{name}"
        if topic_cfg is None:
            continue
        if not isinstance(topic_cfg, dict):
            errors.append(f"{where}: マッピング（audio: ...）である必要がある")
            continue
        unknown(topic_cfg.keys(), TOPIC_KEYS, where)
        _validate_audio(topic_cfg.get('audio'), f"{where}.audio", errors)
        if name not in feed_topics:
            warnings.append(f"{where}: このトピックを使うフィードが無い（feeds[].topic と綴りを確認）")

    for i, watch_cfg in enumerate(config.get('watch') or [], 1):
        where = f"watch[{i}]"
        if not isinstance(watch_cfg, dict):
            errors.append(f"{where}: マッピングである必要がある")
            continue
        unknown(watch_cfg.keys(), WATCH_KEYS, where)
        for required in ('name', 'url', 'prefix'):
            if not isinstance(watch_cfg.get(required), str) or not watch_cfg[required]:
                errors.append(f"{where}: `{required}` が必要")
        keywords = watch_cfg.get('keywords', [])
        if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
            errors.append(f"{where}: `keywords` は文字列のリスト")

    unknown(settings.keys(), SETTINGS_KEYS, 'settings')
    title_format = settings.get('notebook_title_format', 'Tech Radio {date}')
    if not isinstance(title_format, str) or '{date}' not in title_format:
        errors.append('settings.notebook_title_format には {date} が必要（日ごとのノートブックと自動削除の判定に使う）')
    else:
        for placeholder in re.findall(r'\{([^{}]*)\}', title_format):
            if placeholder not in ('date', 'topic'):
                errors.append(
                    f"settings.notebook_title_format: 使えるのは {{date}} と {{topic}} だけ（{{{placeholder}}} は不明）"
                )
        # 1 日 1 冊にまとめるのは正しい使い方（音声は番組ごとに自分の記事だけから作る）。困るのは、
        # ノートブック全体から音声を作る設定と組み合わせたとき
        audio = settings.get('audio')
        whole_notebook = isinstance(audio, dict) and audio.get('scope') == 'notebook'
        if '{topic}' not in title_format and len(feed_topics) > 1 and whole_notebook:
            warnings.append(
                'settings.notebook_title_format に {topic} が無く、settings.audio.scope が notebook なので、'
                'どのトピックの音声にも、その日の全トピックの記事が入る'
            )
    if 'timezone' in settings:
        try:
            ZoneInfo(settings['timezone'])
        except Exception:
            errors.append(f"settings.timezone: 不明なタイムゾーン {settings['timezone']!r}（例: Asia/Tokyo）")
    if 'language' in settings and not isinstance(settings['language'], str):
        errors.append('settings.language: 文字列である必要がある（例: ja）')
    limits = settings.get('limits') or {}
    if not isinstance(limits, dict):
        errors.append('settings.limits: マッピング（per_feed / total / solo）である必要がある')
    else:
        unknown(limits.keys(), LIMITS_KEYS, 'settings.limits')
        for key in LIMITS_KEYS & set(limits):
            if not _positive_int(limits[key]):
                errors.append(f"settings.limits.{key}: 1 以上の整数")
    _validate_audio(settings.get('audio'), 'settings.audio', errors)
    _validate_audio(settings.get('solo_audio'), 'settings.solo_audio', errors)
    summary = settings.get('solo_summary')
    if 'solo_summary' in settings and not (isinstance(summary, str) and summary.strip()):
        errors.append('settings.solo_summary: 空でない文字列（記事の要点を聞く問い）')
    if 'audio_wait_minutes' in settings and not _non_negative_int(settings['audio_wait_minutes']):
        errors.append('settings.audio_wait_minutes: 0 以上の整数（分）')
    cleanup = settings.get('cleanup') or {}
    if not isinstance(cleanup, dict):
        errors.append('settings.cleanup: マッピングである必要がある')
    else:
        unknown(cleanup.keys(), CLEANUP_KEYS, 'settings.cleanup')
        if 'retention_days' in cleanup and not _positive_int(cleanup['retention_days']):
            errors.append('settings.cleanup.retention_days: 1 以上の整数')
        for key in ('enabled', 'dry_run'):
            if key in cleanup and not isinstance(cleanup[key], bool):
                errors.append(f"settings.cleanup.{key}: true / false")
        legacy = cleanup.get('legacy_title_formats') or []
        if not isinstance(legacy, list) or not all(isinstance(t, str) and '{date}' in t for t in legacy):
            errors.append('settings.cleanup.legacy_title_formats: {date} を含む文字列のリスト')
    if 'stale_feed_days' in settings and not _positive_int(settings['stale_feed_days']):
        errors.append('settings.stale_feed_days: 1 以上の整数')
    if 'max_age_hours' in settings and not _positive_int(settings['max_age_hours']):
        errors.append('settings.max_age_hours: 1 以上の整数（時間）')

    if errors:
        raise ConfigError('config.yaml に問題がある:\n' + '\n'.join(f"・{e}" for e in errors))
    return warnings


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load state.json ({e}). Starting with empty state.")
            return {}
    return {}


def save_state(state):
    with open(STATE_PATH, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=True)


def redact(text):
    """Secret がエラー通知経由で外部に漏れるのを防ぐ。"""
    text = str(text)
    for name in ('NOTEBOOKLM_AUTH_JSON', 'NOTIFY_WEBHOOK_URL', 'GITHUB_TOKEN'):
        value = os.environ.get(name)
        if value and len(value) > 8:
            text = text.replace(value, f'<{name} redacted>')

    # ログインの中身は JSON なので、個々のクッキー値が単体で現れることがある
    for raw_auth in _login_documents():
        try:
            for token in _iter_strings(json.loads(raw_auth)):
                if len(token) > 16:
                    text = text.replace(token, '<redacted>')
        except Exception:
            pass

    return text[:1500]


def _login_documents():
    """使っているログインの中身。環境変数か、前の回から引き継いだファイル（scripts/keep_session.py）。"""
    documents = [os.environ.get('NOTEBOOKLM_AUTH_JSON')]
    if os.environ.get('NOTEBOOKLM_HOME'):
        try:
            path = os.path.join(os.environ['NOTEBOOKLM_HOME'], 'profiles', 'default', 'storage_state.json')
            with open(path, encoding='utf-8') as f:
                documents.append(f.read())
        except OSError:
            pass
    return [d for d in documents if d]


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def run_notebooklm_json(args, retries=1, input_text=None):
    """notebooklm CLI を叩いて JSON を返す。retries>1 は冪等な操作にのみ使うこと。

    input_text は標準入力で渡す本文（`source add -`）。引数で渡すと Linux の 1 引数 128 KiB の上限に当たるし、
    失敗したときの通知はコマンドを載せるので、原稿の全文が Slack に出てしまう。
    """
    cmd = ['notebooklm'] + args + ['--json']
    # notebooklm login 等で取得した credentials (NOTEBOOKLM_AUTH_JSON) は環境変数として引き継がれます
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            result = subprocess.run(
                cmd, input=input_text, capture_output=True, encoding='utf-8', check=True, timeout=NOTEBOOKLM_TIMEOUT
            )
            return json.loads(result.stdout)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            last_error = e
            if attempt < retries:
                wait = 2**attempt
                print(f"Attempt {attempt}/{retries} failed ({type(e).__name__}). Retrying in {wait}s...")
                time.sleep(wait)
    raise last_error


AUTH_EXPIRED_HINT = (
    '認証切れ。手元のクローンで `git pull` してから `python3 scripts/setup.py renew` を実行すれば直る'
    '（CLI の版合わせ → ログイン → 確認 → シークレット更新 → 実行の見届けまでやる）。'
    '手作業なら、CI 専用プロファイルで `notebooklm -p ci login --fresh` をやり直し、'
    '`gh secret set NOTEBOOKLM_AUTH_JSON < ~/.notebooklm/profiles/ci/storage_state.json` '
    'でシークレットを更新すること。環境変数モードは書き戻し先が無く自動更新されないため、放置しても直らない。'
    ' default プロファイル（普段使い）を押し戻さないこと。ローカル利用のたびに Cookie が'
    'ローテーションされ、CI にコピーした固定値の寿命が縮む。'
    '更新しても同じエラーが続くなら、認証ではなく NotebookLM 側の変更。requirements-notebooklm.txt の'
    '版を上げる（Dependabot の PR か、notebooklm-py のリリースを確認）。'
)

# 失効したセッションでの CLI の message。出方は 2 通り見つかっている:
# - Google のログイン画面へ飛ばされる（2026-08）
# - notebook.google.com のページは返るが CSRF トークンが無い（2026-10-02〜05）。message は
#   "page structure has changed" と言うが、同じ CLI でも新しくログインしたプロファイルなら通ったので実態は失効
AUTH_EXPIRED_MARKERS = ('Authentication expired or invalid', 'CSRF token not found')


AUDIO_FAILED_NOTE = (
    '記事はノートブックに入ったが、音声を作れなかった。記事は既読にしてあり、音声だけを次の回に自動で作り直す'
    '（48 時間たっても作れなければあきらめる）。急ぐなら NotebookLM アプリから手動で生成できる。'
    'code が rate_limited なら、NotebookLM の利用枠（5 時間ごとと週ごと）を使い切っている。'
)

NOTEBOOK_URL_BASE = 'https://notebooklm.google.com/notebook/'


def _is_rate_limited(e):
    """利用枠の使い切りで失敗したか（CLI の code は版によって大文字・小文字の両方がある）。"""
    if not isinstance(e, subprocess.CalledProcessError):
        return False
    return 'rate_limited' in (_cli_error_envelope(e.stdout) or '').lower()


def _cli_error_envelope(stdout):
    """notebooklm CLI の JSON エラー封筒から code と message だけを取り出す。

    封筒以外（プレーンテキスト、JSON でない、error フラグが無い）は None を返す。
    """
    if not stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get('error'):
        return None
    parts = [str(payload[key]) for key in ('code', 'message') if payload.get(key)]
    return ': '.join(parts) or None


def describe_failure(e):
    """例外を、通知に載せられる説明文へ整形する。

    notebooklm CLI は `--json` 付きで失敗すると stdout に
    {"error": true, "code": ..., "message": ...} を出す。exit code だけを載せると
    認証切れもライブラリのバグも同じ 2 に潰れて区別がつかない（2026-08-05 の
    セッション失効に 2 週間気付けなかったのはこれが理由）。そこで封筒が読めた場合だけ
    code と message を添える。

    stdout/stderr の生の中身はセッションクッキーを運びうるので決して載せない。
    封筒の既知フィールドだけを拾うことで、redact() の後段防御に頼らずに済ませる。
    """
    if not isinstance(e, subprocess.CalledProcessError):
        return f"{type(e).__name__}: {e}"

    msg = f"NotebookLM command failed.\nCommand: {' '.join(e.cmd)}\nExit code: {e.returncode}"
    detail = _cli_error_envelope(e.stdout)
    if detail:
        msg += f"\n{detail}"
        if any(marker in detail for marker in AUTH_EXPIRED_MARKERS):
            msg += f"\n\n{AUTH_EXPIRED_HINT}"
    return msg


def get_or_create_notebook(title):
    """(ノートブックの ID, この実行で作ったか) を返す。"""
    print(f"Listing notebooks to find '{title}'...")
    notebooks_data = run_notebooklm_json(['list'], retries=3)
    for nb in notebooks_data.get('notebooks', []):
        if nb.get('title') == title:
            print(f"Found existing notebook: '{title}' (ID: {nb['id']})")
            return nb['id'], False

    print(f"Notebook '{title}' not found. Creating new one...")
    res = run_notebooklm_json(['create', title])
    return res['notebook']['id'], True


def strip_html(text):
    """RSSの配信文や記事ページからタグを落としてプレーンテキストにする。"""
    text = re.sub(r'<(script|style|svg|nav|footer|button|noscript)\b[^>]*>.*?</\1>', '', text, flags=re.S | re.I)
    text = re.sub(r'<br\s*/?>|</(?:p|div|li|h[1-6]|tr|pre|blockquote|section)\s*>', '\n', text, flags=re.I)
    text = re.sub(r'</t[dh]\s*>', ' ', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'[ \t]+', ' ', html.unescape(text))
    return re.sub(r'\s*\n\s*\n\s*', '\n\n', text).strip()


def _page_meta(page, key):
    """<meta property="og:title" content="..."> の中身。属性の順序と引用符はサイトによって違う。"""
    for tag in re.findall(r'<meta\s[^>]*>', page, flags=re.I):
        attrs = {
            name.lower(): double or single
            for name, double, single in re.findall(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag)
        }
        if key in (attrs.get('property'), attrs.get('name')):
            return html.unescape(attrs.get('content', '')).strip()
    return ''


def fetch_page(url):
    """記事ページを自分で読み、題名・説明・公開時刻・本文を返す。読めなければ None。

    使い道は 4 つ: sitemap には URL しか無いので本当の題名と公開日を補う / 本文の量から音声の長さを決める /
    NotebookLM が URL を取り込めなかったときに、本文をテキストで渡して救う / 題名しか配信しないフィードの
    記事（read_page）に本文を補う。
    名乗る User-Agent はフィードの取得と同じで、ブラウザのふりはしない。断られたら（403 など）あきらめる。
    """
    try:
        response = httpx.get(url, timeout=FEED_TIMEOUT, follow_redirects=True, headers={'User-Agent': USER_AGENT})
        if response.status_code >= 400:
            print(f"Note: could not read {url} (HTTP {response.status_code}).")
            return None
        page = response.text
    except Exception as e:
        print(f"Note: could not read {url} ({type(e).__name__}).")
        return None

    heading = re.search(r'<title[^>]*>(.*?)</title>', page, flags=re.S | re.I)
    title = ' '.join((_page_meta(page, 'og:title') or (strip_html(heading.group(1)) if heading else '')).split())
    if JUNK_TITLE_RE.search(title):
        return None
    published = None
    try:
        stamp = datetime.datetime.fromisoformat(_page_meta(page, 'article:published_time').replace('Z', '+00:00'))
        published = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    except ValueError:
        pass  # 載せていないサイトもある
    # 本文は <main>、無ければ <article>。どちらも無いページは、ナビや一覧を本文と取り違えるので空にする
    body = re.search(r'<main\b[^>]*>(.*)</main>', page, flags=re.S | re.I)
    body = body or re.search(r'<article\b[^>]*>(.*)</article>', page, flags=re.S | re.I)
    # <main> の終わりには、ほかの記事の一覧が付くことが多い。原稿に入れる本文（read_page）には、最初の <article> だけを使う
    article = re.search(r'<article\b[^>]*>(.*?)</article>', body.group(0), flags=re.S | re.I) if body else None
    return {
        'title': title,
        'description': _page_meta(page, 'og:description'),
        'published': published,
        'text': strip_html(body.group(1)) if body else '',
        'article': strip_html(article.group(1)) if article else '',
    }


def enrich_from_page(article, from_sitemap):
    """記事ページから、題名・説明・公開日・本文を補う。読めなければ何も変えずに False を返す。"""
    page = fetch_page(article['link'])
    if not page:
        return False
    article['description'] = page['description']
    article['page_text'] = page['text']
    if article.get('read_page') and (page['article'] or page['description']):
        # <article> が無いページは、どこまでがこの記事か決められないので、ページの説明文を要約として使う
        article['summary'] = page['article'] or page['description']
        article['has_content'] = bool(page['article'])
        article['from_page'] = True
    if from_sitemap:
        # sitemap の題名は URL の末尾から作った仮のもの。lastmod は「更新日」なので公開日で置き換える
        # （sitemap の既読は URL の集合で判定するので、時刻を変えても既読には影響しない）
        article['title'] = page['title'] or article['title']
        article['slug_title'] = not page['title']
        article['ts'] = page['published'] or article['ts']
    return True


def entry_summary(entry):
    """エントリの本文（配信されている範囲）をプレーンテキストで返す。

    content:encoded を配信しているフィードは全文が入ることもあるが、
    OpenAI のように description だけ（=要約のみ）のフィードもある。
    """
    contents = getattr(entry, 'content', None)
    raw = (contents[0].get('value') if contents else '') or getattr(entry, 'summary', '') or ''
    return strip_html(raw)


def entry_categories(entry):
    """RSS の <category> / Atom の <category term> を小文字の集合で返す。"""
    return {(tag.get('term') or '').strip().lower() for tag in getattr(entry, 'tags', None) or []} - {''}


def entry_has_content(entry, link):
    """フィードの配信テキストが記事の本文そのものか（要約ではないか）。

    - content:encoded / Atom <content> がある → 本文を配信している
    - リンクが #アンカー → 1 ページに全項目が並ぶ変更履歴で、項目のテキストがその項目の全部
      （Claude Platform のリリースノートは description に 1 日分の全文を入れている）
    記事ページが別にあって description / <summary> だけのフィード（OpenAI、中央値 149 字）は
    要約なので False。長さでは決めない: OpenAI の要約は最長 683 字、リリースノートの全文は
    短い日で 100 字足らずと重なっている。
    テキスト投入時の但し書き（「本文」か「要約のみ」か）をこれで切り替える。
    """
    contents = getattr(entry, 'content', None)
    if contents and strip_html(contents[0].get('value') or ''):
        return True
    return bool(urldefrag(link).fragment)


def build_text_source(article):
    """記事URLの代わりに投入するテキストソースをMarkdownで組み立てる。

    NotebookLM のフェッチャーを通らないのでボット判定に引っかからず、#アンカーのリンクで
    ページ全体を取り込むこともない。ただし中身はRSSが配信している範囲であって、記事の全文とは
    限らない。ラジオが「全文を読んだ」前提で語ると誤情報になるので、何が入っているか
    （本文か、要約だけか、タイトルだけか）を本文の先頭に必ず書く。
    """
    summary = article.get('summary') or ''
    reason = '記事ページをURLのまま取り込むと中身が正しく入らない配信元のため、'

    if article.get('source_mode') != TEXT_SOURCE_MODE:
        # URL で渡すはずの記事を、こちらで読めたページの本文で救う場合（rescue_unit）
        note = (
            '記事ページを NotebookLM が URL のまま取り込めなかったため、ページの本文を取り出して収録しています。'
            '図・表・動画の中身は含まれません。'
        )
        body = f"## 記事の本文（ページから取り出したもの）\n\n{article['page_text']}"
    elif summary and article.get('from_page'):
        # 題名しか配信しないフィードの記事（read_page）
        if article.get('has_content'):
            note = '公式の記事ページから本文を取り出して収録しています。図・表・動画の中身は含まれません。'
            body = f"## 記事の本文（ページから取り出したもの）\n\n{summary}"
        else:
            note = '公式の記事ページに付いている説明文のみを収録しています。**記事の全文ではありません。**'
            body = f"## ページの説明文（原文のまま）\n\n{summary}"
    elif summary and article.get('has_content'):
        # 変更履歴のRSS（1項目の全文が content:encoded に入っている）など
        note = (
            f'{reason}公式フィードが配信している本文をそのまま収録しています。'
            'フィードの本文が記事ページの全文と同じとは限りません。'
        )
        body = f"## 配信されている本文（フィード原文のまま）\n\n{summary}"
    elif summary:
        note = f'{reason}公式RSSが配信している要約文のみを収録しています。**記事の全文ではありません。**'
        body = f"## 配信されている要約（RSS原文のまま）\n\n{summary}"
    else:
        note = f'{reason}RSSにも要約文がなく、**タイトルと公開日しか判明していません。**'
        body = '## 本文\n\n（RSSに要約文が含まれていないため、タイトル以外の情報はありません）'

    return (
        f"# {article['title']}\n\n"
        f"> ⚠️ {note}\n"
        f"> ここに書かれていない内容を推測で補わず、詳細は「未確認」として扱ってください。\n\n"
        f"- 出典: {article['feed_name']}\n"
        f"- URL: {article['link']}\n"
        f"- 公開日: {_published_date(article)}\n\n"
        f"{body}\n"
    )


def _published_date(article):
    ts = article.get('ts')
    return ts.astimezone(LOCAL_TZ).strftime('%Y-%m-%d') if ts else '不明'


def build_digest_source(articles, title):
    """テキストで入れる複数の記事を、番号と出典の付いた 1 枚の原稿にまとめる。

    1 件ずつ別のソースにすると、NotebookLM は順番も境目も自分で決める。短い変更履歴が 10 件を超えると、
    別の製品の話が混ざる・何件も飛ばす・足りないところを一般論で埋める、が起きやすい。1 枚の原稿に番号順で
    並べ、項目ごとに「どこまで読めているか」を書いておけば、上から 1 件ずつ紹介するよう頼める。
    """
    parts = [
        f"# {title}\n\n"
        f"> ⚠️ 公式のフィードか記事ページにある範囲だけを {len(articles)} 項目に並べた原稿です。収録範囲が「要約のみ」"
        "「題名のみ」の項目は、**記事の全文ではありません。**\n"
        "> 項目どうしは別々の記事です。内容を混ぜたり、関連づけたりしないでください。\n"
        "> ここに書かれていない内容を推測で補わず、詳細は「未確認」として扱ってください。"
    ]
    for number, article in enumerate(articles, 1):
        summary = article.get('summary') or ''
        origin = '記事ページ' if article.get('from_page') else '公式フィード'
        extent = '題名のみ' if not summary else f'{origin}の本文' if article.get('has_content') else '要約のみ'
        parts.append(
            f"## {number}. {article['title']}（{article['feed_name']}）\n\n"
            f"- URL: {article['link']}\n"
            f"- 公開日: {_published_date(article)}\n"
            f"- 収録範囲: {extent}\n\n"
            f"{summary or '（題名以外の情報は配信されていません）'}"
        )
    return '\n\n---\n\n'.join(parts) + '\n'


def source_units(articles, topic):
    """記事を、ノートブックに入れるソースの単位に分ける。

    URL で渡す記事は 1 件で 1 ソース。テキストで渡す記事は、2 件以上あれば 1 枚の原稿にまとめる。
    返すのは {'articles', 'url', 'title', 'text'} の一覧で、url か (title, text) のどちらかが入る。
    """
    texts = [a for a in articles if a.get('source_mode') == TEXT_SOURCE_MODE]
    units = [
        {'articles': [a], 'url': a['link'], 'title': None, 'text': None}
        for a in articles
        if a.get('source_mode') != TEXT_SOURCE_MODE
    ]
    if len(texts) == 1:
        units.append(_text_unit(texts[0]))
    elif texts:
        title = f"{topic} まとめ（{len(texts)} 件）"
        units.append({'articles': texts, 'url': None, 'title': title, 'text': build_digest_source(texts, title)})
    return units


def _text_unit(article):
    # フィード名を添えるのは、変更履歴の "2.1.283" のようなタイトルだけでは何の話か分からないから
    # （URL投入のソースも "記事名 | サイト名" の形になるので揃う）
    title = f"{article['title']} | {article['feed_name']}"
    return {'articles': [article], 'url': None, 'title': title, 'text': build_text_source(article)}


def rescue_unit(article):
    """NotebookLM が取り込めなかった URL の記事を、こちらで読めたページの本文に差し替える。読めなければ None。"""
    if 'page_text' not in article:
        enrich_from_page(article, from_sitemap=False)
    if len(article.get('page_text') or '') < RESCUE_MIN_CHARS:
        return None
    return _text_unit(article)


def source_add_args(unit, notebook_id):
    """`notebooklm source add` の引数を組み立てる。テキストの本文は引数に載せず、標準入力（`-`）で渡す。"""
    if unit['url']:
        return ['source', 'add', unit['url'], '--notebook', notebook_id]
    # --title=... の形にするのは、記事タイトルが '-' で始まってもオプション扱いされないため。
    return ['source', 'add', '-', '--type', 'text', f"--title={unit['title']}", '--notebook', notebook_id]


def add_source(notebook_id, unit):
    print(f"Adding source: {unit['url'] or unit['title']}")
    return run_notebooklm_json(source_add_args(unit, notebook_id), input_text=unit['text'])['source']['id']


def wait_for_source(notebook_id, source_id):
    print(f"Waiting for source to be ready: {source_id}")
    try:
        subprocess.run(
            ['notebooklm', 'source', 'wait', source_id, '--notebook', notebook_id],
            check=True,
            timeout=SOURCE_WAIT_TIMEOUT,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        print(f"Warning: Source {source_id} did not become ready: {type(e).__name__}")
        return False


def add_sources_and_wait(notebook_id, articles, topic=None):
    """ソースを追加して読み込みを待つ。(使えるソース ID, 取り込めないと確定した [(url, title)], 失敗した [(記事, 理由)])。

    使える ID を返すのは `generate audio -s` で「この番組に入れた記事だけ」から音声を作るため。空なら音声は作らない。
    1 件の失敗で全体を止めない。NotebookLM が URL を取り込めなかった記事は、こちらでページを読めれば本文を
    テキストで入れ直す。それもだめなら「失敗」として返し、呼び出し元は未読のまま次の回に試し直す
    （2026-12 まで、失敗した記事も「流した」扱いで既読にしていて、2 か月で 4 件が黙って消えていた）。

    add が成功しても、サイトのボット対策ページを掴まされていることがある (タイトルが "Just a moment..." 等)。
    中身がないので削除して報告する。こちらは何度試しても同じなので、既読にしてよい。
    """
    added, failed = [], []
    for unit in source_units(articles, topic or DEFAULT_TOPIC):
        try:
            added.append((unit, add_source(notebook_id, unit)))
        except Exception as e:
            print(f"Warning: Failed to add source {unit['url'] or unit['title']}: {redact(e)}")
            failed += [(a, failure_reason(e)) for a in unit['articles']]

    ready = []
    for unit, sid in added:
        if wait_for_source(notebook_id, sid):
            ready.append((unit, sid))
        else:
            failed += [(a, 'NotebookLM の読み込みが終わらなかった') for a in unit['articles']]

    # 判定はURL投入分だけ。テキスト投入分はフェッチャーを通っていないので構造上
    # ボット対策ページになり得ず、こちらが付けたタイトルを誤検知するだけになる。
    fetched = [(unit['articles'][0], sid) for unit, sid in added if unit['url']]
    titles = source_titles(notebook_id) if fetched else {}
    blocked = remove_junk_sources(notebook_id, {a['link']: sid for a, sid in fetched}, titles)
    junk_urls = {url for url, _title in blocked}
    failed = [(a, reason) for a, reason in failed if a['link'] not in junk_urls]
    usable = [sid for unit, sid in ready if unit['url'] not in junk_urls]
    for article, sid in fetched:
        if article.get('slug_title') and article['link'] not in junk_urls and titles.get(sid):
            article['title'] = titles[sid]  # こちらでページを読めなかった sitemap の記事。NotebookLM が付けた題名を使う

    lost = [a for a in articles if a['link'] in junk_urls or any(a is f for f, _reason in failed)]
    for article in lost:
        unit = None if article.get('source_mode') == TEXT_SOURCE_MODE else rescue_unit(article)
        if not unit:
            continue
        try:
            sid = add_source(notebook_id, unit)
        except Exception as e:
            print(f"Warning: Failed to add the page text of {article['link']}: {redact(e)}")
            continue
        if wait_for_source(notebook_id, sid):
            print(f"Rescued {article['link']} with the text of the page.")
            usable.append(sid)
            blocked = [(url, title) for url, title in blocked if url != article['link']]
            failed = [(a, reason) for a, reason in failed if a is not article]

    print(f"{len(usable)} source(s) usable, {len(blocked)} blocked, {len(failed)} article(s) to retry.")
    return usable, blocked, failed


def failure_reason(e):
    """記事の一覧に添える 1 行の理由。CLI の code と message だけを使い、生の出力は載せない。"""
    detail = _cli_error_envelope(e.stdout) if isinstance(e, subprocess.CalledProcessError) else None
    return redact(detail or type(e).__name__).splitlines()[0][:200]


def source_titles(notebook_id):
    """{ソース ID: NotebookLM が付けた題名}。読めなければ空（判定を見送るだけで、本体は止めない）。"""
    try:
        listing = run_notebooklm_json(['source', 'list', '--notebook', notebook_id], retries=2)
    except Exception as e:
        print(f"Warning: source list failed; skipping junk detection: {redact(e)}")
        return {}
    return {s.get('id'): s.get('title') or '' for s in listing.get('sources', [])}


def remove_junk_sources(notebook_id, source_ids, titles):
    """ボット対策ページを掴んだソースを題名で見分けて削除し、[(url, title)] を返す。

    見逃しはラジオの質の問題であって配信は壊れないので、消せなくても警告ログにとどめて続行する。
    """
    blocked = []
    for url, sid in source_ids.items():
        title = titles.get(sid, '')
        if not JUNK_TITLE_RE.search(title):
            continue
        print(f"Junk source detected for {url} (title: '{title}'); removing it.")
        try:
            # -y は必須。source delete は確認プロンプトを出すので、TTY のない CI では
            # EOF で Abort になり削除が成立しない（junk を含んだまま音声が生成される）
            run_notebooklm_json(['source', 'delete', sid, '-y', '--notebook', notebook_id])
        except Exception as e:
            print(f"Warning: failed to remove junk source {sid}: {redact(e)}")
        blocked.append((url, title))
    return blocked


def audio_settings_for(config, topic, solo=False):
    """音声設定を (solo_audio →) topics.<topic>.audio → settings.audio → 既定 の順で解決する。

    language だけは settings.language が全体の既定（topics.<topic>.audio.language で上書き可）。
    トピックごとに format（deep-dive / brief / critique / debate）やプロンプトを変えるための入口。
    1 記事 1 本の番組は、まとめの番組とは頼み方が違う（順に紹介ではなく、その記事を掘り下げる）ので、
    settings.solo_audio があれば最後に上書きする。
    """
    settings = config.get('settings') or {}
    merged = {'language': settings.get('language', 'ja')}
    merged.update(settings.get('audio') or {})
    topic_cfg = (config.get('topics') or {}).get(topic) or {}
    merged.update(topic_cfg.get('audio') or {})
    if solo:
        merged.update(settings.get('solo_audio') or {})
    return merged


def audio_length_for(length, chars):
    """`length: auto` を、材料の文字数から CLI の short / default / long に直す。

    材料が少ないのに長い音声を頼むと、足りない分を一般論や推測で埋める。文字数が分からなければ default。
    境目は英文の目安で、short が 500 語まで、long が 3,300 語から（2026-12 の実測で、Claude のブログの
    多くが default、モデル発表のページが long になる）。
    """
    if length != 'auto':
        return length
    if chars is None:
        return 'default'
    return 'short' if chars < 3_000 else 'default' if chars < 20_000 else 'long'


def generate_audio(notebook_id, language='ja', prompt=None, length=None, fmt=None, source_ids=None, later=False):
    print(f"Triggering audio generation (language: {language}, format: {fmt or 'default'})...")
    # --no-wait のため、これは「生成の開始」であって「完了」ではない。
    # --json 付き(run_notebooklm_json)で呼ぶのは、失敗時に CLI の封筒(code/message)を通知に
    # 載せるため。利用枠を使い切ると rate_limited で失敗するが、exit code だけでは分からない。
    args = ['generate', 'audio', '--no-wait', '--notebook', notebook_id, '--language', language]
    if fmt:
        args += ['--format', fmt]
    if length:
        args += ['--length', length]
    # -s を渡すとその回に入れた記事だけから音声を作る。渡さなければノートブック全体（scope: notebook）
    for sid in source_ids or ():
        args += ['-s', sid]
    if later:
        args.append('--later')  # 枠が空いてから作る予約。時刻は NotebookLM が決める（数時間後になる）
    if prompt:
        args.append(prompt)
    result = run_notebooklm_json(args)
    # 標準出力を捕捉したので、ログには要点だけ残す
    print(f"Audio generation {result.get('status', 'triggered')} (task: {result.get('task_id')})")
    return result


def summarize_source(notebook_id, source_id, question, fresh):
    """1 本の記事の要点を NotebookLM に聞き、行の一覧で返す。聞けなくても番組は作るので、空を返すだけ。

    fresh は「この実行で作ったノートブックか」。--new は前の会話を消してから聞くので、記事どうしの話が
    混ざらない代わりに、人が同じノートブックで始めた会話も消してしまう。自分で作った直後だけ使う。
    """
    args = ['ask', '--notebook', notebook_id, '-s', source_id]
    if fresh:
        args += ['--new', '-y']
    try:
        answer = run_notebooklm_json([*args, question]).get('answer') or ''
    except Exception as e:
        print(f"Warning: could not summarize {source_id}: {failure_reason(e)}")
        return []
    # 引用番号（[1] や、出典に結び付かなかった [cite: 1]）と太字の記号を外す
    answer = re.sub(r'\s*\[(?:cite:\s*)?\d+(?:\s*[,\-–]\s*\d+)*\]', '', answer).replace('**', '')
    lines = [re.sub(r'^\s*(?:[-*・•]|\d+[.)])\s*', '', line).strip() for line in answer.splitlines()]
    return [line[:300] for line in lines if line][:SUMMARY_MAX_LINES]


# ---------------------------------------------------------------------------
# 番組（音声 1 本）の計画と制作
#
# 1 本に記事を詰め込むほど、NotebookLM は話を混ぜ、飛ばし、足りない分を推測で埋める。
# 1 記事に十分な中身があるフィード（公式ブログなど）は `episode: solo` で 1 記事 1 本にし、
# 短い更新が毎日何件も出るフィード（変更履歴など）は、トピックごとに 1 枚の原稿へまとめて 1 本にする。
# ---------------------------------------------------------------------------

# 番組の状態
STARTED = 'started'  # 生成を開始した。完成はまだ確かめていない
COMPLETED = 'completed'
QUEUED = 'queued'  # 利用枠がいっぱいで始められなかった。先に始めた音声が終わったら、この回のうちに始め直す
SCHEDULED = 'scheduled'  # この回のうちに枠が空かなかったので、NotebookLM に予約した（数時間後に作られる）
TEXT_ONLY = 'text_only'  # 材料が短すぎるので音声にせず、公式の文章を通知に載せる
NO_SOURCE = 'no_source'  # 取り込めた記事が 1 件も無い
AUDIO_FAILED = 'audio_failed'  # ソースは入ったが音声を作れなかった。次の回に音声だけ作り直す
NOT_PREPARED = 'not_prepared'  # ノートブックを用意できなかった。記事は未読のまま次の回に持ち越す

# state に残す記事の項目（作り直した番組を通知に載せるのに要る分だけ）
OPEN_ARTICLE_KEYS = ('title', 'link', 'feed_name', 'topic', 'source_mode', 'has_content')


@dataclass
class Episode:
    """音声 1 本分。"""

    topic: str
    articles: list
    solo: bool = False
    number: int = 0  # 同じ日のノートブックの中での通し番号。通知と音声の題名をこれで対応させる
    notebook_title: str = ''
    notebook_id: str = ''
    source_ids: list = field(default_factory=list)
    chars: int | None = None  # 材料の文字数（分からなければ None）
    task_id: str | None = None
    status: str = NOT_PREPARED
    error: Exception | None = None
    summary: list = field(default_factory=list)  # 要点（1 記事 1 本の番組だけ）
    blocked: list = field(default_factory=list)  # [(url, title)]
    failed: list = field(default_factory=list)  # [(記事, 理由)]
    at: str = ''  # 最初に作ろうとした時刻
    carried: bool = False  # 前の回に作れず、音声だけを作り直す番組か
    retried: bool = False  # この回のうちに、失敗した音声の作り直しを頼んだか

    @property
    def name(self):
        return self.articles[0]['feed_name'] if self.solo else f'{self.topic} まとめ'

    @property
    def included(self):
        """実際に取り込めた記事。取り込めなかった分は、通知の別の枠で知らせる。"""
        left = {url for url, _title in self.blocked} | {a['link'] for a, _reason in self.failed}
        return [a for a in self.articles if a['link'] not in left]

    def to_state(self):
        saved = {k: getattr(self, k) for k in ('topic', 'solo', 'notebook_title', 'notebook_id', 'source_ids')}
        saved |= {'chars': self.chars, 'task_id': self.task_id, 'at': self.at}
        saved['articles'] = [{k: a[k] for k in OPEN_ARTICLE_KEYS if k in a} for a in self.articles]
        return saved


def plan_episodes(articles, first_number=1):
    """選んだ記事を番組に分ける。並びは config.yaml の feeds: の順で、上にあるフィードほど先に利用枠を使う。"""
    episodes, digests = [], {}
    for article in sorted(articles, key=lambda a: (a.get('_order', 0), a.get('ts') or EPOCH)):
        topic = article.get('topic', DEFAULT_TOPIC)
        if article.get('solo'):
            episodes.append(Episode(topic, [article], solo=True))
        elif topic in digests:
            digests[topic].articles.append(article)
        else:
            digests[topic] = Episode(topic, [article])
            episodes.append(digests[topic])
    for number, episode in enumerate(episodes, first_number):
        episode.number = number
        episode.chars = material_chars(episode.articles)
    return episodes


def material_chars(articles):
    """音声の材料になる文字数。1 件でも分からない記事があれば None。

    URL で渡す記事は、ページを読んでいないか、読めた本文が短すぎれば（JavaScript で中身を出すページなど）
    「分からない」とする。短い記事と取り違えると、大事な記事の音声を min_chars で省いてしまう。
    """
    total = 0
    for article in articles:
        is_text = article.get('source_mode') == TEXT_SOURCE_MODE
        size = len(article.get('summary' if is_text else 'page_text') or '')
        if not is_text and size < RESCUE_MIN_CHARS:
            return None
        total += size
    return total


def produce_episode(config, episode, notebooks):
    """ソースを入れて音声の生成を始める。失敗は episode に書き残し、ほかの番組を止めない。

    notebooks は {題名: (ID, この実行で作ったか) か例外}。同じノートブックを何度も探さず、開けないと分かった
    ノートブックの番組はすぐ諦める（認証切れのとき、番組の数だけ待ち時間と通知を増やさない）。
    """
    title = notebook_title_for(config, topic=episode.topic)
    episode.notebook_title = title
    try:
        if title not in notebooks:
            try:
                notebooks[title] = get_or_create_notebook(title)
            except Exception as e:
                notebooks[title] = e
        if isinstance(notebooks[title], Exception):
            raise notebooks[title]
        episode.notebook_id, created = notebooks[title]
        episode.source_ids, episode.blocked, episode.failed = add_sources_and_wait(
            episode.notebook_id, episode.articles, episode.topic
        )
    except Exception as e:
        # 片方の番組が失敗しても、もう片方のラジオは配信する
        print(f"Error preparing '{episode.name}': {redact(e)}", file=sys.stderr)
        episode.status, episode.error = NOT_PREPARED, e
        return

    if not episode.source_ids:
        print(f"[{episode.name}] No usable sources; skipping audio generation.")
        episode.status = NO_SOURCE
        return
    settings = config.get('settings') or {}
    min_chars = audio_settings_for(config, episode.topic, episode.solo).get('min_chars') or 0
    if episode.chars is not None and episode.chars < min_chars:
        # 数行の要約から何分もの会話を作らせると、ほとんどが推測になる
        print(f"[{episode.name}] Only {episode.chars} characters of material; showing the text instead of audio.")
        episode.status = TEXT_ONLY
        return
    start_audio(config, episode)
    if episode.solo and settings.get('solo_summary'):
        episode.summary = summarize_source(
            episode.notebook_id, episode.source_ids[0], settings['solo_summary'], fresh=created
        )


def start_audio(config, episode, later=False):
    """音声の生成を始める。作れなくてもソースは入っているので、記事は既読にし、音声だけを次の回に作り直す。

    記事を未読のまま残すと、次の回に同じ URL をもう一度入れて重複するだけになる。
    利用枠がいっぱいなら QUEUED にして、start_queued がこの回のうちに始め直す。later なら、枠が空いてからの予約にする。
    """
    audio = audio_settings_for(config, episode.topic, episode.solo)
    try:
        result = generate_audio(
            episode.notebook_id,
            language=audio['language'],
            prompt=audio.get('prompt'),
            length=audio_length_for(audio.get('length'), episode.chars),
            fmt=audio.get('format'),
            # scope: run（既定）= この番組に入れた記事だけで 1 本。同じ日の別の回や別の番組の記事を混ぜない
            source_ids=episode.source_ids if episode.solo or audio.get('scope', 'run') == 'run' else None,
            later=later,
        )
    except Exception as e:
        if not later and _is_rate_limited(e):
            print(f"[{episode.name}] The usage limit is reached; waiting for it to free up.")
            episode.status = QUEUED
            return
        print(f"[{episode.name}] Audio generation failed: {redact(e)}", file=sys.stderr)
        episode.status, episode.error, episode.task_id = AUDIO_FAILED, e, None
        return
    episode.task_id = (result or {}).get('task_id')
    episode.status = SCHEDULED if (result or {}).get('status') == 'scheduled' else STARTED


def start_queued(config, episodes, later=False):
    """利用枠がいっぱいで始められなかった音声を、並びの順に始め直す。まだいっぱいなら、そこでやめる。"""
    for episode in episodes:
        if episode.status == QUEUED:
            start_audio(config, episode, later)
            if episode.status == QUEUED:
                break


def audio_artifacts(notebook_id):
    """{音声の ID: {'status', 'title', ...}}。読めなければ None（「失敗した」とは区別する）。"""
    try:
        listing = run_notebooklm_json(['artifact', 'list', '--type', 'audio', '--notebook', notebook_id])
    except Exception as e:
        print(f"Warning: could not read the audio list: {failure_reason(e)}")
        return None
    return {a.get('id'): a for a in listing.get('artifacts', [])}


def wait_for_audio(config, episodes, minutes):
    """音声の完成を見届ける。失敗した音声は 1 度だけ作り直させ、完成したら番号と出どころの分かる題名を付ける。

    生成中の音声は利用枠を多めに押さえ、完成すると余りを返す（無料枠を測った人の記録では、始めるとおよそ 45%、
    完成後はおよそ 28%）。朝に 10 本以上をまとめて始めると、使い切っていなくても途中で断られるので、1 本終わる
    たびに残りを始め直す。
    時間切れになった番組は「作成中」のまま残し、次の回の最初に確かめる（reopen_episodes）。
    """

    def in_progress():
        return [e for e in episodes if e.status == STARTED and e.task_id]

    waiting = in_progress()
    deadline = time.monotonic() + minutes * 60
    while waiting and time.monotonic() < deadline:
        time.sleep(AUDIO_POLL_SECONDS)
        for notebook_id in dict.fromkeys(e.notebook_id for e in waiting):
            artifacts = audio_artifacts(notebook_id) or {}
            for episode in [e for e in waiting if e.notebook_id == notebook_id]:
                artifact = artifacts.get(episode.task_id) or {}
                if artifact.get('status') == 'completed':
                    episode.status = COMPLETED
                    name_audio(episode, artifact.get('title') or '')
                elif artifact.get('status') == 'failed' and not episode.retried:
                    retry_audio(episode)
                elif artifact.get('status') == 'failed':
                    episode.status, episode.task_id = AUDIO_FAILED, None
                    episode.error = RuntimeError('音声の生成が 2 回続けて途中で失敗した')
        if any(e.status != STARTED for e in waiting):
            start_queued(config, episodes)
        waiting = in_progress()
    print('Audio: ' + ', '.join(f'{n} {status}' for status, n in Counter(e.status for e in episodes).items()))


def retry_audio(episode):
    print(f"[{episode.name}] The audio failed to render; retrying once.")
    episode.retried = True
    try:
        result = run_notebooklm_json(['artifact', 'retry', episode.task_id, '--notebook', episode.notebook_id])
        episode.task_id = result.get('task_id') or episode.task_id
    except Exception as e:
        episode.status, episode.error, episode.task_id = AUDIO_FAILED, e, None


def name_audio(episode, title):
    """音声の題名に、通知と同じ番号と出どころを付ける。1 冊に何本も並ぶので、題名だけでは選べない。"""
    prefix = f'{episode.number}. {episode.name}' if episode.number else episode.name
    if title.startswith(prefix):
        return
    args = ['artifact', 'rename', episode.task_id, f'{prefix}｜{title}'.rstrip('｜'), '--notebook', episode.notebook_id]
    try:
        run_notebooklm_json(args)
    except Exception as e:
        print(f"Warning: could not rename the audio of '{episode.name}': {failure_reason(e)}")


def reopen_episodes(state, now):
    """前の回までに完成を確かめられなかった番組を調べ、音声を作り直すものを返す。(作り直す番組, あきらめた番組の名前)

    まだ作成中のもの（利用枠の予約待ちを含む）は、state に残して次の回にまた見る。
    """
    keep, redo, given_up = [], [], []
    listings = {}
    for saved in state.get(OPEN_KEY) or []:
        fields = {k: v for k, v in saved.items() if k in Episode.__dataclass_fields__}
        episode = Episode(**fields, carried=True)
        if episode.task_id:
            if episode.notebook_id not in listings:
                listings[episode.notebook_id] = audio_artifacts(episode.notebook_id) or {}
            status = (listings[episode.notebook_id].get(episode.task_id) or {}).get('status')
            if status == 'completed':
                continue
        expired = now - datetime.datetime.fromisoformat(episode.at) > OPEN_AUDIO_MAX_AGE
        if episode.task_id and status != 'failed':
            # 一覧に出ないことは失敗の証拠にならない（作りはじめは出ないことがある）。期限までは待つ
            keep += [] if expired else [saved]
        elif expired:
            given_up.append(episode.name)
        else:
            episode.task_id = None
            redo.append(episode)
    state[OPEN_KEY] = keep
    return redo, given_up


def count_source_failures(state, failed, now):
    """取り込めなかった記事を日ごとに数え、別々の日に MAX_SOURCE_TRIES 回失敗した記事（あきらめる分）を返す。

    同じ日のやり直しは 1 回と数える。NotebookLM の数時間の不調で、記事をあきらめてしまわないため。
    """
    today = now.astimezone(LOCAL_TZ).date().isoformat()
    before = state.get(RETRIES_KEY) or {}
    counts = {a['link']: sorted({*before.get(a['link'], []), today}) for a, _reason in failed}
    given_up = [a for a, _reason in failed if len(counts[a['link']]) >= MAX_SOURCE_TRIES]
    for article in given_up:
        del counts[article['link']]
    # 今回失敗しなかった記事の記録は消える（取り込めたか、フィードから消えた）
    state[RETRIES_KEY] = counts
    return given_up


def episode_errors(episodes):
    """{説明文: [ノートブック名]}。同じ原因（認証切れなど）で何本も失敗したときに、1 通にまとめるため。"""
    errors = {}
    for episode in episodes:
        if episode.error:
            note = f'{AUDIO_FAILED_NOTE}\n\n' if episode.status == AUDIO_FAILED else ''
            errors.setdefault(note + describe_failure(episode.error), []).append(episode.notebook_title)
    return errors


def message_id(message):
    """同じ日に同じ失敗を知らせたかを見分ける印。state には文面ではなくこれだけを残す。"""
    return hashlib.sha256(message.encode()).hexdigest()[:12]


def read_usage():
    """利用枠の使用率（%）。例: {'five_hour': 63.2, 'weekly': 12.0}。読めなければ空で、番組づくりには影響させない。"""
    try:
        windows = run_notebooklm_json(['usage']).get('windows') or []
        return {w['kind']: round(w['used_percent'], 1) for w in windows}
    except Exception as e:
        print(f"Note: could not read the usage limits: {failure_reason(e)}")
        return {}


def _post_webhook(webhook_url, payload, label):
    try:
        response = httpx.post(webhook_url, json=payload, timeout=15.0)
        response.raise_for_status()
        print(f"{label} sent successfully.")
    except Exception as e:
        print(f"Failed to send {label.lower()}: {redact(e)}")


def post_text(webhook_url, text, label):
    """文章を Slack / Discord の形で送る。長ければ何通かに分ける。

    text は文章か、かたまり（番組 1 本分など）の一覧。一覧なら、かたまりの途中ではなく境目で分ける。
    1 つで上限を超えるかたまりだけは、行の切れ目で分ける。
    Discord は 1 通 2,000 字を超えると受け付けず、Slack は 4,000 字を超えると途中で切れて見える。
    """
    is_discord = 'discord.com' in webhook_url
    limit = 1900 if is_discord else 3800
    chunk = ''
    for block in [text] if isinstance(text, str) else text:
        for piece in [block] if len(block) <= limit else block.split('\n'):
            piece = piece[:limit]
            if chunk and len(chunk) + 1 + len(piece) > limit:
                _post_webhook(webhook_url, {'content': chunk} if is_discord else {'text': chunk}, label)
                chunk = piece
            else:
                chunk = f'{chunk}\n{piece}' if chunk else piece
    _post_webhook(webhook_url, {'content': chunk} if is_discord else {'text': chunk}, label)


def slack_safe(text, is_discord):
    """Slack の記法を壊す文字を実体参照にする（"Use <Image> ..." のような題名や説明がある）。Discord はそのまま。"""
    return text if is_discord else html.escape(text, quote=False)


def article_line(article, is_discord, bullet='・'):
    """記事 1 件の行。出典を辿れるように、必ずリンクを付ける。"""
    # テキスト投入のうち要約しか入っていない分は、ラジオの情報量が違うので明示する
    # （本文を配信しているフィードは印を付けない）
    summary_only = article.get('source_mode') == TEXT_SOURCE_MODE and not article.get('has_content')
    origin = f"（{article['feed_name']}{'・要約のみ' if summary_only else ''}）"
    if is_discord:
        return f"{bullet}{article['title']}{origin}\n  {article['link']}"
    return f"{bullet}<{article['link']}|{slack_safe(article['title'], is_discord)}>{origin}"


STATUS_NOTES = {
    STARTED: '',
    COMPLETED: '',
    SCHEDULED: '（音声は、利用枠が空いてから自動で作られるよ）',
    TEXT_ONLY: '（短い更新だけなので音声は作らず、公式の文章をそのまま載せるね）',
    NO_SOURCE: '（音声は未生成）',
    AUDIO_FAILED: '（音声は未生成。次の回に自動で作り直すよ）',
}  # QUEUED は、知らせる前に必ず別の状態になる


def episode_block(episode, is_discord, numbered, waited, notebook=''):
    """番組 1 本分の行。1 記事 1 本なら題名と要点、まとめなら記事の一覧を並べる。"""
    note = '（音声は作成中）' if waited and episode.status == STARTED else STATUS_NOTES.get(episode.status, '')
    if episode.carried:
        note = f'（前の回に作れなかった分）{note}'
    number = f'{episode.number}. ' if numbered and episode.number else ''
    articles = episode.included
    if episode.solo:
        points = episode.summary or [articles[0].get('description') or '']
        lines = [article_line(articles[0], is_discord, number or '・') + note]
        lines += [f'　　{slack_safe(point, is_discord)}' for point in points if point]
        return '\n'.join([notebook, *lines] if notebook else lines)
    lines = [f'{number}《{episode.topic}》{note}' + (f' {notebook}' if notebook else '')]
    for article in articles:
        lines.append(article_line(article, is_discord))
        if episode.status == TEXT_ONLY and article.get('summary'):
            lines += [f'　　{slack_safe(line, is_discord)}' for line in article['summary'].splitlines() if line.strip()]
    return '\n'.join(lines)


def headline(episodes):
    """通知の 1 行目。何が出て、ラジオが何本できたか。できていないものを「できた」と言わない。"""
    aired = [a for e in episodes if not e.carried for a in e.included]
    if aired:
        # どのフィード（企業）から新着があったかを集計
        sources = '、'.join(dict.fromkeys(a['feed_name'] for a in aired))  # 順序を保ったユニーク化
        first = f'🎙️ {sources} が新しい記事出してたよ（{len(aired)}件）'
    else:
        first = '🎙️ 新しい記事はなかったけど、前の回に作れなかったラジオを作り直したよ'
    count = Counter(e.status for e in episodes)
    if count[COMPLETED]:
        left = [f'{count[STARTED]} 本は作成中'] if count[STARTED] else []
        left += [f'{count[SCHEDULED]} 本は利用枠が空いてから'] if count[SCHEDULED] else []
        rest = f"（あと {'、'.join(left)}）" if left else ''
        return f'{first}\nラジオが {count[COMPLETED]} 本できたよ〜{rest}'
    if count[STARTED]:
        return f'{first}\nラジオの生成を開始したよ〜' + (f'（{count[STARTED]}本）' if count[STARTED] > 1 else '')
    if count[SCHEDULED]:
        return f'{first}\n今日の利用枠がいっぱいだったから、ラジオは枠が空いてから自動で作られるよ'
    if count[TEXT_ONLY] == len(episodes):
        return f'{first}\n短い更新だけだったから、今回のラジオはおやすみ〜'
    return f'{first}\nラジオの生成は開始できなかったよ（理由は下の注記か別の通知を見てね）'


def send_notification(webhook_url, episodes, waiting=(), given_up=(), waited=False, told=()):
    """この回の番組と、流せなかった記事を知らせる。

    waiting: 1 回の上限を超えて次の回にまわした記事。given_up: 何日も取り込めず、あきらめて既読にした記事。
    waited: 音声の完成を待ったか。待っていなければ、作成中のものを「開始した」とだけ言う。
    told: 流せなかったこと（次の回にまわしたことを含む）を、前の回で知らせてある記事の URL。繰り返さない。
    """
    if not webhook_url:
        print("No notification Webhook URL configured. (NOTIFY_WEBHOOK_URL is empty)")
        return
    is_discord = 'discord.com' in webhook_url

    def notebook_link(episode):
        url = f'{NOTEBOOK_URL_BASE}{episode.notebook_id}'
        return f'{episode.notebook_title}\n  {url}' if is_discord else f'<{url}|{episode.notebook_title}>'

    shown = [e for e in episodes if e.status != NOT_PREPARED and e.included]
    blocks = []
    for episode in shown:
        siblings = [e for e in shown if e.notebook_id == episode.notebook_id]
        # ノートブックへのリンクが無いと、アプリで命名規則から探すことになる。同じノートブックの番組が続くなら
        # リンクは最初の 1 本の上にだけ置き、番号で音声と対応させる
        first = episode is siblings[0] and bool(episode.notebook_id)
        own = notebook_link(episode) if first and len(siblings) == 1 else ''
        block = episode_block(episode, is_discord, len(siblings) > 1, waited, own)
        blocks.append(f'{notebook_link(episode)}\n{block}' if first and len(siblings) > 1 else block)

    parts = [headline(shown), *blocks] if shown else []
    unmade = [a for e in episodes if e.status == NOT_PREPARED for a in e.articles if a['link'] not in told]
    if unmade:
        # ラジオにできなくても、何が出たかは読めるようにする（認証切れの朝に、発表まで見逃さないため）
        lines = '\n'.join(
            article_line(a, is_discord)
            + (f"\n　　{slack_safe(a['description'], is_discord)}" if a.get('description') else '')
            for a in unmade
        )
        parts.append(f'📰 ラジオは作れなかったけど、新着はこれだよ（{len(unmade)}件）\n{lines}')
    fresh = [a for a in waiting if a['link'] not in told]
    if fresh:
        # 優先フィードの記事は、ラジオになるのを待たずに読めるように、全部並べる
        shown_waiting = fresh[: max(LIST_MAX, sum(a['must_see'] for a in fresh))]
        lines = '\n'.join(article_line(a, is_discord) for a in shown_waiting)
        more = f'\n…ほか {len(fresh) - len(shown_waiting)} 件' if len(fresh) > len(shown_waiting) else ''
        parts.append(f'📥 1 回の上限を超えたから、次の回にまわしたよ（{len(fresh)}件）\n{lines}{more}')
    if parts and len(waiting) > len(fresh):
        parts.append(f'📥 前の回からの順番待ちは、あと {len(waiting) - len(fresh)} 件（新しい記事が少ない回に流すね）')
    blocked = [url for e in episodes for url, _title in e.blocked]
    if blocked:
        lines = '\n'.join(f'・{url}' for url in blocked)
        parts.append(f'⚠️ 以下はサイトのボット対策で本文を取り込めなかったから、ラジオには入ってないよ\n{lines}')
    known = {*told, *(a['link'] for a in given_up)}
    failed = [(a, reason) for e in episodes for a, reason in e.failed if a['link'] not in known]
    if failed:
        lines = '\n'.join(f'{article_line(a, is_discord)}\n　　{slack_safe(why, is_discord)}' for a, why in failed)
        parts.append(f'⚠️ 以下は取り込みに失敗したよ。未読のまま残して、次の回に自動で試し直すね\n{lines}')
    if given_up:
        lines = '\n'.join(article_line(a, is_discord) for a in given_up)
        parts.append(f'🙅 {MAX_SOURCE_TRIES} 日続けて取り込めなかったから、あきらめて既読にしたよ\n{lines}')
    if parts:
        post_text(webhook_url, parts, 'Notification')


def send_no_news_notification(webhook_url):
    """新着ゼロでも一報入れる。沈黙が「新着なし」なのか「故障」なのか区別できるように。"""
    if webhook_url:
        post_text(webhook_url, '😪 今回は新着なしだったよ。ラジオはおやすみ〜', 'No-news notification')


def send_maintenance_warning(webhook_url, text):
    """メンテナンス（cleanup 等）の失敗。フィード取得の問題とは別の見出しで出す。"""
    if webhook_url:
        post_text(webhook_url, text, 'Maintenance warning')


def send_feed_warning(webhook_url, warnings):
    if not webhook_url or not warnings:
        return
    lines = "\n".join(f"・{name}: {reason}" for name, reason in warnings)
    post_text(webhook_url, f"⚠️ フィードに問題があるよ\n{lines}", 'Feed warning')


def send_stale_notification(webhook_url, articles):
    """鮮度の足切り（settings.max_age_hours）で流さなかった記事を知らせる。

    黙って消さない。読みたければ辿れるように題名とリンクを出す（障害明けは多いので先頭だけ）。
    """
    if not webhook_url or not articles:
        return
    unique = list({a['link']: a for a in sorted(articles, key=lambda a: a['ts'] or EPOCH, reverse=True)}.values())
    shown = unique[:LIST_MAX]
    is_discord = 'discord.com' in webhook_url
    lines = '\n'.join(article_line(a, is_discord) for a in shown)
    more = f"\n…ほか {len(unique) - len(shown)} 件" if len(unique) > len(shown) else ''
    text = (
        f"⏭ 公開から {MAX_AGE_HOURS} 時間以上たっていたので、ラジオには入れずに既読にしたよ（{len(unique)}件）\n"
        f"{lines}{more}"
    )
    post_text(webhook_url, text, 'Stale notification')


def send_error_notification(webhook_url, error_message, notebook_title=None):
    if not webhook_url:
        print("No notification Webhook URL configured. (NOTIFY_WEBHOOK_URL is empty)")
        return

    is_discord = "discord.com" in webhook_url
    error_message = redact(error_message)

    # GitHub Actionsの実行URLを組み立てる（環境変数から取得）
    github_run_url = ""
    server_url = os.environ.get('GITHUB_SERVER_URL')
    repository = os.environ.get('GITHUB_REPOSITORY')
    run_id = os.environ.get('GITHUB_RUN_ID')
    if server_url and repository and run_id:
        github_run_url = f"\n*実行ログ:* <{server_url}/{repository}/actions/runs/{run_id}|GitHub Actions Run>"

    if is_discord:
        notebook_info = f"ノートブック「{notebook_title}」" if notebook_title else "バッチ処理"
        discord_run_url = f"\n**実行ログ:** <{server_url}/{repository}/actions/runs/{run_id}>" if github_run_url else ""
        text = (
            f"⚠️ **Tech Radio 実行エラー発生**\n"
            f"{notebook_info}の処理中にエラーが発生しました。\n\n"
            f"**エラー内容:**\n```{error_message}```"
            f"{discord_run_url}"
        )
        payload = {"content": text}
    else:
        # Slack Block Kit フォーマット
        notebook_info = f"ノートブック「*{notebook_title}*」" if notebook_title else "バッチ処理"
        payload = {
            "blocks": [
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": "⚠️ Tech Radio 実行エラー発生", "emoji": True},
                },
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"{notebook_info} の処理中にエラーが発生しました。"},
                },
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*エラー内容:*\n```{error_message}```"}},
            ]
        }
        if github_run_url:
            payload["blocks"].append({"type": "context", "elements": [{"type": "mrkdwn", "text": github_run_url}]})

    _post_webhook(webhook_url, payload, 'Error notification')


# ---------------------------------------------------------------------------
# メンテナンス: 古いラジオの削除 / 停滞フィードの検知
#
# 削除は「このバッチが作ったノートブックだけ」が対象。タイトルが
# notebook_title_format の日付形式に完全一致しない限り候補にすら入らないので、
# 手動で作ったノートブックには構造的に触れない。
# ---------------------------------------------------------------------------


def _notebook_title_patterns(config):
    """削除対象を判定する正規表現の一覧。完全一致のみ（手動ノートを守る唯一の砦）。

    {topic} は config に実在するトピック名だけの選択肢に展開する。任意文字にマッチ
    させると「バッチ命名かどうか」の保証が消えるので、絶対に緩めないこと。
    """
    settings = config.get('settings', {})
    templates = [settings.get('notebook_title_format', 'Tech Radio {date}')]
    templates += (settings.get('cleanup') or {}).get('legacy_title_formats') or []
    # feeds[].topic に加えて topics: セクションの名前も候補にする（フィードを外した後も掃除できるように）
    topics = {f.get('topic', DEFAULT_TOPIC) for f in config.get('feeds', [])} | {DEFAULT_TOPIC}
    topics |= set((config.get('topics') or {}).keys())
    # 週 1 回の取りこぼし検査が作るノートブック（Tech Radio Recall {date}）も、古くなれば同じ規則で消す
    if (config.get('weekly_check') or {}).get('recall'):
        topics.add(RECALL_TOPIC)
        templates.append(recall_title_format(templates[0]))
    topic_re = '(?:' + '|'.join(re.escape(t) for t in sorted(topics)) + ')'

    patterns = []
    for template in templates:
        escaped = re.escape(template)
        escaped = escaped.replace(re.escape('{date}'), r'(\d{4}-\d{2}-\d{2})')
        escaped = escaped.replace(re.escape('{topic}'), topic_re)
        patterns.append(re.compile(escaped))
    return patterns


def cleanup_old_notebooks(config, webhook_url, now=None):
    settings = config.get('settings', {})
    cleanup_cfg = settings.get('cleanup') or {}
    if not cleanup_cfg.get('enabled', False):
        return

    retention_days = int(cleanup_cfg.get('retention_days', 7))
    dry_run = bool(cleanup_cfg.get('dry_run', True))
    # "Tech Radio {topic} {date}" → ^Tech\ Radio\ (?:AI|Infra)\ (\d{4}-\d{2}-\d{2})$ 等、完全一致で判定
    patterns = _notebook_title_patterns(config)

    now = now or datetime.datetime.now(LOCAL_TZ)
    cutoff = (now.astimezone(LOCAL_TZ) - datetime.timedelta(days=retention_days)).date()

    notebooks = run_notebooklm_json(['list'], retries=3).get('notebooks', [])
    targets = []
    for nb in notebooks:
        title = nb.get('title') or ''
        m = None
        for pattern in patterns:
            m = pattern.fullmatch(title)
            if m:
                break
        if not m:
            continue  # バッチ命名でないものは絶対に触らない
        try:
            nb_date = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if nb_date < cutoff:
            targets.append(nb)

    if not targets:
        print(f"Cleanup: no notebooks older than {retention_days} days.")
        return

    deleted, failed = [], []
    for nb in targets:
        if dry_run:
            print(f"Cleanup (dry-run): would delete '{nb['title']}' (ID: {nb['id']})")
            deleted.append(nb['title'])
            continue
        try:
            run_notebooklm_json(['delete', '-n', nb['id'], '-y'])
            print(f"Cleanup: deleted '{nb['title']}' (ID: {nb['id']})")
            deleted.append(nb['title'])
        except Exception as e:
            print(f"Cleanup: failed to delete '{nb['title']}': {redact(e)}")
            failed.append(nb['title'])

    if webhook_url:
        lines = '\n'.join(f"・{t}" for t in deleted)
        if dry_run:
            text = f"🧹 [ドライラン] {retention_days}日より古いラジオ {len(deleted)}件が削除対象だよ（まだ消してない）\n{lines}"
        else:
            text = f"🧹 {retention_days}日より古いラジオ {len(deleted)}件を削除したよ\n{lines}"
        if failed:
            text += '\n⚠️ 削除に失敗:\n' + '\n'.join(f"・{t}" for t in failed)
        post_text(webhook_url, text, 'Cleanup notification')


def check_stale_feeds(config, state, webhook_url, now=None):
    """毎月1日(settings.timezone 基準)に、30日以上新着のないフィードを知らせる。"""
    now = now or datetime.datetime.now(LOCAL_TZ)
    if now.astimezone(LOCAL_TZ).day != 1:
        return

    stale_days = int(config.get('settings', {}).get('stale_feed_days', 30))
    stale = []
    for feed_cfg in config.get('feeds', []):
        raw = state.get(feed_state_key(feed_cfg))
        last_new = raw.get('last_new') if isinstance(raw, dict) else None
        if not last_new:
            continue
        age = (now.astimezone(UTC) - datetime.datetime.fromisoformat(last_new)).days
        if age >= stale_days:
            stale.append((feed_cfg.get('name'), age))

    if not stale or not webhook_url:
        return
    lines = '\n'.join(f"・{name}: {age}日間新着なし" for name, age in stale)
    text = f"🩺 月次ヘルスチェック: 長期間新着のないフィードがあるよ（配信停止やサイト構造の変化かも）\n{lines}"
    post_text(webhook_url, text, 'Stale feed notification')


def run_maintenance(config, state, webhook_url):
    """本体処理の成否に影響させないメンテナンス。失敗しても警告通知のみ。"""
    try:
        cleanup_old_notebooks(config, webhook_url)
    except Exception as e:
        print(f"Warning: cleanup failed: {redact(e)}", file=sys.stderr)
        send_maintenance_warning(webhook_url, f'🧹 古いラジオの削除に失敗したよ（{type(e).__name__}）。次回また試すよ')
    try:
        check_stale_feeds(config, state, webhook_url)
    except Exception as e:
        print(f"Warning: stale feed check failed: {redact(e)}", file=sys.stderr)


# ---------------------------------------------------------------------------
# ページ更新の監視 (watch)
#
# サポートページなど「聴くコンテンツではないが即時に知りたい」更新を Slack に
# 通知するだけの経路。ラジオ（NotebookLM/音声）には一切流さない。
#
# 既読判定は watermark ではなく URL→lastmod の辞書で行う。RSS と違い同じ記事の
# lastmod が何度も動く（=再浮上する）ので、単一時刻の透かしでは表現できない。
# キーワードで絞った母集合は有界なので、辞書を丸ごと持っても肥大しない。
# ---------------------------------------------------------------------------


def send_watch_notification(webhook_url, name, updates):
    if not webhook_url:
        print("No notification Webhook URL configured. (NOTIFY_WEBHOOK_URL is empty)")
        return
    is_discord = 'discord.com' in webhook_url
    if is_discord:
        lines = '\n'.join(f"・[{kind}] {art['title']}\n  {art['link']}" for art, kind in updates)
    else:
        lines = '\n'.join(f"・[{kind}] <{art['link']}|{art['title']}>" for art, kind in updates)
    text = f"📌 {name} のページが更新されたよ（{len(updates)}件）\n{lines}"
    post_text(webhook_url, text, 'Watch notification')


def check_watch_pages(config, state, webhook_url):
    """config の watch 対象を確認し、更新を通知して state を進める。warnings を返す。"""
    warnings = []
    for watch_cfg in config.get('watch', []):
        name = watch_cfg.get('name')
        url = watch_cfg.get('url')
        prefix = watch_cfg.get('prefix')
        keywords = [k.lower() for k in watch_cfg.get('keywords', [])]
        print(f"Checking watch target: {name} ({url})")

        feed, problem = fetch_sitemap_feed(url, prefix)
        if problem:
            # 取得失敗時は state に触らない（一時的な404で全記事が「新規」に戻る事故を防ぐ）
            print(f"[watch:{name}] Warning: {problem}")
            warnings.append((name, problem))
            continue

        state_key = f'watch:{url}:{prefix}'
        raw = state.get(state_key)
        seen = raw.get('lastmod') if isinstance(raw, dict) else None
        first_run = seen is None

        current = {}
        updates = []
        for entry in feed.entries:
            slug = entry.link.lower()
            if keywords and not any(k in slug for k in keywords):
                continue
            ts = entry_time(entry)
            lastmod = ts.isoformat() if ts else ''
            current[entry.link] = lastmod
            if first_run:
                continue
            title = re.sub(r'^\d+\s*', '', entry.title)  # スラッグ先頭の記事ID番号を除く
            article = {'title': title, 'link': entry.link}
            if entry.link not in seen:
                updates.append((article, '新規'))
            elif seen[entry.link] != lastmod:
                updates.append((article, '更新'))

        if first_run:
            print(f"[watch:{name}] First run: recording {len(current)} matched pages without notifying.")
        elif updates:
            for art, kind in updates:
                print(f"[watch:{name}] {kind}: {art['link']}")
            send_watch_notification(webhook_url, name, updates)
        else:
            print(f"[watch:{name}] No changes among {len(current)} matched pages.")

        # sitemap から消えたページは追跡をやめる（current で丸ごと置き換え）
        state[state_key] = {'lastmod': current}

    return warnings


# ---------------------------------------------------------------------------
# フィードの取得と既読判定
#
# 既読判定の土台は「透かし(watermark)」= 処理した最新記事の公開時刻。
# 「既読IDの一覧」だけで判定すると、リストを有界にした瞬間に溢れた記事が未読へ戻る。
# 時刻は単調増加するので、フィードが何件返そうと、IDを何件捨てようと壊れない。
#
# ただし透かしだけでは 2 種類の記事を取り違える。
# - 前日付で後から差し込まれた記事: 透かしより古いので、現れた時点で既読扱いになる。
#   → 透かしから LOOKBACK だけ遡った範囲は「処理済み ID に無ければ未読」とみなす。
# - 公開時刻が後から動いた記事（編集で日付が付け直される Vercel、毎週日付が進む定期投稿）:
#   透かしより新しくなり、放送済みなのに新着扱いになる。
#   → 処理した記事の ID は必ず recent_ids に残し、ID で既読と分かるものは時刻を見ない。
# 振り返りの下限 floor は、そのフィードをこの方式で見始めた時点の透かし。移行前に処理した
# 記事は ID を残していないので、floor より前へは遡らない（遡ると 1 週間分を再放送する）。
# ---------------------------------------------------------------------------


def entry_time(entry):
    """エントリの公開時刻を aware な UTC datetime で返す。取得できなければ None。"""
    for attr in ('published_parsed', 'updated_parsed'):
        parsed = getattr(entry, attr, None)
        if parsed:
            return datetime.datetime(*parsed[:6], tzinfo=UTC)
    return None


def entry_key(entry):
    return getattr(entry, 'id', None) or getattr(entry, 'link', None)


def fetch_feed(url):
    """フィードを取得する。(feed, 問題の説明 or None) を返す。"""
    try:
        response = httpx.get(url, timeout=FEED_TIMEOUT, follow_redirects=True, headers={'User-Agent': USER_AGENT})
    except Exception as e:
        return None, f"取得失敗: {type(e).__name__}"

    if response.status_code >= 400:
        return None, f"HTTP {response.status_code}"

    feed = feedparser.parse(response.content)
    if not feed.entries:
        reason = "エントリが0件"
        if getattr(feed, 'bozo', False):
            reason += f" (パース失敗: {type(feed.bozo_exception).__name__})"
        return None, reason

    return feed, None


def fetch_sitemap_feed(url, prefix):
    """RSSを配信しないサイト向け: sitemap.xml をフィードに見立てる。

    prefix 配下のURLだけを記事として扱い、<lastmod> があれば公開時刻代わりに使う。
    lastmod は「最終更新日」なので、既存記事の修正で再浮上しうる。
    lastmod の無い sitemap (claude.com など) では ID のみで新着判定される。
    """
    try:
        response = httpx.get(url, timeout=FEED_TIMEOUT, follow_redirects=True, headers={'User-Agent': USER_AGENT})
    except Exception as e:
        return None, f"取得失敗: {type(e).__name__}"

    if response.status_code >= 400:
        return None, f"HTTP {response.status_code}"

    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as e:
        return None, f"パース失敗: {type(e).__name__}"

    ns = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
    entries = []
    for node in root.findall('sm:url', ns):
        loc = node.findtext('sm:loc', default='', namespaces=ns).strip()
        if not loc.startswith(prefix) or loc.rstrip('/') == prefix.rstrip('/'):
            continue
        entry = SimpleNamespace(
            id=loc,
            link=loc,
            title=loc.rstrip('/').rsplit('/', 1)[-1].replace('-', ' '),
        )
        lastmod = node.findtext('sm:lastmod', default='', namespaces=ns).strip()
        if lastmod:
            try:
                parsed = datetime.datetime.fromisoformat(lastmod.replace('Z', '+00:00'))
                entry.published_parsed = parsed.utctimetuple()
            except ValueError:
                pass
        entries.append(entry)

    if not entries:
        return None, f"{NO_MATCHING_URL}: {prefix}"
    return SimpleNamespace(entries=entries), None


def find_moved_prefix(prefix, seen):
    """sitemap から記事が消えたとき、既読の記事の転送先から新しい置き場所（prefix）を探す。無ければ None。

    2026-10 に claude.com の /blog/ が /resources/articles/ へ、anthropic.com の /engineering/ が /research/ へ
    移り、2 つのフィードが 1 か月近く何も流さなかった（26 本）。どちらも古い記事の URL は新しい場所へ転送して
    いたので、人がしていた「古い記事を開いて転送先を見る」をここでやる。2 件以上が同じ場所を指したときだけ信じる。
    """
    found = Counter()
    for url in sorted(u for u in seen if u.startswith(prefix))[-MOVE_SAMPLES:]:
        slug = url.rstrip('/').rsplit('/', 1)[-1]
        try:
            response = httpx.get(url, timeout=FEED_TIMEOUT, follow_redirects=True, headers={'User-Agent': USER_AGENT})
        except Exception:
            continue
        target = normalize_url(str(response.url))
        if response.status_code < 400 and target != normalize_url(url) and target.endswith(f'/{slug}'):
            # anthropic.com/claude- のように途中で終わる prefix は、最後の / より後ろをそのまま引き継ぐ
            found[target[: -len(slug)] + prefix.rsplit('/', 1)[1]] += 1
    moved_to, count = found.most_common(1)[0] if found else (None, 0)
    return moved_to if count >= 2 else None


def fetch_sitemap_articles(state, feed_cfg):
    """sitemap 型のフィードを、置き場所の引っ越しを追いながら読む。(feed, 問題, 引っ越しの記録 or None) を返す。

    引っ越し先は state に覚えておき、config.yaml を書き換えるまではそれを使う。
    """
    url, prefix = feed_cfg['url'], feed_cfg['prefix']
    raw = state.get(feed_state_key(feed_cfg))
    raw = raw if isinstance(raw, dict) else {}
    current = raw.get('moved_to') or prefix
    feed, problem = fetch_sitemap_feed(url, current)
    if not problem or not problem.startswith(NO_MATCHING_URL):
        return feed, problem, {'to': current, 'new': False} if current != prefix else None

    moved_to = find_moved_prefix(current, raw.get('seen', []))
    if not moved_to:
        return feed, problem, None
    feed, problem = fetch_sitemap_feed(url, moved_to)
    return feed, problem, None if problem else {'from': current, 'to': moved_to, 'new': True}


def feed_state_key(feed_cfg):
    """state のキー。

    sitemap 型は同一URLを prefix 違いで複数フィードが共有しうる（例: anthropic.com の
    /news/ と /engineering/）。URLだけをキーにすると2フィードが1つの既読状態を奪い合い、
    片方の記事が黙ってスキップされるので、キーに prefix を含めて分離する。
    """
    if feed_cfg.get('type') == 'sitemap':
        return f"sitemap:{feed_cfg['url']}:{feed_cfg['prefix']}"
    return feed_cfg['url']


def normalize_url(url):
    """sitemap の既読照合に使う形。末尾の / の有無だけで別の記事にしない。

    antigravity.google は 2026-09 に記事 URL の末尾へ / を付けた。既読集合と 1 件も一致しなくなり、
    全 24 記事が新着に見えて古い記事が再放送された。
    """
    return url.rstrip('/')


def read_sitemap_state(state, key, legacy_url, entries, moved=None):
    """sitemap 型フィードの既読URL集合を返す。(seen or None, 移行したか)。None は真の初回。

    旧形式（URLキー + watermark）が残っていれば、そこから既読集合を復元する。
    旧形式で「既読」だった条件 = recent_ids に載っている、または lastmod が透かし以前。
    moved は、この回に見つけた引っ越し。既読の URL も新しい場所のものに読み替える。
    """
    raw = state.get(key)
    if isinstance(raw, dict) and 'seen' in raw:
        seen = {normalize_url(u) for u in raw['seen']}
        if moved and moved['new']:
            seen = {moved['to'] + u.removeprefix(moved['from']) for u in seen if u.startswith(moved['from'])}
        return seen, False

    # config.yaml の prefix を引っ越し先に書き換えた直後。追いかけていた間の既読を引き継ぐ
    followed = moved_state_key(state, key, legacy_url)
    if followed:
        return {normalize_url(u) for u in state[followed]['seen']}, True

    legacy = state.get(legacy_url)
    if isinstance(legacy, dict) and legacy.get('watermark'):
        watermark = datetime.datetime.fromisoformat(legacy['watermark'])
        recent = set(legacy.get('recent_ids', []))
        seen = {normalize_url(e['id']) for e in entries if e['id'] in recent or (e['ts'] and e['ts'] <= watermark)}
        print(f"Migrating legacy watermark state to a seen-set ({len(seen)} read) for {key}.")
        return seen, True

    return None, False


def moved_state_key(state, key, url):
    """config.yaml の prefix を引っ越し先へ書き換えたとき、書き換える前の state のキーを返す。無ければ None。"""
    head = f'sitemap:{url}:'
    for other, raw in state.items():
        if other.startswith(head) and isinstance(raw, dict) and raw.get('moved_to') and head + raw['moved_to'] == key:
            return other
    return None


def read_feed_state(state, url):
    """(watermark, floor, recent_ids) を返す。未初期化・旧形式(IDのリスト)は初回実行として扱う。

    floor の無い state は振り返り導入前のもの。処理済み記事の ID を同時刻分しか残していないので、
    floor = 現在の透かしとして、それより前へは遡らない（遡ると処理済みの記事を再放送する）。
    """
    raw = state.get(url)
    if isinstance(raw, dict):
        watermark = raw.get('watermark')
        parsed = datetime.datetime.fromisoformat(watermark) if watermark else None
        floor = raw.get('floor')
        parsed_floor = datetime.datetime.fromisoformat(floor) if floor else parsed
        return parsed, parsed_floor, list(raw.get('recent_ids', []))
    if isinstance(raw, list):
        print(f"Migrating legacy state for {url} (treating as first run).")
    return None, None, []


def host_covered_until(state, url, own_key):
    """同じホストの別 RSS フィードが処理済みの範囲（その透かしの最大値）。無ければ None。

    全体版のフィードを狭いフィードに置き換えると、新しいフィードは初回扱いになり最新 1 件を処理する。
    その 1 件は置き換え前のフィードで放送済みのことが多い（2026-09-29 の置き換えで 4 件が再放送
    される計算だった）。同じホストで既に通った時刻より古ければ、初回の 1 件は流さない。
    """
    host = urlparse(url).netloc
    marks = []
    for key, raw in state.items():
        if key == own_key or key.startswith(('sitemap:', 'watch:')) or not isinstance(raw, dict):
            continue
        if raw.get('watermark') and urlparse(key).netloc == host:
            marks.append(datetime.datetime.fromisoformat(raw['watermark']))
    return max(marks) if marks else None


def read_threshold(watermark, floor):
    """この時刻以降の記事は「処理済み ID に無ければ未読」。None は初回（全件が未読）。"""
    if watermark is None:
        return None
    lookback = watermark - LOOKBACK
    return max(lookback, floor) if floor else lookback


def is_unread(entry_id, ts, threshold, recent_ids):
    # 処理済みの ID は、公開時刻が後から動いても既読（Vercel の日付付け直し、定期投稿の再浮上）
    if entry_id in recent_ids:
        return False
    if threshold is None or ts is None:
        return True
    # threshold は透かしから LOOKBACK 遡った時刻。透かしと同時刻の記事や、前日付で後から現れた
    # 記事は、処理済み ID に無い限り未読。ここを透かしちょうどで切ると、日付だけのフィードで
    # 上限により持ち越した同日の記事が消え(2026-09-22 Cloudflare Changelog: 同日 7 件中 4 件)、
    # 前日付で差し込まれた記事も消える(2026-09 の 7 日間で 14 件)。
    return ts >= threshold


def past_runs(state):
    """直近の実行記録（_runs）。記録が無い・壊れているときは空として扱う。"""
    runs = state.get(RUNS_KEY)
    return [run for run in runs if isinstance(run, dict)] if isinstance(runs, list) else []


def handled_links(state):
    """直近の実行記録で、流した・見送った・取り込めなかったのどれかに決まった記事の URL。"""
    return {
        link for run in past_runs(state) for kind in ('aired', 'skipped', 'blocked') for link in run.get(kind) or []
    }


def check_rss_feeds(config, state, now=None):
    """(candidates, feed_results, warnings) を返す。state はまだ変更しない。"""
    now = now or datetime.datetime.now(UTC)
    candidates = []
    feed_results = []
    warnings = []
    # ID だけを付け直された記事を見分けるための、直近の実行で扱い済みの URL（下の repeats）
    handled = handled_links(state)

    for order, feed_cfg in enumerate(config.get('feeds', [])):
        name = feed_cfg.get('name')
        url = feed_cfg.get('url')
        topic = feed_cfg.get('topic', DEFAULT_TOPIC)
        source_mode = feed_cfg.get('source_mode', 'url')
        is_sitemap = feed_cfg.get('type') == 'sitemap'
        solo = feed_cfg.get('episode') == 'solo'
        must_see = bool(feed_cfg.get('priority'))
        read_page = bool(feed_cfg.get('read_page'))
        print(f"Checking feed: {name} ({url})")

        moved = None
        if is_sitemap:
            feed, problem, moved = fetch_sitemap_articles(state, feed_cfg)
        else:
            feed, problem = fetch_feed(url)
        if problem:
            print(f"[{name}] Warning: {problem}")
            warnings.append((name, problem))
            continue

        # categories: RSS のカテゴリで絞る（OpenAI の Company / Startup / Global Affairs のような
        # 開発者向けでない投稿を落とす）。一致しない記事は最初から存在しないものとして扱うので、
        # 既読状態にも透かしにも影響しない。exclude（題名か URL にこの語があれば外す）も同じ扱い。
        wanted = set() if is_sitemap else {c.strip().lower() for c in feed_cfg.get('categories', [])}
        unwanted = [w.strip().lower() for w in feed_cfg.get('exclude', [])]
        filtered_out = 0
        entries = []
        for entry in feed.entries:
            eid = entry_key(entry)
            link = getattr(entry, 'link', None)
            if not eid or not link:
                continue
            title = getattr(entry, 'title', '(no title)')
            haystack = f'{title}\n{link}'.lower()
            if (wanted and not wanted & entry_categories(entry)) or any(w in haystack for w in unwanted):
                filtered_out += 1
                continue
            entries.append(
                {
                    'id': eid,
                    'ts': entry_time(entry),
                    'title': title,
                    'link': link,
                    'feed_name': name,
                    'feed_url': url,
                    'topic': topic,
                    # ボット対策で本文が取れないホストは、URLではなくRSSの配信内容を投入する
                    'source_mode': source_mode,
                    'summary': entry_summary(entry),
                    'has_content': bool(feed_cfg.get('full_text')) or entry_has_content(entry, link),
                    'read_page': read_page,
                    # 番組の分け方と優先順（plan_episodes / select_articles）
                    'solo': solo,
                    'must_see': must_see,
                    '_order': order,
                    'slug_title': is_sitemap,
                }
            )

        # 変更履歴には、同じ日の項目がどれも同じ題名のものがある（Claude Platform の「… release notes — 日付」）。
        # 原稿でも通知でも見分けられるように、リンクの # の後ろを題名に添える
        same_title = Counter(e['title'] for e in entries)
        for e in entries:
            anchor = unquote(urldefrag(e['link']).fragment)
            if anchor and same_title[e['title']] > 1:
                e['title'] += f"（{anchor.replace('-', ' ')}）"

        if not entries and filtered_out:
            # 絞り込みに合う記事が今の表示範囲に無いだけ（取得の失敗ではない）。通知はしない。
            # 既読状態も作らないので、合う記事が現れた回が初回になり、その最新 1 件を処理する
            print(f"[{name}] No entries left after filtering ({filtered_out} skipped).")
            continue
        if not entries:
            print(f"[{name}] Warning: 有効なエントリがありません")
            warnings.append((name, '有効なエントリがありません'))
            continue

        key = feed_state_key(feed_cfg)
        if is_sitemap:
            # sitemap は毎回全URLを返すので、既読URL集合の membership 判定が正確に成立する。
            # lastmod は「最終更新日」であり、古い記事の修正で動く。watermark(時刻)で判定すると
            # 4月の記事が7月の修正で「新着」に化けるので、lastmod は新着判定に使わない。
            seen, _migrated = read_sitemap_state(state, key, url, entries, moved)
            if moved and moved['new']:
                print(f"[{name}] The articles moved from {moved['from']} to {moved['to']}; following them.")
                warnings.append(
                    (
                        name,
                        f"記事の置き場所が {moved['from']} から {moved['to']} へ移っていたので、自動で追いかけた"
                        '（config.yaml の prefix も書き換えておくと確実）',
                    )
                )
            first_run = seen is None
            unread = entries if first_run else [e for e in entries if normalize_url(e['id']) not in seen]
            result = {
                'name': name,
                'url': url,
                'key': key,
                'mode': 'sitemap',
                'entries': entries,
                'first_run': first_run,
                'seen': seen or set(),
                'moved_to': moved['to'] if moved else None,
            }
        else:
            watermark, floor, recent_ids = read_feed_state(state, key)
            first_run = watermark is None
            recent_set = set(recent_ids)
            threshold = read_threshold(watermark, floor)
            unread = [e for e in entries if is_unread(e['id'], e['ts'], threshold, recent_set)]
            result = {
                'name': name,
                'url': url,
                'key': key,
                'mode': 'rss',
                'entries': entries,
                'first_run': first_run,
                'watermark': watermark,
                'floor': floor,
                'recent_ids': recent_ids,
            }

        # 余裕(headroom) = あと何件の新着で、その記事がフィードの表示範囲から押し出されるか。
        # 全体上限で枠が足りない回は、余裕の小さい記事から処理する（select_articles）。
        # sitemap は毎回全 URL を返すので押し出されない。
        if is_sitemap:
            for e in entries:
                e['_headroom'] = NEVER_SCROLLS_OUT
        else:
            by_age = sorted(entries, key=lambda e: e['ts'] or EPOCH, reverse=True)
            for rank, e in enumerate(by_age):
                e['_headroom'] = len(by_age) - rank

        unread.sort(key=lambda e: e['ts'] or EPOCH)
        latest_mode = feed_cfg.get('mode') == 'latest' and not is_sitemap
        result['latest'] = latest_mode

        # ID を付け直されただけの記事（2026-10-09 Claude Code Changelog: 既存の版の GUID と一部の日付が
        # 変わり、放送済みの 2.1.292・2.1.293 と見送った 2.1.287 を新着として流し、放送済みの 4 版を
        # 見送り通知に載せた）。URL が直近の実行記録で流した・見送った・取り込めなかったのどれかなら、
        # ID が新しくても読み終えた記事として扱う（新しい ID は advance_state が記録する）。
        # 同じ URL を複数の記事が持つフィードでは URL が記事を区別しないので、その URL には使わない。
        if not is_sitemap and not first_run and handled:
            link_counts = Counter(e['link'] for e in entries)
            is_repeat = [link_counts[e['link']] == 1 and e['link'] in handled for e in unread]
            repeats = [e for e, repeat in zip(unread, is_repeat, strict=True) if repeat]
            if repeats:
                unread = [e for e, repeat in zip(unread, is_repeat, strict=True) if not repeat]
                result['repeats'] = repeats
                warnings.append(
                    (
                        name,
                        f'{len(repeats)} 件の記事が新しい ID で現れたが、URL は流した（または見送った）記事なので'
                        'もう一度は流さずに既読にした',
                    )
                )
                for e in repeats:
                    print(f"[{name}] Re-issued ID for an article already handled: {e['link']}")

        # 鮮度の足切り（settings.max_age_hours）: 公開から時間が経ちすぎた記事は流さない。朝に最新情報を
        # 聞くためのラジオで、障害明けの溜まった記事や前日付で遅れて現れた記事を何日も後に流しても意味がない。
        # 「処理していない記事を既読にしない」の明示的な例外（mode: latest と同じ扱い）。見送った記事は
        # 既読にして Slack に一覧を出す（黙って消さない）。日付のない記事と sitemap は判定しない。
        # 実行のたびの点検。どちらも設定か取りこぼしの問題なので、直るまで毎回知らせる
        if not is_sitemap and not first_run and not latest_mode:
            if len(entries) >= WINDOW_WARN_MIN and len(unread) == len(entries):
                warnings.append(
                    (
                        name,
                        f'表示されている {len(entries)} 件がすべて未読。これより古い記事は処理する前にフィードから'
                        '消えたかもしれない（1 回の上限を上げるか、狭いフィードに替える）',
                    )
                )
        if not is_sitemap and source_mode != TEXT_SOURCE_MODE:
            pages = Counter(urldefrag(e['link']).url for e in entries if urldefrag(e['link']).fragment)
            shared = sum(n for n in pages.values() if n >= 2)
            if shared:
                warnings.append(
                    (
                        name,
                        f'{shared} 件の記事リンクが同じページの # 位置を指している。URL のままだとページ全体が毎回'
                        '入るので、source_mode: text にする',
                    )
                )

        # priority のフィードは「絶対に逃したくない」と決めたものなので、遅れても流す。
        stale = []
        if MAX_AGE_HOURS and not is_sitemap and not must_see:
            cutoff = now - datetime.timedelta(hours=MAX_AGE_HOURS)
            stale = [e for e in unread if e['ts'] is not None and e['ts'] < cutoff]
            if stale:
                unread = [e for e in unread if e['ts'] is None or e['ts'] >= cutoff]
        if stale and not first_run and not latest_mode:
            # 初回と latest は残りを全部既読にする回なので、見送りとして数えない（通知もしない）
            result['skipped'] = stale
            print(f"[{name}] Skipping {len(stale)} article(s) older than {MAX_AGE_HOURS}h.")
            for e in stale:
                print(f"[{name}] Stale, not aired: {e['link']}")

        if first_run and is_sitemap:
            # sitemap の lastmod は「更新日」なので、どれが最新の記事かは決められない。lastmod 順で
            # 1 件選ぶと、編集されただけの古いページや記事でないページを流してしまう
            # （Claude Code の週まとめで 4 月の Week 14、anthropic.com/claude- で募集ページを選んでいた）。
            # 初回は既読化だけにして、次回以降に現れた URL から放送する。
            picked = []
            print(
                f"[{name}] First run: marking all {len(entries)} URLs as read (a sitemap cannot tell which is newest)."
            )
        elif is_sitemap and len(unread) > max(SITEMAP_REBASELINE_MIN, len(entries) // 2):
            # 一度に半分以上の URL が未読 = 記事が増えたのではなく URL の形式が変わった（末尾の /、
            # 言語パスの付け替え等）。流すと古い記事の再放送になるので、既読を今の URL で付け直す
            picked = []
            result['rebaseline'] = True
            warnings.append(
                (
                    name,
                    f'URL {len(entries)} 件のうち {len(unread)} 件が一度に未読になった。URL の形式が変わったとみなし、'
                    '流さずに既読を付け直した',
                )
            )
            print(f"[{name}] {len(unread)}/{len(entries)} URLs look new at once: re-baselining instead of airing.")
        elif first_run:
            # 初回は最新1件だけ処理し、残りは既読にする（過去記事の洪水を防ぐ）
            picked = unread[-1:]
            covered = host_covered_until(state, url, key)
            if picked and (
                picked[0]['link'] in handled or (covered and picked[0]['ts'] and picked[0]['ts'] <= covered)
            ):
                # 同じホストの別フィード（置き換え前の全体版など）がこの時刻までを処理済みか、同じ記事を直近の
                # 回で流している（2026-12 に GitHub がフィードごと別のホストへ移った）。初回は既読化だけにする
                picked = []
                print(
                    f"[{name}] First run: marking all {len(entries)} entries as read (already covered by a feed on this host)."
                )
            else:
                print(f"[{name}] First run: marking all {len(entries)} entries as read, processing the latest one.")
        elif latest_mode:
            # アグリゲータ向け（mode: latest）: 古い順に消化せず「最新 N 件」だけ拾い、残りの未読は
            # 意図的に既読にする。「処理していない記事を既読にしない」ルールのフィード単位の例外で、
            # 流量の多いフィードが永遠に古い記事を流し続けるのを避けるための選択（docs/DESIGN.md）。
            picked = unread[-MAX_ARTICLES_PER_FEED:]
            if len(unread) > len(picked):
                print(
                    f"[{name}] latest mode: processing the newest {len(picked)} of {len(unread)} unread; skipping the rest."
                )
        else:
            # 古い順に処理する。上限を超えた分は「既読にせず」次回に持ち越す。
            # 1 記事 1 本のフィードと priority のフィードは、フィードごとの上限では切らない（select_articles が
            # 全フィードを見渡して、優先するものと新しいものから選ぶ）
            picked = unread if solo or must_see else unread[:MAX_ARTICLES_PER_FEED]
            result['unread'] = unread
            if len(unread) > len(picked):
                print(f"[{name}] {len(unread)} unread; processing {len(picked)}, carrying over the rest.")

        if solo or is_sitemap or read_page:
            # sitemap には題名も公開日も無く、1 記事 1 本の番組は本文の量で長さを決めるので、記事ページを読んでおく。
            # 題名しか配信しないフィード（read_page）は、ここで読んだ本文を原稿に入れるので、流す分を全部読む
            to_read = picked if read_page and not solo else picked[-MAX_PAGE_FETCHES:]
            misses = 0
            for article in reversed(to_read):
                misses = 0 if enrich_from_page(article, from_sitemap=is_sitemap) else misses + 1
                if misses == 3:
                    break  # このサイトは読ませてくれない（題名は NotebookLM が付けたもので補う）

        for article in picked:
            article['_first_run'] = first_run
            # 全体上限(select_articles)で落とさないための印。初回分と mode: latest 分は常に通す
            # （latest は最新記事なので、古い順の全体上限に掛けると毎回真っ先に落ちてしまう）
            article['_priority'] = first_run or latest_mode
            print(f"[{name}] New article: {article['title']}")

        candidates.extend(picked)
        feed_results.append(result)

    return candidates, feed_results, warnings


def _advance_sitemap_state(state, result, processed_ids, now):
    """sitemap 型の既読URL集合を進める。処理できなかった未読は集合に入れず持ち越す。"""
    current_ids = {normalize_url(e['id']) for e in result['entries']}
    picked_here = current_ids & {normalize_url(i) for i in processed_ids}

    if result['first_run'] or result.get('rebaseline'):
        seen = current_ids  # 初回・URL 形式の付け替え時は、今の URL をすべて既読にする
    else:
        # sitemap から消えたURLは追跡をやめる（集合が sitemap のサイズを超えて肥大しない）
        seen = (result['seen'] | picked_here) & current_ids

    key = result['key']
    prev = state.get(key)
    legacy = state.get(result['url'])
    entry = {'seen': sorted(seen)}
    if result.get('moved_to'):
        entry['moved_to'] = result['moved_to']
    if result['first_run'] or picked_here:
        entry['last_new'] = now.isoformat()
    else:
        # 新着なしでも last_new は引き継ぐ（停滞フィード検知のため）。移行時は旧形式から
        for source in (prev, legacy):
            if isinstance(source, dict) and source.get('last_new'):
                entry['last_new'] = source['last_new']
                break
    # 旧形式（URLキー + watermark）と、引っ越しを追いかけていた書き換え前のキーは、移行済みなので掃除する
    state.pop(moved_state_key(state, key, result['url']), None)
    state[key] = entry
    state.pop(result['url'], None)


def record_run(state, now, aired=(), skipped=(), blocked=(), first_run=(), **details):
    """この回に流したもの・見送ったもの・取り込めなかったものを state に残す（直近 MAX_RUN_HISTORY 回）。

    週 1 回の点検（scripts/weekly_check.py）が、フィードの中身と突き合わせて取りこぼしと二重放送を数えるために使う。
    実行ログは 90 日で消え、取り出すにも API が要るので、読み取りだけで済む state に置く。
    details は番組の本数と音声の結果、利用枠の使用率、知らせた警告の印など。空のものは残さない。
    """
    run = {'at': now.isoformat(), 'aired': aired, 'skipped': skipped, 'blocked': blocked, 'first_run': first_run}
    run |= {k: v for k, v in details.items() if v}
    state[RUNS_KEY] = [*past_runs(state), run][-MAX_RUN_HISTORY:]


def runs_today(state, now):
    """同じ日（LOCAL_TZ）の前の回までの記録。朝の見回りがやり直しを起動した回で、続きとして扱うために見る。"""
    today = now.astimezone(LOCAL_TZ).date()
    return [
        run
        for run in past_runs(state)
        if datetime.datetime.fromisoformat(run['at']).astimezone(LOCAL_TZ).date() == today
    ]


def is_unfinished(run):
    """その回に、作れなかった番組か、取り込めなかった記事が残ったか（main が 0 以外で終わる条件）。"""
    return bool(run.get('failed') or {AUDIO_FAILED, NOT_PREPARED, QUEUED} & (run.get('audio') or {}).keys())


def is_complete(run):
    """その回に、音声を作れて、作り残しも無かったか。使った CLI の版が動く証拠になる（scripts/install_cli.py）。"""
    return bool({STARTED, COMPLETED, SCHEDULED} & (run.get('audio') or {}).keys()) and not is_unfinished(run)


def save_progress(state, feed_results, episodes, now, **facts):
    """ここまでに作った番組の分だけ既読を進めて保存する。(保存した state, あきらめた記事) を返す。

    番組を 1 本作るたびに呼ぶ。途中で止まっても（時間切れなど）、作り終わった番組の記事を次の回にもう一度
    入れないため。渡された state は変えずに写しを進めるので、同じ回の中で何度呼んでも記録は 1 件になる。
    既読にするのは、取り込めた記事と、取り込めないと確定した記事だけ。失敗した分は未読のまま持ち越す。
    """
    saved = copy.deepcopy(state)
    planned = [e for e in episodes if not e.carried]
    failed = [pair for e in planned for pair in e.failed]
    given_up = count_source_failures(saved, failed, now)
    blocked = sorted({url for e in planned for url, _title in e.blocked} | {a['link'] for a in given_up})
    aired = [a['link'] for e in planned if e.status != NOT_PREPARED for a in e.included]
    done = {*aired, *blocked}
    articles = [a for e in planned for a in e.articles]
    processed = [a for a in articles if a['link'] in done]
    advance_state(saved, feed_results, processed, now, [a for a in articles if a['link'] not in done])

    still_open = [e.to_state() for e in episodes if e.status in (STARTED, QUEUED, SCHEDULED, AUDIO_FAILED)]
    saved[OPEN_KEY] = [*saved.get(OPEN_KEY, []), *still_open]
    record_run(
        saved,
        now,
        aired=aired,
        blocked=blocked,
        failed=sorted(saved[RETRIES_KEY]),
        last_number=max((e.number for e in planned if e.status != NOT_PREPARED), default=0),
        audio=dict(Counter(e.status for e in episodes)),
        **facts,
    )
    save_state(saved)
    return saved, given_up


def advance_state(state, feed_results, processed, now=None, unprocessed=()):
    """実際に処理できた記事の分だけ既読を進める。

    unprocessed は、選んだのに処理できなかった記事。初回と mode: latest は残りを全部既読にするので、
    これを渡さないと、取り込みに失敗した最新の 1 件まで既読になる。
    """
    now = now or datetime.datetime.now(UTC)
    processed_ids = {a['id'] for a in processed}
    # 同じ URL を複数のフィードが配信していた場合、ノートブックに入ったのは 1 件でも
    # 全フィードで「処理済み」として既読を進める(dedupe_by_link と対)。GUID はフィードごとに違う
    processed_links = {a['link'] for a in processed if a.get('link')}

    def is_processed(entry):
        return entry['id'] in processed_ids or entry.get('link') in processed_links

    for result in feed_results:
        if result.get('mode') == 'sitemap':
            _advance_sitemap_state(state, result, processed_ids | processed_links, now)
            continue

        key = result['key']
        entries = result['entries']
        prev_watermark = result['watermark']

        picked = [e for e in entries if is_processed(e)]
        # 初回はフィード全体を既読にする。mode: latest も、拾った回は残りの未読を意図的に既読にする
        # （拾えなかった回 = トピック失敗時は何も進めず、次回また最新を拾い直す）
        mark_all = result['first_run'] or (result.get('latest') and picked)
        if mark_all:
            dated = [e['ts'] for e in entries if e['ts']]
        else:
            # 鮮度の足切りで見送った記事と、ID だけ付け直された扱い済みの記事（repeats）も「読み終えた」扱いに
            # する（次回また見送り通知を出さない・同じ記事を流さない）
            consumed = picked + [e for e in [*result.get('skipped', []), *result.get('repeats', [])] if e not in picked]
            if not consumed:
                continue  # このフィードからは何も処理していない → 変更なし
            # 日付なしの記事しか処理しなかった場合も、既読(recent_ids)の記録は必要。
            # その場合 dated が空なので透かしは進めず維持する。
            dated = [e['ts'] for e in consumed if e['ts']]

        # 透かしは戻さない（フィードが縮んでも）。未来日付の記事では「今」より先へ進めない:
        # 誤った日付 1 件で透かしが未来へ飛ぶと、その日までの記事が全部既読扱いになる。
        new_watermark = max(dated) if dated else EPOCH
        if new_watermark > now:
            new_watermark = now
        if prev_watermark:
            new_watermark = max(new_watermark, prev_watermark)
        # 振り返りの下限。初回はこの時点の透かし（それ以前は全件既読にしたので遡る必要がない）
        floor = new_watermark if result['first_run'] else result.get('floor') or prev_watermark
        threshold = read_threshold(new_watermark, floor)

        if mark_all:
            # 全件既読。振り返り範囲に入る記事と日付なしの記事は、時刻では既読と判定できないので ID で覚える
            left = {a['link'] for a in unprocessed}
            recorded = [e['id'] for e in entries if (e['ts'] is None or e['ts'] >= threshold) and e['link'] not in left]
        else:
            # 処理した記事は時刻に関係なく ID で覚える（公開時刻が後から動いても再放送しない）。
            # 記録するのは「処理した」ものだけ。未処理の分まで載せると、持ち越したはずの記事や
            # 前日付で差し込まれた記事が既読扱いで消える。is_unread が振り返り範囲を未読に倒して
            # いるのは、このリストが処理済みの ID を正確に持つことが前提（見送りは意図的な既読なので載せる）。
            recorded = [e['id'] for e in consumed]

        merged = list(dict.fromkeys([*result['recent_ids'], *recorded]))
        kept = merged[-MAX_RECENT_IDS:]

        # 振り返り範囲の記事と日付なしの記事は、透かしでは既読判定できずこのリストにしか記録がない。
        # 上限で溢れさせると未読に戻ってしまうので、必ず残す（毎週日付が進む定期投稿もここで残り続ける）
        must_keep = {e['id'] for e in entries if e['ts'] is None or e['ts'] >= threshold}
        rescued = [i for i in merged if i in must_keep and i not in kept]

        state[key] = {
            'watermark': new_watermark.isoformat(),
            'floor': floor.isoformat(),
            'recent_ids': rescued + kept,
            # 最後に新着を確認した日時。停滞フィードの検知(check_stale_feeds)に使う。
            'last_new': now.isoformat(),
        }


def recall_title_format(template):
    """取りこぼし検査のノートブックの題名の型。{topic} の無い型でも、その日のラジオと同じ題名にしない。"""
    return template if '{topic}' in template else template.replace('{date}', f'{RECALL_TOPIC} {{date}}')


def notebook_title_for(config, topic=None, now=None):
    """ノートブック名は LOCAL_TZ（既定 JST）基準。runner は UTC なので明示しないと朝の回が前日名になる。"""
    now = now or datetime.datetime.now(LOCAL_TZ)
    today_str = now.astimezone(LOCAL_TZ).strftime('%Y-%m-%d')
    template = config.get('settings', {}).get('notebook_title_format', 'Tech Radio {date}')
    if topic == RECALL_TOPIC:
        template = recall_title_format(template)
    return template.format(date=today_str, topic=topic or DEFAULT_TOPIC)


def dedupe_by_link(candidates):
    """フィードをまたいで同じ URL の記事を 1 つにする(先勝ち)。

    同じ記事を配信する 2 つのフィード(例: vercel.com/blog/feed と vercel.com/atom は同一内容)を
    両方購読すると、同じ URL が 2 回ソース投入され、通知に 2 行出て、1 回あたりの上限枠も
    2 つ消費していた。落とした側のフィードの既読は advance_state が URL で照合して進める。
    """
    unique, seen_links = [], set()
    for article in candidates:
        link = article.get('link')
        if link and link in seen_links:
            continue
        if link:
            seen_links.add(link)
        unique.append(article)
    if len(unique) < len(candidates):
        print(f"Dropped {len(candidates) - len(unique)} duplicate URL(s) shared across feeds.")
    return unique


def _is_priority(article):
    return bool(article.get('_priority') or article.get('_first_run'))


def select_articles(candidates, now=None):
    """この回に流す記事を選ぶ。初回実行分（各フィード1件）と mode: latest 分（各フィード N 件）は常に通す。

    1 記事 1 本（episode: solo）の記事は、まとめの枠とは別に MAX_SOLO_EPISODES まで選ぶ。優先フィード
    （priority）を先に、その中では新しい順。上限に届くのは障害明けなどで溜まったときだけで、そのとき
    古い順に流すと、今日の発表が何日も後ろへ回る（2026-12 の Claude Blog は中央値 3.2 日遅れだった）。
    公開から max_age_hours を過ぎた優先フィードの記事は、ほかのフィードの新しい記事の後に回す。溜まった分が
    毎回の枠を使い切ると、待っているあいだにほかのフィードの記事が古くなり、流さずに見送られてしまう。

    まとめに入る記事は、優先フィードの分を必ず通し、残りの枠を、フィードの表示範囲から押し出されるまでの
    余裕が小さい記事から埋める。同じ余裕なら古い順。
    全体を古い順だけで切ると、障害明けのように古い記事を溜めたフィードが毎回枠を使い切り、
    表示件数の少ないフィードの記事が枠を得る前にフィードから消える（2026-08-20〜09-13 に 135 件。
    うち GitHub Changelog は 10 件 ≒ 1 日分しか表示せず、152 件中 101 件を失った）。
    同じフィードの中では古いほど余裕が小さいので、フィード内の「古い順に消化」は変わらない。
    """
    candidates = dedupe_by_link(candidates)
    now = now or datetime.datetime.now(UTC)
    oldest = now - datetime.timedelta(hours=MAX_AGE_HOURS) if MAX_AGE_HOURS else EPOCH

    def solo_rank(article):
        ts = article['ts'] or now
        return not _is_priority(article), ts < oldest, not article.get('must_see'), -ts.timestamp()

    solo = sorted([a for a in candidates if a.get('solo')], key=solo_rank)
    always = sum(_is_priority(a) for a in solo)
    selected_solo = solo[: max(MAX_SOLO_EPISODES, always)]

    shared = [a for a in candidates if not a.get('solo')]
    priority = [a for a in shared if _is_priority(a) or a.get('must_see')]
    rest = sorted(
        [a for a in shared if not (_is_priority(a) or a.get('must_see'))],
        key=lambda e: (e.get('_headroom', NEVER_SCROLLS_OUT), e['ts'] or EPOCH),
    )
    remaining = max(MAX_ARTICLES_TOTAL - len(priority), 0)
    selected = selected_solo + priority + rest[:remaining]
    if len(selected) < len(candidates):
        print(f"Capping articles from {len(candidates)} to {len(selected)}.")
    return selected


def waiting_articles(feed_results, selected):
    """選ばれずに次の回へ持ち越す記事。同じ URL を別のフィードの記事として選んだものは含めない。"""
    chosen = {a['link'] for a in selected}
    left = [e for r in feed_results for e in r.get('unread', []) if e['link'] not in chosen]
    return sorted(dedupe_by_link(left), key=lambda a: (not a['must_see'], a['_order']))


def check_config_command():
    """`--check-config`: config.yaml を検査して終了する。

    ネットワークにも NotebookLM にも state.json にも触れない（副作用ゼロ）。CI の test ジョブと
    ローカルの確認用。壊れた config は batch が走る前にここで止まる。
    """
    try:
        config = load_config()
        warnings = validate_config(config)
    except (ConfigError, yaml.YAMLError, OSError) as e:
        print(f"config.yaml NG\n{e}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"warning: {warning}")
    feeds = config.get('feeds') or []
    default_topic = (config.get('settings') or {}).get('default_topic', DEFAULT_TOPIC)
    topics = sorted({f.get('topic', default_topic) for f in feeds})
    print(f"config.yaml OK: {len(feeds)} feed(s), topics: {', '.join(topics)}")
    return 0


def main():
    if '--check-config' in sys.argv[1:]:
        sys.exit(check_config_command())

    webhook_url = os.environ.get('NOTIFY_WEBHOOK_URL')

    try:
        # 設定の読み込みと検査も try の中で行い、壊れた config も（ログだけでなく）通知に出す
        config = load_config()
        for warning in validate_config(config):
            print(f"Config warning: {warning}")
        apply_settings_overrides(config)
        state = load_state()

        candidates, feed_results, warnings = check_rss_feeds(config, state)

        # ページ更新監視（Slack通知のみ、ラジオ化しない）。失敗しても本体は止めない
        try:
            warnings += check_watch_pages(config, state, webhook_url)
        except Exception as e:
            print(f"Warning: watch check failed: {redact(e)}", file=sys.stderr)
            warnings.append(('ページ更新監視', f'失敗: {type(e).__name__}'))

        # 朝の見回りは、失敗した回を同じ朝のうちにやり直す。前の回で知らせたことを、やり直しのたびに繰り返さない
        run_at = datetime.datetime.now(UTC)
        earlier = runs_today(state, run_at)
        reported = {m for r in earlier for m in r.get('reported', [])}
        warned = {message_id(f'{name}: {reason}'): (name, reason) for name, reason in warnings}
        send_feed_warning(webhook_url, [w for mark, w in warned.items() if mark not in reported])
        # 鮮度の足切りで見送った記事（黙って消さず、一覧を知らせる）
        send_stale_notification(webhook_url, [e for r in feed_results for e in r.get('skipped', [])])

        # 前の回に作れなかった音声の作り直しを先に置く。同じ条件なら、待たせている方から枠を使う
        redo, abandoned = reopen_episodes(state, run_at)
        if abandoned:
            names = '、'.join(abandoned)
            send_maintenance_warning(webhook_url, f'🙅 {names} の音声は 48 時間作れなかったので、あきらめたよ')
        # 失敗した回のやり直しでは、その回が次にまわした記事に手を付けない。溜まっているときに、やり直すたびに
        # 上限まで新しい音声を作ると、利用枠を使い切ってまた失敗する
        put_off = set(earlier[-1].get('waiting', [])) if earlier and is_unfinished(earlier[-1]) else set()
        new_articles = select_articles([a for a in candidates if a['link'] not in put_off])
        waiting = waiting_articles(feed_results, new_articles)
        planned = plan_episodes(new_articles, max((r.get('last_number', 0) for r in earlier), default=0) + 1)
        facts = {
            'skipped': [e['link'] for r in feed_results for e in r.get('skipped', [])],
            'first_run': [r['name'] for r in feed_results if r['first_run']],
            'waiting': [a['link'] for a in waiting],
            'login': os.environ.get('NOTEBOOKLM_SESSION'),  # 前の回から引き継げたか（scripts/keep_session.py）
            # 使った CLI の版と、固定の版でなければ、代わりに使った元の固定（scripts/install_cli.py）
            'cli': os.environ.get('NOTEBOOKLM_CLI'),
            'instead_of': os.environ.get('NOTEBOOKLM_CLI_INSTEAD_OF'),
        }

        if not planned and not redo:
            print("No new articles detected.")
            send_no_news_notification(webhook_url)
            advance_state(state, feed_results, [])
            record_run(state, run_at, reported=list(warned), **facts)
            save_state(state)
            run_maintenance(config, state, webhook_url)
            return

        print(f"Detected {len(new_articles)} new articles in total; making {len(planned)} episode(s).")
        usage_before = read_usage()

        # 1. ノートブックの用意、ソースの追加と待機、音声の生成の開始。失敗は番組ごとに記録して先へ進む
        episodes = [*redo, *planned]
        for episode in redo:
            start_audio(config, episode)
        notebooks = {}  # 題名 -> (ID, この実行で作ったか)。開けなければ例外
        for episode in planned:
            episode.at = run_at.isoformat()
            produce_episode(config, episode, notebooks)
            save_progress(state, feed_results, episodes, run_at, reported=list(warned), **facts)

        # 2. 音声の完成を見届ける（settings.audio_wait_minutes。0 なら「開始した」ところで知らせる）
        if AUDIO_WAIT_MINUTES:
            wait_for_audio(config, episodes, AUDIO_WAIT_MINUTES)
        start_queued(config, episodes, later=True)
        errors = episode_errors(episodes)
        saved, given_up = save_progress(
            state,
            feed_results,
            episodes,
            run_at,
            told=[a['link'] for e in planned if e.status == NOT_PREPARED for a in e.articles],
            usage={'before': usage_before, 'after': read_usage()},
            reported=[*warned, *map(message_id, errors)],
            **facts,
        )

        # 3. 通知の送信（取り込めなかった記事は番組の一覧に載せず、正直に別枠で報告）
        told = {link for r in earlier for link in [*r.get('told', []), *r.get('failed', [])]}
        told |= {link for r in past_runs(state) for link in r.get('waiting', [])}
        send_notification(webhook_url, episodes, waiting, given_up, waited=bool(AUDIO_WAIT_MINUTES), told=told)

        # 4. メンテナンス（古いラジオの削除・停滞フィード検知。失敗しても本体は成功扱い）
        run_maintenance(config, saved, webhook_url)

        # 5. 失敗の報告
        for message, titles in errors.items():
            if message_id(message) in reported:
                print('The same error was already reported today; not repeating it.')
            else:
                send_error_notification(webhook_url, message, '、'.join(dict.fromkeys(titles)))
        if is_unfinished(saved[RUNS_KEY][-1]):
            # 0 以外で終わると、朝の見回り（.github/workflows/morning-tick.yml）が同じ朝のうちにやり直す
            sys.exit(1)
        passed_over = facts['instead_of']
        if passed_over and not any(is_complete(r) and r.get('instead_of') == passed_over for r in past_runs(state)):
            send_maintenance_warning(
                webhook_url,
                f"↩️ notebooklm-py {passed_over} では最後まで作れなかったので、前の {facts['cli']} でやり直したよ。"
                f"次の版が出るまで {facts['cli']} を使うね",
            )
        print("Batch process completed successfully.")

    except Exception as e:
        import traceback

        print(f"Unexpected error: {redact(traceback.format_exc())}", file=sys.stderr)
        send_error_notification(webhook_url, describe_failure(e))
        sys.exit(1)


if __name__ == '__main__':
    main()

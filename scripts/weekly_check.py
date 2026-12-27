#!/usr/bin/env python3
"""週 1 回の点検。結果を Slack / Discord に 1 通だけ送る（.github/workflows/weekly-check.yml から実行）。

1. フィードの健康状態: 取得できるか、実行のたびの警告（表示範囲あふれ・#位置リンク）が出ていないか、
   URL で渡しているフィードの最新記事ページが取れるか（ボット対策の確認ページ・中身のないページ）、
   別々に購読しているフィードの中身が同じになっていないか。
2. 突き合わせ: state.json の実行記録（_runs）と今のフィードを比べ、この 1 週間に
   「フィードに載ったのに流していない記事」と「二度流した記事」、まだ流れていない記事を数える。
3. 運転の記録: 何時に始まったか、音声はできたか、利用枠とログインの余裕。
4. 取りこぼし検査（config の weekly_check.recall: true のとき）: NotebookLM の Deep Research に
   この 1 週間の公式発表を探させ、購読しているサイトの記事なのにどのフィードにも無かったものを出す。

state.json は読むだけで書き換えない。NotebookLM で行うのは Deep Research 用のノートブックを 1 冊作ることだけで、
音声は作らない（そのノートブックは通常の掃除と同じ規則で retention_days 後に消える）。
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
from collections import Counter
from itertools import groupby
from pathlib import Path
from urllib.parse import urldefrag, urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radio_batch as rb  # noqa: E402

# 突き合わせの期間
WINDOW = datetime.timedelta(days=7)
# 直近 24 時間の記事は次の回で流れる途中なので「流していない」に数えない（1 日 1 回の実行を想定）
SETTLE = datetime.timedelta(hours=24)
# 通知に並べる件数
LIST_MAX = 8
# 記事ページの本文がこれより短ければ、JavaScript でしか中身を出さないページか確認ページとみなす
MIN_PAGE_TEXT = 400
# Deep Research の待ち時間（deep は 15〜30 分かかる）
RESEARCH_TIMEOUT = 1800
# 2 つのフィードの記事がこの割合以上重なっていたら、絞り込みが効かなくなったとみなす
SAME_FEED_RATIO = 0.8
SAME_FEED_MIN = 5
# CI 用のログインがこの日数を過ぎたら、更新を勧める（これまで 15〜50 日で切れている）
LOGIN_WARN_DAYS = 35
# 運転の記録に載せる番組の状態と、利用枠の種類
AUDIO_LABELS = {
    rb.COMPLETED: '完成',
    rb.STARTED: '開始',
    rb.SCHEDULED: '枠待ち',
    rb.TEXT_ONLY: '文章だけ',
    rb.AUDIO_FAILED: '音声の失敗',
    rb.NO_SOURCE: '取り込めず',
    rb.NOT_PREPARED: '用意できず',
}
USAGE_LABELS = {'five_hour': '5 時間', 'weekly': '週'}
# 記事ではないページ（norm した URL で見る）。Deep Research は発表の出典として、説明書・ヘルプ・障害情報・掲示板と、
# 更新履歴の一覧も挙げる。「購読の穴」に混ぜると、本当の穴が埋もれる（2026-12-27 は、並べた 8 件が全部これだった）。
# どのサイトにも当てるので、発表ページがありうる場所（/product/ など）は、更新履歴の下だけに絞る
NOT_ARTICLE_RE = re.compile(
    r'^(docs|help|support|status|community)\.'
    r'|/(docs|discussions|events)(/|$)'
    r'|/changelog/(product|product-group|month|label)/'
    r'|/(changelog|releases?|release-notes)$'
)
# 固定している notebooklm CLI の版（CI と setup.py も同じファイルを読む）と、新しい版の問い合わせ先
PIN_FILE = Path(__file__).resolve().parent.parent / 'requirements-notebooklm.txt'
PYPI_URL = 'https://pypi.org/pypi/notebooklm-py/json'
# 新しい版が、公開からこれだけたっても入っていなければ知らせる（更新の PR は公開の 7 日後に来る）
UPDATE_OVERDUE = datetime.timedelta(days=14)


def norm(url):
    """照合用の URL。# 以降・クエリ・末尾の / を落とし、ホストは小文字にする。"""
    parsed = urlparse(urldefrag(url).url)
    return f"{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def link_key(url):
    """記事単位の照合キー。norm と違い # 以降とクエリを残す（changelog は同じページの # 位置で版を分ける）。"""
    parsed = urlparse(url)
    key = f"{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
    if parsed.query:
        key += f"?{parsed.query}"
    if parsed.fragment:
        key += f"#{parsed.fragment}"
    return key


def site_of(url):
    """サイトの単位（blog.cloudflare.com と developers.cloudflare.com を同じ cloudflare.com とみなす）。"""
    host = urlparse(url).netloc.lower().split(':')[0]
    labels = host.split('.')
    return '.'.join(labels[-2:]) if len(labels) >= 2 else host


def recent_runs(state, now):
    runs = state.get(rb.RUNS_KEY)
    runs = runs if isinstance(runs, list) else []
    return [r for r in runs if now - datetime.datetime.fromisoformat(r['at']) <= WINDOW]


def reconcile(runs, results, now):
    """実行記録とフィードを突き合わせる。

    results は rb.check_rss_feeds の結果（state のコピーに対して回したもの）。
    流していない = 期間内（直近 24 時間を除く）に公開され、流した・見送った・取り込めなかったのどれでもなく、
    まだ未読で待っているのでもない記事。新しく足したフィードの初回分は既読化が仕様なので除く。
    sitemap は日付が更新日で「この 1 週間に出た記事」を決められないので、流していない記事は数えない。
    ただし、未読のまま待っている記事は数える。2026-12-20 の点検はこれを数えず、Claude のブログに
    16 本溜まっていたのに「問題なし」と報告した。
    """
    # 記録がある期間だけを見る。記録を取り始める前に流した記事を「流していない」と数えないため
    if not runs:
        return {
            'aired': set(),
            'aired_links': set(),
            'skipped': 0,
            'duplicates': [],
            'missed': [],
            'pending': [],
            'no_history': True,
        }
    start = max(now - WINDOW, min(datetime.datetime.fromisoformat(r['at']) for r in runs))
    # 流した・二度流した・流していないは記事単位（link_key）で数える。changelog は同じページの # 位置で
    # 版を分けるので、# を落とす norm で比べると別の版を流しただけで「二度流した」になり（2026-10-11 の点検で
    # Codex と Platform リリースノート）、1 本でも流したページの残りの版は「流していない」に数えられなかった
    aired_per_run = [{link_key(u) for u in r.get('aired', [])} for r in runs]
    aired_links = set().union(*aired_per_run)
    accounted = aired_links | {link_key(u) for r in runs for u in [*r.get('skipped', []), *r.get('blocked', [])]}
    first_run_feeds = {name for r in runs for name in r.get('first_run', [])}
    twice = Counter(u for links in aired_per_run for u in links)

    missed, pending = [], []
    for result in results:
        if result.get('mode') == 'sitemap':
            pending += [e for e in result.get('unread', []) if e['ts'] is None or e['ts'] <= now - SETTLE]
        if result.get('mode') != 'rss' or result['name'] in first_run_feeds or result.get('first_run'):
            continue
        threshold = rb.read_threshold(result['watermark'], result.get('floor'))
        recent = set(result['recent_ids'])
        for e in result['entries']:
            if e['ts'] is None or not (start <= e['ts'] <= now - SETTLE):
                continue
            if link_key(e['link']) in accounted:
                continue
            if rb.is_unread(e['id'], e['ts'], threshold, recent):
                pending.append(e)
            else:
                missed.append(e)
    return {
        # 取りこぼし検査（Deep Research が返す URL には # が無い）と照らすのはページ単位
        'aired': {norm(u) for r in runs for u in r.get('aired', [])},
        'aired_links': aired_links,
        'skipped': sum(len(r.get('skipped', [])) for r in runs),
        'duplicates': sorted(u for u, n in twice.items() if n >= 2),
        'missed': missed,
        'pending': pending,
        'no_history': False,
    }


def same_feeds(results):
    """別々に購読しているのに、中身がほとんど同じ RSS のフィードを探す。

    2026-12 に GitHub の changelog が別のホストへ移り、ラベル別の 3 つのフィードが、どれも全件を返すように
    なった。取得は成功するので警告は出ず、絞り込んでいたはずの記事が週に 5 本から 23 本に増えていた。
    """
    problems = []
    feeds = [(r['name'], {norm(e['link']) for e in r['entries']}) for r in results if r.get('mode') == 'rss']
    feeds = [(name, links) for name, links in feeds if len(links) >= SAME_FEED_MIN]
    for i, (name, links) in enumerate(feeds):
        for other, other_links in feeds[:i]:
            shared = len(links & other_links)
            if shared >= SAME_FEED_RATIO * min(len(links), len(other_links)):
                reason = f'{other} と中身がほぼ同じ（{len(links)} 件中 {shared} 件）。フィードの絞り込みが効いていない'
                problems.append((name, f'{reason}かもしれない'))
                break
    return problems


def moved_feeds(config, results):
    """記事の置き場所が移り、本体が自動で追いかけている sitemap のフィード。設定を直すまで毎週知らせる。"""
    prefixes = {f['name']: f.get('prefix') for f in config.get('feeds', [])}
    return [
        (r['name'], f"記事の置き場所が移っている。config.yaml の prefix を {r['moved_to']} に書き換える")
        for r in results
        if r.get('moved_to') and r['moved_to'] != prefixes.get(r['name'])
    ]


def audio_cost(runs):
    """音声 1 本が 5 時間の枠の何 % を使ったか（要点を聞いた分も含む）。回ごとの値の中央値。測れる回が無ければ None。

    生成中の音声は枠を多めに押さえているので、全部の音声が完成した回だけで測る。途中で枠が戻った回は低く出る
    （2026-12-25 は、10 本作って 0% → 6.8%）。減っていなければ見分けられないので、平均ではなく中央値にする。
    """
    costs = []
    for run in runs:
        audio, usage = run.get('audio') or {}, run.get('usage') or {}
        before, after = ((usage.get(key) or {}).get('five_hour') for key in ('before', 'after'))
        made = audio.get(rb.COMPLETED)
        unsettled = audio.get(rb.STARTED) or audio.get(rb.AUDIO_FAILED)
        if not made or before is None or after is None or after < before or unsettled:
            continue
        costs.append((after - before) / made)
    return statistics.median(costs) if costs else None


def operation_lines(runs, now, login_date=None):
    """運転の記録を 1〜2 行で。仕組みが効いているか（朝に始まり、音声ができ、枠とログインに余裕があるか）を見る。"""
    facts = []
    starts = {}  # 日付 -> その日の最初の回の時刻
    for run in runs:
        at = datetime.datetime.fromisoformat(run['at']).astimezone(rb.LOCAL_TZ)
        starts[at.date()] = min(starts.get(at.date(), at), at)
    if starts:
        times = sorted(f'{at:%H:%M}' for at in starts.values())
        facts.append(f"1 日の最初の回は {'〜'.join(dict.fromkeys([times[0], times[-1]]))} に開始（{len(times)} 日分）")

    audio = Counter()
    for run in runs:
        audio.update(run.get('audio') or {})
    results = [f'{label} {audio[status]}' for status, label in AUDIO_LABELS.items() if audio[status]]
    if results:
        facts.append(f"番組は {'・'.join(results)}")

    usage = [(run.get('usage') or {}).get('after') or {} for run in runs]
    peaks = [(label, max(u.get(kind, 0) for u in usage)) for kind, label in USAGE_LABELS.items() if usage]
    if any(peak for _label, peak in peaks):
        cost = audio_cost(runs)
        per_audio = f'、音声 1 本で 5 時間の枠の {cost:.0f}%' if cost else ''
        facts.append('利用枠は最大 ' + '・'.join(f'{peak:.0f}%（{label}）' for label, peak in peaks) + per_audio)

    logins = [run['login'] for run in runs if run.get('login')]
    kept = f'（引き継ぎ {logins.count("kept")} / {len(logins)} 回）' if logins else ''
    try:
        days = (now.astimezone(rb.LOCAL_TZ).date() - datetime.date.fromisoformat(login_date or '')).days
        facts.append(f'ログインから {days} 日{kept}')
    except ValueError:
        days = 0  # 日付の記録が無い（手作業で更新した）

    versions = [version for version, _runs in groupby(run['cli'] for run in runs if run.get('cli'))]
    if versions:
        # 固定の版で作れず、前の版に戻してある（scripts/install_cli.py）
        passed_over = next((run.get('instead_of') for run in reversed(runs) if rb.is_complete(run)), None)
        note = f'（{passed_over} では作れなかったので、次の版を待っている）' if passed_over else ''
        facts.append(f"notebooklm-py {' → '.join(versions)}{note}")
    lines = [f"🎛 {'／'.join(facts)}"] if facts else []
    if days >= LOGIN_WARN_DAYS and logins.count('kept') < max(len(logins), 1):
        lines.append(
            '🔑 CI 用のログインは、これまで 15〜50 日で切れている。切れる前に、手元で '
            '`git pull` してから `python3 scripts/setup.py renew` を実行しておくと安心（3 分ほど）'
        )
    return lines


def probe_article(url):
    """記事ページが NotebookLM に取れそうか。問題があれば説明、なければ None。"""
    try:
        response = httpx.get(url, timeout=rb.FEED_TIMEOUT, follow_redirects=True, headers={'User-Agent': rb.USER_AGENT})
    except Exception as e:
        return f'記事ページを取得できない（{type(e).__name__}）'
    if response.status_code >= 400:
        blocked = response.headers.get('cf-mitigated') == 'challenge'
        return f'記事ページが HTTP {response.status_code}' + ('（ボット対策の確認ページ）' if blocked else '')
    title = re.search(r'<title[^>]*>(.*?)</title>', response.text, re.S | re.I)
    if title and rb.JUNK_TITLE_RE.search(title.group(1)):
        return f'記事ページがボット対策の確認ページ（{title.group(1).strip()[:40]}）'
    if len(rb.strip_html(response.text)) < MIN_PAGE_TEXT:
        return '記事ページに本文がほとんど無い（JavaScript でしか中身を出さないページかもしれない）'
    return None


def check_articles(config, results):
    """URL で渡しているフィードごとに、最新記事のページが取れるかを見る。"""
    modes = {f['name']: f.get('source_mode', 'url') for f in config.get('feeds', [])}
    problems = []
    for result in results:
        if modes.get(result['name']) == rb.TEXT_SOURCE_MODE or not result['entries']:
            continue
        newest = max(result['entries'], key=lambda e: e['ts'] or rb.EPOCH)
        problem = probe_article(newest['link'])
        if problem:
            problems.append((result['name'], problem))
    return problems


def build_query(config, now):
    """Deep Research への問い。weekly_check.recall_query があればそれ（{start} {end} を日付に置き換える）。"""
    start, end = (now - WINDOW).date().isoformat(), now.date().isoformat()
    custom = (config.get('weekly_check') or {}).get('recall_query')
    if custom:
        return custom.replace('{start}', start).replace('{end}', end)
    names = ', '.join(sorted({f['name'] for f in config.get('feeds', [])}))
    return (
        f'Between {start} and {end}, what did these sources officially announce, release or change: {names}? '
        'List each item with its official URL (company blog, changelog, release notes or documentation). '
        'Prefer first-party sources over news coverage.'
    )


def feed_scopes(config, results):
    """各フィードの守備範囲を [(接頭辞, 途中まで一致でよいか)] で返す。

    sitemap は設定の prefix（anthropic.com/claude- のように / で終わらないものは途中一致）。RSS は記事リンクの
    親パスの共通部分。ラベル別・カテゴリ別のフィードでも、記事はサイトの同じ場所（github.blog/changelog/ 等）に
    並ぶので、そこに置かれた記事は「絞り込みでわざと外したもの」とみなせる。
    """
    scopes = []
    for feed in config.get('feeds', []):
        if feed.get('type') == 'sitemap' and feed.get('prefix'):
            scopes.append((norm(feed['prefix']), not feed['prefix'].endswith('/')))
    for result in results:
        if result.get('moved_to'):
            scopes.append((norm(result['moved_to']), not result['moved_to'].endswith('/')))
        if result.get('mode') == 'sitemap' or not result['entries']:
            continue
        parents = [norm(e['link']).split('/')[:-1] for e in result['entries']]
        common = []
        for segments in zip(*parents, strict=False):  # 最短のパスで止める
            if len(set(segments)) != 1:
                break
            common.append(segments[0])
        if common:
            scopes.append(('/'.join(common), False))
    return scopes


def watch_matches(config, url):
    """Slack だけに知らせる監視（watch:）の対象か。本体と同じく URL に対するキーワードの部分一致で見る。"""
    for watch in config.get('watch') or []:
        if norm(url).startswith(norm(watch['prefix']) + '/'):
            keywords = [k.lower() for k in watch.get('keywords', [])]
            if not keywords or any(k in url.lower() for k in keywords):
                return True
    return False


def classify_found(found, aired, feed_links, followed_sites, scopes=(), watched=lambda url: False):
    """Deep Research が見つけた URL を分ける。

    - aired: ラジオで流したもの
    - in_feeds: どこかのフィードに載っている（見送り・絞り込み・待ちのどれか）
    - watched: Slack だけに知らせる監視の対象
    - filtered: 購読しているフィードの守備範囲にあるが、ラベル・カテゴリの絞り込みでわざと外しているもの
    - gaps: 購読しているサイトの、どのフィードの守備範囲にも入らない記事（購読の穴。
      /news/ の外にあった anthropic.com/claude-opus-5-5 がこれ）
    - elsewhere: 購読していないサイト（ニュースサイトや、まだ購読していない一次情報）
    記事の一覧ページ（anthropic.com/news など）と、購読しているサイトの記事ではないページ（NOT_ARTICLE_RE）は数えない。
    """
    groups = {'aired': [], 'in_feeds': [], 'watched': [], 'filtered': [], 'gaps': [], 'elsewhere': []}
    seen = set()
    for item in found:
        key = norm(item['url'])
        if not key or key in seen:
            continue
        seen.add(key)
        if key in aired:
            groups['aired'].append(item)
        elif key in feed_links:
            groups['in_feeds'].append(item)
        elif any(link.startswith(key + '/') for link in feed_links):
            continue  # 記事の一覧ページ
        elif watched(item['url']):
            groups['watched'].append(item)
        elif any(key.startswith(s) if partial else key == s or key.startswith(s + '/') for s, partial in scopes):
            groups['filtered'].append(item)
        elif site_of(item['url']) in followed_sites:
            if not NOT_ARTICLE_RE.search(key):
                groups['gaps'].append(item)
        else:
            groups['elsewhere'].append(item)
    return groups


def _notebooklm(args, timeout):
    """notebooklm CLI を --json で呼ぶ。失敗しても出力の JSON（エラーの種類）を読めるよう、例外に載せて返す。"""
    cmd = ['notebooklm', *args, '--json']
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, cmd, output=result.stdout, stderr=result.stderr)
    return json.loads(result.stdout)


def describe_recall_failure(e):
    """取りこぼし検査の失敗を短く説明する。CLI の出力からは既知のフィールド（種類と理由）だけを拾う。

    生の stdout/stderr はセッションクッキーを運びうるので載せない（rb.describe_failure と同じ方針）。
    """
    if isinstance(e, subprocess.TimeoutExpired):
        return f"notebooklm が {int(e.timeout)} 秒で終わらなかった"
    if not isinstance(e, subprocess.CalledProcessError):
        return type(e).__name__
    step = ' '.join(e.cmd[1:3])
    detail = rb._cli_error_envelope(e.output)
    if not detail:
        try:
            payload = json.loads(e.output or '')
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get('error'), str):
            detail = ': '.join(str(payload[k]) for k in ('status', 'error') if payload.get(k))
    return f"notebooklm {step} が終了コード {e.returncode} で失敗" + (f"（{detail}）" if detail else '')


def run_recall(config, now):
    """Deep Research を 1 回走らせ、見つかった [{url, title}] を返す。"""
    title = rb.notebook_title_for(config, topic=rb.RECALL_TOPIC, now=now)
    notebook_id = _notebooklm(['create', title], rb.NOTEBOOKLM_TIMEOUT)['notebook']['id']
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8') as f:
        f.write(build_query(config, now))
        query_path = f.name
    try:
        _notebooklm(
            [
                'source',
                'add-research',
                '--mode',
                'deep',
                '--no-wait',
                '--notebook',
                notebook_id,
                '--prompt-file',
                query_path,
            ],
            rb.NOTEBOOKLM_TIMEOUT,
        )
    finally:
        os.unlink(query_path)
    result = _notebooklm(
        ['research', 'wait', '-n', notebook_id, '--timeout', str(RESEARCH_TIMEOUT)], RESEARCH_TIMEOUT + 300
    )
    found = [
        {'url': s['url'], 'title': s.get('title') or s['url']} for s in result.get('sources') or [] if s.get('url')
    ]
    # レポート本文の中のリンクも拾う（出典として引用されたページ）
    for url in re.findall(r'https?://[^\s)\]>"\'<]+', result.get('report') or ''):
        found.append({'url': url.rstrip('.,'), 'title': url})
    return found


def _version_key(version):
    return tuple(int(n) for n in re.findall(r'\d+', version))


def overdue_update(now):
    """notebooklm-py の新しい版が、公開から UPDATE_OVERDUE たってもまだ入っていなければ (固定, 最新)、無ければ None。

    上流は非公式 API の変化を追いかけて頻繁に直している。古い版に留まったせいで 2026-10-02 から
    4 日止まった（Google の変更に対応した版は 10/01 に出ていた）。更新の PR は Dependabot が出し、設定していれば
    自動でマージされる（docs/OPERATIONS.md）ので、知らせるのは、それが止まっているときだけ。
    問い合わせに失敗したら黙って None。
    """
    try:
        pinned = re.search(r'notebooklm-py\[browser\]==([\w.]+)', PIN_FILE.read_text(encoding='utf-8')).group(1)
        releases = httpx.get(PYPI_URL, timeout=rb.FEED_TIMEOUT).json()['releases']
        newer = {
            version: datetime.datetime.fromisoformat(files[0]['upload_time_iso_8601'])
            for version, files in releases.items()
            # 0.9.0rc1 のような試用版と、取り下げられた版は、Dependabot も出さない
            if re.fullmatch(r'[\d.]+', version) and files and not files[0]['yanked']
            if _version_key(version) > _version_key(pinned)
        }
    except Exception:
        return None
    if not newer or now - min(newer.values()) < UPDATE_OVERDUE:
        return None
    return pinned, max(newer, key=_version_key)


def _link(url, title, is_discord):
    title = title.replace('\n', ' ').strip()[:70] or url
    return f"{title}\n  {url}" if is_discord else f"<{url}|{title}>"


def build_message(period, feed_total, warnings, article_problems, recon, recall, is_discord, update=None, extra=()):
    """週次点検の通知文。問題がなければ短く、あるときだけ中身を並べる。"""
    if recon.get('no_history'):
        summary = '突き合わせは、実行記録がたまる次回から'
    else:
        healthy = feed_total - len({name for name, _ in warnings if name})
        summary = (
            f"流した {len(recon['aired_links'])} 本・鮮度で見送り {recon['skipped']} 本・"
            f"二重 {len(recon['duplicates'])} 本・流していない {len(recon['missed'])} 本・"
            f"待ち {len(recon['pending'])} 本／フィード {healthy} / {feed_total} 本が問題なし"
        )
    lines = [f"🗓 週次点検（{period}）", summary, *extra]
    lines += _problem_lines(warnings, article_problems, recon, recall, is_discord)
    lines += _update_lines(update)
    return '\n'.join(lines)


def _update_lines(update):
    if not update:
        return []
    pinned, latest = update
    return [
        f"⬆️ notebooklm-py の新しい版が出て {UPDATE_OVERDUE.days} 日以上たつのに、まだ {pinned}（最新は {latest}）。"
        'Dependabot の更新 PR が、テストの失敗などで止まっていないかを見る'
    ]


def _problem_lines(warnings, article_problems, recon, recall, is_discord):
    lines = []
    if warnings:
        lines.append('⚠️ フィードの警告')
        lines += [f"・{name}: {reason}" for name, reason in warnings[:LIST_MAX]]
    if article_problems:
        lines.append('⚠️ 記事ページ（source_mode: text を検討）')
        lines += [f"・{name}: {problem}" for name, problem in article_problems[:LIST_MAX]]
    if recon['missed']:
        lines.append('⚠️ フィードに載ったのに流していない記事（原因を調べる価値あり）')
        lines += [
            f"・{_link(e['link'], e['title'], is_discord)}（{e['feed_name']}）" for e in recon['missed'][:LIST_MAX]
        ]
    late = [e for e in recon['pending'] if e.get('must_see')]
    if late:
        lines.append(f"⏳ 優先フィードなのに、1 日以上待っている記事（{len(late)} 件。limits.solo を上げる目安）")
        lines += [f"・{_link(e['link'], e['title'], is_discord)}（{e['feed_name']}）" for e in late[:LIST_MAX]]
    if recon['duplicates']:
        lines.append('⚠️ 二度流した記事')
        lines += [f"・{u}" for u in recon['duplicates'][:LIST_MAX]]
    if recall is not None:
        if isinstance(recall, str):
            lines.append(f"🔎 取りこぼし検査は今週は失敗した（{recall}）")
        else:
            followed = sum(len(recall[k]) for k in ('aired', 'in_feeds', 'watched', 'filtered', 'gaps'))
            lines.append(
                f"🔎 取りこぼし検査（Deep Research）: 購読中のサイトの記事 {followed} 件のうち、"
                f"流した {len(recall['aired'])}・フィードにある {len(recall['in_feeds'])}・"
                f"見張り中 {len(recall['watched'])}・絞り込みで外している {len(recall['filtered'])}・"
                f"購読の穴 {len(recall['gaps'])}"
            )
            lines += [f"・{_link(i['url'], i['title'], is_discord)}" for i in recall['gaps'][:LIST_MAX]]
            others = Counter(site_of(i['url']) for i in recall['elsewhere'])
            if others:
                top = '、'.join(f"{site} {n}" for site, n in others.most_common(5))
                lines.append(f"購読していないサイト {len(recall['elsewhere'])} 件（{top}）")
    return lines


def main():
    webhook_url = os.environ.get('NOTIFY_WEBHOOK_URL')
    is_discord = bool(webhook_url and 'discord.com' in webhook_url)
    now = datetime.datetime.now(rb.UTC)
    period = f"{(now - WINDOW).astimezone(rb.LOCAL_TZ):%m/%d}〜{now.astimezone(rb.LOCAL_TZ):%m/%d}"
    try:
        config = rb.load_config()
        rb.validate_config(config)
        rb.apply_settings_overrides(config)
        period = f"{(now - WINDOW).astimezone(rb.LOCAL_TZ):%m/%d}〜{now.astimezone(rb.LOCAL_TZ):%m/%d}"
        state = rb.load_state()
        # 本体と同じ取得・判定を、state のコピーに対して回す（本物の state は変えない）
        _candidates, results, warnings = rb.check_rss_feeds(config, copy.deepcopy(state), now=now)
        warnings += same_feeds(results) + moved_feeds(config, results)
        runs = recent_runs(state, now)
        recon = reconcile(runs, results, now)
        article_problems = check_articles(config, results)

        recall = None
        if (config.get('weekly_check') or {}).get('recall'):
            if not (os.environ.get('NOTEBOOKLM_AUTH_JSON') or os.environ.get('NOTEBOOKLM_SESSION')):
                recall = 'NOTEBOOKLM_AUTH_JSON が無い'
            else:
                try:
                    found = run_recall(config, now)
                    feed_links = {norm(e['link']) for r in results for e in r['entries']}
                    followed = {site_of(f['url']) for f in config['feeds']}
                    followed |= {site_of(e['link']) for r in results for e in r['entries']}
                    recall = classify_found(
                        found,
                        recon['aired'],
                        feed_links,
                        followed,
                        feed_scopes(config, results),
                        lambda url: watch_matches(config, url),
                    )
                except Exception as e:
                    print(f"Recall check failed: {rb.redact(e)}", file=sys.stderr)
                    recall = rb.redact(describe_recall_failure(e))

        text = build_message(
            period,
            len(config['feeds']),
            warnings,
            article_problems,
            recon,
            recall,
            is_discord,
            update=overdue_update(now),
            extra=operation_lines(runs, now, os.environ.get('NOTEBOOKLM_AUTH_UPDATED')),
        )
        print(text)
        if webhook_url:
            rb.post_text(webhook_url, text, 'Weekly check')
    except Exception as e:
        print(f"Weekly check failed: {rb.redact(e)}", file=sys.stderr)
        if webhook_url:
            text = f"🗓 週次点検が失敗した（{period}）: {rb.redact(rb.describe_failure(e))}"
            rb.post_text(webhook_url, text, 'Weekly check failure')
        sys.exit(1)


if __name__ == '__main__':
    main()

"""番組（音声 1 本）の分け方と、作り終わるまでの流れのテスト。

1 記事 1 本（episode: solo）・優先（priority）・1 枚の原稿・取り込み失敗のやり直し・音声の完成確認を、
NotebookLM の CLI を模した FakeNotebookLM を相手に main() まで通して確かめる。通信はしない。
"""

import copy
import datetime
import json
import subprocess
import sys

import pytest

import radio_batch as rb
from scripts import install_cli

UTC = datetime.UTC
SLACK = 'https://hooks.slack.com/x'
BASE = datetime.datetime(2026, 6, 1, tzinfo=UTC)
HOUR = datetime.timedelta(hours=1)


def cli_error(code, message='だめだった'):
    stdout = json.dumps({'error': True, 'code': code, 'message': message}, ensure_ascii=False)
    return subprocess.CalledProcessError(1, ['notebooklm'], output=stdout)


class FakeNotebookLM:
    """notebooklm CLI の代わり。ノートブック・ソース・音声を持ち、呼ばれた引数を全部覚える。"""

    def __init__(self):
        self.calls = []
        self.notebooks = {}  # 題名 -> ID
        self.sources = {}  # ID -> {'title', 'url', 'text'}
        self.audio = {}  # ID -> {'id', 'title', 'status', 'sources', 'args'}
        self.refused_urls = set()  # source add が失敗する URL
        self.audio_errors = []  # generate audio のたびに先頭から投げる例外（None なら成功）
        self.renders = []  # 音声の結末。先頭から 1 本ずつ使い、無ければ 'completed'
        self.room = 99  # 同時に作れる音声の本数。生成中の音声が利用枠を押さえている様子をまねる
        self.answer = '1. 何が出たか [1]\n2. 何が変わるか [1, 2] [cite: 3]\n3. **試せること**'

    def __call__(self, args, retries=1, input_text=None):
        self.calls.append(args)
        handler = getattr(self, '_'.join(args[:2] if args[0] in ('source', 'artifact', 'generate') else args[:1]))
        return handler(args, input_text)

    def named(self, *head):
        return [c for c in self.calls if tuple(c[: len(head)]) == head]

    def list(self, args, _text):
        return {'notebooks': [{'id': i, 'title': t} for t, i in self.notebooks.items()]}

    def create(self, args, _text):
        self.notebooks[args[1]] = f'nb-{len(self.notebooks) + 1}'
        return {'notebook': {'id': self.notebooks[args[1]]}}

    def usage(self, args, _text):
        return {'windows': [{'kind': 'five_hour', 'used_percent': 12.34}, {'kind': 'weekly', 'used_percent': 5.0}]}

    def source_add(self, args, text):
        if args[2] in self.refused_urls:
            raise cli_error('SOURCE_ADD_FAILED', 'この URL は取り込めない')
        source_id = f'src-{len(self.sources) + 1}'
        title = next((a.split('=', 1)[1] for a in args if a.startswith('--title=')), f'{args[2]} の題名')
        self.sources[source_id] = {'title': title, 'url': args[2], 'text': text}
        return {'source': {'id': source_id}}

    def source_list(self, args, _text):
        return {'sources': [{'id': i, 'title': s['title']} for i, s in self.sources.items()]}

    def ask(self, args, _text):
        return {'answer': self.answer}

    def generate_audio(self, args, _text):
        error = self.audio_errors.pop(0) if self.audio_errors else None
        if error:
            raise error
        audio_id = f'audio-{len(self.audio) + 1}'
        used = [args[i + 1] for i, a in enumerate(args) if a == '-s']
        later = '--later' in args
        if not later and sum(a['status'] == 'in_progress' for a in self.audio.values()) >= self.room:
            raise cli_error('RATE_LIMITED')
        self.audio[audio_id] = {
            'id': audio_id,
            'title': f'自動の題名{len(self.audio) + 1}',
            'status': 'scheduled' if later else 'in_progress',
            'sources': used,
            'args': args,
        }
        return {'task_id': audio_id, 'status': 'scheduled' if later else 'pending'}

    def artifact_list(self, args, _text):
        for audio in self.audio.values():
            if audio['status'] == 'in_progress':
                audio['status'] = self.renders.pop(0) if self.renders else 'completed'
        return {'artifacts': [{k: a[k] for k in ('id', 'title', 'status')} for a in self.audio.values()]}

    def artifact_retry(self, args, _text):
        self.audio[args[2]]['status'] = 'in_progress'
        return {'task_id': args[2], 'status': 'in_progress'}

    def artifact_rename(self, args, _text):
        self.audio[args[2]]['title'] = args[3]
        return {}

    def texts(self):
        return [s['text'] for s in self.sources.values() if s['text']]


class Radio:
    """main() を 1 回ずつ回す舞台。feeds は {URL: [記事]}、state は回をまたいで引き継ぐ。"""

    def __init__(self, monkeypatch):
        self.nlm = FakeNotebookLM()
        self.feeds = {}
        self.pages = {}
        self.state = {}
        self.posted = []
        self.config = {}
        self.exit_code = None
        for name in ('MAX_ARTICLES_PER_FEED', 'MAX_ARTICLES_TOTAL', 'MAX_SOLO_EPISODES', 'AUDIO_WAIT_MINUTES'):
            monkeypatch.setattr(rb, name, getattr(rb, name))  # 設定による上書きを、テストの終わりに元へ戻す
        monkeypatch.setattr(rb, 'run_notebooklm_json', self.nlm)
        monkeypatch.setattr(rb.subprocess, 'run', lambda *a, **k: None)  # source wait は常に成功
        monkeypatch.setattr(rb.time, 'sleep', lambda s: None)
        monkeypatch.setattr(rb, 'fetch_page', self.pages.get)
        monkeypatch.setattr(rb, 'fetch_feed', lambda url: (rb.SimpleNamespace(entries=self.feeds[url]), None))
        monkeypatch.setattr(
            rb, 'fetch_sitemap_feed', lambda url, prefix: (rb.SimpleNamespace(entries=self.feeds[prefix]), None)
        )
        monkeypatch.setattr(rb, '_post_webhook', lambda url, payload, label: self.posted.append(payload))
        monkeypatch.setattr(rb, 'load_config', lambda: self.config)
        monkeypatch.setattr(rb, 'load_state', lambda: copy.deepcopy(self.state))
        monkeypatch.setattr(rb, 'save_state', lambda state: setattr(self, 'state', json.loads(json.dumps(state))))
        monkeypatch.setattr(sys, 'argv', ['radio_batch.py'])
        monkeypatch.setenv('NOTIFY_WEBHOOK_URL', SLACK)

    def run(self):
        """1 回まわして、その回に送った通知の文面を返す。"""
        self.posted.clear()
        self.exit_code = 0
        try:
            rb.main()
        except SystemExit as e:
            self.exit_code = e.code
        return '\n'.join(json.dumps(p, ensure_ascii=False) if 'blocks' in p else p['text'] for p in self.posted)


@pytest.fixture
def radio(monkeypatch):
    return Radio(monkeypatch)


def entry(name, hours=0, **fields):
    link = fields.pop('link', f'https://example.com/{name}')
    published = (BASE + hours * HOUR).timetuple()
    return rb.SimpleNamespace(id=link, link=link, title=name, published_parsed=published, **fields)


def page(title, text='本文' * 2000, hours=0, description='説明文', article=''):
    return {
        'title': title,
        'description': description,
        'published': BASE + hours * HOUR,
        'text': text,
        'article': article,
    }


SITEMAP = {'type': 'sitemap', 'url': 'https://s.example/sitemap.xml'}
BLOG = {**SITEMAP, 'name': 'Claude Blog', 'prefix': 'https://s.example/blog/', 'topic': 'Claude', 'episode': 'solo'}
CHANGELOG = {
    'name': 'Claude Code',
    'url': 'https://c.example/changelog.xml',
    'topic': 'Claude',
    'source_mode': 'text',
}
OTHER = {'name': 'Cloud', 'url': 'https://o.example/feed', 'topic': 'Infra', 'source_mode': 'text', 'full_text': True}


def blog_entry(slug, hours=0):
    return entry(slug, hours, link=f'https://s.example/blog/{slug}')


def warm_up(radio, feeds, **settings):
    """初回（既読化）を済ませ、次の回から新着を見られる状態にする。"""
    radio.config = {'feeds': feeds, 'settings': {'notebook_title_format': 'Radio {date}', **settings}}
    for feed in feeds:
        radio.feeds[feed.get('prefix') or feed['url']] = [blog_entry(f'old-{i}') for i in range(8)]
    for feed in feeds:
        if feed.get('type') != 'sitemap':
            radio.feeds[feed['url']] = [entry(f"{feed['name']}-old")]
    radio.run()
    radio.nlm.__init__()
    for key in ('_runs', '_open_audio'):  # 番号や持ち越しは、各テストの回から数え始める
        del radio.state[key]


def add(radio, feed, *entries):
    radio.feeds[feed.get('prefix') or feed['url']] += entries


# --- 番組の分け方 ----------------------------------------------------------------------


def test_solo_articles_get_their_own_audio_and_changelogs_share_one_manuscript(radio):
    """公式ブログは 1 記事 1 本、短い変更履歴は 1 枚の原稿にまとめて 1 本。混ぜない。"""
    warm_up(radio, [BLOG, CHANGELOG, OTHER], solo_summary='要点を 3 行で')
    radio.pages['https://s.example/blog/opus'] = page('Getting the most out of Opus', hours=5)
    add(radio, BLOG, blog_entry('opus'))
    add(radio, CHANGELOG, entry('2.1.300', 3, summary='Added A'), entry('2.1.301', 4, summary='Fixed B'))
    add(radio, OTHER, entry('Queues', 2, summary='Queues got faster'))

    text = radio.run()

    assert radio.exit_code == 0
    audio = list(radio.nlm.audio.values())
    assert [len(a['sources']) for a in audio] == [1, 1, 1]  # どの音声も、材料は 1 つだけ
    used = [radio.nlm.sources[a['sources'][0]] for a in audio]
    assert used[0]['url'] == 'https://s.example/blog/opus'  # feeds: の順（先頭のフィードから枠を使う）
    assert '## 1. 2.1.300' in used[1]['text'] and '## 2. 2.1.301' in used[1]['text']
    assert 'Queues' in used[2]['text'] and '2.1.300' not in used[2]['text']  # 別トピックの話は入らない

    # 通知: 本当の題名（URL の末尾ではなく）、番号、要点 3 行（引用番号や記号は外す）
    assert '1. <https://s.example/blog/opus|Getting the most out of Opus>（Claude Blog）' in text
    assert '　　何が出たか\n　　何が変わるか\n　　試せること' in text
    assert '2. 《Claude》' in text and '3. 《Infra》' in text
    assert text.count('notebooklm.google.com') == 1  # 同じノートブックなら、リンクは 1 回だけ


def test_manuscript_says_how_much_was_read_and_keeps_items_apart():
    articles = [
        {
            'title': 'A',
            'link': 'https://e.example/a',
            'feed_name': 'F',
            'ts': BASE,
            'summary': '全文',
            'has_content': 1,
        },
        {'title': 'B', 'link': 'https://e.example/b', 'feed_name': 'G', 'ts': None, 'summary': '要約だけ'},
        {'title': 'C', 'link': 'https://e.example/c', 'feed_name': 'G', 'ts': None},
    ]
    text = rb.build_digest_source(articles, 'AI まとめ（3 件）')
    first, a, b, c = text.split('\n\n---\n\n')
    assert '記事の全文ではありません' in first and '推測で補わず' in first and '混ぜたり' in first
    assert '収録範囲: 公式フィードの本文' in a and '2026-06-01' in a
    assert '収録範囲: 要約のみ' in b and '公開日: 不明' in b
    assert '収録範囲: 題名のみ' in c and 'https://e.example/c' in c


def test_read_page_fills_in_the_text_of_a_titles_only_feed(radio):
    """題名しか配信しない changelog は、記事ページの本文を原稿に入れる。どこまで読めたかは項目ごとに書く。"""
    news = {'name': 'News', 'url': 'https://n.example/rss', 'topic': 'New', 'source_mode': 'text', 'read_page': True}
    warm_up(radio, [news])
    add(radio, news, entry('Motion', 1), entry('Sheets', 2), entry('Library', 3))
    older = 'Earlier updates: Whiteboards'
    radio.pages['https://example.com/Motion'] = page('Motion', f'Motion is out. {older}', article='Motion is out.')
    radio.pages['https://example.com/Sheets'] = page('Sheets', f'Sheets is out. {older}', description='A summary.')

    text = radio.run()

    (manuscript,) = radio.nlm.texts()
    first, motion, sheets, library = manuscript.split('\n\n---\n\n')
    assert '収録範囲: 記事ページの本文' in motion and motion.rstrip().endswith('Motion is out.')
    assert '収録範囲: 要約のみ' in sheets and sheets.rstrip().endswith('A summary.')  # <article> が無いページ
    assert '収録範囲: 題名のみ' in library  # 読めなかったページ
    assert 'Whiteboards' not in manuscript  # ページの終わりに並ぶ、ほかの更新は入れない
    assert '|Motion>（News）' in text and '|Sheets>（News・要約のみ）' in text


def test_read_page_reads_every_article_that_airs(radio, monkeypatch):
    """priority のフィードは溜まった分も全部流すので、ページを読む上限で切ると、残りが題名だけで流れてしまう。"""
    monkeypatch.setattr(rb, 'MAX_PAGE_FETCHES', 2)
    news = {'name': 'News', 'url': 'https://n.example/rss', 'topic': 'New', 'source_mode': 'text', 'read_page': True}
    news['priority'] = True
    warm_up(radio, [news])
    names = ['Motion', 'Sheets', 'Library', 'Memory']
    add(radio, news, *(entry(name, hours) for hours, name in enumerate(names, 1)))
    for name in names:
        radio.pages[f'https://example.com/{name}'] = page(name, article=f'{name} is out.')

    radio.run()

    (manuscript,) = radio.nlm.texts()
    assert manuscript.count('収録範囲: 記事ページの本文') == len(names)


def test_a_single_article_read_from_its_page_says_so():
    item = {'title': 'Motion', 'link': 'https://n.example/motion', 'feed_name': 'News', 'source_mode': 'text'}
    body = rb.build_text_source({**item, 'summary': 'Motion is out.', 'has_content': True, 'from_page': True})
    assert '記事ページから本文を取り出して' in body and body.endswith('Motion is out.\n') and 'RSS' not in body
    body = rb.build_text_source({**item, 'summary': 'A summary.', 'has_content': False, 'from_page': True})
    assert '記事の全文ではありません' in body and body.endswith('A summary.\n') and 'RSS' not in body


def test_text_articles_without_solo_or_priority_still_fit_the_old_flow(radio):
    """episode も priority も書かない設定では、これまでどおりトピックごとに 1 本。"""
    feed = {'name': 'Blog', 'url': 'https://b.example/feed', 'topic': 'AI'}
    warm_up(radio, [feed])
    add(radio, feed, entry('n1', 1), entry('n2', 2))
    text = radio.run()
    (audio,) = radio.nlm.audio.values()
    assert len(audio['sources']) == 2 and '《AI》' in text and '生成を開始したよ' in text


# --- 何を先に流すか --------------------------------------------------------------------


def candidate(name, order=0, hours=0, **fields):
    link = f'https://example.com/{name}'
    base = {'id': link, 'link': link, 'title': name, 'ts': BASE + hours * HOUR, 'topic': 'AI', '_order': order}
    return base | {'feed_name': 'F', '_headroom': 5} | fields


def test_must_see_articles_are_never_pushed_back_by_the_total_cap(monkeypatch):
    """2026-12-22 の実例: モデル発表のページが、GitHub のメール通知の修正に枠を取られて次の回へ回った。"""
    monkeypatch.setattr(rb, 'MAX_ARTICLES_TOTAL', 3)
    noise = [candidate(f'noise-{i}', order=0, _headroom=1) for i in range(5)]
    must = [candidate(f'must-{i}', order=1, must_see=True, _headroom=rb.NEVER_SCROLLS_OUT) for i in range(2)]
    chosen = [a['title'] for a in rb.select_articles(noise + must)]
    assert chosen[:2] == ['must-0', 'must-1'] and len(chosen) == 3


def test_solo_cap_keeps_must_see_and_newest_first(monkeypatch):
    monkeypatch.setattr(rb, 'MAX_SOLO_EPISODES', 3)
    solo = [candidate(f'other-{i}', order=0, hours=100 + i, solo=True) for i in range(3)]
    must = [candidate(f'must-{i}', order=1, hours=i, solo=True, must_see=True) for i in range(2)]
    assert [a['title'] for a in rb.select_articles(solo + must)] == ['must-1', 'must-0', 'other-2']


def test_backlog_of_must_see_articles_does_not_starve_todays_other_articles(monkeypatch):
    """溜まった優先記事が枠を使い切ると、ほかのフィードの新しい記事が、待つあいだに古くなって見送られる。"""
    monkeypatch.setattr(rb, 'MAX_SOLO_EPISODES', 3)
    monkeypatch.setattr(rb, 'MAX_AGE_HOURS', 72)
    backlog = [candidate(f'old-{i}', hours=i, solo=True, must_see=True) for i in range(5)]
    today = [candidate('blog', hours=200, solo=True), candidate('must', hours=190, solo=True, must_see=True)]
    chosen = rb.select_articles([*backlog, *today], now=BASE + 201 * HOUR)
    assert [a['title'] for a in chosen] == ['must', 'blog', 'old-4']


def test_waiting_articles_are_listed_only_in_the_run_that_put_them_off(radio):
    """溜まっているあいだ、同じ一覧を毎朝送らない。優先フィードの記事は、最初の回に全部並べる。"""
    warm_up(radio, [{**BLOG, 'priority': True}], limits={'solo': 1})
    slugs = [f'new-{i:02d}' for i in range(4)]
    add(radio, BLOG, *map(blog_entry, slugs))
    for i, slug in enumerate(slugs):
        radio.pages[f'https://s.example/blog/{slug}'] = page(f'記事{i:02d}', hours=i)
    text = radio.run()
    assert '次の回にまわしたよ（3件）' in text and all(f'記事{i:02d}' in text for i in range(4))
    text = radio.run()
    assert '次の回にまわした' not in text and '順番待ちは、あと 2 件' in text and '記事00' not in text


def test_articles_over_the_solo_cap_wait_for_the_next_run_and_are_listed(radio):
    warm_up(radio, [{**BLOG, 'priority': True}], limits={'solo': 2})
    add(radio, BLOG, *[blog_entry(f'new-{i}') for i in range(3)])
    for i in range(3):
        radio.pages[f'https://s.example/blog/new-{i}'] = page(f'新記事{i}', hours=i)

    text = radio.run()
    assert len(radio.nlm.audio) == 2
    assert '次の回にまわしたよ（1件）' in text and text.index('まわした') < text.index('新記事0')
    assert radio.state['_runs'][-1]['waiting'] == ['https://s.example/blog/new-0']

    text = radio.run()  # 次の回で流れる。番号は同じ日の続きから
    assert len(radio.nlm.audio) == 3 and '新記事0' in text
    assert rb.runs_today(radio.state, datetime.datetime.now(UTC))[-1]['last_number'] == 3


def test_priority_feed_ignores_the_per_feed_cap(radio):
    warm_up(radio, [{**CHANGELOG, 'priority': True}], limits={'per_feed': 2, 'total': 2})
    add(radio, CHANGELOG, *[entry(f'2.1.{i}', i, summary='x') for i in range(1, 6)])
    radio.run()
    assert radio.nlm.texts()[0].count('\n## ') == 5


def test_exclude_drops_matching_articles_from_feeds_and_sitemaps(radio):
    """題名か URL に語が入っていれば、最初から無いものとして扱う（募集ページ、製品名だけの告知など）。"""
    warm_up(radio, [{**BLOG, 'exclude': ['claude-corps']}, {**CHANGELOG, 'exclude': ['AI Gateway']}])
    add(radio, BLOG, blog_entry('claude-corps'), blog_entry('real'))
    add(radio, CHANGELOG, entry('Claude is now on ai gateway', 1, summary='x'), entry('2.1.300', 2, summary='x'))
    text = radio.run()
    assert 'real' in text and '2.1.300' in text
    assert 'claude-corps' not in text and 'ai gateway' not in text


def test_items_with_the_same_title_are_told_apart_by_their_anchor(radio):
    """Claude Platform のリリースノートは、同じ日の項目がどれも「… release notes — 日付」という題名。"""
    warm_up(radio, [CHANGELOG])
    page_url = 'https://p.example/release-notes'
    add(
        radio,
        CHANGELOG,
        entry('Release notes — 12/21', 1, link=f'{page_url}#thinking-titles', summary='x'),
        entry('Release notes — 12/21', 2, link=f'{page_url}#fast-mode', summary='x'),
        entry('2.1.300', 3, link=f'{page_url}#2-1-300', summary='x'),
    )
    text = radio.run()
    assert 'Release notes — 12/21（thinking titles）' in text and 'Release notes — 12/21（fast mode）' in text
    assert '|2.1.300>' in text  # 題名だけで区別できるものは、そのまま
    assert '## 1. Release notes — 12/21（thinking titles）' in radio.nlm.texts()[0]


# --- 記事ページから補う ----------------------------------------------------------------

HTML = """<html><head><title>Fallback | Site</title>
<meta content="Opus &amp; you" property="og:title"><meta name='og:description' content='A "guide"'>
<meta property="article:published_time" content="2026-12-21T09:30:00.000Z"/></head>
<body><nav>Menu</nav><main><h1>Opus</h1><p>First line.</p><script>var x = 1</script>
<ul><li>one</li><li>two</li></ul><table><tr><td>a</td><td>b</td></tr></table></main><footer>Legal</footer></body></html>"""


@pytest.fixture
def web(monkeypatch):
    box = {'status_code': 200, 'text': HTML}
    monkeypatch.setattr(rb.httpx, 'get', lambda url, **kw: rb.SimpleNamespace(**box))
    return box


def test_fetch_page_reads_title_date_and_body(web):
    found = rb.fetch_page('https://s.example/a')
    assert found['title'] == 'Opus & you' and found['description'] == 'A "guide"'
    assert found['published'] == datetime.datetime(2026, 12, 21, 9, 30, tzinfo=UTC)
    assert found['text'].splitlines()[0] == 'Opus' and 'First line.\n' in found['text'] and 'a b' in found['text']
    for noise in ('Menu', 'Legal', 'var x'):
        assert noise not in found['text']
    assert found['article'] == ''  # <article> の無いページ


def test_fetch_page_tells_the_article_from_the_list_of_others(web):
    """claude.com/changelog の記事ページは、<main> の終わりに前の更新が 8 件並ぶ。"""
    web['text'] = (
        '<article>Promo</article><main><h1>Motion</h1><dl>Product</dl><article class="body"><p>Motion is out.</p>'
        '<p>On Team plans.</p></article><section><h2>Earlier updates</h2><article><h2>Sheets</h2></article></section></main>'
    )
    found = rb.fetch_page('https://s.example/a')
    assert found['article'].splitlines() == ['Motion is out.', 'On Team plans.']
    assert 'Sheets' in found['text']


def test_fetch_page_gives_up_politely(web):
    """断られたら（403）引き下がる。確認ページや、本文の場所が分からないページを、記事と取り違えない。"""
    web['status_code'] = 403
    assert rb.fetch_page('https://s.example/a') is None
    web.update(status_code=200, text='<title>Just a moment...</title><main>Checking your browser</main>')
    assert rb.fetch_page('https://s.example/a') is None
    web['text'] = '<title>記事</title><body><div>一覧やメニュー</div></body>'
    assert rb.fetch_page('https://s.example/a') == {
        'title': '記事',
        'description': '',
        'published': None,
        'text': '',
        'article': '',
    }


def test_title_falls_back_to_the_one_notebooklm_found(radio):
    """こちらでページを読めなかった sitemap の記事は、URL の末尾ではなく NotebookLM が付けた題名で知らせる。"""
    warm_up(radio, [BLOG])
    add(radio, BLOG, blog_entry('new'))
    assert 'https://s.example/blog/new の題名' in radio.run()


# --- 取り込みの失敗 ---------------------------------------------------------------------


def test_failed_source_is_rescued_with_the_page_text(radio):
    warm_up(radio, [BLOG])
    url = 'https://s.example/blog/new'
    radio.nlm.refused_urls.add(url)
    radio.pages[url] = page('新しい記事', text='ページの本文 ' * 200)
    add(radio, BLOG, blog_entry('new'))
    text = radio.run()
    (body,) = radio.nlm.texts()
    assert 'ページの本文' in body and '推測で補わず' in body and url in body
    assert '新しい記事' in text and '失敗' not in text and radio.exit_code == 0
    assert radio.state['_runs'][-1]['aired'] == [url]


def test_failed_source_stays_unread_and_is_retried(radio):
    """2026-10〜11 の実例: source add に失敗した 4 件が「流した」扱いで既読になり、黙って消えた。"""
    warm_up(radio, [BLOG, CHANGELOG])
    url = 'https://s.example/blog/new'
    radio.nlm.refused_urls.add(url)
    add(radio, BLOG, blog_entry('new'))
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))

    text = radio.run()
    assert '取り込みに失敗' in text and url in text and 'この URL は取り込めない' in text
    assert radio.exit_code == 1  # 朝の見回りがやり直せるように、失敗として終わる
    last = radio.state['_runs'][-1]
    assert last['failed'] == [url] and url not in last['aired']

    radio.nlm.refused_urls.clear()
    text = radio.run()
    assert radio.exit_code == 0 and '取り込みに失敗' not in text
    assert radio.state['_runs'][-1]['aired'] == [url]  # 変更履歴はもう流したので、この 1 件だけ
    assert radio.state['_retries'] == {}


def test_retries_on_the_same_day_do_not_repeat_what_was_already_said(radio, monkeypatch):
    """朝の見回りは、失敗した回を同じ朝に 2 回までやり直す。そのたびに同じ警告を送ると、通知を読まなくなる。"""
    broken = {'name': 'Broken', 'url': 'https://broken.example/feed', 'topic': 'Claude'}
    warm_up(radio, [BLOG, broken])
    healthy = rb.fetch_feed
    monkeypatch.setattr(rb, 'fetch_feed', lambda url: (None, 'HTTP 500') if 'broken' in url else healthy(url))
    radio.nlm.refused_urls.add('https://s.example/blog/new')
    add(radio, BLOG, blog_entry('new'))
    text = radio.run()
    assert '取り込みに失敗' in text and 'Broken: HTTP 500' in text
    assert radio.run() == '' and radio.exit_code == 1  # まだ直っていないので、失敗として終わりはする
    radio.nlm.refused_urls.clear()
    text = radio.run()
    assert '生成を開始したよ' in text and 'HTTP 500' not in text and radio.exit_code == 0


def test_retry_on_the_same_morning_leaves_the_waiting_articles_alone(radio):
    """溜まっているときに、やり直しのたびに上限まで新しい音声を作ると、利用枠を使い切ってまた失敗する。"""
    warm_up(radio, [BLOG], limits={'solo': 2})
    add(radio, BLOG, *[blog_entry(f'new-{i}', i) for i in range(4)])
    radio.nlm.audio_errors = [cli_error('GENERATION_FAILED')]
    radio.run()
    assert radio.exit_code == 1 and len(radio.nlm.named('source', 'add')) == 2

    radio.run()  # 朝の見回りが起動したやり直し。失敗した音声だけを作り直す
    assert radio.exit_code == 0 and len(radio.nlm.named('source', 'add')) == 2
    assert len(radio.state['_runs'][-1]['waiting']) == 2

    radio.run()  # 失敗の残っていない回は、いつもどおり待っている記事を流す
    assert len(radio.nlm.named('source', 'add')) == 4 and 'waiting' not in radio.state['_runs'][-1]


def test_source_is_given_up_after_failing_on_three_days():
    """同じ日のやり直しは 1 回と数える。数時間の不調で、記事をあきらめない。"""
    state = {}
    failed = [({'link': 'https://e.example/a'}, '理由')]
    noon = datetime.datetime(2026, 12, 23, 3, tzinfo=UTC)
    for day in (0, 0, 0, 1):
        assert rb.count_source_failures(state, failed, noon + datetime.timedelta(days=day)) == []
    assert rb.count_source_failures(state, failed, noon + datetime.timedelta(days=2)) == [failed[0][0]]
    assert state['_retries'] == {}


def test_failed_first_article_of_a_new_feed_is_not_marked_read(radio):
    """初回は「最新 1 件だけ流して残りは既読」。その 1 件に失敗したら、既読に混ぜない。"""
    feed = {'name': 'New', 'url': 'https://n.example/feed', 'topic': 'AI'}
    radio.config = {'feeds': [feed], 'settings': {}}
    radio.feeds[feed['url']] = [entry('old', 1), entry('latest', 2)]
    radio.nlm.refused_urls.add('https://example.com/latest')
    radio.run()
    radio.nlm.refused_urls.clear()
    radio.run()
    assert radio.state['_runs'][-1]['aired'] == ['https://example.com/latest']


# --- 音声の長さと、作るかどうか -----------------------------------------------------------


def test_auto_length_follows_the_amount_of_material():
    assert [rb.audio_length_for('auto', n) for n in (0, 2_999, 3_000, 19_999, 20_000, None)] == [
        'short',
        'short',
        'default',
        'default',
        'long',
        'default',
    ]
    assert rb.audio_length_for('long', 10) == 'long' and rb.audio_length_for(None, 10) is None


def test_solo_audio_settings_override_the_digest_settings(radio):
    config = {
        'settings': {'audio': {'prompt': '順に紹介', 'length': 'auto'}, 'solo_audio': {'prompt': '掘り下げる'}},
        'topics': {'Claude': {'audio': {'prompt': 'Claude のまとめ', 'format': 'brief'}}},
    }
    assert rb.audio_settings_for(config, 'Claude')['prompt'] == 'Claude のまとめ'
    solo = rb.audio_settings_for(config, 'Claude', solo=True)
    assert solo['prompt'] == '掘り下げる' and solo['length'] == 'auto' and solo['format'] == 'brief'


def test_too_little_material_is_shown_as_text_instead_of_audio(radio):
    """数行の要約から何分もの会話を作らせると、ほとんどが推測になる。公式の文章をそのまま載せる。"""
    warm_up(radio, [CHANGELOG], audio={'min_chars': 600})
    add(radio, CHANGELOG, entry('GPT launch', 1, summary='A new model is available today.'))
    text = radio.run()
    assert radio.nlm.audio == {} and radio.exit_code == 0
    assert 'A new model is available today.' in text and 'ラジオはおやすみ' in text
    assert radio.state['_open_audio'] == []
    assert radio.run() == '😪 今回は新着なしだったよ。ラジオはおやすみ〜'


def test_page_without_readable_text_is_not_mistaken_for_a_short_article(radio):
    """JavaScript で中身を出すページは、こちらでは数文字しか読めない。短い記事と取り違えて音声を省かない。"""
    warm_up(radio, [BLOG], audio={'min_chars': 600})
    radio.pages['https://s.example/blog/opus'] = page('Opus', text='Loading...')
    add(radio, BLOG, blog_entry('opus'))
    radio.run()
    assert len(radio.nlm.audio) == 1


# --- 利用枠と、完成の見届け ---------------------------------------------------------------


def test_rate_limit_switches_to_deferred_generation(radio):
    """利用枠を使い切ったら、枠が空いてから作る予約に切り替える。指示や長さは変えない。"""
    warm_up(radio, [CHANGELOG], audio={'prompt': '順に紹介'})
    radio.nlm.audio_errors = [cli_error('RATE_LIMITED')]
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    text = radio.run()
    first, second = radio.nlm.named('generate', 'audio')
    assert '--later' not in first and '--later' in second
    assert [a for a in second if a != '--later'] == first and second[-1] == '順に紹介'
    assert '枠が空いてから' in text and 'できたよ' not in text and radio.exit_code == 0


def test_audio_refused_by_a_full_limit_starts_when_an_earlier_one_finishes(radio):
    """生成中の音声が枠を押さえているだけなら、数分待てば続きを作れる。数時間後になる予約は、最後の手段にする。"""
    warm_up(radio, [BLOG], audio_wait_minutes=10)
    add(radio, BLOG, *[blog_entry(f'new-{i}', i) for i in range(5)])
    radio.nlm.room = 2
    text = radio.run()
    assert 'ラジオが 5 本できたよ〜\n' in text and radio.exit_code == 0
    assert not any('--later' in call for call in radio.nlm.named('generate', 'audio'))
    assert radio.state['_open_audio'] == []


def test_audio_still_refused_after_waiting_is_reserved(radio):
    warm_up(radio, [BLOG], audio_wait_minutes=10)
    add(radio, BLOG, *[blog_entry(f'new-{i}', i) for i in range(3)])
    radio.nlm.room = 1
    radio.nlm.audio_errors = [None, cli_error('RATE_LIMITED'), cli_error('RATE_LIMITED'), cli_error('RATE_LIMITED')]
    text = radio.run()
    assert 'ラジオが 1 本できたよ〜（あと 2 本は利用枠が空いてから）' in text and radio.exit_code == 0
    assert sum('--later' in call for call in radio.nlm.named('generate', 'audio')) == 2


def test_audio_that_could_not_start_is_remade_next_run(radio):
    """音声だけ作れなかった番組は、次の回に音声だけを作り直す。記事を入れ直さない。"""
    warm_up(radio, [CHANGELOG])
    radio.nlm.audio_errors = [cli_error('RATE_LIMITED'), cli_error('RATE_LIMITED')]
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    text = radio.run()
    assert radio.exit_code == 1 and '次の回に自動で作り直すよ' in text and 'RATE_LIMITED' in text

    text = radio.run()
    assert radio.exit_code == 0
    assert len(radio.nlm.named('source', 'add')) == 1
    (audio,) = radio.nlm.audio.values()
    assert audio['sources'] == ['src-1']
    assert '前の回に作れなかったラジオを作り直したよ' in text and '2.1.300' in text


def test_waiting_confirms_completion_and_names_the_audio(radio):
    warm_up(radio, [BLOG, CHANGELOG], audio_wait_minutes=10)
    radio.pages['https://s.example/blog/opus'] = page('Opus')
    add(radio, BLOG, blog_entry('opus'))
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    text = radio.run()
    assert 'ラジオが 2 本できたよ' in text and '作成中' not in text
    # 1 冊に何本も並ぶので、題名の頭に通知と同じ番号と出どころを付ける
    assert [a['title'] for a in radio.nlm.audio.values()] == [
        '1. Claude Blog｜自動の題名1',
        '2. Claude まとめ｜自動の題名2',
    ]
    last = radio.state['_runs'][-1]
    assert last['audio'] == {'completed': 2} and last['last_number'] == 2
    assert last['usage']['after'] == {'five_hour': 12.3, 'weekly': 5.0}
    assert radio.state['_open_audio'] == [] and len(radio.state['_runs']) == 1  # 待つ前と後で 2 回保存しても 1 件


def test_failed_render_is_retried_once_then_carried_over(radio):
    warm_up(radio, [CHANGELOG], audio_wait_minutes=10)
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    radio.nlm.renders = ['failed', 'completed']
    assert '1 本できたよ' in radio.run() and radio.exit_code == 0
    assert len(radio.nlm.named('artifact', 'retry')) == 1

    add(radio, CHANGELOG, entry('2.1.301', 2, summary='x'))
    radio.nlm.renders = ['failed', 'failed']
    text = radio.run()
    assert '次の回に自動で作り直すよ' in text and '2 回続けて' in text and radio.exit_code == 1
    assert len(radio.nlm.named('artifact', 'retry')) == 2
    assert '1 本できたよ' in radio.run() and radio.exit_code == 0


def test_unfinished_audio_is_checked_by_the_next_run(radio):
    """完成を待たない設定でも、前の回の音声が失敗していたら次の回に作り直す。作成中なら待つ。"""
    warm_up(radio, [CHANGELOG])
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    radio.run()
    assert len(radio.state['_open_audio']) == 1

    radio.nlm.renders = ['pending']
    assert '新着なし' in radio.run() and len(radio.state['_open_audio']) == 1
    radio.nlm.audio['audio-1']['status'] = 'failed'
    assert '作り直したよ' in radio.run() and len(radio.nlm.audio) == 2
    assert '新着なし' in radio.run() and radio.state['_open_audio'] == []  # 2 本目は完成した


def test_open_audio_is_given_up_after_two_days(radio):
    saved = {'topic': 'AI', 'solo': False, 'notebook_id': 'nb', 'articles': [], 'task_id': None}
    now = BASE + 100 * HOUR
    state = {
        '_open_audio': [
            {**saved, 'at': (now - 49 * HOUR).isoformat()},
            {**saved, 'topic': 'Infra', 'at': (now - 47 * HOUR).isoformat()},
        ]
    }
    redo, given_up = rb.reopen_episodes(state, now)
    assert given_up == ['AI まとめ'] and [e.name for e in redo] == ['Infra まとめ']


# --- ノートブックを用意できない（認証切れなど） ------------------------------------------------


def test_news_is_listed_even_when_the_radio_cannot_be_made(radio):
    """認証が切れた朝でも、何が出たかは読める。原因の通知は 1 通で、やり直しの回では繰り返さない。"""
    warm_up(radio, [BLOG, CHANGELOG, OTHER], notebook_title_format='Radio {topic} {date}')
    radio.pages['https://s.example/blog/opus'] = page('Opus の使い方', description='Opus を使いこなす')
    add(radio, BLOG, blog_entry('opus'))
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    add(radio, OTHER, entry('Queues', 2, summary='x'))

    def expired(args, _text):
        raise cli_error('UNEXPECTED_ERROR', 'Authentication expired or invalid')

    healthy = radio.nlm.list
    radio.nlm.list = expired
    text = radio.run()
    assert radio.exit_code == 1
    assert 'ラジオは作れなかったけど、新着はこれだよ（3件）' in text
    assert 'Opus の使い方' in text and 'Opus を使いこなす' in text
    assert text.count('scripts/setup.py renew') == 1  # 番組の数だけ同じ通知を出さない

    assert radio.run() == '' and radio.exit_code == 1  # 同じ朝のやり直し。知らせてあることは繰り返さない
    radio.nlm.list = healthy
    assert '（3件）' in radio.run() and radio.exit_code == 0  # 直ったら、持ち越した記事でラジオを作る


def test_progress_is_kept_even_if_the_batch_is_killed_midway(radio, monkeypatch):
    """作り終わった番組の記事は、途中で止められた（時間切れなど）後の回にもう一度流さない。"""
    warm_up(radio, [BLOG, CHANGELOG, OTHER])
    radio.pages['https://s.example/blog/opus'] = page('Opus')
    add(radio, BLOG, blog_entry('opus'))
    add(radio, CHANGELOG, entry('2.1.300', 1, summary='x'))
    add(radio, OTHER, entry('Queues', 2, summary='x'))
    healthy = radio.nlm.source_add

    def killed_on_the_third(args, text):
        if len(radio.nlm.sources) == 2:
            raise KeyboardInterrupt
        return healthy(args, text)

    monkeypatch.setattr(radio.nlm, 'source_add', killed_on_the_third)
    with pytest.raises(KeyboardInterrupt):
        radio.run()
    (killed,) = radio.state['_runs']
    assert len(killed['aired']) == 2 and killed['last_number'] == 2 and 'told' not in killed

    monkeypatch.setattr(radio.nlm, 'source_add', healthy)
    text = radio.run()
    assert radio.state['_runs'][-1]['aired'] == ['https://example.com/Queues']
    assert 'Queues' in text and 'opus' not in text.lower() and radio.state['_runs'][-1]['last_number'] == 3


# --- notebooklm-py の版 ------------------------------------------------------------------


def test_a_cli_update_that_cannot_make_the_radio_is_passed_over(radio, monkeypatch):
    """上げたばかりの版で作れなければ、やり直しは前の版で作り、次の版が出るまでそのまま使う。知らせるのは 1 度だけ。"""
    warm_up(radio, [CHANGELOG])

    def edition(pinned, other=False):
        version = install_cli.choose(pinned, rb.past_runs(radio.state), other)
        monkeypatch.setenv('NOTEBOOKLM_CLI', version)
        monkeypatch.setenv('NOTEBOOKLM_CLI_INSTEAD_OF', '' if version == pinned else pinned)
        radio.nlm.audio_errors = [cli_error('RPC_ERROR')] * 9 if version == '0.8.7' else []
        add(radio, CHANGELOG, entry(f'post-{len(radio.nlm.calls)}', len(radio.nlm.calls), summary='x'))
        text = radio.run()
        return version, radio.exit_code, '↩️ notebooklm-py 0.8.7 では最後まで作れなかった' in text

    assert edition('0.8.6') == ('0.8.6', 0, False)
    assert edition('0.8.7') == ('0.8.7', 1, False)
    assert edition('0.8.7', other=True) == ('0.8.6', 0, True)
    assert edition('0.8.7') == ('0.8.6', 0, False)
    assert edition('0.8.8') == ('0.8.8', 0, False)
    assert [r['cli'] for r in radio.state['_runs']] == ['0.8.6', '0.8.7', '0.8.6', '0.8.6', '0.8.8']


# --- 要点・通知の体裁 --------------------------------------------------------------------


def test_summary_uses_a_fresh_chat_only_in_a_notebook_made_by_this_run(radio):
    """--new は前の会話を消す。人が同じノートブックで始めた会話を消さないよう、作った直後だけ使う。"""
    warm_up(radio, [BLOG], solo_summary='要点を')
    add(radio, BLOG, blog_entry('one'))
    radio.run()
    add(radio, BLOG, blog_entry('two'))
    radio.run()
    first, second = radio.nlm.named('ask')
    assert '--new' in first and '-y' in first and '--new' not in second
    assert first[first.index('-s') + 1] == 'src-1' and second[second.index('-s') + 1] == 'src-2'


def test_summary_failure_falls_back_to_the_official_description(radio):
    warm_up(radio, [BLOG], solo_summary='要点を')
    radio.pages['https://s.example/blog/opus'] = page('Opus', description='公式の説明')
    add(radio, BLOG, blog_entry('opus'))
    radio.nlm.answer = ''
    text = radio.run()
    assert '　　公式の説明' in text and radio.exit_code == 0 and len(radio.nlm.audio) == 1


def test_long_messages_are_split_at_line_breaks(monkeypatch):
    posted = []
    monkeypatch.setattr(rb, '_post_webhook', lambda url, payload, label: posted.append(payload))
    text = '\n'.join(f'{i:03d} ' + 'あ' * 60 for i in range(100))
    rb.post_text('https://discord.com/api/webhooks/1/x', text, 'x')
    assert len(posted) > 1 and all(len(p['content']) <= 2000 for p in posted)
    assert '\n'.join(p['content'] for p in posted) == text
    posted.clear()
    rb.post_text(SLACK, '短い', 'x')
    assert posted == [{'text': '短い'}]


def test_long_notifications_are_split_between_episodes(radio):
    """2026-12-23 の本番の初回で、10 本目の見出しだけが 1 通目に残り、記事の一覧は 2 通目に回った。"""
    warm_up(radio, [BLOG], solo_summary='要点を', limits={'per_feed': 7, 'solo': 7})
    radio.nlm.answer = '\n'.join(['あ' * 250] * 3)
    add(radio, BLOG, *(blog_entry(f'post-{i}', i) for i in range(7)))
    radio.run()
    messages = [p['text'] for p in radio.posted]
    assert len(messages) > 1 and all(len(m) <= 3800 for m in messages)
    assert sum(m.count('（Claude Blog）') for m in messages) == 7
    for message in messages:  # どの番組も、題名と 3 行の要点が同じ 1 通に入っている
        assert message.count('　　あ') == 3 * message.count('（Claude Blog）')


def test_slack_link_survives_angle_brackets_in_the_title():
    line = rb.article_line({'title': 'Use <Image> & more', 'link': 'https://e.example/a', 'feed_name': 'F'}, False)
    assert line == '・<https://e.example/a|Use &lt;Image&gt; &amp; more>（F）'


def test_angle_brackets_in_summaries_are_escaped_only_for_slack():
    article = {'title': 'T', 'link': 'https://e.example/a', 'feed_name': 'F', 'description': '<Image> の使い方'}
    episode = rb.Episode('AI', [article], solo=True, status=rb.STARTED)
    assert '　　&lt;Image&gt; の使い方' in rb.episode_block(episode, False, False, False)
    assert '　　<Image> の使い方' in rb.episode_block(episode, True, False, False)


# --- 設定の検査 ------------------------------------------------------------------------


def test_new_keys_are_validated():
    feed = {'name': 'A', 'url': 'https://a.example/feed'}
    good = {
        'feeds': [
            {**feed, 'episode': 'solo', 'priority': True, 'exclude': ['x'], 'source_mode': 'text', 'full_text': True},
            {**feed, 'url': 'https://t.example/rss', 'source_mode': 'text', 'read_page': True},
        ],
        'settings': {
            'limits': {'solo': 4},
            'audio': {'length': 'auto', 'min_chars': 600},
            'solo_audio': {'length': 'auto', 'prompt': 'p'},
            'solo_summary': '要点を',
            'audio_wait_minutes': 0,
        },
    }
    assert rb.validate_config(good) == []
    bad = {
        'feeds': [{**feed, 'episode': 'single', 'priority': 'yes', 'exclude': 'x', 'full_text': 1, 'read_page': 'yes'}],
        'settings': {
            'limits': {'solo': 0},
            'audio': {'length': 'medium', 'min_chars': -1},
            'solo_audio': {'lenght': 'auto'},
            'solo_summary': ' ',
            'audio_wait_minutes': '15',
        },
    }
    with pytest.raises(rb.ConfigError) as e:
        rb.validate_config(bad)
    for key in (
        '`episode`',
        '`priority`',
        '`exclude`',
        '`full_text`',
        '`read_page`',
        'limits.solo',
        'audio.length',
        'audio.min_chars',
        'solo_audio: 不明なキー `lenght`',
        'solo_summary',
        'audio_wait_minutes',
    ):
        assert key in str(e.value), key

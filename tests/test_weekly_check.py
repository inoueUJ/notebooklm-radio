"""scripts/weekly_check.py の判定部分のテスト。ネットワークと notebooklm CLI には触れない。"""

import datetime
import json
import subprocess

import radio_batch as rb
from scripts import weekly_check as wc

UTC = datetime.UTC
NOW = datetime.datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
DAY = datetime.timedelta(days=1)


def entry(i, ts, link=None):
    return {
        'id': f'id-{i}',
        'ts': ts,
        'title': f'記事{i}',
        'link': link or f'https://news.example.com/{i}',
        'feed_name': 'F',
    }


def rss_result(entries, name='F', recent_ids=(), watermark=NOW - 10 * DAY, first_run=False):
    return {
        'name': name,
        'mode': 'rss',
        'entries': entries,
        'first_run': first_run,
        'watermark': watermark,
        'floor': NOW - 30 * DAY,
        'recent_ids': list(recent_ids),
    }


def test_norm_and_site():
    assert wc.norm('https://Blog.Example.com/post/?utm=x#top') == 'blog.example.com/post'
    assert wc.site_of('https://developers.cloudflare.com/changelog/') == 'cloudflare.com'
    assert wc.site_of('https://blog.google/products/gemini/') == 'blog.google'


def test_reconcile_classifies_each_article():
    aired = entry(1, NOW - 3 * DAY)
    skipped = entry(2, NOW - 3 * DAY)
    fresh = entry(3, NOW - 2 * datetime.timedelta(hours=6))  # 直近 24 時間: まだ数えない
    old = entry(4, NOW - 9 * DAY)  # 期間外
    pending = entry(5, NOW - 2 * DAY)  # 未読で待っている（既読の記録にない）
    lost = entry(6, NOW - 2 * DAY)  # 既読なのに流していない
    runs = [
        {'at': (NOW - 3 * DAY).isoformat(), 'aired': [aired['link']], 'skipped': [skipped['link']]},
        {'at': (NOW - 2 * DAY).isoformat(), 'aired': [aired['link'] + '/'], 'skipped': []},  # 二度目
    ]
    result = rss_result([aired, skipped, fresh, old, pending, lost], recent_ids=['id-6'])

    recon = wc.reconcile(runs, [result], NOW)

    assert [e['title'] for e in recon['missed']] == ['記事6']
    assert [e['title'] for e in recon['pending']] == ['記事5']
    assert recon['skipped'] == 1
    assert recon['duplicates'] == ['news.example.com/1']


def test_reconcile_counts_changelog_versions_on_one_page_separately():
    """2026-10-11 の点検: changelog は同じページの # 位置で版を分ける。別の版を流しただけで「二度流した」と
    数えず（Codex と Platform リリースノートが誤って載った）、同じ版を二度流したときだけ数える。
    流していない版もページ単位では隠れない。取りこぼし検査との照合はページ単位のまま。"""
    page = 'https://code.example.com/changelog'
    runs = [
        {'at': (NOW - 3 * DAY).isoformat(), 'aired': [f'{page}#1-0-1']},
        {'at': (NOW - 2 * DAY).isoformat(), 'aired': [f'{page}#1-0-2']},
        {'at': (NOW - DAY).isoformat(), 'aired': [f'{page}#1-0-2', 'https://news.example.com/x']},
    ]
    lost = entry(3, NOW - 2 * DAY, link=f'{page}#1-0-3')  # 既読なのに流していない版

    recon = wc.reconcile(runs, [rss_result([lost], recent_ids=['id-3'])], NOW)

    assert recon['duplicates'] == ['code.example.com/changelog#1-0-2']
    assert len(recon['aired_links']) == 3
    assert 'code.example.com/changelog' in recon['aired']
    assert [e['title'] for e in recon['missed']] == ['記事3']
    assert '流した 3 本' in wc.build_message('p', 20, [], [], recon, None, is_discord=False)


def test_reconcile_ignores_new_feeds_blocked_articles_and_sitemaps():
    lost = entry(1, NOW - 2 * DAY)
    blocked = entry(2, NOW - 2 * DAY)
    runs = [{'at': (NOW - DAY).isoformat(), 'aired': [], 'blocked': [blocked['link']], 'first_run': ['New']}]
    results = [
        rss_result([lost], name='New', recent_ids=['id-1']),  # この週に足したフィードの初回分
        rss_result([blocked], recent_ids=['id-2']),  # ボット対策で取り込めなかった記事（別の通知で報告済み）
        {'name': 'S', 'mode': 'sitemap', 'entries': [lost]},
    ]
    recon = wc.reconcile(runs, results, NOW)
    assert recon['missed'] == [] and recon['pending'] == []


def test_reconcile_counts_sitemap_articles_that_are_still_waiting():
    """2026-12-20 の点検は「待ち」に sitemap を数えず、Claude のブログに 16 本溜まっていたのに問題なしと言った。"""
    old = entry(1, NOW - 3 * DAY) | {'must_see': True}
    fresh = entry(2, NOW - datetime.timedelta(hours=3)) | {'must_see': True}  # 次の回で流れる途中
    undated = entry(3, None)
    blog = {'name': 'Blog', 'mode': 'sitemap', 'entries': [old, fresh, undated], 'unread': [old, fresh, undated]}
    recon = wc.reconcile([{'at': (NOW - DAY).isoformat(), 'aired': []}], [blog], NOW)
    assert [e['title'] for e in recon['pending']] == ['記事1', '記事3'] and recon['missed'] == []

    text = wc.build_message('p', 20, [], [], recon, None, is_discord=False)
    assert '待ち 2 本' in text and '1 日以上待っている記事（1 件' in text and '記事1' in text


def test_feeds_that_became_identical_are_reported():
    """2026-12: GitHub のラベル別フィードが 3 つとも全件を返すようになったが、取得は成功するので誰も気づかなかった。"""

    def feed(name, numbers):
        return rss_result([entry(i, NOW) for i in numbers], name=name)

    problems = wc.same_feeds([feed('Actions', range(10)), feed('Security', range(1, 11)), feed('Other', range(20, 30))])
    assert [name for name, _reason in problems] == ['Security'] and 'Actions と中身がほぼ同じ' in problems[0][1]
    assert wc.same_feeds([feed('A', range(10)), feed('B', range(5, 15))]) == []  # 半分の重なりは普通にある
    assert wc.same_feeds([feed('A', range(3)), feed('B', range(3))]) == []  # 数件では決めない


def test_moved_sitemap_is_reported_until_the_config_is_fixed():
    result = {'name': 'Blog', 'mode': 'sitemap', 'moved_to': 'https://s.example/new/', 'entries': []}
    config = {'feeds': [{'name': 'Blog', 'type': 'sitemap', 'url': 'u', 'prefix': 'https://s.example/old/'}]}
    ((name, reason),) = wc.moved_feeds(config, [result])
    assert name == 'Blog' and 'https://s.example/new/' in reason
    config['feeds'][0]['prefix'] = 'https://s.example/new/'
    assert wc.moved_feeds(config, [result]) == []


def test_operation_record_shows_start_times_audio_usage_and_login_age():
    def run(day, hour, minute, **details):
        at = datetime.datetime(2026, 7, day, hour, minute, tzinfo=rb.JST)
        return {'at': at.isoformat(), 'aired': [], **details}

    runs = [
        run(18, 5, 12, audio={'completed': 6, 'text_only': 1}, usage={'after': {'five_hour': 61.6, 'weekly': 9}}),
        run(19, 6, 31, audio={'audio_failed': 1}, login='kept'),
        run(19, 7, 40, audio={'completed': 1}, login='kept'),  # やり直しの回。開始時刻には数えない
    ]
    (line,) = wc.operation_lines(runs, NOW, '2026-07-01')
    assert '05:12〜06:31 に開始（2 日分）' in line
    assert '完成 7・文章だけ 1・音声の失敗 1' in line
    assert '62%（5 時間）・9%（週）／' in line and 'ログインから 19 日（引き継ぎ 2 / 2 回）' in line

    assert wc.operation_lines([], NOW) == []
    assert '05:12 に開始（1 日分）' in wc.operation_lines(runs[:1], NOW)[0]  # 日付の記録が無くても困らない


def test_cost_per_audio_is_measured_only_when_every_audio_is_done():
    """生成中の音声は、実際に使う分より多く枠を押さえている。途中の回を混ぜると、1 本の値が大きく出る。"""

    def run(before, after, **audio):
        return {'at': NOW.isoformat(), 'audio': audio, 'usage': {'before': before, 'after': after}}

    runs = [
        run({'five_hour': 2, 'weekly': 1}, {'five_hour': 72, 'weekly': 5}, completed=9, scheduled=1),
        run({'five_hour': 0}, {'five_hour': 90}, completed=1, started=6),
        run({'five_hour': 80}, {'five_hour': 5}, completed=3),  # 途中で 5 時間の枠が戻った
        run({}, {'five_hour': 50}, completed=3),
        run({'five_hour': 0}, {'five_hour': 6.8}, completed=10),  # 0% から始めて途中で枠が戻ると、減ったように見えない
        run({'five_hour': 0}, {'five_hour': 85}, completed=10),
    ]
    assert round(wc.audio_cost(runs), 1) == 7.8
    assert '音声 1 本で 5 時間の枠の 8%' in wc.operation_lines(runs, NOW)[0]
    assert wc.audio_cost(runs[1:4]) is None and wc.audio_cost([]) is None


def test_login_renewal_is_suggested_before_it_expires():
    """切れてから知らせると、その朝のラジオは作れない。引き継ぎが効いている間は、急かさない。"""
    runs = [{'at': NOW.isoformat(), 'aired': []}]
    assert 'setup.py renew' not in ''.join(wc.operation_lines(runs, NOW, '2026-06-16'))
    assert 'setup.py renew' in ''.join(wc.operation_lines(runs, NOW, '2026-06-15'))  # 35 日
    kept = [{**runs[0], 'login': 'kept'}]
    assert 'setup.py renew' not in ''.join(wc.operation_lines(kept, NOW, '2026-06-01'))
    assert 'setup.py renew' in ''.join(wc.operation_lines([*kept, {**runs[0], 'login': 'secret'}], NOW, '2026-06-01'))


def test_reconcile_only_covers_the_recorded_period():
    """記録を取り始める前に流した記事を「流していない」と数えない（初回の週次点検）。"""
    before_history = entry(1, NOW - 5 * DAY)
    after_start = entry(2, NOW - 2 * DAY)
    runs = [{'at': (NOW - 3 * DAY).isoformat(), 'aired': []}]
    recon = wc.reconcile(runs, [rss_result([before_history, after_start], recent_ids=['id-1', 'id-2'])], NOW)
    assert [e['title'] for e in recon['missed']] == ['記事2']

    empty = wc.reconcile([], [rss_result([after_start], recent_ids=['id-2'])], NOW)
    assert empty['no_history'] and empty['missed'] == []
    text = wc.build_message('p', 20, [], [], empty, None, is_discord=False)
    assert '次回から' in text


def test_classify_found_separates_gaps_from_what_was_aired_or_is_in_feeds():
    found = [
        {'url': 'https://www.anthropic.com/news/aired#x', 'title': 'aired'},
        {'url': 'https://www.anthropic.com/news/in-feed/', 'title': 'in feed'},
        {'url': 'https://www.anthropic.com/news', 'title': 'listing page'},
        {'url': 'https://support.claude.com/en/articles/1-release-notes', 'title': 'watched'},
        {'url': 'https://github.blog/changelog/2026-09-24-copilot-thing/', 'title': 'outside my labels'},
        {'url': 'https://www.anthropic.com/claude-opus-9', 'title': 'gap'},
        {'url': 'https://techcrunch.com/story', 'title': 'news'},
        {'url': 'https://www.anthropic.com/claude-opus-9?ref=x', 'title': 'duplicate of gap'},
    ]
    config = {
        'feeds': [
            {'name': 'A', 'type': 'sitemap', 'url': 's', 'prefix': 'https://www.anthropic.com/news/'},
            {'name': 'GitHub Actions', 'url': 'https://github.blog/changelog/label/actions/feed/'},
        ],
        'watch': [
            {
                'name': 'W',
                'url': 'w',
                'prefix': 'https://support.claude.com/en/articles/',
                'keywords': ['release-notes'],
            }
        ],
    }
    github = rss_result([entry(1, NOW, 'https://github.blog/changelog/2026-09-20-actions-x/')], name='GitHub Actions')
    groups = wc.classify_found(
        found,
        aired={'www.anthropic.com/news/aired'},
        feed_links={'www.anthropic.com/news/in-feed', 'github.blog/changelog/2026-09-20-actions-x'},
        followed_sites={'anthropic.com', 'github.blog', 'claude.com'},
        scopes=wc.feed_scopes(config, [github]),
        watched=lambda url: wc.watch_matches(config, url),
    )
    assert [i['title'] for i in groups['aired']] == ['aired']
    assert [i['title'] for i in groups['in_feeds']] == ['in feed']
    assert [i['title'] for i in groups['watched']] == ['watched']
    assert [i['title'] for i in groups['filtered']] == ['outside my labels']
    assert [i['title'] for i in groups['gaps']] == ['gap']
    assert [i['title'] for i in groups['elsewhere']] == ['news']


def test_classify_found_does_not_call_docs_and_index_pages_a_gap():
    pages = [
        'https://docs.anthropic.com/en/release-notes/claude-code',
        'https://community.openai.com/t/urgent-pro-200-weekly-allowance-suddenly-dropped/1445855',
        'https://help.openai.com/en/articles/9624314-model-release-notes',
        'https://status.openai.com/incidents/01M5E4G39TD1BW1QWHZG6RFA5H',
        'https://platform.claude.com/docs/en/models/opus-5-5/whats-new-opus-5-5',
        'https://antigravity.google/docs/',
        'https://developers.cloudflare.com/changelog/product-group/network-security/2/',
        'https://developers.cloudflare.com/changelog/product/waf/',
        'https://openai.com/products/release-notes/',
        'https://github.com/vercel/next.js/releases',
        'https://github.com/orgs/community/discussions/214499',
    ]
    articles = [
        'https://www.anthropic.com/claude-opus-5-5',
        'https://claude.com/product/claude-security',
        'https://github.com/changelog/2026-12-10-release-notes-ga/',
    ]
    sites = {wc.site_of(url) for url in pages + articles}
    groups = wc.classify_found([{'url': url, 'title': url} for url in pages + articles], set(), set(), sites)
    assert [item['url'] for item in groups.pop('gaps')] == articles
    assert not any(groups.values())


def test_feed_scopes_use_sitemap_prefixes_and_common_article_paths():
    config = {'feeds': [{'name': 'M', 'type': 'sitemap', 'url': 's', 'prefix': 'https://www.anthropic.com/claude-'}]}
    cloud = rss_result(
        [
            entry(1, NOW, 'https://cloud.google.com/blog/topics/developers-practitioners/a'),
            entry(2, NOW, 'https://cloud.google.com/blog/products/ai-machine-learning/b'),
        ]
    )
    assert wc.feed_scopes(config, [cloud]) == [('www.anthropic.com/claude-', True), ('cloud.google.com/blog', False)]


def test_build_query_default_and_custom():
    config = {'feeds': [{'name': 'Vercel', 'url': 'https://vercel.com/atom'}, {'name': 'Claude Blog', 'url': 'x'}]}
    query = wc.build_query(config, NOW)
    assert 'Claude Blog, Vercel' in query and '2026-07-13' in query and '2026-07-20' in query
    custom = {**config, 'weekly_check': {'recall_query': 'From {start} to {end}: what shipped?'}}
    assert wc.build_query(custom, NOW) == 'From 2026-07-13 to 2026-07-20: what shipped?'


def empty_recon():
    return {
        'aired': {'a', 'b'},
        'aired_links': {'a#1', 'b'},
        'skipped': 0,
        'duplicates': [],
        'missed': [],
        'pending': [],
        'no_history': False,
    }


def test_message_is_short_when_all_is_well():
    text = wc.build_message('07/13〜07/20', 20, [], [], empty_recon(), None, is_discord=False)
    assert text.count('\n') == 1
    assert '流した 2 本' in text and '20 / 20 本が問題なし' in text


def test_message_lists_problems_and_recall_gaps():
    recon = {**empty_recon(), 'missed': [entry(1, NOW - 2 * DAY)], 'duplicates': ['news.example.com/9']}
    recall = {
        'aired': [{'url': 'u1', 'title': 't'}],
        'in_feeds': [],
        'watched': [],
        'filtered': [{'url': 'u2', 'title': 'f'}],
        'gaps': [{'url': 'https://www.anthropic.com/claude-opus-9', 'title': 'Opus 9'}],
        'elsewhere': [{'url': 'https://techcrunch.com/a', 'title': 'x'}],
    }
    text = wc.build_message(
        'p', 20, [('GitHub', 'HTTP 404')], [('OpenAI', '記事ページが HTTP 403')], recon, recall, False
    )
    for expected in (
        'GitHub: HTTP 404',
        'OpenAI: 記事ページが HTTP 403',
        '記事1',
        '二度流した',
        'Opus 9',
        'techcrunch.com 1',
    ):
        assert expected in text
    assert '19 / 20 本が問題なし' in text


def test_recall_failure_reports_only_known_fields():
    """CLI の出力からは既知のフィールドだけを拾う（生の stderr はクッキーを運びうる）。"""
    e = subprocess.CalledProcessError(
        1,
        ['notebooklm', 'research', 'wait', '-n', 'nb', '--json'],
        output=json.dumps({'status': 'timeout', 'error': 'Timed out after 1800s'}),
        stderr='cookie=SECRET',
    )
    text = wc.describe_recall_failure(e)
    assert 'research wait' in text and 'timeout: Timed out after 1800s' in text
    assert 'SECRET' not in text


def test_run_recall_collects_source_urls_and_report_links(monkeypatch):
    calls = []

    def fake(args, timeout):
        calls.append(args)
        if args[0] == 'create':
            return {'notebook': {'id': 'nb-1'}}
        if args[:2] == ['source', 'add-research']:
            return {'status': 'started'}
        return {
            'status': 'completed',
            'sources': [{'url': 'https://vercel.com/changelog/x', 'title': 'X'}, {'title': 'report only'}],
            'report': 'See [the post](https://blog.cloudflare.com/y/). Also https://github.blog/changelog/z.',
        }

    monkeypatch.setattr(wc, '_notebooklm', fake)
    config = {'feeds': [], 'settings': {'notebook_title_format': 'Tech Radio {topic} {date}'}}
    found = wc.run_recall(config, NOW)

    assert [i['url'] for i in found] == [
        'https://vercel.com/changelog/x',
        'https://blog.cloudflare.com/y/',
        'https://github.blog/changelog/z',
    ]
    assert calls[0] == ['create', f'Tech Radio {rb.RECALL_TOPIC} 2026-07-20']
    assert '--no-wait' in calls[1] and '--prompt-file' in calls[1]


def test_article_check_skips_text_mode_feeds(monkeypatch):
    probed = []
    monkeypatch.setattr(wc, 'probe_article', lambda url: probed.append(url) or 'HTTP 403')
    config = {'feeds': [{'name': 'OpenAI', 'url': 'o', 'source_mode': 'text'}, {'name': 'Vercel', 'url': 'v'}]}
    results = [
        rss_result([entry(1, NOW)], name='OpenAI'),
        rss_result([entry(2, NOW - DAY), entry(3, NOW)], name='Vercel'),
    ]
    assert wc.check_articles(config, results) == [('Vercel', 'HTTP 403')]
    assert probed == ['https://news.example.com/3']  # 最新の記事だけを見る


def test_only_an_overdue_notebooklm_update_is_reported(monkeypatch, tmp_path):
    """更新は自動で入る。待っている 2 週間は黙っていて、止まっているときだけ知らせる。"""
    pin = tmp_path / 'requirements-notebooklm.txt'
    pin.write_text('# comment\nnotebooklm-py[browser]==0.8.4\n')
    monkeypatch.setattr(wc, 'PIN_FILE', pin)

    def update(yanked=False, **ages):
        def released(days):
            return [{'upload_time_iso_8601': (NOW - days * DAY).isoformat(), 'yanked': yanked}]

        releases = {version.strip('v').replace('_', '.'): released(days) for version, days in ages.items()}
        monkeypatch.setattr(wc.httpx, 'get', lambda *a, **k: wc.httpx.Response(200, json={'releases': releases}))
        return wc.overdue_update(NOW)

    assert update(v0_8_4=60, v0_8_3=90) is None
    assert update(v0_8_4=60, v0_8_5=13) is None
    # 新しい版が続けて出ても、待った日数は、入っていないいちばん古い版から数える
    assert update(v0_8_4=60, v0_8_9=15, v0_8_10=1) == ('0.8.4', '0.8.10')  # 文字列の比較なら 0.8.9 が最新になる
    assert update(v0_8_4=60, v0_9_0rc1=30) is None and update(yanked=True, v0_8_5=30) is None

    def offline(*a, **k):
        raise wc.httpx.ConnectError('offline')

    monkeypatch.setattr(wc.httpx, 'get', offline)
    assert wc.overdue_update(NOW) is None

    text = wc.build_message('p', 20, [], [], empty_recon(), None, is_discord=False, update=('0.8.4', '0.8.5'))
    assert '最新は 0.8.5' in text and 'まだ 0.8.4' in text
    assert 'notebooklm-py' not in wc.build_message('p', 20, [], [], empty_recon(), None, is_discord=False)


def test_operation_record_shows_which_cli_version_ran():
    def run(cli, audio='completed', **details):
        return {'at': NOW.isoformat(), 'cli': cli, 'audio': {audio: 1}, **details}

    runs = [run('0.8.6'), run('0.8.6'), run('0.8.7')]
    assert wc.operation_lines(runs, NOW)[0].endswith('notebooklm-py 0.8.6 → 0.8.7')
    runs = [run('0.8.6'), run('0.8.7', 'audio_failed'), run('0.8.6', instead_of='0.8.7')]
    assert (
        'notebooklm-py 0.8.6 → 0.8.7 → 0.8.6（0.8.7 では作れなかったので、次の版を待っている）'
        in wc.operation_lines(runs, NOW)[0]
    )

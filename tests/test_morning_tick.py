"""scripts/morning_tick.py（朝の見回り）の判断のテスト。GitHub の API は呼ばない。"""

import datetime
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from scripts import morning_tick as tick

WORKFLOWS = Path(__file__).parents[1] / '.github/workflows'

JST = ZoneInfo('Asia/Tokyo')


def at(hour, minute=0):
    return datetime.datetime(2026, 12, 23, hour, minute, 30, tzinfo=JST)


def run(conclusion, status='completed'):
    return {'status': status, 'conclusion': conclusion}


@pytest.mark.parametrize(
    ('now', 'edition'), [(at(4, 59), None), (at(5), (5, 0)), (at(17, 14), (5, 0)), (at(17, 15), (17, 15))]
)
def test_current_edition_is_the_latest_one_that_should_have_started(now, edition):
    start = tick.current_edition(now, '05:00 17:15')
    assert (start and (start.hour, start.minute)) == edition
    assert not start or (start.date() == now.date() and start.tzinfo is JST)


@pytest.mark.parametrize(
    ('runs', 'go'),
    [
        ([], True),
        ([run(None, 'queued')], False),
        ([run('failure'), run(None, 'in_progress')], False),
        ([run('success')], False),
        ([run('failure')], True),  # 次の見回りでやり直す
        ([run('failure'), run('success')], False),
        ([run('failure'), run('cancelled')], True),
        ([run('failure')] * 3, False),  # 直らない失敗（認証切れなど）で、1 日中まわし続けない
    ],
)
def test_decide(runs, go):
    assert tick.decide(runs, max_tries=3)[0] is go


def test_main_starts_the_batch_once(monkeypatch, capsys):
    calls, runs = [], []

    def fake_api(*args):
        calls.append(args)
        return {'workflow_runs': runs} if 'GET' in args else None

    monkeypatch.setattr(tick, 'github_api', fake_api)
    monkeypatch.setattr(tick, 'current_edition', lambda now, editions: at(5))
    for name, value in {'EDITIONS': '05:00', 'GITHUB_REF_NAME': 'main', 'GITHUB_REPOSITORY': 'o/r'}.items():
        monkeypatch.setenv(name, value)

    tick.main()
    listing, dispatch = calls
    assert 'repos/o/r/actions/workflows/rss-radio.yml/runs' in listing
    assert 'created=>=2026-12-22T20:00:30Z' in listing and 'branch=main' in listing  # 5:00 JST は前日の UTC
    assert 'repos/o/r/actions/workflows/rss-radio.yml/dispatches' in dispatch and dispatch[-1] == 'ref=main'

    calls.clear()
    runs.append(run('success'))
    tick.main()
    assert len(calls) == 1 and 'この回は終わっている' in capsys.readouterr().out

    # 失敗した回のやり直しは、もう一方の版の CLI → いつもの版の順に試す
    for failures, other_cli in [(1, True), (2, False)]:
        calls.clear()
        runs[:] = [run('failure')] * failures
        tick.main()
        assert ('inputs[other_cli]=true' in calls[1]) is other_cli


def test_the_batch_accepts_the_input_the_tick_sends():
    """ワークフローに無い入力を渡すと、GitHub は起動そのものを断る（やり直しが 1 回も始まらない）。"""
    batch = yaml.safe_load((WORKFLOWS / tick.WORKFLOW).read_text(encoding='utf-8'))
    assert 'other_cli' in batch[True]['workflow_dispatch']['inputs']  # YAML では on が True になる
    assert batch['env']['OTHER_CLI'] == '${{ inputs.other_cli }}'


def test_hourly_ticks_are_24_daily_entries_not_one_hourly_line():
    """毎時の 1 行（7 * * * *）では、前の予約が届くまで次が入らず、19 時間に 2 本しか届かなかった（2026-12-23）。

    schedule をコメントにしてあるテンプレートでも、使い始めた人がこの形で始められるようにする。
    """
    entries = re.findall(r"- cron: '([^']+)'", (WORKFLOWS / 'morning-tick.yml').read_text(encoding='utf-8'))
    assert entries == [f'7 {hour} * * *' for hour in range(24)]

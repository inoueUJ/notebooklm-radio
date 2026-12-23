"""scripts/morning_tick.py（朝の見回り）の判断のテスト。GitHub の API は呼ばない。"""

import datetime
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts import morning_tick as tick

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
    assert 'repos/o/r/actions/workflows/rss-radio.yml/dispatches' in dispatch and 'ref=main' in dispatch

    calls.clear()
    runs.append(run('success'))
    tick.main()
    assert len(calls) == 1 and 'この回は終わっている' in capsys.readouterr().out


def test_hourly_ticks_are_24_daily_entries_not_one_hourly_line():
    """毎時の 1 行（7 * * * *）では、前の予約が届くまで次が入らず、19 時間に 2 本しか届かなかった（2026-12-23）。

    schedule をコメントにしてあるテンプレートでも、使い始めた人がこの形で始められるようにする。
    """
    workflow = Path(__file__).parents[1] / '.github/workflows/morning-tick.yml'
    entries = re.findall(r"- cron: '([^']+)'", workflow.read_text(encoding='utf-8'))
    assert entries == [f'7 {hour} * * *' for hour in range(24)]

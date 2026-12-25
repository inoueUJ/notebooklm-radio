#!/usr/bin/env python3
"""朝の見回り。その回がまだなら始め、失敗していたらやり直す（.github/workflows/morning-tick.yml が 1 日に 24 回動かす）。

GitHub の定時実行は、混んでいると何時間も遅れる。作者の 5:10 の回は 2026-12 に中央値で 8.6 時間遅れ、朝の
ラジオが午後に届いていた。ただし遅れは順番待ちで、古い順に始まる（10 分違いで予約した 2 つのワークフローは、
4.8〜14.4 時間遅れた 11 週とも、10〜27 分差で始まった）。だから 1 時間おきの予約を並べておけば、遅れていても
次々に届き、時刻を過ぎて最初に届いたものが、その回をすぐ始められる。手動実行（workflow_dispatch）は遅れない。

並べるのは、1 日 1 回の行を 24 本。毎時を '7 * * * *' の 1 行で書いた 2026-12-23 は、前の予約が届くまで次が
入らなかったらしく、19 時間に 2 本しか届かなかった（11:07 の分が 17:39、18:07 の分が翌 1:29）。24 本に分けると、
次の 23 時間に 18 本が全部届き（間隔の中央値は 59 分）、翌朝の 5:00 の回は 5:32 に自動で始まった。

やり直しの 1 回目は、もう一方の版の notebooklm-py で試す（scripts/install_cli.py）。上げたばかりの版で作れない朝も、
前の版で作って届けるため。違う版が無ければ、同じ版でもう一度試すだけになる。

標準ライブラリと gh だけで動く。依存を入れないので、1 回の見回りは数秒で終わる。
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import time

WORKFLOW = 'rss-radio.yml'


def current_edition(now, editions):
    """もう始まっているはずの、いちばん新しい回の時刻。今日の最初の回より前なら None。

    前の日の回は追わない。朝の回を翌日の未明に始めても、すぐ次の回が来る。
    """
    times = [datetime.time.fromisoformat(text) for text in editions.split()]
    passed = [now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0) for t in times]
    return max((t for t in passed if t <= now), default=None)


def decide(runs, max_tries):
    """(始めるか, 理由)。runs はその回の時刻より後に作られた、バッチの実行（GitHub API の workflow_runs）。

    人が手で始めた実行も、その回の 1 回に数える。途中で止めた実行（cancelled）は、時間切れと見分けが
    つかないので失敗と同じに扱う。
    """
    if any(run['status'] != 'completed' for run in runs):
        return False, '実行中か、順番待ち'
    if any(run['conclusion'] == 'success' for run in runs):
        return False, 'この回は終わっている'
    if len(runs) >= max_tries:
        return False, f'{len(runs)} 回失敗したので、次の回まで始めない'
    return True, f'{len(runs)} 回失敗しているので、やり直す' if runs else 'この回を始める'


def github_api(*args):
    """`gh api` を呼ぶ。1 日に何度も動くものなので、一時的な失敗でワークフローを落とさない。"""
    for attempt in range(1, 4):
        result = subprocess.run(['gh', 'api', *args], capture_output=True, text=True)
        if result.returncode == 0:
            return json.loads(result.stdout) if result.stdout.strip() else None
        time.sleep(attempt * 5)
    sys.exit(f'::error::GitHub API を呼べなかった: {result.stderr.strip()[:300]}')


def main():
    editions, max_tries = os.environ['EDITIONS'], int(os.environ.get('MAX_TRIES', '3'))
    branch = os.environ['GITHUB_REF_NAME']
    workflow = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{WORKFLOW}"

    now = datetime.datetime.now().astimezone()  # ワークフローの TZ
    start = current_edition(now, editions)
    if not start:
        print(f'{now:%H:%M} 今日の最初の回（{editions}）はまだ')
        return
    since = start.astimezone(datetime.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
    query = ['-f', f'branch={branch}', '-f', f'created=>={since}', '-f', 'per_page=50']
    runs = github_api('-X', 'GET', f'{workflow}/runs', *query)['workflow_runs']
    go, reason = decide(runs, max_tries)
    print(f'{now:%H:%M} {start:%H:%M} の回: {reason}')
    if go:
        # いつもの版 → もう一方の版 → いつもの版の順に試す
        other_cli = ['-f', 'inputs[other_cli]=true'] if len(runs) % 2 else []
        github_api('-X', 'POST', f'{workflow}/dispatches', '-f', f'ref={branch}', *other_cli)


if __name__ == '__main__':
    main()

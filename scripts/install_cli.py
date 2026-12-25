#!/usr/bin/env python3
"""notebooklm CLI を入れる（ワークフロー用）。どの版を入れるかは、ここだけで決める。

ふだんは requirements-notebooklm.txt に固定した版を入れる。上げたばかりの固定は、NotebookLM で動くかがまだ
分からない（テストが見るのは CLI のオプションまで）。そこで、最後まで作れた回の版を実行記録から読み、控えにする。
朝の見回りは、失敗した回をやり直すときに OTHER_CLI=true を渡し、ここがもう一方の版を入れる。

- 新しい版で失敗し、前の版で作り直せたら、次の版が出るまで前の版を使い続ける。
- 前の版に留まっているあいだにそれが動かなくなったら（Google 側の変更など）、やり直しは固定の版で試す。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radio_batch as rb  # noqa: E402
from scripts.setup import pinned_version  # noqa: E402

# 一緒に入る部品（Playwright など 15 個ほど）は、公開からこれだけたった版にする。版を固定していないのに、本体と
# 同じくログインに手が届く。乗っ取られて出された版は、たいてい数日で見つかって消される。本体はここでは待たない:
# 自動の更新は Dependabot が同じ日数を待ち、急ぐときは人が固定を書き換える
PARTS_MIN_AGE = '7 days'


def choose(pinned, runs, other=False):
    """入れる版を決める。runs は古い順の実行記録で、other は「いつもと違う方」。控えが無ければ、どちらも固定の版。"""
    complete = [run for run in runs if run.get('cli') and rb.is_complete(run)]
    last = complete[-1] if complete else {}
    proven = last.get('cli', pinned)
    # 今の固定の代わりに使って作れた回が最後なら、その固定は使えなかった版
    first, second = (proven, pinned) if last.get('instead_of') == pinned else (pinned, proven)
    return second if other else first


def main():
    pinned = pinned_version()
    version = choose(pinned, rb.past_runs(rb.load_state()), other=os.environ.get('OTHER_CLI') == 'true')
    print(f'notebooklm-py {version} を入れる（固定は {pinned}）', flush=True)
    parts = ['--exclude-newer', PARTS_MIN_AGE, '--exclude-newer-package', 'notebooklm-py=false']
    subprocess.run(['uv', 'tool', 'install', *parts, f'notebooklm-py[browser]=={version}'], check=True)
    # 後のステップが使う: テストは入れた版を確かめ、バッチは実行記録に残す
    with open(os.environ.get('GITHUB_ENV', os.devnull), 'a', encoding='utf-8') as env:
        env.write(f'NOTEBOOKLM_CLI={version}\n')
        if version != pinned:
            env.write(f'NOTEBOOKLM_CLI_INSTEAD_OF={pinned}\n')


if __name__ == '__main__':
    main()

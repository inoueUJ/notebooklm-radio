#!/usr/bin/env python3
"""ワークフローから 1 通だけ知らせる: python3 scripts/notify.py "文面"

バッチを動かす前（テストや依存の用意）で止まったときに使う。何も入れなくても動くように、標準ライブラリだけにする。
"""

import json
import os
import sys
import urllib.request


def main():
    url = os.environ.get('NOTIFY_WEBHOOK_URL')
    if not url:
        print('NOTIFY_WEBHOOK_URL が無いので、知らせずに終わる。')
        return
    text = f"{sys.argv[1]}\n{os.environ.get('RUN_URL', '')}".strip()
    payload = json.dumps({'content' if 'discord.com' in url else 'text': text}).encode()
    # Discord は、urllib の既定の User-Agent を断る
    headers = {'Content-Type': 'application/json', 'User-Agent': 'notebooklm-radio/1.0'}
    urllib.request.urlopen(urllib.request.Request(url, data=payload, headers=headers), timeout=15)


if __name__ == '__main__':
    main()

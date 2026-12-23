#!/usr/bin/env python3
"""notebooklm を使うコマンドを、前の回から引き継いだログインで動かす（ワークフロー用。任意）。

    python scripts/keep_session.py id                         # キャッシュの鍵に付ける印を出す
    python scripts/keep_session.py run python radio_batch.py  # 引き継いだログインでコマンドを動かす

NOTEBOOKLM_AUTH_JSON は、ログインした時点の固定のコピー。CLI は呼ばれるたびに Google から新しい Cookie を
受け取るが、環境変数には書き戻せないので毎回捨てていて、コピーはいずれ切れる（これまで 15〜50 日）。
ここでは CLI にファイルのログインを使わせ、新しくなった Cookie を次の回へ引き継ぐ。手元のログインが使うたびに
更新されるのと同じ仕組みになる。引き継いだものが使えなければ、これまでどおりシークレットから始める。

引き継ぎは GitHub Actions のキャッシュに、シークレットから作った鍵で暗号化して置く。キャッシュを読めても、
シークレットを知らなければ開けない。ログインし直してシークレットを替えると、古い引き継ぎは探されなくなる。
KEEP_SESSION が true でなければ、何もせずにコマンドを動かす。標準ライブラリと gpg だけを使う。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# ワークフローの actions/cache が、同じパスを出し入れする
SEALED = Path.home() / '.notebooklm-session' / 'sealed.gpg'
CHECK = ['notebooklm', 'auth', 'check', '--test', '--passive', '--json']


def derive(secret, purpose):
    """シークレットから用途ごとの値を作る。印（公開される）から、暗号の鍵は分からない。"""
    return hmac.new(secret.encode(), purpose.encode(), hashlib.sha256).hexdigest()


def gpg(secret, *args):
    """鍵は標準入力で渡す（引数に載せると、同じマシンのほかのプロセスから見える）。"""
    command = ['gpg', '--batch', '--yes', '--quiet', '--pinentry-mode', 'loopback', '--passphrase-fd', '0', *args]
    return subprocess.run(command, input=derive(secret, 'seal'), text=True, capture_output=True).returncode == 0


def seal(secret, session):
    SEALED.parent.mkdir(mode=0o700, exist_ok=True)
    return gpg(secret, '--symmetric', '--cipher-algo', 'AES256', '--output', str(SEALED), str(session))


def unseal(secret, session):
    return SEALED.exists() and gpg(secret, '--output', str(session), '--decrypt', str(SEALED))


def works(env):
    """ログインとして使えるか。読み取りだけの確認で、Cookie は更新されない。出力は捨てる（中身を載せない）。"""
    return subprocess.run(CHECK, env=env, capture_output=True).returncode == 0


def open_session(secret, home):
    """ログインのファイルを用意し、コマンドに渡す環境を返す。"""
    session = home / 'profiles' / 'default' / 'storage_state.json'
    session.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 環境変数が残っていると（空でも）、CLI はファイルを見ない
    env = {k: v for k, v in os.environ.items() if k != 'NOTEBOOKLM_AUTH_JSON'}
    env['NOTEBOOKLM_HOME'] = str(home)
    kept = unseal(secret, session) and works(env)
    if not kept:
        session.touch(mode=0o600)
        session.write_text(secret, encoding='utf-8')
    env['NOTEBOOKLM_SESSION'] = 'kept' if kept else 'secret'  # バッチが実行記録に残す（週次点検が見る）
    print('ログイン: ' + ('前の回から引き継いだものを使う' if kept else 'シークレットから始める'), flush=True)
    return env, session


def run(command):
    """コマンドを動かし、その終了コードを返す。引き継ぎの失敗で、コマンドを止めない。"""
    secret = os.environ.get('NOTEBOOKLM_AUTH_JSON', '')
    if os.environ.get('KEEP_SESSION') != 'true' or not secret:
        return subprocess.run(command).returncode

    home = Path(os.environ.get('RUNNER_TEMP') or tempfile.mkdtemp()) / 'notebooklm-home'
    try:
        env, session = open_session(secret, home)
    except OSError as e:
        print(f'::warning::ログインを引き継げないので、シークレットのまま動かす（{type(e).__name__}）', flush=True)
        return subprocess.run(command).returncode

    code = subprocess.run(command, env=env).returncode

    # 使えなくなったログインを次の回へ渡さない（渡すと、まだ使えるシークレットより先に試される）
    if works(env) and seal(secret, session):
        with open(os.environ.get('GITHUB_OUTPUT', os.devnull), 'a', encoding='utf-8') as output:
            output.write('sealed=true\n')
    else:
        print('::warning::このログインは次の回へ引き継がない', flush=True)
    return code


def main():
    if sys.argv[1:] == ['id']:
        print(derive(os.environ['NOTEBOOKLM_AUTH_JSON'], 'cache key')[:16])
    elif sys.argv[1:2] == ['run'] and sys.argv[2:]:
        sys.exit(run(sys.argv[2:]))
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()

"""scripts/keep_session.py（ログインの引き継ぎ）のテスト。

本物の gpg と、notebooklm のふりをする小さなスクリプトで、2 回続けて動かしたときの流れを確かめる。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import keep_session as ks

SCRIPT = Path(ks.__file__)
SECRET = json.dumps({'cookies': [{'name': 'SID', 'value': 'from-the-secret-0123456789'}]})

# auth check は、ファイルに "dead" と書かれていなければ成功する。環境変数のログインが見えていたら失敗させる
FAKE_CLI = """#!/bin/sh
[ -z "${NOTEBOOKLM_AUTH_JSON+set}" ] || exit 9
[ "$*" = "auth check --test --passive --json" ] || exit 8
! grep -q dead "$NOTEBOOKLM_HOME/profiles/default/storage_state.json"
"""
# バッチの代わり。使ったログインを書き出し、Cookie が新しくなったことにする
COMMAND = """
import os, pathlib, sys
session = pathlib.Path(os.environ['NOTEBOOKLM_HOME'], 'profiles/default/storage_state.json')
print(os.environ['NOTEBOOKLM_SESSION'], session.read_text(), 'NOTEBOOKLM_AUTH_JSON' in os.environ)
session.write_text(sys.argv[1])
sys.exit(int(sys.argv[2]))
"""


@pytest.fixture
def machine(tmp_path, monkeypatch):
    if not shutil.which('gpg'):
        pytest.skip('gpg が無い')
    cli = tmp_path / 'bin' / 'notebooklm'
    cli.parent.mkdir()
    cli.write_text(FAKE_CLI)
    cli.chmod(0o755)
    output = tmp_path / 'output'
    env = {
        **os.environ,
        'PATH': f'{cli.parent}{os.pathsep}{os.environ["PATH"]}',
        'HOME': str(tmp_path / 'home'),
        'GITHUB_OUTPUT': str(output),
        'NOTEBOOKLM_AUTH_JSON': SECRET,
        'KEEP_SESSION': 'true',
    }
    (tmp_path / 'home').mkdir()
    runs = []

    def run(leaves='rotated', code=0, **overrides):
        """1 回ぶんの実行。毎回まっさらなマシンなので、残るのは HOME にある引き継ぎのファイルだけ。"""
        runs.append(1)
        output.write_text('')
        env['RUNNER_TEMP'] = str(tmp_path / f'runner-{len(runs)}')
        command = [sys.executable, str(SCRIPT), 'run', sys.executable, '-c', COMMAND, leaves, str(code)]
        result = subprocess.run(command, env=env | overrides, capture_output=True, text=True)
        return result.returncode, result.stdout, output.read_text()

    return run


def test_the_rotated_login_is_carried_to_the_next_run(machine, tmp_path):
    code, text, output = machine(leaves='rotated-once')
    assert (code, output) == (0, 'sealed=true\n')
    assert f'secret {SECRET} False' in text  # 1 回目はシークレットから。環境変数は渡さない

    sealed = tmp_path / 'home' / '.notebooklm-session' / 'sealed.gpg'
    assert b'rotated-once' not in sealed.read_bytes()

    _code, text, _output = machine()
    assert 'kept rotated-once False' in text


def test_a_failed_batch_still_hands_over_a_working_login(machine):
    code, _text, output = machine(leaves='rotated', code=1)
    assert (code, output) == (1, 'sealed=true\n')  # 終了コードは、そのまま伝える


def test_a_dead_login_is_neither_used_nor_handed_over(machine):
    machine(leaves='rotated')
    _code, _text, output = machine(leaves='dead')
    assert output == ''  # 引き継がない。キャッシュには前の回の分が残る

    _code, text, _output = machine()
    assert 'kept rotated' in text


def test_a_new_secret_does_not_open_the_old_login(machine):
    machine(leaves='rotated')
    renewed = SECRET.replace('from-the-secret', 'renewed')
    _code, text, _output = machine(NOTEBOOKLM_AUTH_JSON=renewed)
    assert f'secret {renewed}' in text
    assert ks.derive(SECRET, 'cache key') != ks.derive(renewed, 'cache key')  # キャッシュでも見つからない


def test_it_does_nothing_unless_enabled(tmp_path):
    env = {**os.environ, 'NOTEBOOKLM_AUTH_JSON': SECRET, 'KEEP_SESSION': 'false', 'HOME': str(tmp_path)}
    command = [sys.executable, '-c', 'import os; print(os.environ["NOTEBOOKLM_AUTH_JSON"]); raise SystemExit(3)']
    result = subprocess.run([sys.executable, str(SCRIPT), 'run', *command], env=env, capture_output=True, text=True)
    assert (result.returncode, result.stdout.strip()) == (3, SECRET) and not list(tmp_path.iterdir())

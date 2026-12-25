"""scripts/install_cli.py（どの版の notebooklm CLI を入れるか）のテスト。uv は呼ばない。"""

import pytest

from scripts import install_cli


def run(cli, instead_of=None, **audio):
    return {'cli': cli, 'instead_of': instead_of, 'audio': audio or {'completed': 3}}


@pytest.mark.parametrize(
    ('runs', 'first', 'other'),
    [
        ([], '0.8.7', '0.8.7'),
        ([{'audio': {'completed': 3}}], '0.8.7', '0.8.7'),  # 版を残していない古い記録
        ([run('0.8.6')], '0.8.7', '0.8.6'),  # 固定を上げたばかり。だめなら前の版で
        ([run('0.8.6'), run('0.8.7', completed=9, audio_failed=1)], '0.8.7', '0.8.6'),
        ([run('0.8.6'), run('0.8.7', text_only=1)], '0.8.7', '0.8.6'),  # 音声を作っていない回は、証拠にならない
        ([run('0.8.6'), run('0.8.7')], '0.8.7', '0.8.7'),  # 新しい版で作れたら、もう戻さない
        ([run('0.8.6'), run('0.8.6', '0.8.7')], '0.8.6', '0.8.7'),  # 前の版に戻した。それもだめになったら、固定の版で
        ([run('0.8.6', '0.8.7'), run('0.8.7')], '0.8.7', '0.8.7'),
        ([run('0.8.5', '0.8.6')], '0.8.7', '0.8.5'),  # 見送った版の、次の版が出た
    ],
)
def test_choose(runs, first, other):
    assert install_cli.choose('0.8.7', runs) == first
    assert install_cli.choose('0.8.7', runs, other=True) == other


def test_main_installs_the_version_and_tells_the_later_steps(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(install_cli.subprocess, 'run', lambda command, check: commands.append(command))
    monkeypatch.setattr(install_cli, 'pinned_version', lambda: '0.8.7')
    monkeypatch.setattr(install_cli.rb, 'load_state', lambda: {'_runs': [run('0.8.6')]})

    def exported(other_cli):
        github_env = tmp_path / f'env-{other_cli}'
        monkeypatch.setenv('GITHUB_ENV', str(github_env))
        monkeypatch.setenv('OTHER_CLI', other_cli)
        install_cli.main()
        return github_env.read_text()

    assert exported('') == exported('false') == 'NOTEBOOKLM_CLI=0.8.7\n'
    assert exported('true') == 'NOTEBOOKLM_CLI=0.8.6\nNOTEBOOKLM_CLI_INSTEAD_OF=0.8.7\n'
    assert [c[-1] for c in commands] == [f'notebooklm-py[browser]=={v}' for v in ('0.8.7', '0.8.7', '0.8.6')]
    assert all('--exclude-newer' in c for c in commands)  # 版を固定していない部品は、出たばかりのものを入れない

import os

from utils.venv_launch import RELAUNCH_FLAG, relaunch_in_project_venv


def make_app(tmp_path, with_venv=True):
    app_dir = tmp_path / 'app'
    app_dir.mkdir()
    script = app_dir / 'main.pyw'
    script.write_text('')
    pythonw = app_dir / '.venv' / 'Scripts' / 'pythonw.exe'
    if with_venv:
        pythonw.parent.mkdir(parents=True)
        pythonw.write_bytes(b'')
    return app_dir, script, pythonw


def launch(script, prefix, environ=None, argv=None):
    calls = []
    relaunched = relaunch_in_project_venv(
        str(script),
        prefix=str(prefix),
        environ=environ if environ is not None else {},
        argv=argv or [str(script)],
        popen=lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    return relaunched, calls


def test_other_interpreter_relaunches_with_project_venv(tmp_path):
    app_dir, script, pythonw = make_app(tmp_path)

    relaunched, calls = launch(
        script,
        prefix=tmp_path / 'Python313',
        environ={'PATH': 'x'},
        argv=[str(script), '--flag'],
    )

    assert relaunched is True
    (command,), kwargs = calls[0]
    assert command == [str(pythonw), str(script), '--flag']
    assert kwargs['cwd'] == str(app_dir)
    assert kwargs['env'][RELAUNCH_FLAG] == '1'
    assert kwargs['env']['PATH'] == 'x'


def test_project_venv_interpreter_runs_normally(tmp_path):
    app_dir, script, _ = make_app(tmp_path)

    relaunched, calls = launch(script, prefix=app_dir / '.venv')

    assert relaunched is False
    assert calls == []


def test_missing_venv_runs_with_current_interpreter(tmp_path):
    _, script, _ = make_app(tmp_path, with_venv=False)

    relaunched, calls = launch(script, prefix=tmp_path / 'Python313')

    assert relaunched is False
    assert calls == []


def test_relaunch_flag_prevents_a_second_relaunch(tmp_path):
    _, script, _ = make_app(tmp_path)

    relaunched, calls = launch(
        script,
        prefix=tmp_path / 'Python313',
        environ={RELAUNCH_FLAG: '1'},
    )

    assert relaunched is False
    assert calls == []


def test_prefix_comparison_ignores_case_and_separators(tmp_path):
    app_dir, script, _ = make_app(tmp_path)
    venv_dir = str(app_dir / '.venv').upper().replace(os.sep, '/')

    relaunched, _ = launch(script, prefix=venv_dir)

    assert relaunched is False

# =============================================================================
# venv_launch.py - Run the app with the project's virtual environment
# =============================================================================
# Purpose: Double-clicking main.pyw runs whichever Python owns the .pyw file
#          association (the newest installed Python via pyw.exe), not the
#          project's .venv with its pinned, tested dependencies. When main.pyw
#          starts under another interpreter and a .venv exists, relaunch it
#          with .venv\Scripts\pythonw.exe and let the original process exit.
#
# Standard library only: this runs before the app's third-party imports.
# =============================================================================

import os
import subprocess
import sys

RELAUNCH_FLAG = 'YOUTUBE_UPLOADER_VENV_RELAUNCHED'


def relaunch_in_project_venv(
    script_path,
    prefix=None,
    environ=None,
    argv=None,
    popen=subprocess.Popen,
):
    """Relaunch `script_path` with the project venv's pythonw.exe if needed.

    Returns True when a relaunch was started and the caller should exit.
    """
    environ = os.environ if environ is None else environ
    if environ.get(RELAUNCH_FLAG):
        return False

    app_dir = os.path.dirname(os.path.abspath(script_path))
    venv_dir = os.path.join(app_dir, '.venv')
    pythonw = os.path.join(venv_dir, 'Scripts', 'pythonw.exe')
    if not os.path.isfile(pythonw):
        return False

    current_prefix = sys.prefix if prefix is None else prefix
    if os.path.normcase(os.path.abspath(current_prefix)) == os.path.normcase(
        os.path.abspath(venv_dir)
    ):
        return False

    argv = sys.argv if argv is None else argv
    env = dict(environ)
    env[RELAUNCH_FLAG] = '1'
    popen(
        [pythonw, os.path.abspath(script_path), *argv[1:]],
        cwd=app_dir,
        env=env,
    )
    return True

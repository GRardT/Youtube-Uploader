from types import SimpleNamespace

import windows_integration as windows_module
from windows_integration import WindowsIntegration


class FakeKernel32:
    def __init__(self, result=1, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def SetProcessShutdownParameters(self, level, flags):
        self.calls.append((level, flags))
        if self.error:
            raise self.error
        return self.result


def install_kernel32(monkeypatch, kernel32):
    monkeypatch.setattr(
        windows_module.ctypes,
        "windll",
        SimpleNamespace(kernel32=kernel32),
        raising=False,
    )


def test_configure_shutdown_ordering_uses_application_first_range(monkeypatch):
    kernel32 = FakeKernel32(result=1)
    messages = []
    install_kernel32(monkeypatch, kernel32)
    integration = WindowsIntegration(log_callback=messages.append)

    assert integration.configure_shutdown_ordering() is True
    assert kernel32.calls == [(0x3FF, 0)]
    assert messages == ["Windows shutdown ordering configured"]


def test_configure_shutdown_ordering_reports_zero_native_return(monkeypatch):
    kernel32 = FakeKernel32(result=0)
    messages = []
    install_kernel32(monkeypatch, kernel32)
    integration = WindowsIntegration(log_callback=messages.append)

    assert integration.configure_shutdown_ordering() is False
    assert kernel32.calls == [(0x3FF, 0)]
    assert messages == ["Warning: Could not configure Windows shutdown ordering"]


def test_configure_shutdown_ordering_degrades_on_native_exception(monkeypatch):
    kernel32 = FakeKernel32(error=OSError("native API unavailable"))
    messages = []
    install_kernel32(monkeypatch, kernel32)
    integration = WindowsIntegration(log_callback=messages.append)

    assert integration.configure_shutdown_ordering() is False
    assert any("native API unavailable" in message for message in messages)


class FakeShortcut:
    def __init__(self, path):
        self.path = path
        self.Arguments = ''
        self.saved = False

    def save(self):
        self.saved = True


class FakeShell:
    def __init__(self):
        self.shortcuts = []

    def CreateShortCut(self, path):
        shortcut = FakeShortcut(path)
        self.shortcuts.append(shortcut)
        return shortcut


def write_startup_shortcut(monkeypatch, tmp_path, with_venv):
    app_dir = tmp_path / 'app'
    app_dir.mkdir()
    startup_dir = tmp_path / 'Startup'
    startup_dir.mkdir()
    if with_venv:
        scripts = app_dir / '.venv' / 'Scripts'
        scripts.mkdir(parents=True)
        (scripts / 'pythonw.exe').write_bytes(b'')
    shell = FakeShell()
    monkeypatch.setattr(windows_module, '__file__', str(app_dir / 'windows_integration.py'))
    monkeypatch.setattr(windows_module, 'winshell', SimpleNamespace(startup=lambda: str(startup_dir)), raising=False)
    monkeypatch.setattr(windows_module, 'Dispatch', lambda name: shell, raising=False)
    integration = WindowsIntegration()
    integration.startup_available = True
    monkeypatch.setattr(integration, '_register_startup_approved', lambda name: None)
    integration.add_to_startup()
    assert len(shell.shortcuts) == 1 and shell.shortcuts[0].saved
    return app_dir, shell.shortcuts[0]


def test_startup_shortcut_launches_project_virtual_environment(monkeypatch, tmp_path):
    app_dir, shortcut = write_startup_shortcut(monkeypatch, tmp_path, with_venv=True)

    assert shortcut.TargetPath == str(app_dir / '.venv' / 'Scripts' / 'pythonw.exe')
    assert shortcut.Arguments == f'"{app_dir / "main.pyw"}"'
    assert shortcut.WorkingDirectory == str(app_dir)


def test_startup_shortcut_falls_back_to_file_association_without_venv(
    monkeypatch, tmp_path
):
    app_dir, shortcut = write_startup_shortcut(monkeypatch, tmp_path, with_venv=False)

    assert shortcut.TargetPath == str(app_dir / 'main.pyw')
    assert shortcut.Arguments == ''
    assert shortcut.WorkingDirectory == str(app_dir)

import importlib.machinery
import importlib.util
from pathlib import Path


class FakeStateManager:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class FakeGui:
    def __init__(self):
        self.run_calls = 0

    def run(self):
        self.run_calls += 1


def load_main_module():
    path = Path(__file__).parents[1] / "main.pyw"
    loader = importlib.machinery.SourceFileLoader("wp07_main_app", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def configure_run_without_real_startup(monkeypatch, module, app):
    monkeypatch.setattr(module.config, "validate_config", lambda: None)
    monkeypatch.setattr(module.messagebox, "showerror", lambda *_args: None)
    monkeypatch.setattr(app, "_setup_global_exception_handler", lambda: None)


def test_manager_initialization_failure_closes_constructed_state_once(monkeypatch):
    module = load_main_module()
    app = module.Application()
    state = FakeStateManager()
    configure_run_without_real_startup(monkeypatch, module, app)

    def fail_after_state_creation():
        app.state_manager = state
        raise RuntimeError("manager startup failed")

    monkeypatch.setattr(app, "_initialize_managers", fail_after_state_creation)

    assert app.run() == 1
    assert state.close_calls == 1


def test_gui_construction_failure_closes_application_owned_state(monkeypatch):
    module = load_main_module()
    app = module.Application()
    state = FakeStateManager()
    configure_run_without_real_startup(monkeypatch, module, app)
    monkeypatch.setattr(
        app,
        "_initialize_managers",
        lambda: setattr(app, "state_manager", state),
    )
    monkeypatch.setattr(
        app,
        "_initialize_gui",
        lambda: (_ for _ in ()).throw(RuntimeError("GUI startup failed")),
    )

    assert app.run() == 1
    assert state.close_calls == 1


def test_partial_startup_cleanup_is_idempotent():
    module = load_main_module()
    app = module.Application()
    state = FakeStateManager()
    app.state_manager = state

    app._cleanup_partial_startup_resources()
    app._cleanup_partial_startup_resources()

    assert state.close_calls == 1


def test_partial_startup_cleanup_does_nothing_before_state_creation():
    module = load_main_module()
    app = module.Application()

    app._cleanup_partial_startup_resources()
    app._cleanup_partial_startup_resources()

    assert app.state_manager is None


def test_successful_gui_construction_transfers_cleanup_ownership(monkeypatch):
    module = load_main_module()
    app = module.Application()
    state = FakeStateManager()
    gui = FakeGui()
    configure_run_without_real_startup(monkeypatch, module, app)
    monkeypatch.setattr(
        app,
        "_initialize_managers",
        lambda: setattr(app, "state_manager", state),
    )
    monkeypatch.setattr(app, "_initialize_gui", lambda: setattr(app, "gui", gui))

    assert app.run() == 0
    assert gui.run_calls == 1
    assert state.close_calls == 0

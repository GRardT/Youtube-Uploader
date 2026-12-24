import os
import pickle

import pytest

import auth.token_store as token_store_module
from auth.token_store import CorruptTokenError, TokenStore, TokenStoreError


def test_load_credentials_returns_none_when_token_is_missing(tmp_path):
    messages = []
    store = TokenStore(tmp_path / "token.pickle", logger=messages.append)

    assert store.load_credentials() is None
    assert messages == ["No existing token file found"]


def test_permission_hardening_is_best_effort_when_windows_support_is_missing(
    tmp_path,
    monkeypatch,
):
    messages = []
    store = TokenStore(tmp_path / "token.pickle", logger=messages.append)
    monkeypatch.setattr(token_store_module, "WINDOWS_SECURITY_AVAILABLE", False)

    store._secure_token_file(tmp_path / "completed-token.tmp")

    assert any("security modules not available" in message for message in messages)


def test_save_credentials_secures_temp_before_serializing_and_atomic_replace(
    tmp_path,
    monkeypatch,
):
    token_path = tmp_path / "token.pickle"
    store = TokenStore(token_path)
    credentials = {"access": "test-value"}
    events = []
    real_replace = os.replace

    def sync_temp(file_descriptor):
        assert isinstance(file_descriptor, int)
        events.append(("sync", file_descriptor))

    def secure_temp(path):
        path = os.fspath(path)
        assert os.path.exists(path)
        assert os.path.dirname(path) == os.fspath(tmp_path)
        assert path != os.fspath(token_path)
        assert os.path.getsize(path) == 0
        assert events == []
        events.append(("secure", path))

    def replace_temp(source, target):
        assert events[-1][0] == "sync"
        with open(source, "rb") as token_file:
            assert pickle.load(token_file) == credentials
        assert os.fspath(target) == os.fspath(token_path)
        events.append(("replace", os.fspath(source)))
        real_replace(source, target)

    monkeypatch.setattr(store, "_secure_token_file", secure_temp)
    monkeypatch.setattr(token_store_module.os, "fsync", sync_temp)
    monkeypatch.setattr(token_store_module.os, "replace", replace_temp)

    store.save_credentials(credentials)

    with token_path.open("rb") as token_file:
        assert pickle.load(token_file) == credentials
    assert [event[0] for event in events] == ["secure", "sync", "replace"]
    assert list(tmp_path.glob(".token.pickle.*.tmp")) == []


def test_serialization_failure_preserves_existing_token_and_cleans_temp(
    tmp_path,
    monkeypatch,
):
    token_path = tmp_path / "token.pickle"
    original = b"last-valid-token"
    token_path.write_bytes(original)
    store = TokenStore(token_path)
    serialization_error = pickle.PicklingError("cannot serialize")
    monkeypatch.setattr(
        token_store_module.pickle,
        "dump",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(serialization_error),
    )

    with pytest.raises(TokenStoreError) as caught:
        store.save_credentials(object())

    assert caught.value.__cause__ is serialization_error
    assert token_path.read_bytes() == original
    assert list(tmp_path.glob(".token.pickle.*.tmp")) == []


def test_replace_failure_preserves_existing_token_and_cleans_temp(
    tmp_path,
    monkeypatch,
):
    token_path = tmp_path / "token.pickle"
    original = b"last-valid-token"
    token_path.write_bytes(original)
    store = TokenStore(token_path)
    replace_error = OSError("replace interrupted")
    monkeypatch.setattr(
        token_store_module.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(replace_error),
    )

    with pytest.raises(TokenStoreError) as caught:
        store.save_credentials({"new": "credentials"})

    assert caught.value.__cause__ is replace_error
    assert token_path.read_bytes() == original
    assert list(tmp_path.glob(".token.pickle.*.tmp")) == []


def test_corrupt_token_backup_is_created_beside_configured_token(
    tmp_path,
    monkeypatch,
):
    token_dir = tmp_path / "configured"
    token_dir.mkdir()
    token_path = token_dir / "token.pickle"
    token_path.write_bytes(b"not a pickle")
    store = TokenStore(token_path)
    secured_paths = []
    monkeypatch.setattr(store, "_secure_token_file", secured_paths.append)
    monkeypatch.setattr(token_store_module.time, "time_ns", lambda: 123456789)

    with pytest.raises(CorruptTokenError) as caught:
        store.load_credentials()

    backups = list(token_dir.glob("token_corrupt_123456789.pickle"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"not a pickle"
    assert not token_path.exists()
    assert secured_paths == [os.fspath(backups[0])]
    assert caught.value.__cause__ is not None


def test_token_read_error_does_not_move_token(tmp_path, monkeypatch):
    token_path = tmp_path / "token.pickle"
    token_path.write_bytes(b"still-present")
    store = TokenStore(token_path)
    read_error = PermissionError("access denied")
    real_open = open

    def fail_token_open(path, mode="r", *args, **kwargs):
        if os.fspath(path) == os.fspath(token_path) and mode == "rb":
            raise read_error
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_token_open)

    with pytest.raises(TokenStoreError) as caught:
        store.load_credentials()

    assert caught.value.__cause__ is read_error
    assert token_path.exists()
    assert list(tmp_path.glob("token_corrupt_*.pickle")) == []


def test_backup_failure_preserves_deserialization_cause(
    tmp_path,
    monkeypatch,
):
    token_path = tmp_path / "token.pickle"
    token_path.write_bytes(b"not a pickle")
    messages = []
    store = TokenStore(token_path, logger=messages.append)
    backup_error = OSError("backup unavailable")
    monkeypatch.setattr(
        token_store_module.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(backup_error),
    )

    with pytest.raises(TokenStoreError) as caught:
        store.load_credentials()

    assert not isinstance(caught.value, CorruptTokenError)
    assert caught.value.__cause__ is not None
    assert caught.value.__cause__ is not backup_error
    assert token_path.exists()
    assert any("Could not backup corrupted token" in message for message in messages)


def test_normal_persistence_logs_do_not_contain_credential_values(tmp_path):
    token_path = tmp_path / "token.pickle"
    secret = "test-refresh-token-that-must-not-be-logged"
    messages = []
    store = TokenStore(token_path, logger=messages.append)
    store._secure_token_file = lambda _path: None

    store.save_credentials({"refresh_token": secret})
    assert store.load_credentials() == {"refresh_token": secret}

    assert all(secret not in message for message in messages)


def test_logger_failure_cannot_reclassify_valid_token_as_corrupt(tmp_path):
    token_path = tmp_path / "token.pickle"
    credentials = {"access": "valid"}
    with token_path.open("wb") as token_file:
        pickle.dump(credentials, token_file)
    store = TokenStore(
        token_path,
        logger=lambda _message: (_ for _ in ()).throw(RuntimeError("logger failed")),
    )

    assert store.load_credentials() == credentials
    assert token_path.exists()
    assert list(tmp_path.glob("token_corrupt_*.pickle")) == []


def test_logger_failure_cannot_turn_successful_save_into_failure(tmp_path):
    token_path = tmp_path / "token.pickle"
    credentials = {"access": "valid"}
    store = TokenStore(
        token_path,
        logger=lambda _message: (_ for _ in ()).throw(RuntimeError("logger failed")),
    )

    store.save_credentials(credentials)

    with token_path.open("rb") as token_file:
        assert pickle.load(token_file) == credentials

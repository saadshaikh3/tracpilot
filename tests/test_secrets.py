from __future__ import annotations

import keyring
import pytest
from keyring.backends import fail

from tracpilot import secrets
from tracpilot.secrets import SecretKey


def test_set_get_delete(memory_keyring) -> None:
    assert secrets.get_secret(SecretKey.TRAC_PASSWORD) is None
    secrets.set_secret(SecretKey.TRAC_PASSWORD, "s3cret")
    assert memory_keyring.store[("tracpilot", "trac_password")] == "s3cret"
    assert secrets.get_secret(SecretKey.TRAC_PASSWORD) == "s3cret"
    assert secrets.describe(SecretKey.TRAC_PASSWORD) == "stored"
    assert secrets.delete_secret(SecretKey.TRAC_PASSWORD) is True
    assert secrets.delete_secret(SecretKey.TRAC_PASSWORD) is False
    assert secrets.describe(SecretKey.TRAC_PASSWORD) == "not stored"


def test_empty_value_refused() -> None:
    with pytest.raises(ValueError):
        secrets.set_secret(SecretKey.ANTHROPIC_API_KEY, "")


def test_delete_all(memory_keyring) -> None:
    secrets.set_secret(SecretKey.TRAC_EMAIL, "a@example.org")
    secrets.set_secret(SecretKey.SMTP_PASSWORD, "x")
    memory_keyring.store[("other-app", "trac_email")] = "keep me"
    report = secrets.delete_all()
    assert sorted(report.deleted) == ["smtp_password", "trac_email"]
    assert sorted(report.absent) == ["anthropic_api_key", "trac_password", "trac_session"]
    assert report.failed == {}
    assert memory_keyring.store == {("other-app", "trac_email"): "keep me"}


def test_check_keychain_roundtrip_leaves_nothing(memory_keyring) -> None:
    ok, detail = secrets.check_keychain()
    assert ok, detail
    assert memory_keyring.store == {}


def test_check_keychain_with_no_backend() -> None:
    keyring.set_keyring(fail.Keyring())
    ok, detail = secrets.check_keychain()
    assert not ok
    assert "no usable keychain" in detail


def test_errors_never_contain_value(monkeypatch) -> None:
    def boom(*_args):
        raise keyring.errors.PasswordSetError("backend said no")

    monkeypatch.setattr(keyring, "set_password", boom)
    with pytest.raises(secrets.KeychainError) as exc:
        secrets.set_secret(SecretKey.TRAC_PASSWORD, "do-not-leak")
    assert "do-not-leak" not in str(exc.value)
    assert "trac_password" in str(exc.value)


def test_long_values_are_split_and_removed_completely(memory_keyring) -> None:
    key = SecretKey.TRAC_SESSION
    value = "".join(str(i % 10) for i in range(4500))
    secrets.set_long_secret(key, value)
    assert secrets.get_long_secret(key) == value
    assert max(len(v) for v in memory_keyring.store.values()) <= 1280  # Windows' limit
    secrets.set_long_secret(key, "short")  # leaves no old parts behind
    assert secrets.get_long_secret(key) == "short"
    assert len(memory_keyring.store) == 1
    secrets.set_long_secret(key, value)
    del memory_keyring.store[("tracpilot", "trac_session.2")]
    assert secrets.get_long_secret(key) is None
    assert "trac_session" in secrets.delete_all().deleted
    assert memory_keyring.store == {}

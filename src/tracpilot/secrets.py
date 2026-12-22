"""OS keychain wrapper. All credentials live under the service name ``tracpilot``.

Values are never logged, printed or written to disk by this module. Callers must not put
them in exceptions or log lines either; use :func:`describe` to say whether one is stored.
"""

from __future__ import annotations

import contextlib
import secrets as _stdlib_secrets
from dataclasses import dataclass
from enum import StrEnum

import keyring
import keyring.errors
from keyring.backends import fail as _fail_backend

SERVICE = "tracpilot"


class SecretKey(StrEnum):
    TRAC_EMAIL = "trac_email"
    TRAC_PASSWORD = "trac_password"
    TRAC_SESSION = "trac_session"  # Trac's login cookie: as sensitive as the password
    ANTHROPIC_API_KEY = "anthropic_api_key"
    SMTP_PASSWORD = "smtp_password"


class KeychainError(RuntimeError):
    """The OS keychain is unavailable or refused the operation."""


def _wrap(action: str, key: str, exc: Exception) -> KeychainError:
    # Never include the value; the key name and exception type are enough to debug.
    return KeychainError(f"Keychain could not {action} '{key}' ({type(exc).__name__}).")


def get_secret(key: SecretKey) -> str | None:
    try:
        return keyring.get_password(SERVICE, key.value)
    except keyring.errors.KeyringError as exc:
        raise _wrap("read", key.value, exc) from None


def set_secret(key: SecretKey, value: str) -> None:
    if not value:
        raise ValueError(f"refusing to store an empty value for {key.value}")
    try:
        keyring.set_password(SERVICE, key.value, value)
    except keyring.errors.KeyringError as exc:
        raise _wrap("store", key.value, exc) from None


def delete_secret(key: SecretKey) -> bool:
    """Delete one entry. Returns False if it wasn't there."""
    try:
        keyring.delete_password(SERVICE, key.value)
    except keyring.errors.PasswordDeleteError:
        return False
    except keyring.errors.KeyringError as exc:
        raise _wrap("delete", key.value, exc) from None
    return True


# Windows refuses keychain entries over 1280 characters, so a long value is split over
# "<key>", "<key>.1", "<key>.2" ... The first entry starts with the number of parts.
_PART_CHARS = 1000
_MAX_PARTS = 16


def set_long_secret(key: SecretKey, value: str) -> None:
    parts = [value[i : i + _PART_CHARS] for i in range(0, len(value), _PART_CHARS)]
    if not 1 <= len(parts) <= _MAX_PARTS:
        raise ValueError(f"the value for {key.value} is empty or too long")
    delete_long_secret(key)
    try:
        for n, part in enumerate(parts[1:], 1):
            keyring.set_password(SERVICE, f"{key.value}.{n}", part)
        keyring.set_password(SERVICE, key.value, f"{len(parts)}|{parts[0]}")
    except Exception as exc:  # the Windows backend raises its own error types
        with contextlib.suppress(KeychainError):
            delete_long_secret(key)
        raise _wrap("store", key.value, exc) from None


def get_long_secret(key: SecretKey) -> str | None:
    """The whole value, or None if it isn't stored or a part is missing."""
    count, found, first = (get_secret(key) or "").partition("|")
    if not found or not count.isdigit():
        return None
    parts = [first]
    for n in range(1, int(count)):
        try:
            part = keyring.get_password(SERVICE, f"{key.value}.{n}")
        except keyring.errors.KeyringError as exc:
            raise _wrap("read", key.value, exc) from None
        if part is None:
            return None
        parts.append(part)
    return "".join(parts)


def delete_long_secret(key: SecretKey) -> bool:
    """Delete every part. Returns False if there was nothing."""
    found = delete_secret(key)
    for n in range(1, _MAX_PARTS):
        try:
            keyring.delete_password(SERVICE, f"{key.value}.{n}")
            found = True
        except keyring.errors.PasswordDeleteError:
            continue
        except keyring.errors.KeyringError as exc:
            raise _wrap("delete", key.value, exc) from None
    return found


def has_secret(key: SecretKey) -> bool:
    return get_secret(key) is not None


def describe(key: SecretKey) -> str:
    """Human-readable presence check that never reveals the value."""
    return "stored" if has_secret(key) else "not stored"


@dataclass
class DeleteReport:
    deleted: list[str]
    absent: list[str]
    failed: dict[str, str]


def delete_all() -> DeleteReport:
    """Remove every TracPilot keychain entry (used by uninstall)."""
    report = DeleteReport(deleted=[], absent=[], failed={})
    for key in SecretKey:
        try:
            delete = delete_long_secret if key is SecretKey.TRAC_SESSION else delete_secret
            (report.deleted if delete(key) else report.absent).append(key.value)
        except KeychainError as exc:
            report.failed[key.value] = str(exc)
    return report


def backend_name() -> str:
    kr = keyring.get_keyring()
    return f"{type(kr).__module__}.{type(kr).__name__}"


def check_keychain() -> tuple[bool, str]:
    """Round-trip a throwaway entry to prove the keychain works for this user."""
    kr = keyring.get_keyring()
    if isinstance(kr, _fail_backend.Keyring):
        return False, "no usable keychain backend found"
    probe_user = f"__doctor_probe_{_stdlib_secrets.token_hex(4)}"
    probe_value = _stdlib_secrets.token_urlsafe(16)
    try:
        keyring.set_password(SERVICE, probe_user, probe_value)
        ok = keyring.get_password(SERVICE, probe_user) == probe_value
    except keyring.errors.KeyringError as exc:
        return False, f"{backend_name()} refused access ({type(exc).__name__})"
    finally:
        with contextlib.suppress(keyring.errors.KeyringError):
            keyring.delete_password(SERVICE, probe_user)
    if not ok:
        return False, f"{backend_name()} did not return what was stored"
    return True, backend_name()

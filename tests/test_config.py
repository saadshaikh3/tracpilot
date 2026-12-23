from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from tracpilot.config import (
    FilterSet,
    Settings,
    SettingsError,
    band_index,
    load_settings,
    save_settings,
)


def test_defaults_match_spec() -> None:
    s = Settings()
    assert s.backend == "claude_code"
    assert s.auto_submit is False
    assert s.models.drafter == "claude-sonnet-5-5"
    assert s.models.reviewer == "claude-opus-5-5"
    assert s.models.reviewer != s.models.drafter
    assert s.limits.max_drafts_per_run == 10
    assert s.limits.max_submissions_per_run == 10
    assert (s.limits.min_delay_seconds, s.limits.max_delay_seconds) == (2.0, 6.0)
    assert s.schedule.times == ["07:30", "11:30", "15:30", "19:30"]
    assert s.schedule.random_offset_minutes == 20
    assert s.notifications.desktop is True
    assert s.insights.critique_threshold == 3.5
    assert (s.writing.statement_min_words, s.writing.statement_max_words) == (500, 800)


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "config.yaml") == Settings()


def test_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    s = Settings(
        filters=[
            FilterSet(
                name="ward nursing",
                keywords=["staff nurse"],
                band_min="Band 5",
                band_max="6",
                locations=[{"place": "Leeds", "radius_miles": 15}],
                contract_types=["permanent"],
            )
        ]
    )
    save_settings(s, path)
    text = path.read_text(encoding="utf-8")
    assert "keychain" in text  # header reminds the reader where secrets live
    loaded = load_settings(path)
    assert loaded == s
    assert loaded.filters[0].band_min == "5"


def test_secrets_in_config_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("notifications:\n  email:\n    smtp_password: hunter2\n", encoding="utf-8")
    with pytest.raises(SettingsError) as exc:
        load_settings(path)
    assert "keychain" in str(exc.value)
    assert "hunter2" not in str(exc.value)


def test_unknown_keys_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("bakend: claude_code\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(path)


def test_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("a: [1, 2\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(path)


@pytest.mark.parametrize(
    ("band", "index"), [("1", 0), ("5", 4), ("Band 8a", 7), ("8D", 10), ("9", 11)]
)
def test_band_index(band: str, index: int) -> None:
    assert band_index(band) == index


def test_band_order_and_unknown_band() -> None:
    with pytest.raises(ValidationError):
        FilterSet(name="x", band_min="7", band_max="5")
    with pytest.raises(ValidationError):
        FilterSet(name="x", band_min="10")


def test_other_validations() -> None:
    with pytest.raises(ValidationError):
        Settings(backend="claude_code", fallback_backend="claude_code")
    with pytest.raises(ValidationError):
        Settings(filters=[FilterSet(name="a"), FilterSet(name="a")])
    with pytest.raises(ValidationError):
        Settings(schedule={"times": ["7.30pm"]})
    with pytest.raises(ValidationError):
        Settings(limits={"min_delay_seconds": 9, "max_delay_seconds": 3})
    assert Settings(schedule={"times": ["19:00", "7:05"]}).schedule.times == ["07:05", "19:00"]
    assert len(Settings(schedule={"daily_time": "07:30"}).schedule.times) == 4  # older file

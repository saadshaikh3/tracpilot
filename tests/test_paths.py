from __future__ import annotations

from pathlib import Path

import pytest

from tracpilot import paths


def test_machine_dirs_follow_override(isolated_home: Path) -> None:
    assert paths.config_dir() == isolated_home.resolve() / "config"
    assert paths.app_config_file().parent == paths.config_dir()
    assert paths.browser_profile_dir().is_relative_to(paths.state_dir())
    assert paths.site_changes_dir().is_relative_to(paths.log_dir())
    assert len(paths.machine_dirs()) == 4


def test_machine_dirs_without_override_use_platformdirs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACPILOT_HOME")
    assert "tracpilot" in str(paths.config_dir()).lower()


def test_default_data_dir_is_named_tracpilot() -> None:
    assert paths.default_data_dir().name == "TracPilot"


def test_layout_ensure_creates_spec_structure(data_dir: Path) -> None:
    layout = paths.DataLayout(data_dir)
    assert layout.missing_directories()
    layout.ensure()
    assert layout.missing_directories() == []
    for rel in [
        "cv",
        "profile",
        "context",
        "applications",
        "learning/playbook_history",
        "learning/critiques",
        "learning/reports",
        "exports",
    ]:
        assert (data_dir / rel).is_dir(), rel
    assert layout.db_path == data_dir / "tracpilot.db"
    assert not layout.looks_like_existing_data()
    layout.db_path.touch()
    assert layout.looks_like_existing_data()


def test_data_dir_pointer_roundtrip(data_dir: Path) -> None:
    assert paths.read_data_dir() is None
    with pytest.raises(paths.DataFolderNotConfigured):
        paths.require_layout()
    paths.write_data_dir(data_dir)
    assert paths.read_data_dir() == data_dir.resolve()
    assert paths.require_layout().root == data_dir.resolve()


def test_corrupt_pointer_is_treated_as_not_set_up() -> None:
    paths.app_config_file().parent.mkdir(parents=True)
    paths.app_config_file().write_text("{not json", encoding="utf-8")
    assert paths.read_data_dir() is None


def test_atomic_write_replaces_content(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "file.txt"
    paths.atomic_write_text(target, "one")
    paths.atomic_write_text(target, "two")
    assert target.read_text(encoding="utf-8") == "two"
    assert [p.name for p in target.parent.iterdir()] == ["file.txt"]

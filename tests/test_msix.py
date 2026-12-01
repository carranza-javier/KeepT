"""Store (MSIX) build: package detection, data folders and no GitHub update check."""

from pathlib import Path

from keept import paths
from keept.platform import msix


def test_not_packaged_from_source():
    assert msix.package_family_name() is None
    assert msix.package_cache_dir() is None


def test_packaged_paths_live_in_the_package_folder(monkeypatch):
    cache = Path("C:/Users/x/AppData/Local/Packages/KettenKI.KeepT_abc/LocalCache")
    monkeypatch.setattr(msix, "package_cache_dir", lambda: cache)
    monkeypatch.delenv("KEEPT_CONFIG_DIR", raising=False)
    monkeypatch.delenv("KEEPT_MODELS_DIR", raising=False)
    assert paths.config_dir() == cache / "Roaming" / "KeepT"
    assert paths.data_dir() == cache / "Local" / "KeepT"
    assert paths.models_dir() == cache / "Local" / "KeepT" / "models"


def test_package_cache_dir_uses_family_name(monkeypatch):
    monkeypatch.setattr(msix, "package_family_name", lambda: "KettenKI.KeepT_abc")
    monkeypatch.setenv("LOCALAPPDATA", "C:/L")
    assert msix.package_cache_dir() == Path("C:/L/Packages/KettenKI.KeepT_abc/LocalCache")


def test_no_update_check_when_packaged(monkeypatch):
    from types import SimpleNamespace

    from keept.updates import UpdateChecker

    cfg = SimpleNamespace(check_updates=True, last_update_check=0)
    checker = UpdateChecker(cfg, lambda: None)
    assert checker.due()
    monkeypatch.setattr(msix, "package_family_name", lambda: "KettenKI.KeepT_abc")
    assert not checker.due()

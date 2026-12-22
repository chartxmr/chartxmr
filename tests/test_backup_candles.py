import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("backup_candles", Path(__file__).resolve().parent.parent / "deploy/backup-candles.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def test_backup_keeps_the_fuller_copy(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "FOLDER", tmp_path)
    days = {f"2026-12-{d:02d}": [1.0, 2.0, 0.5, 1.5] for d in range(3, 10)}
    monkeypatch.setattr(b, "bars", lambda unit, today: dict(days))
    b.backup()
    path = b.saved()[0]
    before = path.read_text()
    assert len(json.loads(before)["btc"]) == 7
    days.pop("2026-12-05")
    with pytest.raises(ValueError):
        b.backup()
    assert path.read_text() == before


def test_old_copies_are_thinned_but_month_starts_stay(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "FOLDER", tmp_path)
    monkeypatch.setattr(b, "KEEP", 5)
    monkeypatch.setattr(b, "bars", lambda unit, today: {"2026-12-03": [1, 1, 1, 1]})
    for d in range(1, 21):
        (tmp_path / f"candles-2026-01-{d:02d}.json").write_text("{}")
    b.backup()
    names = [f.name for f in b.saved()]
    assert "candles-2026-01-01.json" in names and len(names) == 6

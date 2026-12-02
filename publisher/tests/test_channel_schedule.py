import os
import sys
from types import SimpleNamespace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from publisher import config, main  # noqa: E402


@pytest.mark.parametrize("year,easter", [(2025, date(2025, 4, 20)), (2026, date(2026, 4, 5)), (2027, date(2027, 3, 28))])
def test_easter(year, easter):
    assert main._easter(year) == easter


@pytest.mark.parametrize("day,quiet", [
    (date(2026, 12, 4), False),  # Friday
    (date(2026, 12, 5), True),   # Saturday
    (date(2026, 12, 6), True),   # Sunday
    (date(2026, 12, 8), True),   # Immacolata, a Tuesday
    (date(2026, 4, 6), True),    # Easter Monday
    (date(2026, 4, 7), False),
])
def test_quiet_day(day, quiet):
    assert main._quiet_day(day) is quiet


def _at(monkeypatch, when: str):
    now = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(config.TIMEZONE))
    monkeypatch.setattr(main, "datetime", type("FrozenDatetime", (datetime,), {"now": classmethod(lambda cls, tz=None: now)}))
    monkeypatch.setattr(main, "time", SimpleNamespace(strftime=lambda fmt, *a: now.strftime(fmt)))


def _folder(root, name, done=None):
    path = root / name
    path.mkdir(parents=True)
    (path / "stato.yaml").write_text(yaml.safe_dump({"piattaforme": done or {}}))
    return str(path)


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DONE_DIR", str(tmp_path / "_pubblicati"))
    return tmp_path


def test_channel_silent_at_weekends(watch, monkeypatch):
    folder = _folder(watch, "a")
    _at(monkeypatch, "2026-12-05 18:00")
    assert main._held("telegram", folder, {"programma": "2026-12-05 12:00"})
    assert not main._held("youtube", folder, {"programma": "2026-12-05 12:00"})
    _at(monkeypatch, "2026-12-07 12:00")
    assert not main._held("telegram", folder, {"programma": "2026-12-05 12:00"})


def test_story_and_post_share_the_daily_slot(watch, monkeypatch):
    _at(monkeypatch, "2026-12-03 15:00")
    _folder(watch / "_pubblicati", "earlier", {"storia": {"url": "x", "quando": "2026-12-03 12:00"}})
    folder = _folder(watch, "b")
    assert main._held("telegram", folder, {"programma": "2026-12-03 12:00"})
    _at(monkeypatch, "2026-12-04 12:00")
    assert not main._held("telegram", folder, {"programma": "2026-12-03 12:00"})

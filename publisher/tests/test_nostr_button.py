import json
import os
import sys

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from publisher import config, main  # noqa: E402
from publisher.platforms import telegram  # noqa: E402

LONG = "https://njump.me/note1long"


def _folder(root, name, done, text=""):
    path = root / name
    path.mkdir(parents=True)
    (path / "stato.yaml").write_text(yaml.safe_dump({"piattaforme": done}))
    (path / "post.yaml").write_text(yaml.safe_dump({"pubblica": "si", "telegram": {"text": text}}))
    return str(path)


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DONE_DIR", str(tmp_path / "_pubblicati"))
    _folder(tmp_path / "_pubblicati", "long", {"youtube": {"url": "https://youtu.be/abc"},
                                               "nostr": {"url": f"{LONG} (2 relay)"},
                                               "telegram": {"url": "https://t.me/AlanBimbatiBlog/10"}})
    return tmp_path


def test_own_note_first(watch):
    assert main._nostr_url({"nostr": {"url": "https://njump.me/note1own (1 relay)"}}, "https://youtu.be/abc") \
        == "https://njump.me/note1own"


def test_short_links_the_long_video_note(watch):
    assert main._nostr_url({"nostr_storia": {"url": "https://njump.me/note1story"}},
                           "https://www.youtube.com/watch?v=abc") == LONG
    assert main._nostr_url({}, "https://youtu.be/other") == ""
    assert main._nostr_url({}, "") == ""


def test_refresh_edits_only_posts_with_a_note(watch, monkeypatch):
    _folder(watch, "short", {"telegram": {"url": "https://t.me/AlanBimbatiBlog/11"}},
            'Titolo\n\n▶️ <a href="https://youtu.be/abc">Guarda il video completo su YouTube</a>')
    _folder(watch, "alone", {"telegram": {"url": "https://t.me/AlanBimbatiBlog/12"}}, "Titolo\n\ntesto")
    edits = []
    monkeypatch.setattr(telegram, "set_buttons", lambda *a: edits.append(a))
    touched = main.refresh_telegram_buttons(only=LONG)
    assert [t[1] for t in touched] == ["https://t.me/AlanBimbatiBlog/11", "https://t.me/AlanBimbatiBlog/10"]
    assert edits[0] == ("https://t.me/AlanBimbatiBlog/11", "https://youtu.be/abc", LONG)


def test_buttons_order():
    rows = json.loads(telegram._buttons("https://youtu.be/abc", LONG))["inline_keyboard"]
    assert [r[0]["text"] for r in rows] == ["▶️ Guarda su YouTube", "🟣 Guarda su Nostr", "📲 Seguimi sul canale"]
    assert len(json.loads(telegram._buttons("", ""))["inline_keyboard"]) == 1

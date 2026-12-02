import os
import sys
import tempfile

# Before main is imported: a fake token, and a database and download folder that are thrown away.
_tmp = tempfile.mkdtemp(prefix="ortixify-test-")
os.environ.update(BOT_TOKEN="123:test", DB_PATH=os.path.join(_tmp, "test.sqlite3"),
                  DOWNLOAD_DIR=os.path.join(_tmp, "downloads"), COOKIES_FILE=os.path.join(_tmp, "none.txt"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import main  # noqa: E402
import storage  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch, tmp_path):
    db = str(tmp_path / "bot.sqlite3")
    storage.init_db(db)
    monkeypatch.setattr(main, "DB_PATH", db)
    # Nothing in a test may reach Telegram.
    monkeypatch.setattr(main, "_tg_post", lambda *a, **k: pytest.fail(f"unexpected Telegram call {a[:1]}"))
    return db

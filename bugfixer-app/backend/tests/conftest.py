import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("BUGFIXER_DB", str(tmp_path / "test.db"))
    for v in ("XAI_API_KEY", "BUGFIXER_LOCAL_REPO", "BUGFIXER_PUSH", "BUGFIXER_CHECK_CMD"):
        monkeypatch.delenv(v, raising=False)
    import store
    store.init_db()
    yield

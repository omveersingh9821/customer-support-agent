import pytest

from store import db
from store.seed import seed


@pytest.fixture
def store_path(tmp_path, monkeypatch):
    """A freshly seeded store in a temp file, so tests never touch your dev database."""
    path = str(tmp_path / "test_store.db")
    seed(path)
    monkeypatch.setenv("STORE_DB_PATH", path)
    return path


@pytest.fixture
def conn(store_path):
    connection = db.connect(store_path)
    yield connection
    connection.close()

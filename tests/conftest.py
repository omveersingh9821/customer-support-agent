import mongomock
import pytest

from app.main import app, store_db
from store.seed import seed


@pytest.fixture(autouse=True)
def offline_guard(monkeypatch):
    """The input guard's classifier is a real model call: tests get a fake that says ok
    unless a test installs its own."""
    from agent import guards

    monkeypatch.setattr(guards, "classify", lambda message: {"label": "ok", "reason": "test"})


@pytest.fixture(autouse=True)
def fast_mcp(monkeypatch):
    """No real backoff waits in tests; close MCP connections after each test."""
    monkeypatch.setenv("COURIER_RETRY_BASE_S", "0")
    yield
    from agent import mcp_host

    mcp_host.release()


@pytest.fixture
def mongo_db():
    """A freshly seeded in-memory MongoDB (mongomock): fast, free, offline, never touches Atlas."""
    client = mongomock.MongoClient(tz_aware=True)
    database = client["seller_support_test"]
    seed(database, validators=False)  # mongomock can't run $jsonSchema validators
    yield database
    client.close()


@pytest.fixture
def api_db(mongo_db):
    """Point the FastAPI app at the in-memory database for one test."""
    app.dependency_overrides[store_db] = lambda: mongo_db
    yield mongo_db
    app.dependency_overrides.clear()

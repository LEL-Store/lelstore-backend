"""Test bootstrap for the LEL Store backend.

Phase 0 goal: an isolated, reproducible test session. Every required setting
is overridden with a test value *before* the application imports, so a local
developer's `.env` (which points at Neon) can never leak into the suite.

Run:
    docker compose -f docker-compose.test.yml up -d
    .venv/bin/pytest
"""

import os
import atexit
import shutil
import tempfile

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5433/lel_test",
)

# KYC uploads must never write into the working tree during tests.
KYC_TEST_DIR = tempfile.mkdtemp(prefix="lel-kyc-test-")
atexit.register(shutil.rmtree, KYC_TEST_DIR, True)
os.environ["KYC_STORAGE_DIR"] = KYC_TEST_DIR
CASE_TEST_DIR = tempfile.mkdtemp(prefix="lel-case-test-")
atexit.register(shutil.rmtree, CASE_TEST_DIR, True)
os.environ["CASE_STORAGE_DIR"] = CASE_TEST_DIR

# --- Override settings BEFORE core.config / main are imported ---------------
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["ENVIRONMENT"] = "test"
os.environ["SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["REFRESH_SECRET_KEY"] = "test-refresh-secret-not-for-production"
os.environ["ALGORITHM"] = "HS256"
os.environ["PII_ENCRYPTION_KEY"] = "cl0TjCIi8-QFJ8LZpg3kcVFr99RBYb1RkkZaMsIhAS4="
os.environ["ALLOWED_ORIGINS"] = '["http://localhost"]'
os.environ["LOG_TO_CONSOLE"] = "False"
os.environ["SEND_LOGIN_EMAIL"] = "False"

# Anti-bot must be inert in tests: no Turnstile secret, no mobile app key.
# Tests exercise the honeypot path explicitly; real Turnstile calls are out.
os.environ["TURNSTILE_SECRET_KEY"] = ""
os.environ["MOBILE_APP_KEY"] = ""

# Never touch a remote Redis from tests. With no local Redis the cache layer
# fails open immediately (connection refused) instead of waiting on the
# production URL in `.env`.
os.environ["REDIS_URL"] = "redis://localhost:6379/0"
os.environ["REDIS_PASSWORD"] = ""

# No real payment-provider credentials in tests; the client stays in mock mode.
for _key in (
    "FLUTTERWAVE_SECRET_KEY",
    "FLUTTERWAVE_PUBLIC_KEY",
    "FLUTTERWAVE_ENCRYPTION_KEY",
    "FLUTTERWAVE_SECRET_HASH",
):
    os.environ[_key] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import core.model  # noqa: E402,F401  register every ORM model on Base.metadata
from db.session import Base, get_db  # noqa: E402
from main import app  # noqa: E402
from core import rate_limit  # noqa: E402

# Auth rate limits (3 signups/minute/IP) would make the suite order-dependent.
# Rate limiting has its own unit coverage; disable the middleware rules here.
rate_limit.RULES.clear()

# Notifications enqueue email/push through Celery. There is no broker in the
# test environment, and Celery's Redis retry loop would add ~20s per
# notification. Make task dispatch a no-op; notification rows still persist.
from core import tasks as _tasks  # noqa: E402


def _discard(*args, **kwargs):
    return None


for _name in dir(_tasks):
    _task = getattr(_tasks, _name)
    if hasattr(_task, "delay") and hasattr(_task, "apply_async"):
        _task.delay = _discard
        _task.apply_async = _discard


@pytest.fixture(scope="session")
def engine():
    """Create the schema once per session against the isolated test database."""
    eng = create_engine(TEST_DATABASE_URL, future=True, pool_pre_ping=True)
    Base.metadata.drop_all(bind=eng)
    Base.metadata.create_all(bind=eng)
    yield eng
    Base.metadata.drop_all(bind=eng)
    eng.dispose()


@pytest.fixture()
def db(engine):
    """Function-scoped session; all rows are truncated after each test."""
    Session = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False, future=True
    )
    session = Session()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
        with engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture()
def client(db):
    """FastAPI TestClient wired to the test session."""

    def _get_db_override():
        yield db

    app.dependency_overrides[get_db] = _get_db_override
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()

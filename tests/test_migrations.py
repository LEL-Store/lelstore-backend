"""The Alembic chain must build the same schema the models describe.

The rest of the suite creates tables with ``create_all``, which never runs a
migration. This test upgrades a fresh, separate database to ``head`` and
checks that every model table and column exists there, so a model change
without a matching migration (or a broken migration) fails CI.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from db.session import Base

from tests.conftest import TEST_DATABASE_URL

ROOT = Path(__file__).resolve().parents[1]

# Created at app startup with ``create(checkfirst=True)`` instead of a
# migration (see core/whatsapp_models.py and core/whatsapp_admin.py). Known
# debt: remove from this list once proper migrations exist.
CREATED_AT_STARTUP = {"whatsapp_links", "whatsapp_admin_links"}


@pytest.fixture()
def migrated_url():
    url = make_url(TEST_DATABASE_URL)
    name = f"{url.database}_migrations"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    target = url.set(database=name)
    try:
        yield target.render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_alembic_upgrade_head_matches_models(migrated_url):
    env = {**os.environ, "DATABASE_URL": migrated_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr[-4000:]

    engine = create_engine(migrated_url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        missing = []
        for table in Base.metadata.sorted_tables:
            if table.name in CREATED_AT_STARTUP:
                continue
            if table.name not in tables:
                missing.append(table.name)
                continue
            columns = {c["name"] for c in inspector.get_columns(table.name)}
            missing += [f"{table.name}.{c.name}" for c in table.columns if c.name not in columns]
    finally:
        engine.dispose()

    assert not missing, f"Models define tables/columns no migration creates: {missing}"

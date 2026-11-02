from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# Exercise the feature explicitly in tests; deployment defaults remain off until rollout.
os.environ.setdefault("SUPPLIER_KNOWLEDGE_MODE", "active")


@pytest.fixture
def postgres_session_factory() -> sessionmaker[Session]:
    url = os.environ["DATABASE_URL"]
    assert url.rsplit("/", 1)[-1].endswith("_test")
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    command.upgrade(Config("alembic.ini"), "head")
    migrated_engine = create_engine(url)
    factory = sessionmaker(bind=migrated_engine, expire_on_commit=False)
    yield factory
    migrated_engine.dispose()

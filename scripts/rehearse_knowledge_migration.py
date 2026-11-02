"""Clone a consistent local database snapshot and rehearse the additive migration.

Never starts workers or restores over an existing database. Source artifact backup
and a writer-stopped cutover backup remain separate operational requirements.
"""
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.clock import SystemBangkokClock
from app.config import get_settings
from app.persistence.db import create_session_factory
from app.services.product_identity import synchronize_identities


def fingerprints(connection, tables):
    quote = connection.dialect.identifier_preparer.quote
    return {table: hashlib.sha256(json.dumps(sorted(connection.scalars(text(
        f"SELECT to_jsonb(t)::text FROM {quote(table)} AS t")).all())).encode()).hexdigest()
        for table in sorted(tables)}


def sequences(connection):
    quote = connection.dialect.identifier_preparer.quote
    return {name: list(connection.execute(text(f"SELECT last_value, is_called FROM {quote(name)}")).one())
            for name in inspect(connection).get_sequence_names()}


def docker_postgres(arguments, **kwargs):
    result = subprocess.run(["docker", "compose", "exec", "-T", "postgres", *arguments],
        capture_output=True, timeout=120, **kwargs)
    if result.returncode:
        raise RuntimeError(f"PostgreSQL {arguments[0]} failed; source database was not modified")
    return result.stdout


def main():
    url = make_url(get_settings().database_url)
    if url.host not in {"localhost", "127.0.0.1"} or url.port != 5432:
        raise ValueError("Rehearsal requires the project's local Docker PostgreSQL")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    target = f"quotation_knowledge_rehearsal_{stamp}"
    directory = Path("backups") / f"knowledge-rehearsal-{stamp}"
    directory.mkdir(parents=True, exist_ok=False)
    source = create_engine(url)
    with source.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            connection.execute(text("SET TRANSACTION READ ONLY"))
            snapshot = connection.scalar(text("SELECT pg_export_snapshot()"))
            tables = inspect(connection).get_table_names()
            before = fingerprints(connection, tables)
            sequence_before = sequences(connection)
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            archive = docker_postgres(["pg_dump", "-U", url.username, "-d", url.database,
                "-Fc", "--no-owner", "--snapshot", snapshot])
            if not archive.startswith(b"PGDMP"):
                raise ValueError("Invalid database archive")
            (directory / "database.dump").write_bytes(archive)
            sequence_after = sequences(connection)
    if sequence_before != sequence_after:
        raise RuntimeError("Source sequences changed during capture; retry when writers are idle")
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        quoted = connection.dialect.identifier_preparer.quote(target)
        connection.execute(text(f"CREATE DATABASE {quoted}"))
    admin.dispose()
    target_url = url.set(database=target)
    docker_postgres(["pg_restore", "-U", url.username, "-d", target, "--no-owner", "--exit-on-error"], input=archive)
    clone = create_engine(target_url)
    with clone.connect() as connection:
        if fingerprints(connection, tables) != before or sequences(connection) != sequence_before:
            raise RuntimeError("Restored database does not exactly match the captured snapshot")
    previous_url = os.environ.get("DATABASE_URL")
    try:
        os.environ["DATABASE_URL"] = target_url.render_as_string(hide_password=False)
        get_settings.cache_clear()
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        if previous_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_url
        get_settings.cache_clear()
    business_tables = set(tables) - {"alembic_version"}
    with clone.connect() as connection:
        if fingerprints(connection, business_tables) != {table: before[table] for table in business_tables}:
            raise RuntimeError("Migration changed pre-existing business rows in the clone")
    with create_session_factory(clone).begin() as session:
        coverage = synchronize_identities(session, SystemBangkokClock().now())
    unchanged = business_tables - {"workflow_events"}
    with clone.connect() as connection:
        if fingerprints(connection, unchanged) != {table: before[table] for table in unchanged}:
            raise RuntimeError("Backfill changed pre-existing business rows in the clone")
        migrated_revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    report = {"source_revision": revision, "clone_revision": migrated_revision, "clone_database": target,
        "archive_sha256": hashlib.sha256(archive).hexdigest(), "table_fingerprints": before,
        "sequences": sequence_before, "coverage": coverage, "restore_verified": True,
        "migration_preserves_business_rows": True, "backfill_preserves_business_rows": True,
        "artifact_backup": False, "live_cutover": False}
    (directory / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"report": str(directory / "report.json"), "clone_database": target, "coverage": coverage}))
    source.dispose()
    clone.dispose()


if __name__ == "__main__":
    main()

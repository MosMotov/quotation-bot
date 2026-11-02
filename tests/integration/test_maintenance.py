import json
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.config import Settings
from app.ops import backup as maintenance
from app.ops.postgres import LocalPostgres
from app.persistence.models import QuotationVersion, SupplierImport
from app.clock import FixedTrialClock
from app.services.quotations import QuotationService
from tests.integration.test_quotations import _selected_comparison

ROOT = Path(__file__).resolve().parents[2]


def test_real_postgres_backup_restore_rebases_paths_preserves_hashes_and_refuses_overwrite(postgres_session_factory, tmp_path, monkeypatch):
    factory = postgres_session_factory
    comparison = _selected_comparison(factory)
    quote = QuotationService(factory, FixedTrialClock()).confirm_offer(comparison)
    with factory() as session:
        stored_hash = session.get(QuotationVersion, quote.version_id).content_hash
    url = factory.kw["bind"].url
    factory.kw["bind"].dispose()
    workspace = tmp_path / "workspace"
    (workspace / "data/telegram").mkdir(parents=True)
    (workspace / "data/telegram/doc.txt").write_text("recover this document")
    (workspace / ".env.local").write_text("DO_NOT_COPY_THIS_SECRET=private")
    settings = Settings(_env_file=None, database_url=url.render_as_string(hide_password=False),
        telegram_data_dir="data/telegram", gmail_attachment_dir="data/gmail/attachments", mock_quotation_db="data/mock.sqlite3")
    monkeypatch.setattr(maintenance, "get_settings", lambda: settings)
    monkeypatch.setattr(maintenance, "LocalPostgres", lambda config: LocalPostgres(config, compose_root=ROOT))
    monkeypatch.setenv("MOCK_QUOTATION_DB", str(workspace / "mock.sqlite3"))
    monkeypatch.chdir(workspace)
    bundle = maintenance.backup(tmp_path / "backups")
    _, manifest = maintenance.load_backup(bundle)
    assert ".env.local" not in [row["path"] for row in manifest["files"]]
    database = "quotation_restore_maintenance_test"
    pg = LocalPostgres(settings, compose_root=ROOT)
    admin = pg.engine("postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        assert not connection.scalar(text("SELECT 1 FROM pg_database WHERE datname=:db"), {"db": database})
    try:
        dest = tmp_path / "recovered"
        maintenance.restore(bundle, dest, database)
        assert (dest / "data/telegram/doc.txt").read_text() == "recover this document"
        with admin.connect() as connection:
            assert connection.scalar(text("SELECT datallowconn FROM pg_database WHERE datname=:db"), {"db": database}) is False
        document = dest / "data/telegram/doc.txt"
        document.write_text("tampered document")
        with pytest.raises(ValueError, match="Recovered files changed"):
            maintenance.activate_restore(dest)
        document.write_text("recover this document")
        report_path = dest / "restore-report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report_path.write_text(json.dumps({**report, "restore_id": "f" * 32}), encoding="utf-8")
        with pytest.raises(ValueError, match="does not match this database"):
            maintenance.activate_restore(dest)
        with admin.connect() as connection:
            assert connection.scalar(text("SELECT datallowconn FROM pg_database WHERE datname=:db"), {"db": database}) is False
        report_path.write_text(json.dumps(report), encoding="utf-8")
        maintenance.activate_restore(dest)
        restored = pg.engine(database)
        try:
            with restored.connect() as connection:
                assert connection.scalar(select(QuotationVersion.content_hash).where(QuotationVersion.id == quote.version_id)) == stored_hash
                paths = connection.execute(select(SupplierImport.stored_path)).scalars().all()
                assert paths and all(Path(path).is_file() and str(dest) in path for path in paths)
            with pytest.raises(ValueError, match="overwrites an existing database"):
                maintenance.restore(bundle, tmp_path / "second-recovery", database)
            with admin.connect() as connection:
                assert connection.scalar(text("SELECT datallowconn FROM pg_database WHERE datname=:db"), {"db": database}) is True
        finally:
            restored.dispose()
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database}" WITH (FORCE)'))
        admin.dispose()

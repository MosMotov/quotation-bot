import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from uuid import uuid4

from sqlalchemy import MetaData, select, text

from app.config import get_settings
from app.ops.postgres import LocalPostgres

PATH_COLUMNS = {"stored_path", "document_pdf_path", "document_xlsx_path"}
FILE_SETTINGS = ("gmail_sync_state_file", "quotation_seller_profile_file", "mock_quotation_db")
DIRECTORY_SETTINGS = ("telegram_data_dir", "gmail_attachment_dir", "web_search_artifact_dir")
DATA_DIRS = ("telegram", "gmail", "vst-source", "vst-analysis", "web-search", "peak-preview",
             "peak-production-demo", "peak-production-smoke", "peak-api-reference", "product-knowledge", "ocr")


def digest(path):
    with Path(path).open("rb") as stream:
        return sha256_stream(stream)


def sha256_stream(stream):
    h = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def safe_member(root, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or any(part in {"..", "."} or ":" in part or "\\" in part for part in relative.parts):
        raise ValueError("Unsafe backup member path")
    path = root.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Backup member escapes its directory")
    for parent in (path, *path.parents):
        if parent == root.parent:
            break
        if parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction()):
            raise ValueError("Backup members cannot use filesystem links")
    return path


def fingerprints(engine):
    metadata = MetaData()
    metadata.reflect(bind=engine, schema="public")
    result = {}
    with engine.connect() as connection:
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        for table in sorted(metadata.tables.values(), key=lambda item: item.name):
            if not table.primary_key.columns:
                raise ValueError(f"Table {table.name} has no primary key for recovery verification")
            quoted = connection.dialect.identifier_preparer.quote(table.name)
            order = ",".join(connection.dialect.identifier_preparer.quote(c.name) for c in table.primary_key.columns)
            rows = connection.execution_options(stream_results=True).execute(text(
                f"SELECT row_to_json(t)::text FROM public.{quoted} AS t ORDER BY {order}"))
            h, count = sha256(), 0
            for row in rows:
                h.update(row[0].encode("utf-8") + b"\n")
                count += 1
            result[table.name] = {"rows": count, "sha256": h.hexdigest()}
    return result


def collect_files(root, settings, engine):
    roots = {root / "data" / name for name in DATA_DIRS}
    roots.update(root / name for name in ("src", "migrations", "docs/Sample/04_Quotation_Template"))
    roots.update((root / Path(getattr(settings, name))).resolve() for name in DIRECTORY_SETTINGS)
    roots.update((root / Path(getattr(settings, name))).resolve() for name in FILE_SETTINGS if getattr(settings, name))
    roots.update(root / name for name in (
        "pyproject.toml", "alembic.ini", "docker-compose.yml", "AGENTS.md", ".env.example", ".env.local.example",
        "requirements-windows.lock", "requirements-build.lock", "runtime-lock.json", "README.md", "scripts", "docker"))
    roots.update(root.glob("*.ps1"))
    roots.update(root.glob("*.bat"))
    mock_database = (root / settings.mock_quotation_db).resolve()
    roots.update(Path(str(mock_database) + suffix) for suffix in ("", "-wal", "-shm"))
    excluded = {(root / getattr(settings, key)).resolve() for key in (
        "gmail_client_id_file", "gmail_client_secret_file", "gmail_refresh_token_file", "serper_api_key_file",
        "google_search_session_file") if getattr(settings, key, None)}
    missing = []
    metadata = MetaData()
    metadata.reflect(bind=engine, schema="public")
    with engine.connect() as connection:
        for table in metadata.tables.values():
            for column in table.columns:
                if column.name not in PATH_COLUMNS:
                    continue
                for value in connection.execute(select(column).distinct()).scalars():
                    if not value:
                        continue
                    path = (root / value).resolve()
                    if path.is_file():
                        roots.add(path)
                    else:
                        missing.append({"table": table.name, "column": column.name, "path": value})
    files = set()
    for path in roots:
        path = path.resolve()
        if path in {root, root.parent, Path(path.anchor)}:
            raise ValueError("A configured data directory is too broad to back up safely")
        if path.is_symlink() or path.is_junction():
            raise ValueError("Configured backup roots cannot be filesystem links")
        if path.is_file():
            if path not in excluded:
                files.add(path)
        elif path.is_dir():
            for child in path.rglob("*"):
                if child.is_symlink() or child.is_junction():
                    raise ValueError("Data directories cannot contain filesystem links")
                if child.is_file() and "__pycache__" not in child.parts and child.suffix not in {".pyc", ".pyo"}:
                    if child.resolve() not in excluded:
                        files.add(child)
    mappings = [{"source": str(root), "target": "."}]
    external = sorted({path if path.is_dir() else path.parent for path in roots if not path.resolve().is_relative_to(root)}, key=lambda p: len(str(p)))
    for path in external:
        if not any(path.is_relative_to(Path(item["source"])) for item in mappings):
            mappings.append({"source": str(path), "target": "external/" + sha256(str(path).encode()).hexdigest()[:16]})
    result = []
    for path in sorted(files):
        mapping = next(item for item in mappings if path.is_relative_to(Path(item["source"])))
        relative = (Path(mapping["target"]) / path.relative_to(mapping["source"])).as_posix()
        result.append((path, relative))
    return result, mappings, missing, [path for path in roots if path.is_dir()]


def backup(destination):
    root, settings = Path.cwd().resolve(), get_settings()
    if (root / "data/local-processes.json").exists():
        raise ValueError("Stop the Windows services first, or use backup-local.ps1")
    pg = LocalPostgres(settings)
    server = pg.verify()
    engine = pg.engine()
    try:
        with engine.connect() as connection:
            others = connection.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()"))
            if others:
                raise ValueError("Other database clients are connected; close them before a consistent backup")
        files, mappings, missing, directories = collect_files(root, settings, engine)
        target = Path(destination).resolve()
        if any(target.is_relative_to(path.resolve()) for path in directories) or target.is_relative_to(root / "data"):
            raise ValueError("Store backups outside the active data directories")
        if any(path == target or target.is_relative_to(path) for path, _ in files):
            raise ValueError("Backup destination overlaps source files")
        target.mkdir(parents=True, exist_ok=True)
        required = sum(path.stat().st_size for path, _ in files)
        with engine.connect() as connection:
            required += connection.scalar(text("SELECT pg_database_size(current_database())"))
        if shutil.disk_usage(target).free < required + 256 * 1024 * 1024:
            raise ValueError("Insufficient free space for database and file backup")
        name = datetime.now(timezone.utc).strftime("backup-%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
        stage = target / (name + ".partial")
        stage.mkdir()
        manifest = {"format": 1, "created_at": datetime.now(timezone.utc).isoformat(), "server": server,
            "source_root": str(root), "mappings": mappings, "missing_source_references": missing,
            "secrets_included": False, "files": [], "file_settings": {}, "directory_settings": {}}
        print("Verifying source database rows...", file=sys.stderr, flush=True)
        manifest["tables"] = fingerprints(engine)
        print("Creating PostgreSQL custom-format dump...", file=sys.stderr, flush=True)
        with (stage / "database.dump").open("wb") as stream:
            pg.tool(["pg_dump", "-Fc", "--no-owner", "--no-acl"], output=stream)
        manifest["database_sha256"] = digest(stage / "database.dump")
        print(f"Copying and verifying {len(files)} files...", file=sys.stderr, flush=True)
        for source, relative in files:
            dest = safe_member(stage / "files", relative)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            checksum = digest(dest)
            if checksum != digest(source):
                raise ValueError("A source file changed while copying; backup was not completed")
            if relative == "alembic.ini":
                body = dest.read_text(encoding="utf-8")
                body = re.sub(r"(?m)^sqlalchemy\.url\s*=.*$", "sqlalchemy.url = postgresql+psycopg://user:password@127.0.0.1/quotation", body)
                dest.write_text(body, encoding="utf-8")
                checksum = digest(dest)
            manifest["files"].append({"path": relative, "size": dest.stat().st_size, "sha256": checksum})
        for kind, names in (("file_settings", FILE_SETTINGS), ("directory_settings", DIRECTORY_SETTINGS)):
            for key in names:
                if getattr(settings, key):
                    manifest[kind][key] = str((root / getattr(settings, key)).resolve())
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        complete = target / name
        stage.rename(complete)
        print(json.dumps({"backup": str(complete), "files": len(files), "missing_source_references": len(missing)}))
        return complete
    finally:
        engine.dispose()


def load_backup(path):
    path = Path(path).resolve()
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != 1 or path.name.endswith(".partial"):
        raise ValueError("Unsupported or incomplete backup")
    if digest(path / "database.dump") != manifest["database_sha256"]:
        raise ValueError("Database backup checksum mismatch")
    seen = set()
    for item in manifest["files"]:
        if item["path"].casefold() in seen:
            raise ValueError("Duplicate backup member")
        seen.add(item["path"].casefold())
        source = safe_member(path / "files", item["path"])
        if source.stat().st_size != item["size"] or digest(source) != item["sha256"]:
            raise ValueError("Backup file checksum mismatch")
    return path, manifest


def relocate(value, mappings, destination):
    if isinstance(value, dict):
        return {key: relocate(item, mappings, destination) for key, item in value.items()}
    if isinstance(value, list):
        return [relocate(item, mappings, destination) for item in value]
    if not isinstance(value, str):
        return value
    for mapping in sorted(mappings, key=lambda item: len(item["source"]), reverse=True):
        source = mapping["source"].replace("\\", "/").rstrip("/")
        candidate = value.replace("\\", "/")
        if candidate.casefold() == source.casefold() or candidate.casefold().startswith(source.casefold() + "/"):
            suffix = candidate[len(source):].lstrip("/")
            return str(safe_member(destination, (Path(mapping["target"]) / suffix).as_posix())) if suffix or mapping["target"] != "." else str(destination)
    return value


def restore(backup_path, destination, database):
    root, settings = Path.cwd().resolve(), get_settings()
    source, manifest = load_backup(backup_path)
    pg = LocalPostgres(settings)
    server = pg.verify()
    if not re.fullmatch(r"quotation_restore_[a-z0-9_]{1,44}", database) or database == pg.url.database:
        raise ValueError("Restore database must be a new quotation_restore_* database")
    destination = Path(destination).resolve()
    if destination.exists() or root.is_relative_to(destination) or destination.is_relative_to(root) or destination.is_relative_to(source):
        raise ValueError("Restore to a new directory outside active data and backup directories")
    admin = pg.engine("postgres", isolation_level="AUTOCOMMIT")
    engine = None
    created = False
    restore_id = uuid4().hex
    try:
        with admin.connect() as connection:
            if connection.scalar(text("SELECT 1 FROM pg_database WHERE datname=:name"), {"name": database}):
                raise ValueError("Restore never overwrites an existing database")
            connection.execute(text(f'CREATE DATABASE "{database}" TEMPLATE template0'))
            created = True
            connection.execute(text(f"COMMENT ON DATABASE \"{database}\" IS 'quotation-restore:{restore_id}'"))
        destination.mkdir(parents=True)
        (destination / ".restore-incomplete").touch()
        print("Restoring into a new isolated database...", file=sys.stderr, flush=True)
        with (source / "database.dump").open("rb") as stream:
            pg.tool(["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-acl"],
                    database=database, input_file=stream)
        engine = pg.engine(database)
        print("Comparing every restored database row with the backup...", file=sys.stderr, flush=True)
        if fingerprints(engine) != manifest["tables"]:
            raise ValueError("Restored database rows do not match the backup")
        print(f"Restoring and verifying {len(manifest['files'])} files...", file=sys.stderr, flush=True)
        for item in manifest["files"]:
            target = safe_member(destination, item["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(safe_member(source / "files", item["path"]), target)
            if digest(target) != item["sha256"]:
                raise ValueError("Restored file checksum mismatch")
        metadata = MetaData()
        metadata.reflect(bind=engine, schema="public")
        with engine.begin() as connection:
            for table in metadata.tables.values():
                columns = [column for column in table.columns if column.name in PATH_COLUMNS]
                if table.name == "workbook_source_imports":
                    columns.append(table.c.manifest_json)
                if not columns:
                    continue
                for row in connection.execute(select(table)).mappings():
                    changes = {}
                    for column in columns:
                        value = row[column.name]
                        if column.name == "manifest_json":
                            updated = {**value, "stored_path": relocate(value["stored_path"], manifest["mappings"], destination)} if value and "stored_path" in value else value
                        else:
                            original = str(Path(manifest["source_root"]) / value) if value and not Path(value).is_absolute() else value
                            updated = relocate(original, manifest["mappings"], destination)
                        if value != updated:
                            changes[column.name] = updated
                    if changes:
                        statement = table.update()
                        for key in table.primary_key.columns:
                            statement = statement.where(key == row[key.name])
                        connection.execute(statement.values(**changes))
        restored_settings = {key.upper(): relocate(value, manifest["mappings"], destination)
            for kind in ("file_settings", "directory_settings") for key, value in manifest[kind].items()}
        report = {"database": database, "destination": str(destination), "server": server, "restore_id": restore_id,
            "tables_verified": len(manifest["tables"]), "files_verified": len(manifest["files"]),
            "source_backup": str(source), "settings_paths": restored_settings, "connections_disabled": True,
            "missing_source_references": manifest["missing_source_references"], "file_inventory": manifest["files"]}
    finally:
        if engine:
            engine.dispose()
        # Keep restored queues offline, including after a partial recovery failure.
        with admin.connect() as connection:
            if created:
                connection.execute(text(f'ALTER DATABASE "{database}" ALLOW_CONNECTIONS false'))
        admin.dispose()
    (destination / ".restore-incomplete").unlink()
    (destination / "restore-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"restored": str(destination), "database": database, "files_verified": len(manifest["files"]),
                      "tables_verified": len(manifest["tables"]), "connections_disabled": True}))
    return report


def activate_restore(destination):
    destination = Path(destination).resolve()
    if (destination / ".restore-incomplete").exists():
        raise ValueError("Recovery is incomplete; activation refused")
    report = json.loads((destination / "restore-report.json").read_text(encoding="utf-8"))
    database, restore_id = report["database"], report["restore_id"]
    if not re.fullmatch(r"quotation_restore_[a-z0-9_]{1,44}", database) or not re.fullmatch(r"[a-f0-9]{32}", restore_id):
        raise ValueError("Invalid recovery identity")
    for item in report["file_inventory"]:
        if digest(safe_member(destination, item["path"])) != item["sha256"]:
            raise ValueError("Recovered files changed; review them before activation")
    pg = LocalPostgres(get_settings())
    pg.verify(database="postgres")
    admin = pg.engine("postgres", isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            identity = connection.scalar(text("SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=:name"), {"name": database})
            if identity != "quotation-restore:" + restore_id:
                raise ValueError("Recovery report does not match this database; activation refused")
            connection.execute(text(f'ALTER DATABASE "{database}" ALLOW_CONNECTIONS true'))
    finally:
        admin.dispose()
    report["connections_disabled"] = False
    (destination / "restore-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"activated_database": database, "services_started": False}))


def main():
    parser = argparse.ArgumentParser(description="Local consistent backup and isolated restore")
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("backup")
    create.add_argument("--destination", required=True)
    recover = sub.add_parser("restore")
    recover.add_argument("--backup", required=True)
    recover.add_argument("--destination", required=True)
    recover.add_argument("--database", required=True)
    activate = sub.add_parser("activate")
    activate.add_argument("--destination", required=True)
    args = parser.parse_args()
    try:
        if args.action == "backup":
            backup(args.destination)
        elif args.action == "restore":
            restore(args.backup, args.destination, args.database)
        else:
            activate_restore(args.destination)
    except Exception as exc:
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(f"Maintenance failed: {message}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

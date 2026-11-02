import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import time

import pytest

from app.ops.backup import digest, load_backup, relocate, safe_member
from app.ops.logging import RotatingTextStream, prune_sessions

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("member", ["../escape", "/absolute", "C:/drive", "a/../../bad", "a\\..\\bad"])
def test_restore_member_cannot_escape_destination(tmp_path, member):
    with pytest.raises(ValueError):
        safe_member(tmp_path, member)


def test_backup_detects_tampered_database_and_files_before_restore(tmp_path):
    (tmp_path / "files/data").mkdir(parents=True)
    dump, source = tmp_path / "database.dump", tmp_path / "files/data/a.xlsx"
    dump.write_bytes(b"database")
    source.write_bytes(b"supplier")
    manifest = {"format": 1, "database_sha256": digest(dump), "files": [
        {"path": "data/a.xlsx", "size": source.stat().st_size, "sha256": digest(source)}]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert load_backup(tmp_path)[1] == manifest
    source.write_bytes(b"modified")
    with pytest.raises(ValueError, match="file checksum"):
        load_backup(tmp_path)
    source.write_bytes(b"supplier")
    dump.write_bytes(b"modified")
    with pytest.raises(ValueError, match="Database backup checksum"):
        load_backup(tmp_path)


def test_relocation_is_prefix_bounded_and_supports_separate_storage(tmp_path):
    original = str(tmp_path / "original")
    external = str(tmp_path / "supplier-files")
    restored = tmp_path / "restored"
    mappings = [{"source": original, "target": "."}, {"source": external, "target": "external/one"}]
    assert relocate(original + "/data/doc.pdf", mappings, restored) == str(restored / "data/doc.pdf")
    assert relocate(external + "/list.xlsx", mappings, restored) == str(restored / "external/one/list.xlsx")
    assert relocate(original + "-different/file", mappings, restored) == original + "-different/file"
    assert relocate("https://example.com/quote", mappings, restored) == "https://example.com/quote"
    with pytest.raises(ValueError):
        relocate(original + "/../escape", mappings, restored)


def test_huge_unicode_log_writes_are_bounded_and_secrets_redacted(tmp_path):
    path = tmp_path / "app.out.log"
    stream = RotatingTextStream(path, max_bytes=1024, backups=2, secrets=["private-secret-value"])
    stream.write("ข้อมูล" * 5000)
    stream.write(" private-secret-value https://api.telegram.org/bot123456:ABCsecret/sendMessage\n")
    stream.close()
    files = list(tmp_path.glob("app.out.log*"))
    assert len(files) <= 3
    assert all(p.stat().st_size <= 1024 for p in files)
    value = "".join(p.read_text(encoding="utf-8") for p in files)
    assert "private-secret-value" not in value and "ABCsecret" not in value
    assert "[REDACTED]" in value


def test_log_session_archives_and_retention_keep_unrelated_files(tmp_path):
    path = tmp_path / "app.err.log"
    path.write_text("previous session")
    stream = RotatingTextStream(path, max_bytes=1024, backups=2)
    stream.write("current session")
    stream.close()
    old = list(tmp_path.glob("*.previous"))
    assert len(old) == 1 and old[0].read_text() == "previous session"
    os.utime(old[0], (time.time() - 30 * 86400,) * 2)
    unrelated = tmp_path / "customer.xlsx"
    unrelated.write_bytes(b"keep")
    prune_sessions(tmp_path, keep=2, days=14)
    assert not old[0].exists() and unrelated.exists()


def test_log_write_failure_does_not_recurse_into_stderr(tmp_path, monkeypatch):
    stream = RotatingTextStream(tmp_path / "app.err.log")
    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(stream.handler, "_open", fail)
    with pytest.raises(OSError, match="Cannot write service log"):
        stream.write("traceback")
    stream.close()


def test_service_logging_redirects_existing_uvicorn_handlers_without_httpx_info(tmp_path):
    code = '''
import logging,sys
logger=logging.getLogger("uvicorn.error")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler(sys.stderr))
from app.ops.logging import configure_service_logging
configure_service_logging("app")
print("printed-output")
logger.info("uvicorn-output")
logging.getLogger("httpx").info("must-not-enable-httpx-info")
sys.stderr.write("private-secret-value https://api.telegram.org/bot123456:ABCsecret/getUpdates")
'''
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "DATABASE_URL": "postgresql://unused",
        "QUOTATION_MANAGED_LOGGING": "1", "TELEGRAM_BOT_TOKEN": "private-secret-value"}
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    out = (tmp_path / "data/logs/app.out.log").read_text()
    err = (tmp_path / "data/logs/app.err.log").read_text()
    assert "printed-output" in out and "uvicorn-output" in err
    assert "must-not-enable-httpx-info" not in out + err
    assert "private-secret-value" not in out + err and "ABCsecret" not in out + err


def test_diagnostics_do_not_print_values_from_configuration_errors(tmp_path, monkeypatch):
    from app.ops import check

    for name in ("runtime-lock.json", "requirements-windows.lock"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    def broken_settings():
        raise ValueError("never-output-this-credential")
    monkeypatch.setattr(check, "get_settings", broken_settings)
    report = check.check_system(tmp_path)
    assert report["status"] == "error"
    assert "never-output-this-credential" not in json.dumps(report)


@pytest.mark.skipif(os.name != "nt", reason="Windows runtime")
def test_backup_failure_still_resumes_previously_running_runtime(tmp_path):
    for name in ("backup-local.ps1", "stop-local.ps1", "local-process-helpers.ps1"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / ".venv")], check=True, capture_output=True, timeout=40)
    module = tmp_path / "src/app/ops"
    module.mkdir(parents=True)
    (module.parent / "__init__.py").touch()
    (module / "__init__.py").touch()
    (module / "backup.py").write_text("raise SystemExit(7)\n")
    (tmp_path / "start-local.ps1").write_text(
        "'resumed' | Set-Content -LiteralPath (Join-Path $PSScriptRoot 'resumed.marker')\n$global:LASTEXITCODE = 0\n")
    data = tmp_path / "data"
    data.mkdir()
    worker = subprocess.Popen([sys.executable, "-m", "http.server", "0", "--bind", "127.0.0.1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (data / "local-processes.json").write_text(json.dumps([{"name": "job-worker", "pid": worker.pid,
        "executable": sys.executable, "expected": "-m http.server"}]))
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(tmp_path / "backup-local.ps1"), "-BackupRoot", str(tmp_path / "backups")], capture_output=True, timeout=40)
        assert result.returncode != 0
        assert (tmp_path / "resumed.marker").read_text(encoding="utf-8-sig").strip() == "resumed"
        worker.wait(timeout=5)
    finally:
        subprocess.run(["taskkill", "/PID", str(worker.pid), "/T", "/F"], capture_output=True)

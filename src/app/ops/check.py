import argparse
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from urllib.request import urlopen

from sqlalchemy import text

from app.config import get_settings
from app.ops.postgres import LocalPostgres


def locked_packages(root):
    result = {}
    for line in (root / "requirements-windows.lock").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==", 1)
            result[name] = version
    return result


def check_system(root=None):
    root = Path(root or Path.cwd()).resolve()
    checks = []

    def record(name, status, detail):
        checks.append({"name": name, "status": status, "detail": detail})

    runtime = json.loads((root / "runtime-lock.json").read_text(encoding="utf-8"))
    correct = platform.system() == runtime["platform"] and platform.architecture()[0] == runtime["architecture"] and platform.python_version() == runtime["python"]
    record("python", "ok" if correct else "error", f"{platform.system()} {platform.architecture()[0]} Python {platform.python_version()}; expected {runtime['python']}")
    drift = []
    for name, expected in locked_packages(root).items():
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = "missing"
        if actual != expected:
            drift.append(f"{name}: {actual} (expected {expected})")
    record("dependencies", "error" if drift else "ok", "; ".join(drift) if drift else "All pinned package versions match")
    try:
        settings = get_settings()
        record("configuration", "ok", "Configuration parsed; credentials are not printed")
    except Exception as exc:
        record("configuration", "error", type(exc).__name__ + ": check .env.local values")
        return {"status": "error", "checks": checks}
    paths = {root / "data/logs", root / settings.telegram_data_dir, root / settings.gmail_attachment_dir, root / settings.web_search_artifact_dir}
    for path in sorted(paths):
        existing = path
        while not existing.exists():
            existing = existing.parent
        try:
            with tempfile.TemporaryFile(dir=existing) as stream:
                stream.write(b"write-check")
            free = shutil.disk_usage(existing).free
            record("storage:" + path.name, "ok" if free >= 1024**3 else "warning", f"Writable; free {free // (1024**2)} MiB")
        except OSError as exc:
            record("storage:" + path.name, "error", type(exc).__name__ + ": check directory permissions")
    if shutil.which("docker") is None:
        record("postgres", "error", "Docker CLI missing")
    else:
        try:
            pg = LocalPostgres(settings)
            server = pg.verify()
            engine = pg.engine()
            try:
                with engine.connect() as connection:
                    migration = connection.scalar(text("SELECT version_num FROM alembic_version"))
                record("postgres", "ok", "Local Docker PostgreSQL reachable; version " + server["server_version_num"])
                from alembic.config import Config
                from alembic.script import ScriptDirectory
                expected = ScriptDirectory.from_config(Config(str(root / "alembic.ini"))).get_current_head()
                record("schema", "ok" if migration == expected else "error", f"Database migration {migration}; expected {expected}")
            finally:
                engine.dispose()
            containers = subprocess.run(["docker", "compose", "ps", "--format", "json"], capture_output=True, timeout=15)
            if containers.returncode:
                record("docker_services", "error", "Could not inspect Compose services")
            else:
                items = [json.loads(line) for line in containers.stdout.decode().splitlines() if line.strip()]
                forbidden = [item["Service"] for item in items if item["Service"] != "postgres" and item.get("State") == "running"]
                record("docker_services", "error" if forbidden else "ok", "Unexpected Docker app/worker containers" if forbidden else "Only PostgreSQL runs in Docker")
        except Exception as exc:
            record("postgres", "error", type(exc).__name__ + ": check Docker/PostgreSQL, database credentials and migrations")
    registry_check = r'''
    . (Join-Path $env:QUOTATION_CHECK_ROOT "local-process-helpers.ps1")
    $file = Join-Path $env:QUOTATION_CHECK_ROOT "data\local-processes.json"
    if (-not (Test-Path -LiteralPath $file)) { Write-Output '[]'; exit 0 }
    $entries = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
    $processes = @(Get-CimInstance Win32_Process)
    $result = @(foreach ($entry in $entries) {
        if ($entry.name -eq "supervisor") { continue }
        $p = $processes | Where-Object { $_.ProcessId -eq $entry.pid } | Select-Object -First 1
        [pscustomobject]@{name=$entry.name; alive=[bool](Test-ManagedIdentity $entry $p);
            venv=($entry.executable -eq (Join-Path $env:QUOTATION_CHECK_ROOT ".venv\Scripts\python.exe"))}
    })
    ConvertTo-Json -InputObject $result -Compress
    '''
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", registry_check], capture_output=True,
            timeout=20, env={**os.environ, "QUOTATION_CHECK_ROOT": str(root)})
        processes = json.loads(result.stdout.decode("utf-8-sig")) if result.returncode == 0 else []
        by_name = {item["name"]: item for item in processes}
        expected = {"app", "mock-quotation", "job-worker", "telegram-worker", "gmail-worker"}
        good = expected <= by_name.keys() and all(by_name[name]["alive"] and by_name[name]["venv"] for name in expected)
        record("windows_services", "ok" if good else "error", "All five services run from .venv as native Windows processes" if good else "Missing/stale process registry or services outside .venv")
    except Exception as exc:
        record("windows_services", "error", type(exc).__name__ + ": cannot inspect Windows processes")
    base = settings.app_base_url.rstrip("/")
    try:
        from urllib.parse import urlsplit
        if urlsplit(base).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Diagnostic HTTP checks are restricted to the local machine")
        with urlopen(base + "/health", timeout=5) as response:
            health = json.load(response)
        record("app", "ok" if health.get("status") == "ok" else "error", "Application /health")
        with urlopen(base + "/health/workers", timeout=5) as response:
            workers = json.load(response)["workers"]
        for name, worker in workers.items():
            record(name, "ok" if worker["status"] == "healthy" else "warning", worker["status"])
    except Exception as exc:
        record("app", "error", type(exc).__name__ + ": application unavailable; run start-local.ps1")
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            actual = browser.version
            browser.close()
        record("chromium", "ok" if actual == runtime["chromium"] else "error", f"{actual}; expected {runtime['chromium']}")
    except Exception as exc:
        record("chromium", "error", type(exc).__name__ + ": run .venv\\Scripts\\python -m playwright install chromium")
    cli = shutil.which(settings.codex_cli_path) or (settings.codex_cli_path if Path(settings.codex_cli_path).is_file() else None)
    record("codex_cli", "ok" if cli else "error", "Executable found (no paid model call made)" if cli else "Codex executable not found")
    for name, present in (("telegram", bool(settings.telegram_bot_token and settings.telegram_allowed_chat_id and settings.telegram_allowed_user_id)),
                          ("google_search", bool(settings.serper_api_key or (settings.serper_api_key_file and Path(settings.serper_api_key_file).is_file()))),
                          ("gmail", bool((settings.gmail_refresh_token or settings.gmail_refresh_token_file) and (settings.gmail_client_id or settings.gmail_client_id_file)))):
        record(name + "_credentials", "ok" if present else "warning", "Configured; validity not checked with external service" if present else "Missing configuration")
    status = "error" if any(item["status"] == "error" for item in checks) else "warning" if any(item["status"] == "warning" for item in checks) else "ok"
    return {"status": status, "checks": checks}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        report = check_system()
    except Exception as exc:
        report = {"status": "error", "checks": [{"name": "diagnostic", "status": "error", "detail": type(exc).__name__}]}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for item in report["checks"]:
            print(f"[{item['status'].upper()}] {item['name']}: {item['detail']}")
    raise SystemExit(1 if report["status"] == "error" else 0)


if __name__ == "__main__":
    main()

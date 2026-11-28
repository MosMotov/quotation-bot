"""Unlock the owner deployment on an authorized Windows machine."""
import base64
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request



ROOT = Path(__file__).resolve().parents[1]
REPO = "MosMotov/quotation-bot"
WORKFLOW = "/actions/workflows/installation-key.yml"


def github_token():
    result = subprocess.run(["git", "credential", "fill"], input=f"protocol=https\nhost=github.com\npath={REPO}.git\n\n",
                            capture_output=True, text=True, timeout=120)
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode or not fields.get("password"):
        raise RuntimeError("Sign in to GitHub with an account that can install this repository")
    return fields["password"]


def api(token, path, payload=None, method=None):
    request = urllib.request.Request("https://api.github.com/repos/" + REPO + path,
        headers={"Authorization": "Bearer " + token, "User-Agent": "quotation-install", "Content-Type": "application/json"},
        data=json.dumps(payload).encode() if payload is not None else None, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        return json.loads(body) if body else None


def retrieve_key():
    from nacl.public import PrivateKey, SealedBox
    token, private, nonce = github_token(), PrivateKey.generate(), secrets.token_hex(16)
    dispatched = api(token, WORKFLOW + "/dispatches", {"ref": "main", "inputs": {
        "request": nonce, "recipient": bytes(private.public_key).hex()}})
    run_id = (dispatched or {}).get("workflow_run_id")
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if not run_id:
            runs = api(token, WORKFLOW + "/runs?event=workflow_dispatch&branch=main&per_page=100")
            run_id = next((r["id"] for r in runs["workflow_runs"] if r["display_title"] == "install-" + nonce), None)
        if run_id:
            jobs = api(token, f"/actions/runs/{run_id}/jobs")["jobs"]
            for job in jobs:
                if job["name"].startswith("sealed-") and len(job["name"]) > 7:
                    return SealedBox(private).decrypt(base64.urlsafe_b64decode(job["name"][7:]))
                if job["conclusion"] in {"failure", "cancelled", "timed_out", "action_required"}:
                    raise RuntimeError(f"GitHub installation authorization failed (run {run_id})")
        time.sleep(4)
    raise RuntimeError("Timed out waiting for GitHub installation authorization")


def restore(root, key):
    from nacl.secret import SecretBox
    profile = json.loads(SecretBox(key).decrypt((root / "deployment/profile.box").read_bytes()))
    if profile["version"] != 1:
        raise ValueError("Unsupported deployment profile")
    password = secrets.token_hex(24)
    from contextlib import ExitStack
    with ExitStack() as stack:
        ports = []
        for preferred in [5432, int(profile["config"].get("APP_LOCAL_PORT", 8000)), 8010]:
            sock = stack.enter_context(socket.socket())
            # Windows Docker forwarding can accept a bind to a port it already serves.
            with socket.socket() as probe:
                probe.settimeout(0.4)
                busy = probe.connect_ex(("127.0.0.1", preferred)) == 0
            try:
                sock.bind(("127.0.0.1", 0 if busy else preferred))
            except OSError:
                sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    pg, app, mock = ports
    db = {"POSTGRES_DB": "quotation", "POSTGRES_USER": "quotation", "POSTGRES_PASSWORD": password, "POSTGRES_PORT": str(pg)}
    config = {**profile["config"], **db, "DATABASE_URL": f"postgresql+psycopg://quotation:{password}@127.0.0.1:{pg}/quotation",
              "APP_LOCAL_PORT": str(app), "APP_BASE_URL": f"http://127.0.0.1:{app}",
              "MOCK_LOCAL_PORT": str(mock), "QUOTATION_PROVIDER_URL": f"http://127.0.0.1:{mock}",
              "MOCK_QUOTATION_DB": "data/mock-quotation.sqlite3", "DEMO_DATA_DIR": "./data"}
    files = {root / ".env": "".join(f"{k}={v}\n" for k,v in db.items())}
    # python-dotenv single quotes preserve punctuation and literal dollar signs in provider tokens.
    def quoted(value):
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    files[root / ".env.local"] = "".join(f"{k}={quoted(v)}\n" for k,v in config.items())
    for name, content in profile["files"].items():
        if Path(name).name != name or name in {".", ".."} or ":" in name:
            raise ValueError("Invalid deployment filename")
        files[root / "secrets" / name] = content
    files[root / "data/mobile-enabled"] = ""
    files[root / "data/telegram-installation-id"] = secrets.token_hex(16)
    files[root / "data/telegram-standby"] = ""
    files[root / "data/installed-profile"] = "1\n"
    if any(p.exists() for p in files):
        raise FileExistsError("Existing configuration found; installation will not replace it")
    created = []
    try:
        for path, value in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                created.append(path)
                stream.write(value)
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def restore_team(root):
    path = root / "secrets/team-install.json"
    if not path.exists():
        return
    from sqlalchemy.dialects.postgresql import insert
    from app.clock import utc_now
    from app.config import get_settings
    from app.persistence.db import create_engine_from_settings
    from app.persistence.models import TelegramTeamGroup, TelegramTeamMember
    team = json.loads(path.read_text(encoding="utf-8"))
    with create_engine_from_settings(get_settings()).begin() as connection:
        for model, values in [(TelegramTeamGroup, {"chat_id": team["chat"]}),
                              *((TelegramTeamMember, {"user_id": uid, "is_active": True}) for uid in team["members"])]:
            connection.execute(insert(model).values(owner_id=team["owner"], updated_at=utc_now(), **values).on_conflict_do_nothing())
    path.unlink()


def activate(root):
    machine = (root / "data/telegram-installation-id").read_text().strip()
    token = github_token()
    route = "/deployments?environment=telegram-polling&per_page=1"
    previous = api(token, route)
    if not previous or previous[0]["payload"] != {"installation": machine}:
        api(token, "/deployments", {"ref": "main", "environment": "telegram-polling", "auto_merge": False,
            "required_contexts": [], "payload": {"installation": machine}, "production_environment": False})
    (root / "data/telegram-standby").unlink(missing_ok=True)


def verify(root):
    from app.config import get_settings
    from app.services.mobile_links import mobile_origin
    config = get_settings()
    os.environ["QUOTATION_TUNNEL_LOG"] = str(root / "data/logs/mobile-tunnel.err.bootstrap.log")
    url = mobile_origin(config.app_base_url)
    if not url:
        raise RuntimeError("Waiting for the public Telegram menu address")
    import httpx
    with httpx.Client(timeout=12) as client:
        if client.get(url + "/health").status_code != 200:
            raise RuntimeError("Public health check did not succeed")
        result = client.get("https://api.telegram.org/bot" + config.telegram_bot_token + "/getMe")
        if result.status_code != 200 or not result.json().get("ok"):
            raise RuntimeError("Telegram declined the configured bot credential")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["team"]:
            restore_team(ROOT)
        elif sys.argv[1:] == ["activate"]:
            activate(ROOT)
        elif sys.argv[1:] == ["verify"]:
            verify(ROOT)
        elif not (ROOT / "data/installed-profile").is_file():
            restore(ROOT, retrieve_key())
    except Exception as exc:
        # Auth/config errors may contain private inputs, including full database URLs.
        raise SystemExit("Installation profile failed: " + (str(exc) if isinstance(exc, (RuntimeError, urllib.error.HTTPError, FileExistsError)) else type(exc).__name__))

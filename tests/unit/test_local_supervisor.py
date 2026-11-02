import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows runtime")
ROOT = Path(__file__).resolve().parents[2]


def powershell(script, *args):
    # Windows Start-Process can inherit pipe handles into the restarted worker.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ROOT / script), *map(str, args)], stdout=output, stderr=errors, timeout=20)
        errors.seek(0)
        result.stderr = errors.read().decode(errors="replace")
        return result


def terminate_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def test_supervisor_restarts_dead_process_and_preserves_live_process(tmp_path):
    (tmp_path / "data" / "logs").mkdir(parents=True)
    registry = tmp_path / "data" / "local-processes.json"
    args = ["-m", "http.server", "0", "--bind", "127.0.0.1"]
    registry.write_text(json.dumps([{"name": "job-worker", "pid": 0,
        "executable": sys.executable, "expected": " ".join(args), "args": args}]))
    worker_pid = None
    try:
        result = powershell("supervise-local.ps1", "-ProjectRoot", tmp_path,
                            "-IntervalSeconds", 1, "-MaxCycles", 2)
        assert result.returncode == 0, result.stderr
        worker_pid = json.loads(registry.read_text(encoding="utf-8-sig"))[0]["pid"]
        assert worker_pid > 0
        assert powershell("supervise-local.ps1", "-ProjectRoot", tmp_path,
                          "-IntervalSeconds", 1, "-MaxCycles", 1).returncode == 0
        assert json.loads(registry.read_text(encoding="utf-8-sig"))[0]["pid"] == worker_pid
    finally:
        if not worker_pid and registry.exists():
            worker_pid = json.loads(registry.read_text(encoding="utf-8-sig"))[0]["pid"]
        if worker_pid:
            terminate_tree(worker_pid)


def test_stopping_runtime_stops_supervisor_first_and_prevents_respawn(tmp_path):
    (tmp_path / "data" / "logs").mkdir(parents=True)
    registry = tmp_path / "data" / "local-processes.json"
    worker = subprocess.Popen([sys.executable, "-m", "http.server", "0", "--bind", "127.0.0.1"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    supervisor = None
    try:
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(ROOT / "supervise-local.ps1"), "-ProjectRoot", str(tmp_path), "-IntervalSeconds", "1"]
        supervisor = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        registry.write_text(json.dumps([
            {"name": "job-worker", "pid": worker.pid, "executable": sys.executable,
             "expected": "-m http.server", "args": ["-m", "http.server", "0", "--bind", "127.0.0.1"]},
            {"name": "supervisor", "pid": supervisor.pid,
             "executable": str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
             "expected": "supervise-local.ps1"},
        ]))
        result = powershell("stop-local.ps1", "-ProjectRoot", tmp_path)
        assert result.returncode == 0, result.stderr
        supervisor.wait(timeout=5)
        worker.wait(timeout=5)
        time.sleep(1.2)
        assert not registry.exists()
    finally:
        terminate_tree(worker.pid)
        if supervisor:
            terminate_tree(supervisor.pid)


def test_stop_kills_replacement_not_yet_saved_in_registry(tmp_path):
    (tmp_path / "data").mkdir()
    marker = tmp_path / "replacement.pid"
    script = tmp_path / "supervise-local.ps1"
    script.write_text(
        f"$child = Start-Process -FilePath '{sys.executable}' "
        "-ArgumentList @('-m', 'http.server', '0', '--bind', '127.0.0.1') "
        "-WindowStyle Hidden -PassThru\n"
        f"$child.Id | Set-Content -LiteralPath '{marker}'\nStart-Sleep -Seconds 30\n")
    supervisor = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child_pid = None
    try:
        deadline = time.monotonic() + 8
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert marker.exists()
        child_pid = int(marker.read_text(encoding="utf-8-sig").strip())
        (tmp_path / "data" / "local-processes.json").write_text(json.dumps([{
            "name": "supervisor", "pid": supervisor.pid,
            "executable": str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
            "expected": "supervise-local.ps1"}]))
        result = powershell("stop-local.ps1", "-ProjectRoot", tmp_path)
        assert result.returncode == 0, result.stderr
        check = subprocess.run(["powershell", "-NoProfile", "-Command",
            f"if (Get-Process -Id {child_pid} -ErrorAction SilentlyContinue) {{ exit 1 }}"],
            capture_output=True)
        assert check.returncode == 0, "Unregistered replacement survived explicit stop"
    finally:
        terminate_tree(supervisor.pid)
        if child_pid:
            terminate_tree(child_pid)


def test_start_rejects_live_worker_even_without_http_services(tmp_path):
    (tmp_path / "data").mkdir()
    worker = subprocess.Popen([sys.executable, "-m", "http.server", "0", "--bind", "127.0.0.1"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        (tmp_path / "data" / "local-processes.json").write_text(json.dumps([{
            "name": "job-worker", "pid": worker.pid, "executable": sys.executable,
            "expected": "-m http.server"}]))
        result = powershell("start-local.ps1", "-ProjectRoot", tmp_path)
        assert result.returncode != 0
        assert "Local runtime is already running" in result.stderr
        assert worker.poll() is None
    finally:
        terminate_tree(worker.pid)


def test_start_rejects_concurrent_start_for_same_project(tmp_path):
    lock_name = "Local\\QuotationStart_" + hashlib.sha256(str(tmp_path).lower().encode()).hexdigest()
    marker = tmp_path / "locked"
    script = tmp_path / "hold-start-lock.ps1"
    script.write_text(f"$mutex = [Threading.Mutex]::new($false, '{lock_name}')\n"
                      "$mutex.WaitOne() | Out-Null\n"
                      f"'locked' | Set-Content -LiteralPath '{marker}'\nStart-Sleep -Seconds 30")
    holder = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                               "-File", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 8
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert marker.exists()
        result = powershell("start-local.ps1", "-ProjectRoot", tmp_path)
        assert result.returncode != 0
        assert "Another local startup is in progress" in result.stderr
    finally:
        terminate_tree(holder.pid)


def test_launcher_death_cleans_interpreter_before_restarting(tmp_path):
    (tmp_path / "data" / "logs").mkdir(parents=True)
    registry = tmp_path / "data" / "local-processes.json"
    args = ["-m", "http.server", "0", "--bind", "127.0.0.1"]
    registry.write_text(json.dumps([{"name": "job-worker", "pid": 0,
        "executable": sys.executable, "expected": " ".join(args), "args": args}]))
    tracked = None
    try:
        assert powershell("supervise-local.ps1", "-ProjectRoot", tmp_path,
                          "-IntervalSeconds", 1, "-MaxCycles", 2).returncode == 0
        tracked = json.loads(registry.read_text(encoding="utf-8-sig"))[0]
        assert len(tracked.get("children", [])) == 1, "Interpreter identity was not tracked"
        old_interpreter = tracked["children"][0]["pid"]
        subprocess.run(["taskkill", "/PID", str(tracked["pid"]), "/F"], capture_output=True, check=True)
        assert powershell("supervise-local.ps1", "-ProjectRoot", tmp_path,
                          "-IntervalSeconds", 1, "-MaxCycles", 2).returncode == 0
        new = json.loads(registry.read_text(encoding="utf-8-sig"))[0]
        assert new["pid"] != tracked["pid"]
        check = subprocess.run(["powershell", "-NoProfile", "-Command",
            f"if (Get-Process -Id {old_interpreter} -ErrorAction SilentlyContinue) {{ exit 1 }}"],
            capture_output=True)
        assert check.returncode == 0, "Old interpreter survived launcher restart"
        tracked = new
        assert powershell("stop-local.ps1", "-ProjectRoot", tmp_path).returncode == 0
        check = subprocess.run(["powershell", "-NoProfile", "-Command",
            f"if (Get-Process -Id {new['children'][0]['pid']} -ErrorAction SilentlyContinue) {{ exit 1 }}"],
            capture_output=True)
        assert check.returncode == 0
    finally:
        if registry.exists():
            tracked = json.loads(registry.read_text(encoding="utf-8-sig"))[0]
        if tracked:
            terminate_tree(tracked["pid"])
            for child in tracked.get("children", []):
                terminate_tree(child["pid"])

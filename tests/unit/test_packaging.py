import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import yaml


def test_web_assets_are_included_in_built_package() -> None:
    project = Path(__file__).parents[2]
    config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))

    package_data = config["tool"]["setuptools"]["package-data"]["app"]

    assert "web_assets/templates/*.html" in package_data
    assert "web_assets/static/*.css" in package_data
    assert "render_quotation_pdf.ps1" in package_data
    assert (project / "src" / "app" / "render_quotation_pdf.ps1").is_file()
    mock_assets = config["tool"]["setuptools"]["package-data"]["mock_quotation"]
    assert "templates/*.html" in mock_assets
    assert "fonts/*.ttf" in mock_assets
    assert "fonts/OFL.txt" in mock_assets


def test_windows_demo_scripts_and_worker_packaging_exist() -> None:
    project = Path(__file__).parents[2]
    compose = yaml.safe_load((project / "docker-compose.yml").read_text("utf-8"))

    assert "job-worker" in compose["services"]
    assert (project / "start-demo.bat").is_file()
    assert (project / "stop-demo.bat").is_file()
    assert (project / "reset-demo.bat").is_file()
    assert (project / "start-local.ps1").is_file()
    assert (project / "stop-local.ps1").is_file()
    assert "start-local.ps1" in (project / "start-demo.bat").read_text("utf-8")
    assert "stop-local.ps1" in (project / "stop-demo.bat").read_text("utf-8")
    postgres_healthcheck = compose["services"]["postgres"]["healthcheck"]["test"]
    assert "127.0.0.1" in " ".join(postgres_healthcheck)


def test_windows_scripts_execute_safely_with_fake_docker(tmp_path: Path) -> None:
    if os.name != "nt":
        return
    project = Path(__file__).parents[2]
    for filename in (
        "start-demo.bat",
        "stop-demo.bat",
        "reset-demo.bat",
        ".env.example",
        "docker-compose.yml",
        "start-local.ps1",
        "stop-local.ps1",
    ):
        shutil.copy2(project / filename, tmp_path / filename)
    docker_log = tmp_path / "docker.log"
    powershell_log = tmp_path / "powershell.log"
    (tmp_path / "docker.cmd").write_text(
        '@echo off\r\necho %*>>"%DOCKER_LOG%"\r\nexit /b 0\r\n',
        encoding="utf-8",
    )
    (tmp_path / "powershell.cmd").write_text(
        '@echo off\r\necho %*>>"%POWERSHELL_LOG%"\r\n'
        'if /i "%~2"=="-Command" "%REAL_POWERSHELL%" %*\r\n'
        'exit /b 0\r\n',
        encoding="utf-8",
    )
    real_powershell = shutil.which("powershell.exe")
    assert real_powershell is not None
    environment = {
        **os.environ,
        "PATH": f"{tmp_path};{os.environ['PATH']}",
        "DOCKER_LOG": str(docker_log),
        "POWERSHELL_LOG": str(powershell_log),
        "REAL_POWERSHELL": real_powershell,
    }

    subprocess.run(
        ["cmd.exe", "/d", "/c", "start-demo.bat"],
        cwd=tmp_path,
        env=environment,
        check=True,
    )
    marker = tmp_path / "data" / "must-be-removed.txt"
    marker.write_text("old state", encoding="utf-8")
    subprocess.run(
        ["cmd.exe", "/d", "/c", "stop-demo.bat"],
        cwd=tmp_path,
        env=environment,
        check=True,
    )
    subprocess.run(
        ["cmd.exe", "/d", "/c", "reset-demo.bat", "--yes"],
        cwd=tmp_path,
        env=environment,
        check=True,
    )

    commands = docker_log.read_text("utf-8").splitlines()
    assert commands == [
        "compose up -d --wait --wait-timeout 120 postgres",
        "compose stop postgres",
        "compose stop postgres",
        "compose up -d --wait --wait-timeout 120 postgres",
    ]
    assert all(
        not any(name in command for name in (" app", "job-worker", "telegram-worker", "gmail-worker"))
        for command in commands
    )
    powershell_calls = powershell_log.read_text("utf-8")
    assert "start-local.ps1" in powershell_calls
    assert "stop-local.ps1" in powershell_calls
    assert not marker.exists()

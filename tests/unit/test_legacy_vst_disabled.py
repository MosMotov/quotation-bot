import subprocess
import sys
from pathlib import Path

import pytest

from app.services.vst_import import DISABLED_MESSAGE, VstImportService


@pytest.mark.parametrize("operation", ["stage", "publish"])
def test_legacy_service_refuses_before_any_side_effect(operation):
    class ForbiddenDependency:
        def __getattr__(self, name):
            pytest.fail(f"Disabled importer accessed dependency: {name}")

        def __fspath__(self):
            pytest.fail("Disabled importer accessed a source file")

    forbidden = ForbiddenDependency()
    service = VstImportService(forbidden, forbidden)
    args = (forbidden,) if operation == "stage" else (forbidden,) * 3
    with pytest.raises(RuntimeError, match="Legacy VST importer is disabled"):
        getattr(service, operation)(*args)


@pytest.mark.parametrize("entry_point", ["python", "powershell"])
def test_legacy_commands_refuse_without_database_or_workbook(tmp_path, monkeypatch, entry_point):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(root / "src"))
    if entry_point == "python":
        command = [sys.executable, "-m", "app.vst_import"]
    else:
        if sys.platform != "win32":
            pytest.skip("Windows PowerShell entry point")
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                   "-File", str(root / "scripts/import-vst.ps1")]
    command += [str(tmp_path / "missing.xlsx")]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "Legacy VST importer is disabled" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_python_entry_point_explains_supported_replacement():
    from app.vst_import import main

    with pytest.raises(SystemExit) as error:
        main()
    assert str(error.value) == DISABLED_MESSAGE

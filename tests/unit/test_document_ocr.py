from pathlib import Path
import subprocess
from types import SimpleNamespace

from PIL import Image
import pytest

from app.services.document_ocr import TesseractOCR


def test_ocr_passes_file_arguments_and_preserves_table_spacing(monkeypatch, tmp_path):
    monkeypatch.setenv("TESSDATA_PREFIX", "unrelated-global-directory")
    def run(command, **kwargs):
        assert Path(command[1]).is_file()
        assert command[3:] == ["-l", "eng+tha", "--psm", "3", "-c", "preserve_interword_spaces=1"]
        assert kwargs["timeout"] == 7 and "shell" not in kwargs
        assert kwargs["env"]["TESSDATA_PREFIX"] == str(tmp_path.resolve())
        Path(command[2] + ".txt").write_text("X100    5000 pages\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess, "run", run)
    assert TesseractOCR("ocr engine.exe", "eng+tha", data_dir=tmp_path).read_page(Image.new("RGB", (20, 20)), timeout=7) == "X100    5000 pages"


@pytest.mark.parametrize("error,expected,message", [
    (FileNotFoundError(), ValueError, "OCR_UNAVAILABLE"),
    (subprocess.TimeoutExpired("tesseract", 1), TimeoutError, "deadline"),
])
def test_ocr_failure_is_explicit(monkeypatch, error, expected, message):
    def run(*args, **kwargs):
        raise error
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(expected, match=message):
        TesseractOCR().read_page(Image.new("RGB", (20, 20)), timeout=1)

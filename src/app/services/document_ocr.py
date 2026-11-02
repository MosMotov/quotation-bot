"""Bounded native OCR; transcriptions remain reviewable source evidence."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


class TesseractOCR:
    def __init__(self, executable="tesseract", languages="eng", *, data_dir=None):
        installed = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tesseract-OCR/tesseract.exe"
        self.executable = shutil.which(executable) or (str(installed) if executable == "tesseract" and installed.is_file() else executable)
        self.languages = languages
        self.data_dir = str(Path(data_dir).resolve()) if data_dir else None

    def read_page(self, image, *, timeout):
        with tempfile.TemporaryDirectory(prefix="quotation-ocr-") as directory:
            source, target = Path(directory) / "page.png", Path(directory) / "page"
            image.save(source)
            try:
                result = subprocess.run([self.executable, str(source), str(target), "-l", self.languages,
                    "--psm", "3", "-c", "preserve_interword_spaces=1"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, check=False,
                    env={**os.environ, **({"TESSDATA_PREFIX": self.data_dir} if self.data_dir else {})})
            except FileNotFoundError:
                raise ValueError("OCR_UNAVAILABLE: install Tesseract or configure its executable") from None
            except subprocess.TimeoutExpired:
                raise TimeoutError("Document OCR deadline exceeded") from None
            output = target.with_suffix(".txt")
            if result.returncode or not output.is_file():
                raise ValueError("OCR_FAILED: Tesseract could not read the page; check language data")
            if output.stat().st_size > 2_000_000:
                raise ValueError("OCR page exceeds extraction limit")
            return output.read_text(encoding="utf-8").strip()

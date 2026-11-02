# Datasheet OCR

The Windows job worker uses native Tesseract for PDF pages containing images or no text layer. PostgreSQL remains the only Docker service. Native PDF text is retained alongside OCR, and OCR sections retain the original page number and an explicit transcription label in Knowledge review.

Install the supported Windows package:

```powershell
winget install --id UB-Mannheim.TesseractOCR --exact --source winget --silent --accept-source-agreements --accept-package-agreements --disable-interactivity
```

The adapter looks on PATH, then in `C:\Program Files\Tesseract-OCR\tesseract.exe`. Override with `TESSERACT_CLI_PATH` when installed elsewhere. `TESSERACT_LANGUAGES` defaults to `eng`; use `eng+tha` only after installing the matching Thai traineddata in Tesseract's tessdata directory. Missing engines or language data produce an explicit research failure, rather than incomplete published evidence.

Reference: [Tesseract installation](https://tesseract-ocr.github.io/tessdoc/Installation.html) and [command-line usage](https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html).

For Thai/English documents without writing into Program Files, run the project setup script. It installs the Thai model from pinned official tessdata_fast commit `87416418657359cb625c412a48b6e1d6d41c29bd`, verifies SHA-256, and copies the installed English/orientation models into `data/ocr/tessdata`. Existing differing Thai model files are not overwritten.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup-thai-ocr.ps1
$env:TESSDATA_PREFIX = (Resolve-Path .\data\ocr\tessdata).Path
$env:TESSERACT_LANGUAGES = 'eng+tha'
# Start the native services from this same environment using the repository runtime scripts.
```

For persistent native-worker configuration, set `TESSERACT_DATA_DIR=data/ocr/tessdata` and `TESSERACT_LANGUAGES=eng+tha` in `.env.local`. The adapter resolves the directory and passes it as `TESSDATA_PREFIX` to each Tesseract subprocess, including after a fresh service restart. Without that setting it preserves the inherited environment. Adding only `TESSDATA_PREFIX` to the Pydantic `.env` file does not export it to Tesseract. The setup script does not restart services or change live configuration. Thai model SHA-256: `294227cc2d1292b0acb28d61d4115c88252b96d466ca90b417cf4cf0c67bf07c`.

A local bilingual smoke image preserved model P100 and the 3,000-pages/month/device workload. Some Thai words, including the trailing quantity unit, were misread. This is evidence of usable transcription with errors, not an automatic-verification gate; the existing manual source-review requirement remains necessary.

Limits: 50 OCR pages per document, 30 seconds per page, 120-second OCR document deadline, rendered images at most 12 million pixels and 6,000 pixels per dimension. Existing document/page/text bounds still apply. A page with images but no readable OCR result fails the capture explicitly; native text from other pages is not published as if extraction were complete. These failures remain visible in research history.

OCR text is not proof that a numeric specification was transcribed correctly. Assertions based on OCR remain proposed for review against the downloadable original page. The text-only model verifier does not promote them. Reviewers must check model, table column, numeric value, unit and scope before accepting. Cross-page identity references now require the same document version and complete context for automatic text verification; documents containing OCR context still require manual review.

Validation on this machine: native Tesseract 5.4.0.20240606 read a synthetic mixed PDF with native cover/header text and a rasterized printer specification on page 2, retaining model P100 and monthly volume 5000. This does not establish accuracy on all supplier documents or Thai scans.

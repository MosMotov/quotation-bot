param([string]$TesseractDirectory = 'C:\Program Files\Tesseract-OCR')
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$modelDirectory = Join-Path $projectRoot 'data\ocr\tessdata'
$engine = Join-Path $TesseractDirectory 'tesseract.exe'
if (-not (Test-Path -LiteralPath $engine)) { throw 'Install native Tesseract first; see docs/DATASHEET_OCR.md.' }
New-Item -ItemType Directory -Path $modelDirectory -Force | Out-Null
$target = Join-Path $modelDirectory 'tha.traineddata'
$expectedHash = '294227cc2d1292b0acb28d61d4115c88252b96d466ca90b417cf4cf0c67bf07c'
$source = 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/tha.traineddata'
if (-not (Test-Path -LiteralPath $target)) {
    $download = Join-Path $modelDirectory 'tha.traineddata.download'
    Invoke-WebRequest -Uri $source -OutFile $download -UseBasicParsing -TimeoutSec 30
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $expectedHash) {
        throw 'Thai OCR model checksum mismatch; downloaded file was not installed.'
    }
    Move-Item -LiteralPath $download -Destination $target
}
if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $expectedHash) {
    throw 'Existing Thai OCR model differs from the pinned version; refusing to overwrite it.'
}
foreach ($language in @('eng', 'osd')) {
    $destination = Join-Path $modelDirectory "$language.traineddata"
    if (-not (Test-Path -LiteralPath $destination)) {
        Copy-Item -LiteralPath (Join-Path $TesseractDirectory "tessdata\$language.traineddata") -Destination $destination
    }
}
& $engine --tessdata-dir $modelDirectory --list-langs
if ($LASTEXITCODE -ne 0) { throw 'Tesseract could not load the project language directory.' }
Write-Output "Project OCR models ready: $modelDirectory"

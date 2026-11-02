param(
    [string]$Workbook,
    [int]$BatchSize = 25,
    [int]$Parallel = 1,
    [switch]$StageOnly
)

$ErrorActionPreference = 'Stop'
throw 'Legacy VST importer is disabled. Upload supplier XLSX/CSV files through Telegram and confirm the import there.'

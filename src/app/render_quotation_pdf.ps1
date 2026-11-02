param(
    [Parameter(Mandatory = $true)]
    [string]$WorkbookPath,
    [Parameter(Mandatory = $true)]
    [string]$PdfPath
)

$ErrorActionPreference = "Stop"
$excel = $null
$workbook = $null

try {
    $excel = New-Object -ComObject Excel.Application
    $excel.Visible = $false
    $excel.DisplayAlerts = $false
    $excel.AutomationSecurity = 3
    $workbook = $excel.Workbooks.Open($WorkbookPath, 0, $true)
    $excel.CalculateFullRebuild()
    $workbook.ExportAsFixedFormat(0, $PdfPath, 0, $true, $false, [Type]::Missing, [Type]::Missing, $false)
    if (-not (Test-Path -LiteralPath $PdfPath -PathType Leaf)) {
        throw "Excel did not create the quotation PDF"
    }
} finally {
    if ($workbook -ne $null) {
        $workbook.Close($false)
        [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($workbook)
    }
    if ($excel -ne $null) {
        $excel.Quit()
        [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($excel)
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}

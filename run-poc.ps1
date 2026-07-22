param(
    [int]$MaxSegments = 1,
    [switch]$FullBook
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$InputDir = Join-Path $Root 'input'

if (-not (Test-Path -LiteralPath $Python)) {
    throw 'Khong tim thay .venv. Hay bao Bong kiem tra lai moi truong Python.'
}

$Pdfs = @(Get-ChildItem -LiteralPath $InputDir -Filter '*.pdf' -File)
if ($Pdfs.Count -eq 0) {
    throw 'Chua co PDF. Hay bo mot file PDF vao D:\Translating_Project\input.'
}
if ($Pdfs.Count -gt 1) {
    throw 'POC chi tu dong chon khi input co dung mot PDF. Hay de lai mot file de test.'
}

$Pdf = $Pdfs[0].FullName
Write-Host "Dang kiem tra: $($Pdfs[0].Name)" -ForegroundColor Cyan
& $Python -m book_translator inspect $Pdf
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host 'Dang chay pipeline agent...' -ForegroundColor Cyan
if ($FullBook) {
    & $Python -m book_translator translate $Pdf
} else {
    & $Python -m book_translator translate $Pdf --max-segments $MaxSegments
}
exit $LASTEXITCODE


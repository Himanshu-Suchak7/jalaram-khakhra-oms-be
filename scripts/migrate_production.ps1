# Run Alembic migrations on the production (Mumbai) database.
# Usage (from anywhere):  powershell -ExecutionPolicy Bypass -File "D:\data\order management system\oms backend\scripts\migrate_production.ps1"
# Asks for the Mumbai SESSION pooler URL (port 5432) in a hidden prompt; nothing is saved or printed.

$ErrorActionPreference = 'Stop'
$backend = Split-Path -Parent $PSScriptRoot
Set-Location $backend

$secure = Read-Host "Mumbai session pooler URL (port 5432)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $url = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim().Trim('"') }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

if ($url -notmatch 'ap-south-1\.pooler\.supabase\.com:5432/') {
    Write-Host "That is not the Mumbai session pooler URL (expected ...ap-south-1.pooler.supabase.com:5432/...). Nothing was run." -ForegroundColor Red
    exit 1
}

try {
    $env:APP_ENV = 'production'
    $env:DATABASE_URL = $url
    Write-Host "Current revision:"
    & "$backend\.venv\Scripts\python.exe" -m alembic current
    if ($LASTEXITCODE -ne 0) { throw "Could not read the current revision." }
    Write-Host "Upgrading to head..."
    & "$backend\.venv\Scripts\python.exe" -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "Migration failed." }
    Write-Host "Now at:"
    & "$backend\.venv\Scripts\python.exe" -m alembic current
    Write-Host "Done." -ForegroundColor Green
}
finally {
    Remove-Item Env:DATABASE_URL, Env:APP_ENV -ErrorAction SilentlyContinue
    $url = $null
}

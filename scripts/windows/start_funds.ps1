# Local-only Web entry. The existing database is migrated additively on startup.
param([ValidateRange(1024,65535)][int]$Port = 18748)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = (Get-Command python -CommandType Application).Source }
Push-Location -LiteralPath $root
try {
    Write-Output "Insight: http://127.0.0.1:$Port/funds"
    Write-Output "Demo:    http://127.0.0.1:$Port/funds/demo"
    & $python -X utf8 -m uvicorn web.app:app --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) { throw 'Local server exited with an error.' }
} finally {
    Pop-Location
}

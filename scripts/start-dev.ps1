$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv")) {
    python -m venv .venv
}

& ".\.venv\Scripts\python.exe" -m pip install -r requirements.txt -r ta-requirements.txt

if (-not (Test-Path "frontend\node_modules")) {
    Push-Location "frontend"
    npm.cmd install
    Pop-Location
}

$env:PYTHONPATH = $root
$env:LOG_LEVEL = if ($env:LOG_LEVEL) { $env:LOG_LEVEL } else { "INFO" }

$backend = Start-Process -FilePath ".\.venv\Scripts\python.exe" `
    -ArgumentList "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8888", "--reload" `
    -WorkingDirectory $root `
    -PassThru

try {
    Push-Location "frontend"
    npm.cmd run dev -- --host 0.0.0.0
}
finally {
    Pop-Location
    if ($backend -and -not $backend.HasExited) {
        Stop-Process -Id $backend.Id
    }
}

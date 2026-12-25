param(
    [int]$Port = 8765,
    [switch]$Demo
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) {
    Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
    python -m venv .venv
}

& ".\.venv\Scripts\Activate.ps1"

Write-Host "Installing / verifying dependencies..." -ForegroundColor Cyan
python -m pip install -q --upgrade pip
pip install -q -r requirements.txt

Write-Host ""
Write-Host "Tip (Windows 11): Make sure Ollama or LM Studio is running with gemma4:12b:" -ForegroundColor Yellow
Write-Host "  ollama pull gemma4:12b" -ForegroundColor Gray
Write-Host ""

$argsList = @("main.py", "--port", "$Port")
if ($Demo) { $argsList += "--demo" }
python @argsList

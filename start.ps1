param(
    [int]$Port = 8765,
    [switch]$Demo
)

$ErrorActionPreference = "Stop"
$env:ANTIGRAVITY_STUDIO_SUPERVISED = "1"

while ($true) {
    Set-Location $PSScriptRoot

    $oldHead = ""
    $newHead = ""
    if ($env:ANTIGRAVITY_STUDIO_SKIP_UPDATE -ne "1" -and (Test-Path ".git") -and (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Host "[Update] Checking GitHub for latest updates..." -ForegroundColor Cyan
        try {
            $oldHead = (git rev-parse HEAD 2>$null).Trim()
            git pull --ff-only
            if ($LASTEXITCODE -eq 0) {
                $newHead = (git rev-parse HEAD 2>$null).Trim()
            } else {
                Write-Host "[Update] Warning: git pull failed (offline or local edits). Starting with current files." -ForegroundColor Yellow
            }
        } catch {
            Write-Host "[Update] Warning: git pull failed ($($_.Exception.Message)). Starting with current files." -ForegroundColor Yellow
        }
        Write-Host ""
    }

    if (-not (Test-Path ".venv")) {
        Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
        python -m venv .venv
        & ".\.venv\Scripts\Activate.ps1"
        Write-Host "Installing / verifying dependencies..." -ForegroundColor Cyan
        python -m pip install -q --upgrade pip
        pip install -q -r requirements.txt
    } else {
        & ".\.venv\Scripts\Activate.ps1"
        if ($oldHead -and $newHead -and ($oldHead -ne $newHead)) {
            $changed = git diff --name-only $oldHead $newHead
            if ($changed -match "requirements\.txt") {
                Write-Host "[Update] requirements.txt changed - updating dependencies..." -ForegroundColor Cyan
                pip install -q -r requirements.txt
            }
        }
    }

    Write-Host ""
    Write-Host "Tip (Windows 11): Make sure Ollama or LM Studio is running with gemma4:12b:" -ForegroundColor Yellow
    Write-Host "  ollama pull gemma4:12b" -ForegroundColor Gray
    Write-Host ""

    $argsList = @("main.py", "--port", "$Port")
    if ($Demo) { $argsList += "--demo" }

    $ErrorActionPreference = "Continue"
    & python @argsList
    $serverExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"

    if ($serverExit -eq 42) {
        Write-Host ""
        Write-Host "============================================================" -ForegroundColor Cyan
        Write-Host "  [Reboot] Update & Reboot requested from UI." -ForegroundColor Cyan
        Write-Host "  Pulling latest changes from GitHub and restarting..." -ForegroundColor Cyan
        Write-Host "============================================================" -ForegroundColor Cyan
        Write-Host ""
        Start-Sleep -Seconds 1
        continue
    }

    exit $serverExit
}

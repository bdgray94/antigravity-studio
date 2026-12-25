param(
    [int]$Port = 0,
    [switch]$Demo
)

$ErrorActionPreference = "Continue"
$env:ANTIGRAVITY_STUDIO_SUPERVISED = "1"

try {
    while ($true) {
        Set-Location $PSScriptRoot

        $effectivePort = $Port
        if ($effectivePort -le 0) {
            $envPort = $env:ANTIGRAVITY_STUDIO_PORT
            if (-not $envPort) {
                $envPort = [System.Environment]::GetEnvironmentVariable("ANTIGRAVITY_STUDIO_PORT", "User")
            }
            if ($envPort -and ($envPort -match '^\d+$')) {
                $effectivePort = [int]$envPort
            } else {
                $effectivePort = 8765
            }
        }

        $oldHead = ""
        $newHead = ""
        if ($env:ANTIGRAVITY_STUDIO_SKIP_UPDATE -ne "1" -and (Test-Path ".git") -and (Get-Command git -ErrorAction SilentlyContinue)) {
            Write-Host "[Update] Checking GitHub for latest updates..." -ForegroundColor Cyan
            $rawOld = git rev-parse HEAD 2>$null
            if ($LASTEXITCODE -eq 0 -and $rawOld) { $oldHead = "$rawOld".Trim() }
            git pull --ff-only
            if ($LASTEXITCODE -eq 0) {
                $rawNew = git rev-parse HEAD 2>$null
                if ($LASTEXITCODE -eq 0 -and $rawNew) { $newHead = "$rawNew".Trim() }
            } else {
                Write-Host "[Update] Warning: git pull failed (offline or local edits). Starting with current files." -ForegroundColor Yellow
            }
            Write-Host ""
        }

        $venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
        if (-not (Test-Path $venvPython)) {
            Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
            if (Get-Command py -ErrorAction SilentlyContinue) {
                & py -3 -m venv .venv
            } elseif (Get-Command python -ErrorAction SilentlyContinue) {
                & python -m venv .venv
            } else {
                Write-Host "[ERROR] Python 3 was not found on PATH." -ForegroundColor Red
                exit 1
            }
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) {
                Write-Host "[ERROR] Failed to create .venv virtual environment." -ForegroundColor Red
                exit 1
            }
            Write-Host "Installing / verifying dependencies..." -ForegroundColor Cyan
            & $venvPython -m pip install -q --upgrade pip
            & $venvPython -m pip install -q -r requirements.txt
            if ($LASTEXITCODE -ne 0) {
                Write-Host "[ERROR] Failed to install dependencies from requirements.txt." -ForegroundColor Red
                exit 1
            }
        } elseif ($oldHead -and $newHead -and ($oldHead -ne $newHead)) {
            $changed = git diff --name-only $oldHead $newHead 2>$null
            if ($changed -match "requirements\.txt") {
                Write-Host "[Update] requirements.txt changed - updating dependencies..." -ForegroundColor Cyan
                & $venvPython -m pip install -q -r requirements.txt
            }
        }

        Write-Host ""
        Write-Host "Tip (Windows 11): Make sure Ollama or LM Studio is running with gemma4:12b:" -ForegroundColor Yellow
        Write-Host "  ollama pull gemma4:12b" -ForegroundColor Gray
        Write-Host ""

        $argsList = @("main.py", "--port", "$effectivePort")
        if ($Demo) { $argsList += "--demo" }

        & $venvPython @argsList
        $serverExit = $LASTEXITCODE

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
} catch {
    Write-Host ""
    Write-Host "[ERROR] Antigravity Studio launcher failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace -ForegroundColor DarkGray
    exit 1
}

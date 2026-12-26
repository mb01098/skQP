param(
    [string]$ProjectRoot = $PSScriptRoot,
    [string]$MT5Path = "C:\Program Files\MetaTrader 5\terminal64.exe",
    [int]$ApiPort = 8766,
    [int]$FrontendPort = 5174,
    [switch]$OpenBrowser
)

$ErrorActionPreference = "Stop"

$FrontendRoot = Join-Path $ProjectRoot "frontend"
$EnvFile = Join-Path $ProjectRoot ".env"
$RequirementsFile = Join-Path $ProjectRoot "requirements.txt"
$RunFile = Join-Path $ProjectRoot "run.py"
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

$NodeCommand = Get-Command node -ErrorAction SilentlyContinue
$NpmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue

if (-not $NodeCommand) {
    foreach ($candidate in @(
        "C:\Program Files\nodejs\node.exe",
        "C:\Program Files (x86)\nodejs\node.exe"
    )) {
        if (Test-Path $candidate) {
            $NodeCommand = Get-Item $candidate
            $env:PATH = "C:\Program Files\nodejs;$env:PATH"
            break
        }
    }
}

if (-not $NpmCommand) {
    foreach ($candidate in @(
        "C:\Program Files\nodejs\npm.cmd",
        "$env:APPDATA\npm\npm.cmd"
    )) {
        if (Test-Path $candidate) {
            $NpmCommand = Get-Item $candidate
            break
        }
    }
}

$NodeExe = if ($NodeCommand) {
    if ($NodeCommand.FullName) { $NodeCommand.FullName } elseif ($NodeCommand.Source) { $NodeCommand.Source } else { $NodeCommand.Path }
} else { $null }
$NpmExe = if ($NpmCommand) {
    if ($NpmCommand.FullName) { $NpmCommand.FullName } elseif ($NpmCommand.Source) { $NpmCommand.Source } else { $NpmCommand.Path }
} else { $null }

if (-not (Test-Path $ProjectRoot)) {
    throw "Project path not found: $ProjectRoot"
}
if (-not (Test-Path $FrontendRoot)) {
    throw "Frontend path not found: $FrontendRoot"
}
if (-not (Test-Path $RequirementsFile)) {
    throw "Requirements file not found: $RequirementsFile"
}
if (-not (Test-Path $RunFile)) {
    throw "Launcher file not found: $RunFile"
}
if (-not $NodeExe -or -not $NpmExe) {
    throw "Node.js/npm was not found in PATH. Install Node.js LTS and reopen PowerShell."
}
if (-not (Test-Path $MT5Path)) {
    Write-Warning "MT5 executable was not found at: $MT5Path"
}

if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $ProjectRoot ".env.example") $EnvFile
}

$envLines = [System.IO.File]::ReadAllLines($EnvFile)
$mt5PathWasSet = $false
$apiPortWasSet = $false

for ($i = 0; $i -lt $envLines.Count; $i++) {
    if ($envLines[$i] -match "^MT5_PATH\s*=") {
        $envLines[$i] = "MT5_PATH=$MT5Path"
        $mt5PathWasSet = $true
    }
    if ($envLines[$i] -match "^API_PORT\s*=") {
        $envLines[$i] = "API_PORT=$ApiPort"
        $apiPortWasSet = $true
    }
}

if (-not $mt5PathWasSet) {
    $envLines += "MT5_PATH=$MT5Path"
}
if (-not $apiPortWasSet) {
    $envLines += "API_PORT=$ApiPort"
}

[System.IO.File]::WriteAllLines($EnvFile, $envLines)

$env:MT5_PATH = $MT5Path
$env:API_PORT = "$ApiPort"
$env:QP_FRONTEND_PORT = "$FrontendPort"

Write-Host ""
Write-Host "QUANT PILOT paths"
Write-Host "  Project:    $ProjectRoot"
Write-Host "  Python:     $VenvPython"
Write-Host "  Frontend:   $FrontendRoot"
Write-Host "  Node:       $NodeExe"
Write-Host "  npm:        $NpmExe"
Write-Host "  MT5:        $MT5Path"
Write-Host "  Environment:$EnvFile"
Write-Host "  App:        http://localhost:$FrontendPort"
Write-Host "  API:        http://127.0.0.1:${ApiPort}/api/health"
Write-Host ""

Set-Location $ProjectRoot

$SystemPython = Get-Command python -ErrorAction SilentlyContinue
if (-not (Test-Path $VenvPython)) {
    if (-not $SystemPython) {
        throw "Python was not found in PATH."
    }
    Write-Host "Creating Python virtual environment..."
    & $SystemPython.Source -m venv (Join-Path $ProjectRoot ".venv")
}

if (-not (Test-Path $VenvPython)) {
    throw "Virtualenv Python was not found: $VenvPython"
}

Write-Host "Checking Python dependencies..."
& $VenvPython -m pip install -q -r $RequirementsFile
if ($LASTEXITCODE -ne 0) {
    throw "Python dependency installation failed."
}

if (-not (Test-Path (Join-Path $FrontendRoot "node_modules"))) {
    Write-Host "Installing frontend dependencies..."
    Push-Location $FrontendRoot
    try {
        & $NpmExe install --no-audit --no-fund
    }
    finally {
        Pop-Location
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend dependency installation failed."
    }
}

if ($OpenBrowser) {
    Start-Job -ScriptBlock {
        param($Url)
        Start-Sleep -Seconds 8
        Start-Process $Url
    } -ArgumentList "http://localhost:$FrontendPort" | Out-Null
}

Write-Host "Starting QUANT PILOT..."
& $VenvPython $RunFile

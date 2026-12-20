param(
    [string[]]$PytestArgs = @("backend/tests")
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$backendDir = Join-Path $repoRoot "backend"
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
. (Join-Path $PSScriptRoot 'validation/test-workspace.ps1')
if (!$env:PROJECT_TEST_TEMP) {
    Invoke-OmiTestEntry -ProjectRoot $repoRoot -Entry $PSCommandPath -Options $PSBoundParameters
    return
}
$run = Get-OmiTestRun -ProjectRoot $repoRoot
$pycacheDir = Join-Path $run 'pycache'
if (!($PytestArgs -match '^--basetemp(=|$)')) {
    $PytestArgs += @('--basetemp', (Join-Path $run ('pytest-' + [Guid]::NewGuid().ToString('N'))))
}

if (-not (Test-Path -LiteralPath $backendDir)) {
    throw "Missing backend directory: $backendDir"
}

if (-not (Test-Path -LiteralPath $python)) {
    throw "Missing Python executable: $python. Rebuild .venv from the repo root before running backend tests."
}

$previousPythonPath = $env:PYTHONPATH
$previousPycachePrefix = $env:PYTHONPYCACHEPREFIX
if ([string]::IsNullOrWhiteSpace($previousPythonPath)) {
    $env:PYTHONPATH = $backendDir
}
else {
    $env:PYTHONPATH = "$backendDir;$previousPythonPath"
}
$env:PYTHONPYCACHEPREFIX = $pycacheDir

Push-Location -LiteralPath $repoRoot
try {
    & $python -m pytest -p scripts.validation.pytest_workspace -p no:cacheprovider @PytestArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
    $env:PYTHONPATH = $previousPythonPath
    $env:PYTHONPYCACHEPREFIX = $previousPycachePrefix
}

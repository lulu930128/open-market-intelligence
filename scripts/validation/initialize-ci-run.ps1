# One per ephemeral job. Use relative paths for artifact uploads with a stable file layout.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or !$env:GITHUB_ENV) { throw 'GitHub Actions workspace required' }
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
$relative = 'temp/run-' + [Guid]::NewGuid().ToString('N')
$run = Join-Path $root $relative
New-Item -ItemType Directory -Path $run -ErrorAction Stop | Out-Null
$settings = [ordered]@{
    PROJECT_TEST_TEMP = $run
    OMI_TEST_RELATIVE = $relative
    TEMP = $run
    TMP = $run
    TMPDIR = $run
    PYTHONDONTWRITEBYTECODE = '1'
    PYTHONPYCACHEPREFIX = (Join-Path $run 'pycache')
    PWTEST_CACHE_DIR = (Join-Path $run 'pw-cache')
    npm_config_logs_dir = (Join-Path $run 'npm-logs')
}
foreach ($entry in $settings.GetEnumerator()) {
    Add-Content -LiteralPath $env:GITHUB_ENV -Value "$($entry.Key)=$($entry.Value)" -Encoding utf8
}

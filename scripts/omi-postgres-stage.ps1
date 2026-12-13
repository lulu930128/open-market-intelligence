# Local, isolated import target only. Never changes OMI runtime settings.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Create','Check','Prepare','Import','Resume','Audit','CutoverAudit','Compare','CompareTyped','VerifyTyped','RehearseWrite','Status','DeltaRehearsal','CaptureDelta','ApplyDelta','Materialize')][string]$Action,
    [Parameter(Mandatory)][string]$Workspace,
    [string]$Python,
    [string]$VerifyTable,
    [int]$Workers = 2
)
$ErrorActionPreference = 'Stop'
if ($VerifyTable -and $Action -ne 'VerifyTyped') { throw 'VerifyTable requires VerifyTyped' }
$root = (Get-Item -LiteralPath $Workspace).FullName
$config = Join-Path $root 'stage.json'
$image = 'postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67'
function Invoke-StageDocker {
    $result = & docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Local Docker operation failed' }
    return $result
}
if ($env:DOCKER_HOST -or (Invoke-StageDocker context inspect --format '{{.Endpoints.docker.Host}}') -notlike 'npipe://*') {
    throw 'Local Docker Desktop context required'
}
if ($Action -eq 'Create') {
    if (Test-Path -LiteralPath $config) { throw 'Stage already registered' }
    $id = [guid]::NewGuid().ToString('N')
    $name = "omi-stage-$id"
    $database = "omi_stage_$id"
    $password = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
    $sealed = ConvertFrom-SecureString (ConvertTo-SecureString -String $password -AsPlainText -Force)
    $volume = Invoke-StageDocker volume create --label "omi.stage=$id" "$name-pgdata"
    if ($volume -ne "$name-pgdata") { throw 'Unexpected volume identity' }
    # A random bootstrap password is never passed on the command line or recorded in Config.Env.
    $entry = 'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom | base64)"; exec docker-entrypoint.sh postgres -c log_error_verbosity=terse -c log_min_error_statement=panic -c shared_buffers=1GB -c max_wal_size=6GB -c checkpoint_timeout=15min'
    $container = Invoke-StageDocker run --detach --pull=never --name $name --label "omi.stage=$id" --publish '127.0.0.1::5432' --memory=5g --memory-swap=6g --shm-size=512m --mount "type=volume,src=$volume,dst=/var/lib/postgresql/data" --entrypoint sh $image -ec $entry
    $deadline = [DateTime]::UtcNow.AddSeconds(90)
    do {
        Start-Sleep -Milliseconds 500
        & docker exec $container pg_isready -q -h 127.0.0.1 -U postgres
        if ([DateTime]::UtcNow -ge $deadline) { throw "PostgreSQL not ready: $name" }
    } while ($LASTEXITCODE -ne 0)
    @"
CREATE ROLE omi_loader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '$password';
CREATE DATABASE $database OWNER omi_loader TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';
REVOKE ALL ON DATABASE $database FROM PUBLIC;
"@ | & docker exec -i -u postgres $container psql -X -q -v ON_ERROR_STOP=1 -U postgres
    if ($LASTEXITCODE -ne 0) { throw "Bootstrap failed: $name" }
    $system = Invoke-StageDocker exec -u postgres $container psql -XAt -c 'SELECT system_identifier FROM pg_control_system()'
    $record = @{id=$id; container=$container; volume=$volume; database=$database; system=$system; sealed=$sealed}
    $stream = [IO.File]::Open($config, 'CreateNew', 'Write', 'None')
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json))
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush($true)
    } finally { $stream.Dispose() }
}
$record = Get-Content -LiteralPath $config -Raw -Encoding UTF8 | ConvertFrom-Json
if ($record.id -cnotmatch '^[a-f0-9]{32}$' -or $record.container -cnotmatch '^[a-f0-9]{64}$' -or
    $record.database -cne "omi_stage_$($record.id)") { throw 'Invalid stage identity' }
$info = (Invoke-StageDocker inspect --type container $record.container | ConvertFrom-Json)[0]
if ($info.Config.Labels.'omi.stage' -ne $record.id -or $info.Config.Image -ne $image -or
    $info.Mounts.Count -ne 1 -or $info.Mounts[0].Name -ne "omi-stage-$($record.id)-pgdata" -or !$info.State.Running) {
    throw 'Stage container mismatch'
}
$addr = Invoke-StageDocker port $record.container '5432/tcp'
if ($addr -notmatch '^127\.0\.0\.1:(\d+)$') { throw 'Loopback mapping required' }
$port = [int]$Matches[1]
$system = Invoke-StageDocker exec -u postgres $record.container psql -XAt -c 'SELECT system_identifier FROM pg_control_system()'
if ($record.system -ne $system) { throw 'Stage cluster mismatch' }
Write-Output "PostgreSQL staging cluster $system, loopback port $port"
if ($Action -in @('Prepare','Import','Resume','Audit','CutoverAudit','Compare','CompareTyped','VerifyTyped','RehearseWrite','Status','DeltaRehearsal','CaptureDelta','ApplyDelta','Materialize')) {
    # Windows PowerShell can bind default parameters before PSScriptRoot is set.
    # Check only needs Docker, and the other actions still accept an explicit interpreter.
    if (-not $Python) { $Python = Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe' }
    $options = @()
    if ($Action -eq 'Status') { $options = @('--status') }
    if ($Action -eq 'Compare') { $options = @('--compare') }
    if ($Action -eq 'CompareTyped') { $options = @('--compare-typed') }
    if ($Action -eq 'VerifyTyped') { $options = @('--verify-typed') }
    if ($VerifyTable) { $options += @('--verify-table', $VerifyTable) }
    if ($Action -eq 'CutoverAudit') { $options = @('--cutover-audit') }
    if ($Action -eq 'RehearseWrite') { $options = @('--rehearse-write') }
    if ($Action -eq 'DeltaRehearsal') { $options = @('--delta-rehearsal') }
    if ($Action -eq 'CaptureDelta') { $options = @('--capture-delta') }
    if ($Action -eq 'ApplyDelta') { $options = @('--apply-delta') }
    if ($Action -eq 'Materialize') { $options = @('--materialize') }
    if ($Action -eq 'Prepare') { $options = @('--prepare') }
    if ($Action -eq 'Resume') { $options = @('--resume-incomplete') }
    if ($Action -eq 'Audit') { $options = @('--audit') }
    if ($Action -in @('Import','Resume')) {
        $memory = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
        if ($memory.AvailableMBytes -lt 2048) { $Workers = [Math]::Min($Workers, 2) }
        elseif ($memory.AvailableMBytes -lt 6144) { $Workers = [Math]::Min($Workers, 4) }
        if ($memory.CommitLimit - $memory.CommittedBytes -lt 6GB) { throw 'Insufficient host commit reserve' }
        Write-Output "Import worker limit: $Workers"
    }
    $old = $env:OMI_STAGE_PASSWORD
    try {
        $secret = ConvertTo-SecureString $record.sealed
        $env:OMI_STAGE_PASSWORD = [pscredential]::new('omi_loader',$secret).GetNetworkCredential().Password
        & $Python -B -u (Join-Path $PSScriptRoot 'omi_postgres_import.py') --workspace $root --port $port --stage $record.id --workers $Workers @options
        if ($LASTEXITCODE) { throw 'PostgreSQL staging import incomplete' }
    } finally { $env:OMI_STAGE_PASSWORD = $old }
}

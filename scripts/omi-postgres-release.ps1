# Explicitly separate application adoption from staging. No secrets in argv or dotenv.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Rehearse','PublishReadOnly','EnableWrites','RestoreTest')][string]$Action,
    [Parameter(Mandatory)][string]$Workspace,
    [string]$AppliedReceipt,
    [string]$RollbackReceipt,
    [string]$BackupDirectory
)
$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath $Workspace).FullName
$python = Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'
& (Join-Path $PSScriptRoot 'omi-postgres-stage.ps1') -Action Check -Workspace $root
$record = Get-Content -LiteralPath (Join-Path $root 'stage.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$oldSecret = $env:OMI_STAGE_PASSWORD
$oldDatabase = $env:DATABASE_URL
try {
    $env:DATABASE_URL = 'sqlite:///:memory:'
    $env:OMI_STAGE_PASSWORD = [pscredential]::new('omi_loader',(ConvertTo-SecureString $record.sealed)).GetNetworkCredential().Password
    $options = @($Action, $root, $record.container, $record.system)
    if ($Action -eq 'PublishReadOnly') {
        if (!$AppliedReceipt -or !$RollbackReceipt) { throw 'Missing reconciliation or recovery receipt' }
        $options += @($AppliedReceipt, $RollbackReceipt)
    }
    if ($Action -eq 'RestoreTest') {
        if (!$BackupDirectory) {
            # Use the same host Settings as the backend, without opening the primary DB.
            $backend = Join-Path $PSScriptRoot '..\backend'
            $category = & $python -B -c "import sys; sys.path.insert(0, sys.argv[1]); from app.config import settings; print(settings.cold_category_path('backup'))" $backend
            if ($LASTEXITCODE -or !$category -or !(Test-Path -LiteralPath $category -PathType Container)) {
                throw 'Cold backup category unavailable'
            }
            $parent = Join-Path $category 'PostgreSQL'
            [IO.Directory]::CreateDirectory($parent) | Out-Null
            $BackupDirectory = Join-Path $parent ([guid]::NewGuid().ToString('N'))
            $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
            $acl = [Security.AccessControl.DirectorySecurity]::new()
            $acl.SetAccessRuleProtection($true, $false)
            $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
            [IO.Directory]::CreateDirectory($BackupDirectory, $acl) | Out-Null
            Write-Output "BackupDirectory=$BackupDirectory"
        }
        $options += @((Get-Item -LiteralPath $BackupDirectory).FullName)
    }
    & $python -B -u (Join-Path $PSScriptRoot 'omi_postgres_release.py') @options
    if ($LASTEXITCODE) { throw 'Release operation incomplete. Inspect receipts before any retry.' }
} finally {
    $env:OMI_STAGE_PASSWORD = $oldSecret
    $env:DATABASE_URL = $oldDatabase
}

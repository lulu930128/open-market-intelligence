# Keep the shared Windows retention lock for the entire child process tree.
# The CI runner uses its own clean checkout and never depends on a workstation path.
function Get-OmiTestRun {
    param([Parameter(Mandatory)][string]$ProjectRoot)
    $value = $env:PROJECT_TEST_TEMP
    if (!$value -or ![IO.Path]::IsPathRooted($value)) { throw 'PROJECT_TEST_TEMP_REQUIRED' }
    $run = Get-Item -LiteralPath $value -Force -ErrorAction Stop
    $temp = [IO.Path]::GetFullPath((Join-Path $ProjectRoot 'temp'))
    if ($run -isnot [IO.DirectoryInfo] -or $run.Parent.FullName -ne $temp -or
        $run.Name -notmatch '^run-[a-f0-9]{32}$') { throw 'INVALID_OMI_TEST_RUN' }
    for ($dir = $run; $null -ne $dir; $dir = $dir.Parent) {
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'LINKED_OMI_TEST_RUN' }
    }
    foreach ($key in 'TEMP','TMP','TMPDIR') {
        if ([Environment]::GetEnvironmentVariable($key) -ne $run.FullName) { throw "Unscoped test variable: $key" }
    }
    return $run.FullName
}

function Set-OmiWindowsTestEnvironment {
    param([Parameter(Mandatory)]$Variables)
    # A minimal Windows child must not turn %SystemDrive%\ProgramData into a relative path.
    $windows = [Environment]::GetFolderPath([Environment+SpecialFolder]::Windows)
    $drive = [IO.Path]::GetPathRoot($windows).TrimEnd('\')
    $common = [Environment]::GetFolderPath([Environment+SpecialFolder]::CommonApplicationData)
    if ($drive -notmatch '^[a-z]:$') { throw 'INVALID_SYSTEM_DRIVE' }
    if (!$common -or $common.Contains('%') -or ![IO.Path]::IsPathRooted($common)) {
        $common = $drive + '\ProgramData'
    }
    $Variables['SystemRoot'] = $windows
    $Variables['WINDIR'] = $windows
    $Variables['SystemDrive'] = $drive
    $Variables['ProgramData'] = $common
}

function Invoke-OmiTestEntry {
    param([string]$ProjectRoot, [string]$Entry, [System.Collections.IDictionary]$Options)
    $runner = 'C:/work/engineering/_shared/project-test-temp/ProjectTestTemp.ps1'
    if (!(Test-Path -LiteralPath $runner -PathType Leaf)) {
        throw 'Run inside an isolated test workspace. See docs/guides/development.md.'
    }
    & $runner -ProjectRoot $ProjectRoot -Test {
        & $Entry @Options
    }
}

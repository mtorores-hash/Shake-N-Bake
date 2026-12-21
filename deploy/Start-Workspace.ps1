[CmdletBinding(PositionalBinding = $false)]
param(
    [Alias('h')][switch]$Help,
    [switch]$DryRun,
    [string]$VenvDir,
    [string]$DataDir,
    [ValidateRange(1, 65535)][int]$Port = 8870,
    [Parameter(ValueFromRemainingArguments = $true)]
    [ValidateSet('--help', '--dry-run')][string[]]$CommonFlags
)

$ErrorActionPreference = 'Stop'
if ($Help -or $CommonFlags -contains '--help') {
    Write-Output 'Start-Workspace.ps1 [-DryRun] [-VenvDir PATH] [-DataDir PATH] [-Port 8870]'
    Write-Output 'Run the workspace on loopback until Ctrl+C. The default data directory is %LOCALAPPDATA%\Shake-n-Bake\recordings.'
    Write-Output 'SNB_WORKSPACE_VENV and SNB_DATA_DIR can override the defaults.'
    return
}

. (Join-Path $PSScriptRoot 'Workspace-Paths.ps1')
$python = Join-Path (Get-SnbVenvPath $VenvDir) 'Scripts/python.exe'
$server = Join-Path (Get-SnbWorkspacePath) 'server.py'
$data = Get-SnbDataPath $DataDir
$url = "http://127.0.0.1:$Port"
if ($DryRun -or $CommonFlags -contains '--dry-run') {
    Write-Output "Workspace URL: $url"
    Write-Output "Python: $python"
    Write-Output "Server: $server"
    Write-Output "Recordings and profiles: $data"
    return
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Workspace Python is missing at $python. Run Setup-Workspace.ps1 with the same virtual environment path."
}
if (-not (Test-Path -LiteralPath $server -PathType Leaf)) { throw "Workspace server is missing at $server" }

[System.IO.Directory]::CreateDirectory($data) | Out-Null
$previousData = $env:SNB_DATA_DIR
try {
    $env:SNB_DATA_DIR = $data
    Write-Output "Recordings and profiles: $data"
    Write-Output "Open $url after the workspace starts. Press Ctrl+C to stop."
    & $python -B -E -s $server --port $Port
    $serverExit = $LASTEXITCODE
    if ($serverExit -ne 0) { throw "The workspace exited with code $serverExit. Check the console above." }
} finally {
    $env:SNB_DATA_DIR = $previousData
}

function Get-SnbWorkspacePath {
    (Get-Item -LiteralPath (Join-Path $PSScriptRoot '../wobblescope-extension')).FullName
}

function Get-SnbVenvPath {
    param([string]$VenvDir)

    if (-not $VenvDir) { $VenvDir = $env:SNB_WORKSPACE_VENV }
    if (-not $VenvDir) { $VenvDir = Join-Path (Get-SnbWorkspacePath) '.venv' }
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($VenvDir)
}

function Get-SnbDataPath {
    param([string]$DataDir)

    if (-not $DataDir) { $DataDir = $env:SNB_DATA_DIR }
    if (-not $DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'Shake-n-Bake/recordings' }
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
}

[CmdletBinding(PositionalBinding = $false)]
param(
    [Alias('h')][switch]$Help,
    [switch]$DryRun,
    [string]$VenvDir,
    [string]$Wheelhouse,
    [Parameter(ValueFromRemainingArguments = $true)]
    [ValidateSet('--help', '--dry-run')][string[]]$CommonFlags
)

$ErrorActionPreference = 'Stop'
if ($Help -or $CommonFlags -contains '--help') {
    Write-Output 'Setup-Workspace.ps1 [-DryRun] [-VenvDir PATH] [-Wheelhouse PATH]'
    Write-Output 'Create the workspace venv and install its Python requirements. Set SNB_PYTHON to choose an interpreter.'
    Write-Output 'The default venv is software/wobblescope-extension/.venv. SNB_WORKSPACE_VENV can override it.'
    return
}

. (Join-Path $PSScriptRoot 'Workspace-Paths.ps1')
$workspace = Get-SnbWorkspacePath
$venv = Get-SnbVenvPath $VenvDir
$venvPython = Join-Path $venv 'Scripts/python.exe'
$requirements = Join-Path $workspace 'requirements.txt'
if (-not (Test-Path -LiteralPath $requirements -PathType Leaf)) {
    throw "Workspace requirements are missing at $requirements"
}
if ($Wheelhouse) {
    $wheelDirectory = Get-Item -LiteralPath $Wheelhouse
    if (-not $wheelDirectory.PSIsContainer) { throw "Wheelhouse path is not a directory: $Wheelhouse" }
    $Wheelhouse = $wheelDirectory.FullName
}

if ($DryRun -or $CommonFlags -contains '--dry-run') {
    Write-Output "Workspace: $workspace"
    Write-Output "Virtual environment: $venv"
    Write-Output "Requirements: $requirements"
    Write-Output 'Python discovery: SNB_PYTHON, py -3, python3, python'
    if ($Wheelhouse) { Write-Output "Install offline from wheelhouse: $Wheelhouse" }
    return
}

function Find-SnbPython {
    $candidates = @(
        @{ Name = 'py'; Arguments = @('-3') },
        @{ Name = 'python3'; Arguments = @() },
        @{ Name = 'python'; Arguments = @() }
    )
    if ($env:SNB_PYTHON) {
        $candidates = @(@{ Name = $env:SNB_PYTHON; Arguments = @() })
    }

    foreach ($candidate in $candidates) {
        $application = Get-Command -Name $candidate.Name -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $application) { continue }
        # The default python.exe Store alias can open the Store instead of running Python.
        if (-not $env:SNB_PYTHON -and $candidate.Name -ne 'py' -and
            $application.Source -match '[\\/]Microsoft[\\/]WindowsApps[\\/]') { continue }

        $arguments = $candidate.Arguments
        $null = & $application.Source @arguments -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>$null
        if ($LASTEXITCODE -eq 0) {
            return @{ Command = $application.Source; Arguments = $arguments }
        }
    }
    throw 'Python 3.10 or newer is required. Install Python or set SNB_PYTHON to its executable path.'
}

if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    $python = Find-SnbPython
    $arguments = $python.Arguments
    & $python.Command @arguments -I -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Python could not create the virtual environment at $venv" }
}

$null = & $venvPython -I -m pip --version 2>$null
if ($LASTEXITCODE -ne 0) {
    & $venvPython -I -m ensurepip
    if ($LASTEXITCODE -ne 0) { throw "Pip could not be initialized in $venv" }
}
$pipOptions = @()
if ($Wheelhouse) { $pipOptions += @('--no-index', '--only-binary=:all:', '--find-links', $Wheelhouse) }
& $venvPython -I -m pip --disable-pip-version-check --no-input --timeout 10 --retries 1 install @pipOptions -r $requirements
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed for $venv" }
& $venvPython -I -c 'import numpy; print("NumPy " + numpy.__version__)'
if ($LASTEXITCODE -ne 0) { throw "NumPy could not be imported from $venv" }
Write-Output "Workspace environment ready at $venv. Run Start-Workspace.ps1 to launch."

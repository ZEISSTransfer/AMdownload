$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
& "$PSScriptRoot\Get-DeploymentPackages.ps1"
& "$PSScriptRoot\Expand-DeploymentPackages.ps1"
$python = Join-Path $ProjectRoot 'app\amd-e1fc954b1dcb\.venv\python.exe'
& $python -B "$PSScriptRoot\prepare.py"
exit $LASTEXITCODE

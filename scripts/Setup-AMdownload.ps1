param([ValidateSet('Auto', 'Source', 'Legacy')][string]$AppleMusicDecryptMode = 'Auto',
      [switch]$IncludeCliUI = $true)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
& "$PSScriptRoot\Get-DeploymentPackages.ps1" -AppleMusicDecryptMode $AppleMusicDecryptMode -IncludeCliUI:$IncludeCliUI
& "$PSScriptRoot\Expand-DeploymentPackages.ps1"
$python = Join-Path $ProjectRoot 'app\amd-e1fc954b1dcb\.venv\python.exe'
& $python -s -B -E "$PSScriptRoot\prepare.py"
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    [Console]::Error.WriteLine("AMdownload prepare.py failed (exit code $exitCode). See the Python output above.")
}
exit $exitCode

param([ValidateSet('prepare','start','stop','status')][string]$Action = 'status')
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Environment.ps1"
& $Python -B "$PSScriptRoot\backend.py" $Action
exit $LASTEXITCODE

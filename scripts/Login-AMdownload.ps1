$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Environment.ps1"
& $Python -B "$PSScriptRoot\backend.py" login
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $Python -B "$PSScriptRoot\backend.py" start
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Output 'Check that the reported regions include your signed-in account region. No music has been downloaded.'

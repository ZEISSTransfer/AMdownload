param([switch]$Legacy)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Environment.ps1"
foreach ($name in @('ffmpeg.exe','ffprobe.exe')) {
    if (-not (Test-Path -LiteralPath (Join-Path $FfmpegBin $name))) {
        throw 'FFmpeg/ffprobe is missing; refusing to start without integrity verification.'
    }
}
& $Python -B "$PSScriptRoot\backend.py" start
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$backendStatus = (& $Python -B "$PSScriptRoot\backend.py" status) | ConvertFrom-Json
if (-not ($backendStatus.regions -contains 'cn')) {
    & $Python -B "$PSScriptRoot\backend.py" stop
    Write-Output 'The backend is not signed into a CN account. Run Login-AMdownload.cmd locally first.'
    exit 1
}
Push-Location -LiteralPath $AppRoot
try {
    if ($Legacy) { & $Python -B main.py --legacy-ui }
    else { & $Python -B main.py }
    $appExit = $LASTEXITCODE
} finally {
    Pop-Location
    & $Python -B "$PSScriptRoot\backend.py" stop
}
exit $appExit

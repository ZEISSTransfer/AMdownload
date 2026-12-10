$ProjectRoot = Split-Path -Parent $PSScriptRoot
$AppRoot = Join-Path $ProjectRoot 'app\amd-e1fc954b1dcb'
$Python = Join-Path $AppRoot '.venv\python.exe'
if (-not (Test-Path -LiteralPath $Python)) { throw 'The bundled Python runtime is missing. Run Setup-AMdownload.ps1 first.' }
$env:PYTHONNOUSERSITE = '1'
$FfmpegBin = & $Python -B "$PSScriptRoot\project_paths.py"
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the FFmpeg directory.' }
$env:TEMP = Join-Path $ProjectRoot 'tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
$env:PIP_CACHE_DIR = Join-Path $ProjectRoot 'cache\pip'
$env:UV_CACHE_DIR = Join-Path $ProjectRoot 'cache\uv'
$env:XDG_CACHE_HOME = Join-Path $ProjectRoot 'cache'
$env:XDG_CONFIG_HOME = Join-Path $ProjectRoot 'state\config'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$env:PATH = $FfmpegBin + ';' + $env:PATH

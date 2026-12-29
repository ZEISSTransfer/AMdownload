param([switch]$Download)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\DeploymentPackages.ps1"
$lock = "$ProjectRoot\config\cli-ui.lock.txt"
Assert-DeploymentHash 'CLI UI requirements' $lock $UiLockHash
$python = "$AppRoot\.venv\python.exe"
$wheels = "$ProjectRoot\packages\cli-ui-wheels"
$target = "$ProjectRoot\app\cli-ui-$UiLockHash"
$options = @('--disable-pip-version-check', '--only-binary=:all:', '--no-deps', '--require-hashes', '-r', $lock)
if ($Download) {
    & "$PSScriptRoot\Get-DeploymentPackages.ps1" -CliUIOnly
}
$check = @'
import sys
from pathlib import Path
from importlib.metadata import version
sys.path.insert(0, sys.argv[1])
import prompt_toolkit, wcwidth, PIL.Image
from wcwidth import iter_graphemes
for module in (prompt_toolkit, wcwidth, PIL.Image):
    if not Path(module.__file__).is_relative_to(sys.argv[1]):
        sys.exit(1)
for line in Path(sys.argv[2]).read_text().splitlines():
    name, pin = line.split()[0].split('==')
    if version(name) != pin:
        sys.exit(1)
'@
if (Test-Path -LiteralPath $target) {
    & $python -B -c $check $target $lock
    if ($LASTEXITCODE) { throw "Incomplete UI installation: $target" }
    return
}
$stage = "$target-$([guid]::NewGuid().ToString('N'))"
& $python -m pip install --no-index --find-links $wheels --target $stage @options
if ($LASTEXITCODE) { throw 'Offline UI install failed' }
& $python -B -c $check $stage $lock
if ($LASTEXITCODE) { throw 'UI import check failed' }
[IO.Directory]::Move($stage, $target)

param(
    [Parameter(Position = 0)][string]$Url,
    [switch]$OpenFolder,
    [switch]$Retry,
    [switch]$Legacy,
    [switch]$Tui,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$RemainingArgs
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Environment.ps1"

$launchArgs = @('run')
if ($Legacy -or $Tui) {
    # launch.py holds the run lock and stops the backend only if it started it.
    $launchArgs = @('tui')
    if ($Legacy) { $launchArgs += '--legacy-ui' }
} else {
    if ($Retry) { $launchArgs += '--retry' }
    if ($Url) { $launchArgs += $Url }
    if ($OpenFolder) { $launchArgs += '--open-folder' }
}

& $Python -X utf8 -B "$PSScriptRoot\launch.py" @launchArgs @RemainingArgs
exit $LASTEXITCODE

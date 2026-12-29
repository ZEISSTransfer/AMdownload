param([ValidateSet('Auto', 'Source', 'Legacy')][string]$AppleMusicDecryptMode = 'Auto',
      [switch]$IncludeCliUI = $true, [switch]$CliUIOnly)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
. "$PSScriptRoot\DeploymentPackages.ps1"

function Confirm-PackageArchive {
    param($Package, [string]$Path)

    if ($Package.Contains('manifest') -and $Package['manifest']) { Read-VerifiedSourceArchive -Path $Path }
    else { Assert-DeploymentHash $Package.name $Path $Package.sha256 }
}

function Get-VerifiedPackage {
    param($Package)

    $name = $Package.name
    $destination = $Package.archive
    if (Test-Path -LiteralPath $destination) {
        Confirm-PackageArchive -Package $Package -Path $destination
        Write-Output "${name}: cached archive verified"
        return
    }
    if (-not $Package.Contains('url') -or -not $Package['url']) {
        throw "$name requires the original cached ZIP at '$destination'. Expected SHA-256: $($Package.sha256). Use -AppleMusicDecryptMode Source to install from source."
    }
    $url = $Package['url']

    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination)) | Out-Null
    $partial = "$destination.partial"
    # Leave a path for diagnostics even when the connection fails before the first byte.
    [IO.File]::Create($partial).Dispose()
    if ([Net.ServicePointManager]::SecurityProtocol -ne [Net.SecurityProtocolType]::SystemDefault) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    }
    Write-Output "${name}: downloading to $partial"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $partial -TimeoutSec 600 -MaximumRedirection 10
    } catch {
        $status = 'unavailable'
        if ($_.Exception.Response -is [Net.HttpWebResponse]) { $status = [int]$_.Exception.Response.StatusCode }
        $details = $_.Exception.Message
        $cause = $_.Exception.GetBaseException().Message
        if ($cause -ne $details) { $details += " ($cause)" }
        throw "$name download failed. URL: $url. HTTP status: $status. $details`nPartial archive retained at '$partial'."
    }
    Confirm-PackageArchive -Package $Package -Path $partial
    [IO.File]::Move($partial, $destination)
    Write-Output "${name}: downloaded archive verified"
}

if ($IncludeCliUI -or $CliUIOnly) {
    $uiLock = "$ProjectRoot\config\cli-ui.lock.txt"
    Assert-DeploymentHash 'CLI UI requirements' $uiLock $UiLockHash
    foreach ($line in Get-Content -LiteralPath $uiLock) {
        if ($line -notmatch '^([\w-]+)==([\d.]+) --hash=sha256:([a-f0-9]{64})$') {
            throw 'Unexpected CLI UI lock entry'
        }
        $name, $version, $hash = $Matches[1], $Matches[2], $Matches[3]
        $folder = "$ProjectRoot\packages\cli-ui-wheels"
        $cached = Get-ChildItem -LiteralPath $folder -Filter "$name-$version-*.whl" -ErrorAction SilentlyContinue |
            Where-Object { (Get-FileHash -LiteralPath $_.FullName).Hash -eq $hash }
        if ($cached) { continue }
        $release = Invoke-RestMethod -Uri "https://pypi.org/pypi/$name/$version/json" -TimeoutSec 60
        $wheel = @($release.urls | Where-Object { $_.digests.sha256 -eq $hash })
        if ($wheel.Count -ne 1 -or $wheel[0].url -notmatch '^https://files\.pythonhosted\.org/' -or
            $wheel[0].filename -notmatch '^[\w.-]+\.whl$') { throw "Missing pinned wheel for $name" }
        Get-VerifiedPackage ([ordered]@{ name = $name; archive = "$folder\$($wheel[0].filename)"
                                        url = $wheel[0].url; sha256 = $hash })
    }
    if ($CliUIOnly) { return }
}

if ($AppleMusicDecryptMode -eq 'Auto') {
    if (Test-Path -LiteralPath $LegacyPackage.archive) { $AppleMusicDecryptMode = 'Legacy' }
    else { $AppleMusicDecryptMode = 'Source' }
}
Write-Output "AppleMusicDecrypt mode: $AppleMusicDecryptMode"
if ($AppleMusicDecryptMode -eq 'Legacy') {
    Get-VerifiedPackage $LegacyPackage
    $downloader = [ordered]@{ mode = 'Legacy'; legacy = $LegacyPackage }
} else {
    Assert-DeploymentHash 'AppleMusicDecrypt requirements lock' $RequirementsLock.path $RequirementsLock.sha256
    Get-VerifiedPackage $SourcePackage
    Get-VerifiedPackage $PythonPackage
    $downloader = [ordered]@{
        mode = 'Source'
        source = $SourcePackage
        python = $PythonPackage
        requirements = $RequirementsLock
    }
}
Get-VerifiedPackage $WrapperPackage

[IO.Directory]::CreateDirectory("$ProjectRoot\reports") | Out-Null
$lockFile = "$ProjectRoot\reports\versions.lock.json"
[ordered]@{
    schema = 2
    cli_ui_sha256 = if ($IncludeCliUI) { $UiLockHash } else { $null }
    prepared_at_utc = [DateTime]::UtcNow.ToString('o')
    applemusicdecrypt = $downloader
    packages = @($WrapperPackage)
} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $lockFile -Encoding UTF8

Write-Output "All package archives verified. Lock file: $lockFile"

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$ProjectRoot = Split-Path -Parent $PSScriptRoot

function Get-VerifiedPackage {
    param([string]$Name, [string]$Uri, [string]$Destination, [string]$Sha256)
    if ($Sha256 -notmatch '^[a-fA-F0-9]{64}$') { throw "Invalid expected SHA256 for $Name" }
    New-Item -ItemType Directory -Path (Split-Path -Parent $Destination) -Force | Out-Null
    if (Test-Path -LiteralPath $Destination) {
        $actual = (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -eq $Sha256.ToLowerInvariant()) {
            Write-Output "$Name : cached archive verified"
            return
        }
        throw "Existing archive hash differs: $Destination"
    }
    $partial = "$Destination.partial"
    Write-Output "$Name : downloading to $Destination"
    Invoke-WebRequest -Uri $Uri -OutFile $partial -TimeoutSec 600 -MaximumRedirection 10
    $actual = (Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Sha256.ToLowerInvariant()) { throw "$Name SHA256 mismatch; partial file retained for inspection" }
    Move-Item -LiteralPath $partial -Destination $Destination
    Write-Output "$Name : SHA256 verified"
}

$packages = @(
    [ordered]@{
        name = 'AppleMusicDecrypt-Windows'
        repository = 'WorldObservationLog/AppleMusicDecrypt'
        commit = 'e1fc954b1dcbe300e2f731e8dc42899d050f22e2'
        run_id = 41418711174
        artifact_id = 13128438362
        sha256 = '1f7c6c14e6d89ce8d04330282f3f7393294fd00d0819b01daca7bef650ffe482'
        url = 'https://nightly.link/WorldObservationLog/AppleMusicDecrypt/actions/artifacts/13128438362.zip'
        archive = "$ProjectRoot\packages\AppleMusicDecrypt-e1fc954b1dcb-Windows.zip"
        install = "$ProjectRoot\app\amd-e1fc954b1dcb"
    },
    [ordered]@{
        name = 'wrapper-lite-qemu-windows-x86_64'
        repository = 'SyngUp/wrapper'
        previous_repository = 'WorldObservationLog/wrapper'
        repository_id = 821851187
        commit = 'e51e370a6b0660ed9d722fff1add079098aeb935'
        run_id = 42351661878
        artifact_id = 13565524179
        sha256 = '3a7ace6760df25f57f34d2e58cf522bfe86e318ffb88eed23127efbac6b19170'
        url = 'https://nightly.link/SyngUp/wrapper/actions/artifacts/13565524179.zip'
        archive = "$ProjectRoot\packages\wrapper-lite-e51e370a6b06-windows-x86_64.zip"
        install = "$ProjectRoot\backend\lite-e51e370a6b06"
    }
)

New-Item -ItemType Directory -Path "$ProjectRoot\reports" -Force | Out-Null
$lockFile = "$ProjectRoot\reports\versions.lock.json"
[ordered]@{schema=1; prepared_at_utc=[DateTime]::UtcNow.ToString('o'); packages=$packages} |
    ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $lockFile -Encoding utf8

foreach ($package in $packages) {
    Get-VerifiedPackage -Name $package.name -Uri $package.url -Destination $package.archive -Sha256 $package.sha256
}

Write-Output "All package archives verified. Lock file: $lockFile"

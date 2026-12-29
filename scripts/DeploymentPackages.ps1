$UiLockHash = '314503154068ec307bf0ddcb3ff25735169b6debab6e267fa8006edcfe892cbb'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$appCommit = 'e1fc954b1dcbe300e2f731e8dc42899d050f22e2'
$AppRoot = Join-Path $ProjectRoot 'app\amd-e1fc954b1dcb'
$SourcePackage = [ordered]@{
    name = 'AppleMusicDecrypt source'
    repository = 'WorldObservationLog/AppleMusicDecrypt'
    commit = $appCommit
    url = "https://github.com/WorldObservationLog/AppleMusicDecrypt/archive/$appCommit.zip"
    archive = "$ProjectRoot\packages\AppleMusicDecrypt-e1fc954b1dcb-source.zip"
    install = $AppRoot
    prefix = "AppleMusicDecrypt-$appCommit/"
    manifest = "$ProjectRoot\config\applemusicdecrypt-source.sha256"
    manifest_sha256 = '7ea8c09bd7bdccadc1af6ee1678894d94a27a052b8bc2d2e26c854b8d75b8667'
}
$PythonPackage = [ordered]@{
    name = 'Winpython64-3.12.10.1dot.zip'
    repository = 'winpython/winpython'
    release = '16.6.20250620final'
    url = 'https://github.com/winpython/winpython/releases/download/16.6.20250620final/Winpython64-3.12.10.1dot.zip'
    archive = "$ProjectRoot\packages\Winpython64-3.12.10.1dot.zip"
    sha256 = '7a1f004aec39615977b2b245423a50115530d16af3418df77977186a555d0a40'
    prefix = 'WPy64-312101/python/'
}
$RequirementsLock = [ordered]@{
    path = "$ProjectRoot\config\applemusicdecrypt-requirements.lock.txt"
    sha256 = 'd188c251243cf93447818452d38bb667f7e5c1ac2cb9ecc3b245ad296010d605'
}
$LegacyPackage = [ordered]@{
    name = 'AppleMusicDecrypt-Windows'
    repository = 'WorldObservationLog/AppleMusicDecrypt'
    commit = $appCommit
    run_id = 41418711174
    artifact_id = 13128438362
    sha256 = '1f7c6c14e6d89ce8d04330282f3f7393294fd00d0819b01daca7bef650ffe482'
    archive = "$ProjectRoot\packages\AppleMusicDecrypt-e1fc954b1dcb-Windows.zip"
    install = $AppRoot
}
$WrapperPackage = [ordered]@{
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

function Assert-DeploymentHash {
    param([string]$Name, [string]$Path, [string]$Sha256)

    if ($Sha256 -notmatch '^[a-f0-9]{64}$') { throw "Invalid expected SHA-256 for $Name" }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "$Name is missing: $Path" }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Sha256) {
        $size = (Get-Item -LiteralPath $Path).Length
        throw "$Name SHA-256 mismatch for '$Path' ($size bytes). Expected SHA-256: $Sha256. Actual SHA-256: $actual. The file was retained for inspection."
    }
}

function Get-DeploymentZipFiles {
    param($Zip, [string]$Path, [long]$SizeLimit, [string]$RequiredPrefix)

    $files = [Collections.Generic.Dictionary[string,IO.Compression.ZipArchiveEntry]]::new([StringComparer]::Ordinal)
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $total = 0L
    foreach ($entry in $Zip.Entries) {
        $name = $entry.FullName
        $isDirectory = $name.EndsWith('/')
        if ($isDirectory) { $name = $name.Substring(0, $name.Length - 1) }
        if ($name -match '[\\:\x00-\x1F<>"|?*]') { throw "Unsafe ZIP path '$($entry.FullName)' in '$Path'" }
        foreach ($part in $name.Split('/')) {
            if (-not $part -or $part -match '[. ]$|^(CON|PRN|AUX|NUL|COM[1-9\u00B9\u00B2\u00B3]|LPT[1-9\u00B9\u00B2\u00B3])(?: *\.|$)') {
                throw "Unsafe ZIP path '$($entry.FullName)' in '$Path'"
            }
        }
        if ((($entry.ExternalAttributes -shr 16) -band 0xF000) -eq 0xA000) {
            throw "ZIP symlink '$($entry.FullName)' in '$Path'"
        }
        if (-not $seen.Add($name)) { throw "Duplicate ZIP entry '$($entry.FullName)' in '$Path'" }
        if ($RequiredPrefix -and -not $entry.FullName.StartsWith($RequiredPrefix, [StringComparison]::Ordinal)) {
            throw "Unexpected ZIP entry '$($entry.FullName)' in '$Path'. Expected all entries under '$RequiredPrefix'."
        }
        if ($entry.Length -lt 0 -or ($isDirectory -and $entry.Length -ne 0)) {
            throw "Invalid unpacked length for '$($entry.FullName)' in '$Path'"
        }
        $total += $entry.Length
        if ($total -gt $SizeLimit) { throw "ZIP exceeds the unpacked size limit ($SizeLimit bytes): '$Path'" }
        if (-not $isDirectory) { $files.Add($name, $entry) }
    }
    return ,$files
}

function Open-DeploymentZip {
    param([string]$Path)

    try { [IO.Compression.ZipFile]::OpenRead($Path) }
    catch { throw "Could not open ZIP '$Path'. $($_.Exception.GetBaseException().Message)" }
}

function Write-DeploymentZipFiles {
    param($Files, [string]$Destination, [string]$Prefix)

    $base = [IO.Path]::GetFullPath($Destination).TrimEnd('\') + '\'
    foreach ($entry in $Files.Values) {
        if ($Prefix -and -not $entry.FullName.StartsWith($Prefix, [StringComparison]::Ordinal)) { continue }
        $relative = $entry.FullName.Substring($Prefix.Length)
        $target = [IO.Path]::GetFullPath((Join-Path $base $relative))
        if (-not $target.StartsWith($base, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Unsafe ZIP extraction path '$($entry.FullName)' in '$base'"
        }
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target)
    }
}

function Get-SourceEntryHash {
    param($Entry, [string]$Path)

    $stream = $Entry.Open()
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $buffer = New-Object byte[] 65536
        $total = 0L
        while (($read = $stream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $total += $read
            if ($total -gt $Entry.Length) { throw 'Unpacked data exceeds the declared entry size.' }
            [void]$hasher.TransformBlock($buffer, 0, $read, $null, 0)
        }
        if ($total -ne $Entry.Length) { throw 'Unpacked data is shorter than the declared entry size.' }
        [void]$hasher.TransformFinalBlock($buffer, 0, 0)
        return [BitConverter]::ToString($hasher.Hash).Replace('-', '').ToLowerInvariant()
    } catch {
        throw "Could not verify '$($Entry.FullName)' in '$Path'. $($_.Exception.GetBaseException().Message)"
    } finally {
        $hasher.Dispose()
        $stream.Dispose()
    }
}

function Read-VerifiedSourceArchive {
    param([string]$Path, [string]$Destination)

    $manifest = $SourcePackage.manifest
    Assert-DeploymentHash 'AppleMusicDecrypt source manifest' $manifest $SourcePackage.manifest_sha256
    $expected = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    foreach ($line in Get-Content -LiteralPath $manifest -Encoding UTF8) {
        if ($line -cnotmatch '^([a-f0-9]{64})  (.+)$') { throw "Invalid source manifest entry in '$manifest': $line" }
        $expected.Add($Matches[2], $Matches[1])
    }

    $zip = Open-DeploymentZip $Path
    try {
        $prefix = $SourcePackage.prefix
        $files = Get-DeploymentZipFiles -Zip $zip -Path $Path -SizeLimit 32MB -RequiredPrefix $prefix
        $differences = @(
            foreach ($relative in $expected.Keys) {
                if (-not $files.ContainsKey($prefix + $relative)) { "Missing file: $relative" }
            }
            foreach ($entry in $files.Values) {
                $relative = $entry.FullName.Substring($prefix.Length)
                $actual = Get-SourceEntryHash $entry $Path
                if (-not $expected.ContainsKey($relative)) { "Unexpected file: $relative" }
                elseif ($actual -ne $expected[$relative]) {
                    "Modified file: $relative. Expected SHA-256: $($expected[$relative]). Actual SHA-256: $actual"
                }
            }
        )
        if ($differences.Count) {
            throw "AppleMusicDecrypt source archive '$Path' failed content manifest verification against '$manifest'.`n$($differences -join "`n")"
        }
        if ($Destination) { Write-DeploymentZipFiles -Files $files -Destination $Destination -Prefix $prefix }
    } finally { $zip.Dispose() }
}

function Expand-VerifiedBinaryArchive {
    param($Package, [string]$Destination, [long]$SizeLimit = 8GB)

    $archive = $Package.archive
    if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) { throw "$($Package.name) archive missing: '$archive'" }
    # Keep a read handle open so the archive cannot change between hashing and extraction.
    $guard = [IO.File]::OpenRead($archive)
    try {
        Assert-DeploymentHash $Package.name $archive $Package.sha256
        $zip = Open-DeploymentZip $archive
        try {
            $files = Get-DeploymentZipFiles -Zip $zip -Path $archive -SizeLimit $SizeLimit
            $prefix = if ($Package -is [Collections.IDictionary]) { $Package['prefix'] } else { $Package.prefix }
            if ($prefix -and -not $files.ContainsKey($prefix + 'python.exe')) {
                throw "Missing '${prefix}python.exe' in '$archive'"
            }
            Write-DeploymentZipFiles -Files $files -Destination $Destination -Prefix $prefix
        } finally { $zip.Dispose() }
    } finally { $guard.Dispose() }
}

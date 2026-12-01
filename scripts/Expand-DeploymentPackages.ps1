$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$lock = Get-Content -LiteralPath "$ProjectRoot\reports\versions.lock.json" -Raw | ConvertFrom-Json
Add-Type -AssemblyName System.IO.Compression.FileSystem

foreach ($package in $lock.packages) {
    # Older locally generated manifests also listed an external FFmpeg package.
    if ($package.name -eq 'FFmpeg and ffprobe essentials') { continue }
    $markers = switch ($package.name) {
        'AppleMusicDecrypt-Windows' { 'main.py'; '.venv\python.exe' }
        'wrapper-lite-qemu-windows-x86_64' { 'qemu\data.img'; 'qemu\lite-initramfs.cpio.gz'; 'qemu\bin\qemu-system-x86_64.exe' }
        default { throw "Unknown deployment package: $($package.name)" }
    }
    if (-not (Test-Path -LiteralPath $package.archive)) { throw "Archive missing: $($package.archive)" }
    $actual = (Get-FileHash -LiteralPath $package.archive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $package.sha256) { throw "Archive hash mismatch: $($package.name)" }
    $destination = [IO.Path]::GetFullPath($package.install)
    $allowedProject = [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\') + '\'
    if (-not $destination.StartsWith($allowedProject, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Install path is outside the authorised locations: $destination"
    }
    if (Test-Path -LiteralPath $destination) {
        $missing = @($markers | Where-Object { -not (Test-Path -LiteralPath (Join-Path $destination $_) -PathType Leaf) })
        if ($missing.Count -eq 0) { Write-Output "$($package.name) : using existing installation"; continue }
        throw "Incomplete installation. Inspect the existing folder before retrying: $destination"
    }
    $zip = [IO.Compression.ZipFile]::OpenRead($package.archive)
    try {
        $base = $destination.TrimEnd('\') + '\'
        $total = 0L
        foreach ($entry in $zip.Entries) {
            $target = [IO.Path]::GetFullPath((Join-Path $destination $entry.FullName))
            if (-not $target.StartsWith($base, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Unsafe archive path in $($package.name)"
            }
            $unixType = ($entry.ExternalAttributes -shr 16) -band 0xF000
            if ($unixType -eq 0xA000) { throw "Archive symlink requires review: $($entry.FullName)" }
            $total += $entry.Length
        }
        if ($total -gt 8GB) { throw "Unexpected unpacked size: $($package.name)" }
        Write-Output "$($package.name) : $($zip.Entries.Count) entries, $([math]::Round($total/1MB,1)) MiB unpacked"
    } finally { $zip.Dispose() }
    $parent = Split-Path -Parent $destination
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    $unpacking = Join-Path $parent ('.unpack-' + [guid]::NewGuid().ToString('N'))
    try {
        [IO.Compression.ZipFile]::ExtractToDirectory($package.archive, $unpacking)
        foreach ($marker in $markers) {
            if (-not (Test-Path -LiteralPath (Join-Path $unpacking $marker) -PathType Leaf)) { throw "Missing $marker in package" }
        }
        [IO.Directory]::Move($unpacking, $destination)
    } finally {
        if (Test-Path -LiteralPath $unpacking) {
            $resolved = (Resolve-Path -LiteralPath $unpacking).Path
            if ($resolved -ne $unpacking -or -not $resolved.StartsWith($allowedProject, [StringComparison]::OrdinalIgnoreCase)) { throw "Unexpected extraction directory" }
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
    Write-Output "$($package.name) : extracted to $destination"
}

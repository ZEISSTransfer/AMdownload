$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\DeploymentPackages.ps1"

$importCheck = @'
import importlib

modules = (
    'temari', 'httpx', 'pydantic', 'textual', 'lxml.etree', 'pywidevine',
    'pyplayready', 'construct', 'mutagen', 'Crypto', 'loguru', 'm3u8',
    'creart', 'bs4', 'regex', 'tenacity', 'tabulate', 'async_lru', 'src.config',
)
for module in modules:
    print('Importing ' + module, flush=True)
    importlib.import_module(module)
'@

function Invoke-AppleMusicDecryptPython {
    param([string]$Directory, [string]$Step, [string]$LogFile, [string[]]$Arguments)

    $environment = @{
        TEMP = "$ProjectRoot\tmp"
        TMP = "$ProjectRoot\tmp"
        TMPDIR = "$ProjectRoot\tmp"
        PIP_CACHE_DIR = "$ProjectRoot\cache\pip"
        XDG_CACHE_HOME = "$ProjectRoot\cache"
        PYTHONNOUSERSITE = '1'
        PYTHONUTF8 = '1'
        PYTHONDONTWRITEBYTECODE = '1'
        PYTHONPATH = $null
        PYTHONHOME = $null
        PYTHONUSERBASE = $null
        VIRTUAL_ENV = $null
        PIP_REQUIRE_VIRTUALENV = $null
    }
    [IO.Directory]::CreateDirectory($environment.TEMP) | Out-Null
    [IO.Directory]::CreateDirectory($environment.PIP_CACHE_DIR) | Out-Null
    $previousEnvironment = @{}
    foreach ($key in $environment.Keys) { $previousEnvironment[$key] = [Environment]::GetEnvironmentVariable($key) }
    $previousEncoding = [Console]::OutputEncoding
    $python = Join-Path $Directory '.venv\python.exe'
    Add-Content -LiteralPath $LogFile -Encoding UTF8 -Value @('', "[$Step] $Directory")
    Write-Output "AppleMusicDecrypt: $Step (log: $LogFile)"

    $exitCode = $null
    Push-Location -LiteralPath $Directory
    try {
        foreach ($key in $environment.Keys) { [Environment]::SetEnvironmentVariable($key, $environment[$key]) }
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        # PowerShell 5.1 represents native stderr as error records when redirected.
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = $null
        $output = & $python -s -B @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } catch {
        $output = $_
    } finally {
        $ErrorActionPreference = 'Stop'
        [Console]::OutputEncoding = $previousEncoding
        foreach ($key in $environment.Keys) { [Environment]::SetEnvironmentVariable($key, $previousEnvironment[$key]) }
        Pop-Location
    }

    if ($null -ne $output) {
        $output | ForEach-Object { [string]$_ } | Add-Content -LiteralPath $LogFile -Encoding UTF8
    }
    Add-Content -LiteralPath $LogFile -Encoding UTF8 -Value "Exit code: $exitCode"
    if ($exitCode -ne 0) {
        $status = "exit code $exitCode"
        if ($null -eq $exitCode) { $status = 'no exit code (process could not start)' }
        $tail = (Get-Content -LiteralPath $LogFile -Encoding UTF8 -Tail 30) -join [Environment]::NewLine
        throw "AppleMusicDecrypt $Step failed ($status). Log: '$LogFile'$([Environment]::NewLine)$tail"
    }
}

$lockFile = "$ProjectRoot\reports\versions.lock.json"
if (-not (Test-Path -LiteralPath $lockFile -PathType Leaf)) {
    throw "Deployment lock missing at '$lockFile'. Run Get-DeploymentPackages.ps1 first."
}
$lock = Get-Content -LiteralPath $lockFile -Raw | ConvertFrom-Json
# Take verification pins from the script so the generated report cannot override them.
$installations = switch ($lock.schema) {
    1 {
        foreach ($entry in $lock.packages) {
            $pin = switch ($entry.name) {
                'AppleMusicDecrypt-Windows' { $LegacyPackage }
                'wrapper-lite-qemu-windows-x86_64' { $WrapperPackage }
                'FFmpeg and ffprobe essentials' { $null }
                default { throw "Unknown deployment package: $($entry.name)" }
            }
            if ($pin) {
                [pscustomobject]@{ name = $pin.name; sha256 = $pin.sha256; archive = $entry.archive; install = $entry.install; prefix = $null }
            }
        }
    }
    2 {
        switch ($lock.applemusicdecrypt.mode) {
            'Source' { $SourcePackage }
            'Legacy' { $LegacyPackage }
            default { throw "Unknown AppleMusicDecrypt mode in '$lockFile'. Run Get-DeploymentPackages.ps1 again." }
        }
        $WrapperPackage
    }
    default { throw "Unknown deployment lock schema in '$lockFile'. Run Get-DeploymentPackages.ps1 again." }
}

$allowedProject = [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\') + '\'
foreach ($package in $installations) {
    $destination = [IO.Path]::GetFullPath($package.install)
    if (-not $destination.StartsWith($allowedProject, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Install path is outside the authorised locations: $destination"
    }
    $isSource = $package.name -eq $SourcePackage.name
    $isDownloader = $isSource -or $package.name -eq $LegacyPackage.name
    $markers = if ($isDownloader) { 'main.py', '.venv\python.exe' }
    else { 'qemu\data.img', 'qemu\lite-initramfs.cpio.gz', 'qemu\bin\qemu-system-x86_64.exe' }

    $logFile = $null
    if ($isDownloader) {
        [IO.Directory]::CreateDirectory("$ProjectRoot\logs") | Out-Null
        $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffffffZ')
        $logFile = "$ProjectRoot\logs\setup-applemusicdecrypt-$stamp.log"
    }
    if (Test-Path -LiteralPath $destination) {
        $helpText = "Inspect or move/remove '$destination' before retrying setup."
        $missing = @($markers | Where-Object { -not (Test-Path -LiteralPath (Join-Path $destination $_) -PathType Leaf) })
        if ($missing.Count) { throw "Incomplete $($package.name) installation. Missing: $($missing -join ', '). $helpText" }
        if ($isDownloader) {
            try {
                Invoke-AppleMusicDecryptPython -Directory $destination -Step 'core dependency imports' -LogFile $logFile -Arguments @('-c', $importCheck)
            } catch {
                throw "$($_.Exception.Message)$([Environment]::NewLine)$helpText"
            }
        }
        Write-Output "$($package.name): using existing installation"
        continue
    }

    $parent = Split-Path -Parent $destination
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    $unpacking = Join-Path $parent ('.unpack-' + [guid]::NewGuid().ToString('N'))
    try {
        if ($isSource) {
            Assert-DeploymentHash 'AppleMusicDecrypt requirements lock' $RequirementsLock.path $RequirementsLock.sha256
            Read-VerifiedSourceArchive -Path $package.archive -Destination $unpacking
            Expand-VerifiedBinaryArchive -Package $PythonPackage -Destination (Join-Path $unpacking '.venv') -SizeLimit 512MB
        } else {
            Expand-VerifiedBinaryArchive -Package $package -Destination $unpacking
        }
        foreach ($marker in $markers) {
            if (-not (Test-Path -LiteralPath (Join-Path $unpacking $marker) -PathType Leaf)) {
                throw "Missing '$marker' in $($package.name) installation staged at '$unpacking'"
            }
        }
        if ($isSource) {
            # Reinstall the locked wheels even when a matching version ships with WinPython.
            $installArgs = @(
                '-m', 'pip', 'install', '--no-deps', '--require-hashes', '--no-build-isolation',
                '--no-user', '--disable-pip-version-check', '--force-reinstall',
                '--cache-dir', "$ProjectRoot\cache\pip", '-r', $RequirementsLock.path
            )
            Invoke-AppleMusicDecryptPython -Directory $unpacking -Step 'pip install' -LogFile $logFile -Arguments $installArgs
            Invoke-AppleMusicDecryptPython -Directory $unpacking -Step 'pip check' -LogFile $logFile -Arguments @('-m', 'pip', 'check')
        }
        if ($isDownloader) {
            Invoke-AppleMusicDecryptPython -Directory $unpacking -Step 'core dependency imports' -LogFile $logFile -Arguments @('-c', $importCheck)
        }
        if ($isSource) {
            [ordered]@{
                mode = 'Source'
                commit = $SourcePackage.commit
                python_package = $PythonPackage.name
                python_sha256 = $PythonPackage.sha256
                requirements_sha256 = $RequirementsLock.sha256
                installed_at_utc = [DateTime]::UtcNow.ToString('o')
            } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $unpacking '.amdownload-install.json') -Encoding UTF8
        }
        [IO.Directory]::Move($unpacking, $destination)
    } finally {
        if (Test-Path -LiteralPath $unpacking) {
            $resolved = (Resolve-Path -LiteralPath $unpacking).Path
            if ($resolved -ne $unpacking -or -not $resolved.StartsWith($allowedProject, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Unexpected extraction directory: $resolved"
            }
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
    Write-Output "$($package.name): extracted to $destination"
}
if ($lock.cli_ui_sha256) {
    if ($lock.cli_ui_sha256 -ne $UiLockHash) { throw 'Refresh the CLI UI deployment lock.' }
    & "$PSScriptRoot\Install-CliUI.ps1"
}

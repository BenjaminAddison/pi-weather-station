<#
WeatherPi: put an update on the WeatherPi's SD card, or undo that (D32).
Started by "Install WeatherPi update.bat" / "Undo WeatherPi update.bat"; the owner never runs
this directly. Docs: docs/updating-from-the-sd-card.md.

What it does to the card's boot partition (the FAT32 part Windows shows):
  1. copies the "weatherpi-update" folder next to this script onto the card and checks every
     file against SHA256SUMS;
  2. keeps cmdline.txt byte for byte as cmdline.txt.weatherpi-backup;
  3. edits the existing cmdline.txt line for one update start, exactly like weatherpi.bootupdate
     on the Pi: first line only, BOM and CR dropped, overlayroot= removed (writable root, as in
     maintenance mode), old systemd.run*/systemd.unit= removed, the update arguments added at
     the end; written as one line, UTF-8 without BOM, LF.
Every write to the card is temp file -> flush -> rename (Write-Durable), never in place.
The Pi (start.sh) puts the backup back as the first thing it does in the update start.

Keep this file ASCII-only: Windows PowerShell 5.1 reads a BOM-less script as ANSI.

Tests: -TransformFile IN -TransformOut OUT writes the armed form of IN (nothing else).
#>
[CmdletBinding()]
param(
    [switch]$Undo,
    [string]$Drive,
    [string]$TransformFile,
    [string]$TransformOut
)
$ErrorActionPreference = 'Stop'

$UpdateDirName = 'weatherpi-update'
$BackupName = 'cmdline.txt.weatherpi-backup'
$LogName = 'weatherpi-update-log.txt'
$OnPi = '/boot/firmware'
# Added at the end of the line; the plain form Raspberry Pi Imager uses. start.sh puts the
# backup back first, then runs update.sh. Same as RUN_ARGS in pi/weatherpi/bootupdate.py.
$RunArgs = @(
    "systemd.run=$OnPi/$UpdateDirName/start.sh",
    'systemd.run_success_action=reboot',
    'systemd.run_failure_action=reboot',
    'systemd.unit=kernel-command-line.target'
)
$DropPrefixes = @('overlayroot=', 'systemd.run=', 'systemd.run_success_action=',
    'systemd.run_failure_action=', 'systemd.unit=')
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$Utf8Strict = New-Object System.Text.UTF8Encoding($false, $true)

# ---------------------------------------------------------------- cmdline.txt rules

function Get-CmdlineArgs([byte[]]$Bytes) {
    $start = 0
    if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) {
        $start = 3
    }
    try { $text = $Utf8Strict.GetString($Bytes, $start, $Bytes.Length - $start) }
    catch { throw "cmdline.txt isn't text" }
    $line = (($text -split "`n", 2)[0]) -replace "`r", ''
    $parts = @([regex]::Matches($line, '(?:[^\s"]+|"[^"]*")+') | ForEach-Object { $_.Value })
    $hasRoot = @($parts | Where-Object { $_.StartsWith('root=', [StringComparison]::Ordinal) })
    if ($hasRoot.Count -eq 0) { throw 'cmdline.txt has no root= argument' }
    return , $parts
}

function Test-Dropped([string]$Arg) {
    foreach ($p in $DropPrefixes) { if ($Arg.StartsWith($p, [StringComparison]::Ordinal)) { return $true } }
    return $false
}

function Get-ArmedCmdline([byte[]]$Bytes) {
    $all = Get-CmdlineArgs $Bytes  # assign first: piping the call would pass the array as one item
    $kept = @($all | Where-Object { -not (Test-Dropped $_) })
    $line = (($kept + $RunArgs) -join ' ') + "`n"
    return , $Utf8NoBom.GetBytes($line)
}

function Test-Armed([byte[]]$Bytes) {
    try { return (Get-CmdlineArgs $Bytes) -ccontains $RunArgs[0] } catch { return $false }
}

if ($TransformFile) {
    try {
        $armed = Get-ArmedCmdline ([IO.File]::ReadAllBytes($TransformFile))
        [IO.File]::WriteAllBytes($TransformOut, $armed)
        exit 0
    } catch {
        [Console]::Error.WriteLine("not armed: $($_.Exception.Message)")
        exit 1
    }
}

# ---------------------------------------------------------------- helpers

function Say([string]$Text = '') { Write-Host $Text }
function Stop-WithMessage([string]$Text) {
    Say ''
    Write-Host $Text -ForegroundColor Red
    exit 1
}

$MoveFileExReady = $false
try {
    Add-Type -Namespace WeatherPi -Name NativeFile -MemberDefinition @'
[DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
public static extern bool MoveFileEx(string existingName, string newName, int flags);
'@
    $MoveFileExReady = $true
} catch { }

function Write-Durable([string]$Path, [byte[]]$Bytes) {
    # Temp file -> flush to the card -> rename over the target -> flushed. If the card is pulled
    # or the PC loses power part way, the target is the old file or the new one, never a
    # truncated one (FAT has no journal; the rename only rewrites the directory entry).
    $tmp = "$Path.weatherpi-tmp"
    $fs = New-Object IO.FileStream($tmp, [IO.FileMode]::Create, [IO.FileAccess]::Write,
        [IO.FileShare]::None, 4096, [IO.FileOptions]::WriteThrough)
    try { $fs.Write($Bytes, 0, $Bytes.Length); $fs.Flush($true) } finally { $fs.Close() }
    if ($MoveFileExReady) {
        # MOVEFILE_REPLACE_EXISTING (1) | MOVEFILE_WRITE_THROUGH (8): returns once it's on the card
        if (-not [WeatherPi.NativeFile]::MoveFileEx($tmp, $Path, 9)) {
            throw "couldn't replace $Path (error $([Runtime.InteropServices.Marshal]::GetLastWin32Error()))"
        }
    } elseif (Test-Path -LiteralPath $Path) {
        [IO.File]::Replace($tmp, $Path, $null)
    } else {
        [IO.File]::Move($tmp, $Path)
    }
}

function Get-Sha256([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $fs = [IO.File]::OpenRead($Path)
    try { return (-join ($sha.ComputeHash($fs) | ForEach-Object { $_.ToString('x2') })) }
    finally { $fs.Close(); $sha.Dispose() }
}

function Test-UpdateFolder([string]$Dir) {
    # Files listed in SHA256SUMS that are missing or different (empty = all good).
    $bad = @()
    $sums = Join-Path $Dir 'SHA256SUMS'
    if (-not (Test-Path -LiteralPath $sums)) { return , @('SHA256SUMS') }
    foreach ($line in [IO.File]::ReadAllLines($sums)) {
        if (-not $line.Trim()) { continue }
        $i = $line.IndexOf('  ')
        $want = $line.Substring(0, $i).Trim().ToLowerInvariant()
        $rel = $line.Substring($i + 2)
        $file = Join-Path $Dir ($rel -replace '/', '\')
        if (-not (Test-Path -LiteralPath $file) -or (Get-Sha256 $file) -ne $want) { $bad += $rel }
    }
    return , $bad
}

function Read-Manifest([string]$Dir) {
    $m = @{}
    $path = Join-Path $Dir 'manifest.env'
    if (Test-Path -LiteralPath $path) {
        foreach ($line in [IO.File]::ReadAllLines($path)) {
            $i = $line.IndexOf('=')
            if ($i -gt 0) { $m[$line.Substring(0, $i).Trim()] = $line.Substring($i + 1).Trim() }
        }
    }
    return $m
}

function Read-State([string]$CardDir) {
    # weatherpi-update\STATE on the card: "<status> <update id> <time>", written by the Pi.
    $path = Join-Path $CardDir 'STATE'
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $parts = ([IO.File]::ReadAllText($path).Trim() -split '\s+')
    return [pscustomobject]@{ Status = $parts[0]; Id = $(if ($parts.Count -gt 1) { $parts[1] } else { '' }) }
}

function Find-Card {
    $disks = @(Get-CimInstance Win32_LogicalDisk | Where-Object { $_.Size -gt 0 })
    if ($Drive) { $disks = @($disks | Where-Object { $_.DeviceID -eq $Drive.TrimEnd('\').ToUpper() }) }
    $pi = @(); $weatherpi = @()
    foreach ($d in $disks) {
        $root = $d.DeviceID + '\'
        $cfg = Join-Path $root 'config.txt'
        if (-not ((Test-Path -LiteralPath (Join-Path $root 'cmdline.txt')) -and (Test-Path -LiteralPath $cfg))) { continue }
        $pi += $d
        $text = ''
        try { $text = [IO.File]::ReadAllText($cfg) } catch { }
        if ($text -match '(?m)^\s*dtoverlay=w1-gpio,gpiopin=9') { $weatherpi += $d }
    }
    if ($weatherpi.Count -eq 0) {
        if ($pi.Count -gt 0) {
            Stop-WithMessage ("The card in drive $($pi[0].DeviceID) is a Raspberry Pi card, but not a WeatherPi one. " +
                'Please use the card from the WeatherPi.')
        }
        Stop-WithMessage ("No WeatherPi SD card found. Put the WeatherPi's card in the adapter, plug it in, " +
            'wait until it appears in File Explorer, then run this again.')
    }
    if ($weatherpi.Count -eq 1) { return $weatherpi[0].DeviceID }
    Say 'More than one WeatherPi card is plugged in:'
    foreach ($d in $weatherpi) { Say "  $($d.DeviceID)  $($d.VolumeName)" }
    $answer = (Read-Host 'Type the drive letter of the card to use (for example E)').Trim().TrimEnd(':').ToUpper()
    $pick = @($weatherpi | Where-Object { $_.DeviceID -eq "${answer}:" })
    if ($pick.Count -ne 1) { Stop-WithMessage 'That is not one of the drives above. Nothing was changed.' }
    return $pick[0].DeviceID
}

function Copy-LogToDesktop([string]$Card) {
    $log = Join-Path $Card $LogName
    if (-not (Test-Path -LiteralPath $log)) { return $null }
    $dest = Join-Path ([Environment]::GetFolderPath('Desktop')) ("WeatherPi update log " + (Get-Date -Format 'yyyy-MM-dd HH-mm') + '.txt')
    Copy-Item -LiteralPath $log -Destination $dest
    return $dest
}

function Show-Eject([string]$Card) {
    try { Write-VolumeCache -DriveLetter $Card.TrimEnd(':') -ErrorAction Stop } catch { }
    Say ''
    Say "Now remove the card safely (drive $Card):"
    Say "  1. Open File Explorer and click 'This PC'."
    Say "  2. Right-click the card's drive ($Card) and choose 'Eject'."
    Say "  3. Wait for 'Safe to Remove Hardware' (or until the drive disappears),"
    Say '     then unplug the adapter and take the card out.'
}

# ---------------------------------------------------------------- undo

$card = $null
if ($Undo) {
    Say 'WeatherPi: undo a prepared update'
    Say '================================='
    $card = Find-Card
    $root = $card + '\'
    $cmdline = Join-Path $root 'cmdline.txt'
    $backup = Join-Path $root $BackupName
    if (-not (Test-Path -LiteralPath $backup)) {
        if (Test-Armed ([IO.File]::ReadAllBytes($cmdline))) {
            Stop-WithMessage 'This card is prepared for an update, but its backup is missing. Please contact the person who sent you the update.'
        }
        Say 'This card is not prepared for an update. Nothing to undo.'
        exit 0
    }
    $orig = [IO.File]::ReadAllBytes($backup)
    try { $null = Get-CmdlineArgs $orig } catch { Stop-WithMessage "The backup of cmdline.txt looks wrong ($($_.Exception.Message)). Nothing was changed." }
    if (Test-Armed $orig) { Stop-WithMessage 'The backup of cmdline.txt is itself an update file. Nothing was changed.' }
    Write-Durable $cmdline $orig
    $cardDir = Join-Path $root $UpdateDirName
    $m = Read-Manifest $cardDir
    if (Test-Path -LiteralPath $cardDir) {
        # so the WeatherPi doesn't start this update by itself either
        Write-Durable (Join-Path $cardDir 'STATE') ($Utf8NoBom.GetBytes("cancelled $($m['WEATHERPI_UPDATE_ID']) $((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))`n"))
    }
    Say ''
    Write-Host "Done: cmdline.txt on $card is back as it was. The WeatherPi will start normally." -ForegroundColor Green
    Show-Eject $card
    exit 0
}

# ---------------------------------------------------------------- install

Say 'WeatherPi: put an update on the SD card'
Say '======================================='
$src = Join-Path $PSScriptRoot $UpdateDirName
if (-not (Test-Path -LiteralPath (Join-Path $src 'update.sh'))) {
    Stop-WithMessage ("The update files aren't next to this script. If you opened the .zip file, first " +
        "right-click it, choose 'Extract All...', then run the .bat from the extracted folder.")
}
$manifest = Read-Manifest $src
$version = $manifest['WEATHERPI_UPDATE_VERSION']
$id = $manifest['WEATHERPI_UPDATE_ID']
if (-not $version -or -not $id) { Stop-WithMessage 'The update files are incomplete (manifest.env). Please download the update again.' }
$bad = Test-UpdateFolder $src
if ($bad.Count) { Stop-WithMessage "The update files are damaged ($($bad[0])). Please download the update again." }
Say "Update: WeatherPi software $version"

$card = Find-Card
$root = $card + '\'
$cmdline = Join-Path $root 'cmdline.txt'
$backup = Join-Path $root $BackupName
$cardDir = Join-Path $root $UpdateDirName
Say "WeatherPi card: drive $card"

# Has this card been in the WeatherPi with this update already?
$state = Read-State $cardDir
if ($state -and $state.Id -eq $id -and $state.Status -in @('done', 'failed', 'started')) {
    $copied = Copy-LogToDesktop $card
    Say ''
    switch ($state.Status) {
        'done' { Write-Host "This card has been updated to $version already. All done." -ForegroundColor Green }
        'failed' { Write-Host 'The WeatherPi tried this update, but it did not work. Please send weatherpi-update-log.txt from the card to whoever looks after your WeatherPi: it says whether the WeatherPi still has its old software or has the new software that failed its checks.' -ForegroundColor Yellow }
        'started' { Write-Host 'The WeatherPi started this update but did not finish it (perhaps the power went off).' -ForegroundColor Yellow }
    }
    if ($copied) { Say "The update report is on your Desktop: $(Split-Path $copied -Leaf)"; Say 'Please email it to the person who sent you the update.' }
    if ($state.Status -ne 'started') { Show-Eject $card; exit 0 }
    $again = Read-Host 'Prepare the card to try the update again? Type Y and press Enter (anything else: no)'
    if ($again.Trim().ToUpper() -ne 'Y') { Show-Eject $card; exit 0 }
}

$current = [IO.File]::ReadAllBytes($cmdline)
$alreadyArmed = Test-Armed $current
if ($alreadyArmed) {
    if (-not (Test-Path -LiteralPath $backup)) {
        Stop-WithMessage 'This card is prepared for an update, but its backup is missing. Please contact the person who sent you the update.'
    }
    $original = [IO.File]::ReadAllBytes($backup)
} else {
    $original = $current
}
try { $armed = Get-ArmedCmdline $original }
catch { Stop-WithMessage "cmdline.txt on the card looks wrong ($($_.Exception.Message)). Nothing was changed. Please contact the person who sent you the update." }

$need = (Get-ChildItem -LiteralPath $src -Recurse -File | Measure-Object -Sum Length).Sum + 1MB
$free = (Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$card'").FreeSpace
if ($free -lt $need * 2) { Stop-WithMessage "There isn't enough free space on the card's drive $card. Nothing was changed." }

Say 'Copying the update to the card...'
$tmp = Join-Path $root ($UpdateDirName + '.new')
if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
Copy-Item -LiteralPath $src -Destination $tmp -Recurse
$bad = Test-UpdateFolder $tmp
if ($bad.Count) {
    Remove-Item -LiteralPath $tmp -Recurse -Force
    Stop-WithMessage "Copying to the card went wrong ($($bad[0])). Nothing was changed. Try another USB port, or the card may be failing."
}
if (Test-Path -LiteralPath $cardDir) { Remove-Item -LiteralPath $cardDir -Recurse -Force }
Rename-Item -LiteralPath $tmp -NewName $UpdateDirName

Say 'Preparing the WeatherPi to install it on its next start...'
if (-not $alreadyArmed) { Write-Durable $backup $original }
$check = [IO.File]::ReadAllBytes($backup)
if ([Convert]::ToBase64String($check) -ne [Convert]::ToBase64String($original)) {
    Stop-WithMessage 'Saving the backup of cmdline.txt failed. cmdline.txt was not changed.'
}
Write-Durable $cmdline $armed
$written = [IO.File]::ReadAllBytes($cmdline)
$ok = ([Convert]::ToBase64String($written) -eq [Convert]::ToBase64String($armed)) -and (Test-Armed $written)
if (-not $ok) {
    Write-Durable $cmdline $original
    Stop-WithMessage 'Writing cmdline.txt failed; it was put back as it was. Nothing else needs doing.'
}

Say ''
Write-Host "Done: the update ($version) is on the card." -ForegroundColor Green
Show-Eject $card
Say ''
Say "Then follow the rest of 'How to update your WeatherPi.txt'."
exit 0

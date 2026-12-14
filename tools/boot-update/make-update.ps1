<#
Build the owner's update package (D32): dist\WeatherPi-update-<version>.zip

    powershell -ExecutionPolicy Bypass -File tools\boot-update\make-update.ps1
    powershell -ExecutionPolicy Bypass -File tools\boot-update\make-update.ps1 -TzIfUtc ''

The zip holds, in a folder "WeatherPi update <version>":
    Install WeatherPi update.bat         what the owner double-clicks
    Undo WeatherPi update.bat            only if you ask them to
    How to update your WeatherPi.txt     the owner's instructions
    files\weatherpi-update-card.ps1      run by the .bat files
    files\weatherpi-update\              copied onto the card's boot partition:
        update.sh, manifest.env, SHA256SUMS, README.txt, payload\pi\... (this repo's pi/)

-TzIfUtc (default Africa/Johannesburg): if the Pi's time zone turns out to be UTC, the update
sets it to this. '' leaves the time zone alone.
-TestFailAt checks|install|verify: a DRY-RUN package (named ...-TEST-fail-<step>.zip) whose
update.sh fails on purpose at that step (install: after install.sh has run). Never send one.
-SigningKey (default $env:WEATHERPI_SIGNING_KEY, else %USERPROFILE%\.ssh\weatherpi-update-signing):
the key that signs manifest.env as manifest.env.sig (ssh-keygen -Y sign, namespace
weatherpi-update), so the package can also be installed over the network (D35). If the key is
loaded in ssh-agent (ssh-add), it signs through the agent with no prompt; otherwise it asks for
the key's passphrase. The signature is then checked against pi\weatherpi\agent\update-signers,
the keys the WeatherPi will trust. Without the key the package is built UNSIGNED: it can still
go on the SD card, but a WeatherPi refuses it over the network. -Unsigned skips signing.
Dry-run every package on the test Pi first: docs/updating-from-the-sd-card.md.
Keep this file ASCII-only (Windows PowerShell 5.1).
#>
[CmdletBinding()]
param(
    [string]$TzIfUtc = 'Africa/Johannesburg',
    [ValidateSet('', 'checks', 'install', 'verify')]
    [string]$TestFailAt = '',
    [string]$OutDir,
    [string]$SigningKey = $(if ($env:WEATHERPI_SIGNING_KEY) { $env:WEATHERPI_SIGNING_KEY } else { Join-Path $env:USERPROFILE '.ssh\weatherpi-update-signing' }),
    [switch]$Unsigned,
    [string]$Signers  # tests only: the trusted-keys file to check against (default: the Pi's)
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $OutDir) { $OutDir = Join-Path $repo 'dist' }
$OutDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir).TrimEnd('\', '/')
$utf8 = New-Object System.Text.UTF8Encoding($false)

$init = Get-Content -Raw (Join-Path $repo 'pi\weatherpi\__init__.py')
if ($init -notmatch '__version__\s*=\s*"([^"]+)"') { throw 'no __version__ in pi/weatherpi/__init__.py' }
$version = $Matches[1]
if ($version -match 'dev') { Write-Warning "version $version is a dev version" }

Push-Location $repo
try {
    $files = @(git ls-files --cached --others --exclude-standard -- pi |
        Where-Object { $_ -notmatch '^pi/(tests/|conftest\.py$|requirements-dev\.txt$)' -and $_ -notmatch '__pycache__' } |
        Sort-Object -Unique)
    $dirty = @(git status --porcelain -- pi)
    $commit = (git rev-parse --short HEAD).Trim()
} finally { Pop-Location }
if ($dirty.Count) {
    Write-Warning 'pi/ has uncommitted changes; they are included. Commit before building a release.'
    $commit += '-dirty'
}

$name = "WeatherPi update $version"
if ($TestFailAt) { $name += " - TEST fail at $TestFailAt" }  # never mistaken for a real one
$stage = Join-Path $OutDir $name
if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
$upd = Join-Path $stage 'files\weatherpi-update'
New-Item -ItemType Directory -Force -Path (Join-Path $upd 'payload') | Out-Null

# The Pi side must be LF-only: a CR breaks bash, systemd units and nft on the Pi.
$textExt = '\.(sh|py|service|timer|conf|nft|yaml|yml|sql|html|md|txt)$'
foreach ($f in $files) {
    $src = Join-Path $repo ($f -replace '/', '\')
    if (-not (Test-Path -LiteralPath $src -PathType Leaf)) { continue }  # deleted in the work tree
    $bytes = [IO.File]::ReadAllBytes($src)
    if ($f -match $textExt -and ([Array]::IndexOf($bytes, [byte]13) -ge 0)) { throw "CR in $f (must be LF)" }
    $dest = Join-Path $upd ('payload\' + ($f -replace '/', '\'))
    New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
    [IO.File]::WriteAllBytes($dest, $bytes)
}
foreach ($runnerName in @('update.sh', 'start.sh')) {  # start.sh: the fallback entry (D32)
    $runner = [IO.File]::ReadAllBytes((Join-Path $repo "pi\bootupdate\$runnerName"))
    if ([Array]::IndexOf($runner, [byte]13) -ge 0) { throw "CR in pi/bootupdate/$runnerName" }
    [IO.File]::WriteAllBytes((Join-Path $upd $runnerName), $runner)
}

$readme = @"
WeatherPi update $version

Please don't change, move or delete anything in this folder while the update is on the card.
The WeatherPi installs it by itself the next time it starts, then writes
weatherpi-update-log.txt next to this folder. Instructions: "How to update your WeatherPi.txt".
"@
[IO.File]::WriteAllText((Join-Path $upd 'README.txt'), ($readme -replace "`r`n", "`n") + "`n", $utf8)

# SHA256SUMS (sha256sum -c format, LF) over everything except itself and manifest.env.
$sha = [Security.Cryptography.SHA256]::Create()
$lines = foreach ($file in (Get-ChildItem -LiteralPath $upd -Recurse -File | Sort-Object FullName)) {
    $rel = $file.FullName.Substring($upd.Length + 1) -replace '\\', '/'
    if ($rel -in @('SHA256SUMS', 'manifest.env', 'manifest.env.sig')) { continue }
    $hash = -join ($sha.ComputeHash([IO.File]::ReadAllBytes($file.FullName)) | ForEach-Object { $_.ToString('x2') })
    "$hash  $rel"
}
$sumsText = ($lines -join "`n") + "`n"
$sumsBytes = $utf8.GetBytes($sumsText)
[IO.File]::WriteAllBytes((Join-Path $upd 'SHA256SUMS'), $sumsBytes)
$sumsHash = -join ($sha.ComputeHash($sumsBytes) | ForEach-Object { $_.ToString('x2') })
$built = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
# The id names this build, not just its files: a dry-run package (-TestFailAt) or a different
# -TzIfUtc from the same tree must not share an id with the normal one, or the WeatherPi and
# the card script treat the second as "already tried" and skip it.
$idSource = "$sumsHash`n$built`n$TzIfUtc`n$TestFailAt`n"
$id = (-join ($sha.ComputeHash($utf8.GetBytes($idSource)) | ForEach-Object { $_.ToString('x2') })).Substring(0, 16)

$manifest = "WEATHERPI_UPDATE_VERSION=$version`nWEATHERPI_UPDATE_ID=$id`nWEATHERPI_UPDATE_BUILT=$built`n" +
    "WEATHERPI_UPDATE_COMMIT=$commit`nWEATHERPI_UPDATE_TZ_IF_UTC=$TzIfUtc`n" +
    "WEATHERPI_UPDATE_SUMS_SHA256=$sumsHash`n"  # D35: the signature on manifest.env covers every file
if ($TestFailAt) { $manifest += "WEATHERPI_UPDATE_TEST_FAIL=$TestFailAt`n" }
[IO.File]::WriteAllText((Join-Path $upd 'manifest.env'), $manifest, $utf8)

# D35: sign manifest.env, then check the signature against the keys the WeatherPi will trust.
$signed = $false
$manifestPath = Join-Path $upd 'manifest.env'
$signers = if ($Signers) { $Signers } else { Join-Path $repo 'pi\weatherpi\agent\update-signers' }
if ($Unsigned) {
    Write-Warning 'UNSIGNED package (-Unsigned): SD card only; a WeatherPi refuses it over the network.'
} elseif (-not (Test-Path -LiteralPath $SigningKey)) {
    Write-Warning "No signing key at $SigningKey. UNSIGNED package: SD card only; a WeatherPi refuses it over the network."
} else {
    # If the public half is loaded in ssh-agent, pass the .pub file so ssh-keygen signs via
    # the agent without prompting for the passphrase on every build.
    $keyForSign = $SigningKey
    $pubCandidate = if ($SigningKey.EndsWith('.pub')) { $SigningKey } else { "$SigningKey.pub" }
    $inAgent = $false
    if ((Test-Path -LiteralPath $pubCandidate) -and (Get-Command ssh-add -ErrorAction SilentlyContinue)) {
        $pubParts = ((Get-Content -LiteralPath $pubCandidate -Raw).Trim() -split '\s+')
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $agentKeys = @(& ssh-add -L 2>$null)
            $agentOk = ($LASTEXITCODE -eq 0)
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($agentOk -and $pubParts.Count -ge 2) {
            $needle = "$($pubParts[0]) $($pubParts[1])"
            if ($agentKeys | Where-Object { $p = ($_.Trim() -split '\s+'); $p.Count -ge 2 -and "$($p[0]) $($p[1])" -eq $needle }) {
                $keyForSign = $pubCandidate
                $inAgent = $true
            }
        }
    }
    if (-not $inAgent -and $SigningKey.EndsWith('.pub')) {
        $privCandidate = $SigningKey.Substring(0, $SigningKey.Length - 4)
        if (Test-Path -LiteralPath $privCandidate) { $keyForSign = $privCandidate }
    }
    $keygen = (Get-Command ssh-keygen -ErrorAction Stop).Source
    & $keygen -Y sign -f $keyForSign -n weatherpi-update $manifestPath
    if ($LASTEXITCODE -ne 0) { throw "ssh-keygen -Y sign failed ($LASTEXITCODE)" }
    # verify reads the signed data on stdin: cmd's < passes the file byte for byte (a
    # PowerShell 5.1 pipe would re-encode it)
    $sigPath = "$manifestPath.sig"
    cmd /c "`"$keygen`" -Y verify -f `"$signers`" -I weatherpi-update -n weatherpi-update -s `"$sigPath`" < `"$manifestPath`""
    if ($LASTEXITCODE -ne 0) {
        throw 'The signature does not verify against pi\weatherpi\agent\update-signers: add this key there (and ship it to the WeatherPi on the SD card) first.'
    }
    $signed = $true
}

$here = $PSScriptRoot
Copy-Item -LiteralPath (Join-Path $here 'weatherpi-update-card.ps1') -Destination (Join-Path $stage 'files')
foreach ($f in @('Install WeatherPi update.bat', 'Undo WeatherPi update.bat', 'How to update your WeatherPi.txt')) {
    Copy-Item -LiteralPath (Join-Path $here $f) -Destination $stage
}

$zipName = "WeatherPi-update-$version"
if ($TestFailAt) { $zipName += "-TEST-fail-$TestFailAt" }
$zip = Join-Path $OutDir "$zipName.zip"
if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
# ZipFile::CreateFromDirectory in Windows PowerShell 5.1 (.NET Framework) writes backslash
# entry names, which Linux keeps literal instead of treating as folders. Write "/" explicitly.
$archive = [IO.Compression.ZipFile]::Open($zip, [IO.Compression.ZipArchiveMode]::Create)
try {
    $base = Split-Path $stage -Leaf
    foreach ($file in (Get-ChildItem -LiteralPath $stage -Recurse -File | Sort-Object FullName)) {
        $rel = $file.FullName.Substring($stage.Length + 1) -replace '\\', '/'
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
            $archive, $file.FullName, "$base/$rel", [IO.Compression.CompressionLevel]::Optimal
        ) | Out-Null
    }
} finally {
    $archive.Dispose()
}
$zipHash = -join ($sha.ComputeHash([IO.File]::ReadAllBytes($zip)) | ForEach-Object { $_.ToString('x2') })
[IO.File]::WriteAllText("$zip.sha256", "$zipHash  $(Split-Path $zip -Leaf)`n", $utf8)

Write-Host "Built $zip"
Write-Host "  version $version, update id $id, commit $commit, $($lines.Count) files, time zone if UTC: '$TzIfUtc'"
if ($signed) { Write-Host '  signed: installs over the network as well as from the SD card' }
else { Write-Warning 'UNSIGNED: SD card only.' }
Write-Host '  Dry-run it on the test Pi before sending it (docs/updating-from-the-sd-card.md).'
if ($TestFailAt) { Write-Warning "TEST package: fails on purpose at '$TestFailAt'. Never send it to anyone." }

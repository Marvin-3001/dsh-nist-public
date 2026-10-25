# prepare-runtime.ps1 - build one NIST profile's runtime copy.
#
# The plugin never writes into the NIST installation: the automation puts its
# locator and result files in the *program* directory, so searches run inside a
# copy of that directory. The libraries are reached by the absolute path recorded in
# the copy's own nistms.INI, so no library content is copied or redistributed.
#
# One profile is one copy: the copy's nistms.ini is built from NIST's own
# settings_<TYPE>.INI and then normalized (Mode/Type, Automatic=1, Hits to Print,
# every non-empty Library_n slot = -Library). The pure text transform lives in
# python/nist_reader/profile_build.py so it can be tested without NIST.
#
# Usage:
#   .\tools\prepare-runtime.ps1 -Source D:\NIST -Profile ei -Library mainlib `
#       -Name ei-mainlib -Dest D:\NIST-runtime-ei -Hits 10
#
# The copy lands at "<Source>-runtime-<Name>" unless -Dest names another directory.
# The script prints the profiles: fragment to merge into the plugin config.
#
# Exit codes: 0 ok, 2 usage/precondition failure, 3 verification failure.
#
# ASCII only on purpose: Windows PowerShell reads a BOM-less .ps1 as ANSI, and
# non-ASCII text in this file would be mis-decoded on some hosts.

[CmdletBinding()]
param(
    # The installed NIST MS Search program directory (the folder holding nistms.exe).
    [Parameter(Mandatory = $true)][string]$Source,
    # Where to build the copy. Defaults to "<Source>-runtime-<Name>".
    [string]$Dest,
    # Which saved profile to activate: 'ei' (Mode=1/Type=1) or 'msms' (Mode=2/Type=6).
    [ValidateSet('ei', 'msms')][string]$Profile = 'ei',
    # The one library directory this profile searches (a directory name under
    # Library Directory, or a full path). Every non-empty Library_n slot is set to it.
    [Parameter(Mandatory = $true)][string]$Library,
    # Optional library family for auto selection: mainlib, hr, lr, apci.
    # EI defaults to mainlib; a Tandem profile should state hr/lr/apci.
    [string]$Family,
    # Profile key in the plugin config. Defaults to "<Profile>-<Library>".
    [string]$Name,
    # Hits the report may contain. NIST's profile default is 2.
    [int]$Hits = 10,
    # Library directories to verify. Defaults to the -Library directory itself.
    [string[]]$LibraryDirs,
    # Replace an existing copy, keeping the old one as <Dest>.bak-<timestamp>.
    [switch]$Force,
    # Print the planned changes; do not copy, verify, or write anything.
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

function Fail([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 2
}

function Info([string]$Message) { Write-Host "  $Message" }
function Step([string]$Message) { Write-Host ""; Write-Host $Message -ForegroundColor Cyan }

if (-not $Name) { $Name = "$Profile-$Library" }
if ($Name -match '[\r\n"]') { Fail '-Name must be a single line without double quotes (it is a YAML key).' }
if (-not $Family -and $Profile -eq 'ei') { $Family = 'mainlib' }
if ($Hits -lt 1) { Fail "-Hits must be at least 1." }

# --- preconditions ---------------------------------------------------------

Step '1. Checking the NIST installation and the requested library'
if (-not (Test-Path -LiteralPath $Source)) { Fail "-Source '$Source' does not exist." }
if (-not (Test-Path -LiteralPath (Join-Path $Source 'nistms.exe'))) {
    Fail "-Source '$Source' holds no nistms.exe, so it is not a NIST MS Search program directory."
}
if (Test-Path -LiteralPath (Join-Path $Source 'nistms$.exe')) {
    Info 'found nistms$.exe (a launcher; this plugin uses nistms.exe instead)'
}

$template = Join-Path $Source $(if ($Profile -eq 'ei') { 'settings_EI.INI' } else { 'settings_MSMS.INI' })
if (-not (Test-Path -LiteralPath $template)) {
    Fail "'$template' does not exist, so the '$Profile' profile cannot be built."
}
Info "template: $(Split-Path $template -Leaf)"

$rootLine = Select-String -LiteralPath $template -Pattern '^\s*Library Directory\s*=' | Select-Object -First 1
if (-not $rootLine) { Fail "'$template' has no [MAIN] Library Directory, so the library path is unknown." }
$libraryRoot = ($rootLine.Line -replace '^\s*Library Directory\s*=\s*', '').Trim().TrimEnd('\')
if (-not $libraryRoot) { Fail "'$template' has an empty Library Directory." }

$libraryPath = if (Test-Path -LiteralPath $Library) {
    (Resolve-Path -LiteralPath $Library).Path
} else {
    Join-Path $libraryRoot $Library
}
if (-not (Test-Path -LiteralPath $libraryPath)) {
    Fail "library '$Library' does not exist (looked at '$libraryPath')."
}
if (-not (Test-Path -LiteralPath (Join-Path $libraryPath 'LIBSIGN.MSD'))) {
    Fail "'$libraryPath' holds no LIBSIGN.MSD, so it is not a NIST library directory."
}
Info "library: $libraryPath"

if ($LibraryDirs) {
    $verifiedLibraries = @()
    foreach ($candidate in $LibraryDirs) {
        if (-not (Test-Path -LiteralPath $candidate)) { Fail "library directory '$candidate' does not exist." }
        if (-not (Test-Path -LiteralPath (Join-Path $candidate 'LIBSIGN.MSD'))) {
            Fail "library directory '$candidate' holds no LIBSIGN.MSD, so it is not a NIST library."
        }
        $verifiedLibraries += Get-Item -LiteralPath $candidate
    }
} else {
    $verifiedLibraries = @(Get-Item -LiteralPath $libraryPath)
}
if (-not $Family) {
    Write-Host "WARNING: -Family was not given; auto selection cannot distinguish Tandem hr/lr/apci." -ForegroundColor Yellow
    Info 'set -Family hr|lr|apci for a Tandem profile, or add libraryFamily by hand.'
}

if (-not $Dest) { $Dest = "$Source-runtime-$Name" }
$sourceFull = [IO.Path]::GetFullPath($Source).TrimEnd('\')
$destFull = [IO.Path]::GetFullPath($Dest).TrimEnd('\')
if ($destFull.Equals($sourceFull, [StringComparison]::OrdinalIgnoreCase)) {
    Fail '-Dest must not be the NIST installation itself.'
}
if ($destFull.StartsWith($sourceFull + '\', [StringComparison]::OrdinalIgnoreCase)) {
    Fail '-Dest must not be inside the NIST installation; the installation is read-only to this plugin.'
}
# Use the absolute path from here on, so the printed YAML and the swap target are unambiguous.
$Dest = $destFull

# --- Python core -----------------------------------------------------------

$pythonCandidates = @(
    (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\.venv\bin\python3')
)
$python = $pythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) {
    Fail 'the plugin venv was not found. Build it first (see README), then rerun this script; the INI build core needs it.'
}
$env:PYTHONPATH = Join-Path $PSScriptRoot '..\python'

$buildArgs = @(
    '-B', '-m', 'nist_reader.profile_build',
    '--template', $template,
    '--profile', $Profile,
    '--library', $Library,
    '--hits', "$Hits"
)

if ($DryRun) {
    Step '2. Dry run: the lines this profile would change'
    $output = & $python @buildArgs '--dry-run' 2>&1
    Write-Host ($output -join "`n")
    if ($LASTEXITCODE -ne 0) { exit 3 }
    Info "would build '$Dest'; nothing was copied or written."
    exit 0
}

# --- build -----------------------------------------------------------------

if (Test-Path -LiteralPath $Dest) {
    if (-not $Force) { Fail "'$Dest' already exists. Pass -Force to replace it (the old copy is renamed to .bak)." }
}

$new = "$Dest.new"
if (Test-Path -LiteralPath $new) { Remove-Item -LiteralPath $new -Recurse -Force }
Step "2. Building the runtime copy at '$new'"
New-Item -ItemType Directory -Force -Path $new | Out-Null
Get-ChildItem -LiteralPath $Source -File | Copy-Item -Destination $new -Force
$copied = @(Get-ChildItem -LiteralPath $new -File)
$sizeMb = [math]::Round((($copied | Measure-Object Length -Sum).Sum) / 1MB, 1)
Info "copied $($copied.Count) files, $sizeMb MB (libraries are not copied)"

Step '3. Building the profile INI from the NIST template'
$targetIni = Join-Path $new 'nistms.ini'
$output = & $python @buildArgs '--out' $targetIni 2>&1
Write-Host ($output -join "`n")
if ($LASTEXITCODE -ne 0) {
    Remove-Item -LiteralPath $new -Recurse -Force
    Fail "the INI build failed; '$new' was removed and the previous copy (if any) is untouched."
}
if (-not (Test-Path -LiteralPath $targetIni)) {
    Remove-Item -LiteralPath $new -Recurse -Force
    Fail "the INI build reported success but '$targetIni' does not exist."
}

# --- verification ----------------------------------------------------------

Step '4. Verifying the new copy with the plugin own preflight'
$env:DSH_NIST_DEST = $new
$env:DSH_NIST_PROFILE = $Profile
$env:DSH_NIST_HITS = "$Hits"
$env:DSH_NIST_NAME = $Name
$env:DSH_NIST_LIBS = (($verifiedLibraries | ForEach-Object { $_.FullName }) -join [IO.Path]::PathSeparator)
& $python -B -m nist_bridge --preflight
if ($LASTEXITCODE -ne 0) {
    Remove-Item -LiteralPath $new -Recurse -Force
    Fail "verification failed with exit code $LASTEXITCODE; '$new' was removed."
}

# --- swap ------------------------------------------------------------------

Step '5. Publishing the new copy'
if (Test-Path -LiteralPath $Dest) {
    $backup = "$Dest.bak-" + (Get-Date -Format 'yyyyMMdd-HHmmss')
    Move-Item -LiteralPath $Dest -Destination $backup
    Info "previous copy -> $backup"
}
Move-Item -LiteralPath $new -Destination $Dest

# --- hand-off --------------------------------------------------------------

$destForYaml = $Dest.Replace('\', '/')
$pluginRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$venvPython = (Join-Path $pluginRoot '.venv\Scripts\python.exe').Replace('\', '/')
Step 'Done'
Info "runtime copy: $Dest"
Write-Host ""
Write-Host 'Merge this under - id: nist / config: (keep your other keys):'
Write-Host ""
Write-Host ("    defaultProfile: `"$Name`"")
Write-Host '    profiles:'
Write-Host ("      `"$Name`":")
Write-Host ("        spectrumType: " + $Profile)
if ($Family) { Write-Host ("        libraryFamily: " + $Family) }
Write-Host ("        programPath: " + $destForYaml + '/nistms.exe')
Write-Host ("        workDir: " + $destForYaml)
Write-Host '        libraryDirs:'
foreach ($lib in $verifiedLibraries) { Write-Host ("          - '" + $lib.FullName.Replace('\', '/') + "'") }
Write-Host ("        topN: " + $Hits)
Write-Host ""
Write-Host ("pythonPath stays: " + $venvPython)
Write-Host 'Then restart dsh web and run nist_check in a session.'
exit 0

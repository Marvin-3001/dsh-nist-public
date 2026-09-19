# prepare-runtime.ps1 - build the NIST MS Search runtime copy this plugin searches in.
#
# The plugin never writes into the NIST installation: the automation puts its
# locator and result files in the *program* directory, so searches run inside a
# copy of that directory. The libraries are reached by the absolute path recorded in
# the copy's own nistms.INI, so no library content is copied or redistributed.
#
# This script also sets the profile keys a search depends on, so a new deployment
# works without opening the NIST GUI.
#
# Usage:
#   .\tools\prepare-runtime.ps1 -Source <NIST program directory> -Profile ei -Hits 10
#
# The copy lands at "<Source>-runtime" unless -Dest names another directory. The
# script prints the plugin config row to paste into your dsh profile.
#
# Exit codes: 0 ok, 2 usage/precondition failure, 3 verification failure.
#
# ASCII only on purpose: Windows PowerShell reads a BOM-less .ps1 as ANSI, and
# non-ASCII text in this file would be mis-decoded on some hosts.

[CmdletBinding()]
param(
    # The installed NIST MS Search program directory (the folder holding nistms.exe).
    [Parameter(Mandatory = $true)][string]$Source,
    # Where to build the copy. Defaults to "<Source>-runtime".
    [string]$Dest,
    # Which saved profile to activate: 'ei' (Mode=1/Type=1) or 'msms' (Mode=2/Type=6).
    [ValidateSet('ei', 'msms')][string]$Profile = 'ei',
    # Hits the report may contain. The profile default is 2, which silently
    # truncates every report, so it is raised here.
    [int]$Hits = 10,
    # Library directories to verify. Defaults to the EI bases (mainlib, replib and the
    # retention-index library). Only extend this if you really search the MS/MS
    # libraries: the plugin verifies the directories you list here, not whatever the
    # NIST profile happens to have registered, and over-listing makes nist_check
    # report directories as verified when they are not part of the search.
    [string[]]$LibraryDirs,
    # Replace an existing copy.
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

function Fail([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 2
}

function Info([string]$Message) { Write-Host "  $Message" }
function Step([string]$Message) { Write-Host ""; Write-Host $Message -ForegroundColor Cyan }

# --- preconditions ---------------------------------------------------------

Step '1. Checking the NIST installation'
if (-not (Test-Path -LiteralPath $Source)) { Fail "-Source '$Source' does not exist." }
if (-not (Test-Path -LiteralPath (Join-Path $Source 'nistms.exe'))) {
    Fail "-Source '$Source' holds no nistms.exe, so it is not a NIST MS Search program directory."
}
if (Test-Path -LiteralPath (Join-Path $Source 'nistms$.exe')) {
    Info 'found nistms$.exe (a launcher; this plugin uses nistms.exe instead)'
}

$availableLibraries = @(Get-ChildItem -LiteralPath $Source -Directory |
    Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'LIBSIGN.MSD') })
if ($availableLibraries.Count -eq 0) {
    Write-Host 'WARNING: no library directory (one holding LIBSIGN.MSD) found beside the program.' -ForegroundColor Yellow
    Info 'the copy will still build, but a search needs at least one library'
} else {
    Info ("library directories found: " + (($availableLibraries | ForEach-Object { $_.Name }) -join ', '))
}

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
    $defaults = @('mainlib', 'replib', 'nist_ri')
    $verifiedLibraries = @($availableLibraries | Where-Object { $defaults -contains $_.Name })
    if ($verifiedLibraries.Count -eq 0) { $verifiedLibraries = $availableLibraries }
    Info ("verifying: " + (($verifiedLibraries | ForEach-Object { $_.Name }) -join ', '))
}

if (-not $Dest) { $Dest = "$Source-runtime" }

# --- build -----------------------------------------------------------------

Step "2. Building the runtime copy at '$Dest'"
if (Test-Path -LiteralPath $Dest) {
    if (-not $Force) { Fail "'$Dest' already exists. Pass -Force to replace it." }
    Remove-Item -LiteralPath $Dest -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $Dest | Out-Null

# Every top-level FILE of the program directory: executables, DLLs, INI profiles,
# examples. Library subdirectories are deliberately not copied.
Get-ChildItem -LiteralPath $Source -File | Copy-Item -Destination $Dest -Force
$copied = @(Get-ChildItem -LiteralPath $Dest -File)
$sizeMb = [math]::Round((($copied | Measure-Object Length -Sum).Sum) / 1MB, 1)
Info "copied $($copied.Count) files, $sizeMb MB"

# --- profile ---------------------------------------------------------------

Step "3. Selecting the '$Profile' profile (no GUI needed)"
$profileFile = Join-Path $Source $(if ($Profile -eq 'ei') { 'settings_EI.INI' } else { 'settings_MSMS.INI' })
$targetIni = Join-Path $Dest 'nistms.INI'
if (Test-Path -LiteralPath $profileFile) {
    Copy-Item -LiteralPath $profileFile -Destination $targetIni -Force
    Info "nistms.INI <- $(Split-Path $profileFile -Leaf)"
} elseif (-not (Test-Path -LiteralPath $targetIni)) {
    Fail "neither '$profileFile' nor the copy's nistms.INI exists, so no profile can be configured."
} else {
    Write-Host "WARNING: '$profileFile' not found; keeping the copy's existing nistms.INI." -ForegroundColor Yellow
}

# 'Automatic Search On' off makes NIST import the spectrum and never search it, so
# no result file ever appears. 'Hits to Print' defaults to 2. Both are set here
# rather than left to a dialog.
Step '4. Setting the profile keys the automation requires'

# Rewrite the first occurrence of each key inside [Search Options], appending when
# the key is absent. First-occurrence-wins matches how the program reads the file.
function Set-IniKey {
    param([string[]]$Lines, [string]$Key, [string]$Value)
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i] -match ("^\s*" + [regex]::Escape($Key) + "\s*=")) {
            $Lines[$i] = "$Key=$Value"
            return , $Lines
        }
    }
    $header = -1
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i] -match '^\[Search Options\]\s*$') { $header = $i; break }
    }
    if ($header -lt 0) { Fail "nistms.INI has no [Search Options] section; cannot set '$Key'." }
    $before = @()
    if ($header -gt 0) { $before = $Lines[0..($header - 1)] }
    $after = @($Lines[$header..($Lines.Count - 1)])
    return , ($before + @("$Key=$Value") + $after)
}

$expectedMode = if ($Profile -eq 'ei') { '1' } else { '2' }
$expectedType = if ($Profile -eq 'ei') { '1' } else { '6' }
$lines = Get-Content -LiteralPath $targetIni
$lines = Set-IniKey -Lines $lines -Key 'Mode' -Value $expectedMode
$lines = Set-IniKey -Lines $lines -Key 'Type' -Value $expectedType
$lines = Set-IniKey -Lines $lines -Key 'Automatic' -Value '1'
$lines = Set-IniKey -Lines $lines -Key 'Hits to Print' -Value "$Hits"
Set-Content -LiteralPath $targetIni -Value $lines -Encoding ascii

foreach ($key in @('Mode', 'Type', 'Automatic', 'Hits to Print', 'Library Directory')) {
    $line = (Select-String -LiteralPath $targetIni -Pattern ("^" + [regex]::Escape($key) + "=") |
        Select-Object -First 1).Line
    if ($line) { Info $line } else { Info "$key=<absent>" }
}

# --- verification ----------------------------------------------------------

Step '5. Verifying the copy with the plugin own checks'
$pythonCandidates = @(
    (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\.venv\bin\python3')
)
$python = $pythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) {
    Write-Host 'WARNING: the plugin venv was not found, so the deep checks were skipped.' -ForegroundColor Yellow
    Info 'build the venv first (see README), then run the nist_check tool'
} else {
    $env:PYTHONPATH = Join-Path $PSScriptRoot '..\python'
    $env:DSH_NIST_DEST = $Dest
    $env:DSH_NIST_PROFILE = $Profile
    $env:DSH_NIST_HITS = "$Hits"
    $env:DSH_NIST_LIBS = (($verifiedLibraries | ForEach-Object { $_.FullName }) -join [IO.Path]::PathSeparator)
    & $python -m nist_bridge --preflight
    if ($LASTEXITCODE -ne 0) {
        Write-Host ""
        Write-Host "ERROR: verification failed with exit code $LASTEXITCODE." -ForegroundColor Red
        exit 3
    }
}

# --- hand-off --------------------------------------------------------------

$destForYaml = $Dest.Replace('\', '/')
$pluginRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$venvPython = (Join-Path $pluginRoot '.venv\Scripts\python.exe').Replace('\', '/')
Step 'Done'
Info "runtime copy: $Dest"
Write-Host ""
Write-Host 'Add this row to ~/.dsh/profiles/<profile>/cordis.patch.yml:'
Write-Host ""
Write-Host '- id: nist'
Write-Host '  config:'
Write-Host '    graceMs: 5000'
Write-Host '    requestTimeoutMs: 900000'
Write-Host '    searchTimeoutS: 300'
Write-Host ("    pythonPath: " + $venvPython)
Write-Host ("    programPath: " + $destForYaml + '/nistms.exe')
Write-Host ("    workDir: " + $destForYaml)
Write-Host '    libraryDirs:'
foreach ($lib in $verifiedLibraries) { Write-Host ("      - '" + $lib.FullName.Replace('\', '/') + "'") }
Write-Host ("    spectrumType: " + $Profile)
Write-Host ("    topN: " + $Hits)
Write-Host ""
Write-Host 'Then restart dsh web and run nist_check in a session.'
exit 0

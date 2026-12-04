# Install FontHatch for Affinity on Windows.
#
# Interactive: it explains what it's about to do, asks a few questions (each
# has a sensible default - just press Enter), and ends with a step-by-step
# guide for Affinity plus troubleshooting, also saved as HOW-TO.txt.
#
# What it does, all inside your own user account (no administrator rights):
#   1. finds Python 3.10 or newer;
#   2. creates a private Python environment in %LOCALAPPDATA%\FontHatch\affinity
#      and installs FontHatch (only the engine, not the legacy GUI) into it;
#   3. optionally starts FontHatch now and at every login (a shortcut in your
#      Startup folder);
#   4. puts the Affinity script (FontHatch.js) on your clipboard, ready to
#      paste into Affinity's Script Editor.
#
# Run it from a downloaded copy of the project, in PowerShell:
#     powershell -ExecutionPolicy Bypass -File affinity\install\install-windows.ps1
# or straight from GitHub:
#     irm https://raw.githubusercontent.com/Tonino-RB/PlotHatcher/master/affinity/install/install-windows.ps1 | iex
#
# Options (after -File ...install-windows.ps1), or environment variables when
# piping through iex:
#   -Yes            / FONTHATCH_YES=1            don't ask anything, take every default
#   -NoBackground   / FONTHATCH_NO_BACKGROUND=1  don't start FontHatch at login
#   -Port N         / FONTHATCH_PORT=N           port FontHatch listens on (default 8765)
# Other environment overrides: FONTHATCH_REF (branch or tag to install from
# GitHub, default master), PYTHON (interpreter to use).
# Undo it all with affinity\install\uninstall-windows.ps1.
#
# (ASCII only: Windows PowerShell 5.1 misreads other characters in a file
# saved without a byte-order mark.)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Repo = 'Tonino-RB/PlotHatcher'
$Ref = if ($env:FONTHATCH_REF) { $env:FONTHATCH_REF } else { 'master' }
$DefaultPort = 8765
$AppDir = Join-Path $env:LOCALAPPDATA 'FontHatch\affinity'
$Venv = Join-Path $AppDir 'venv'
$Guide = Join-Path $AppDir 'HOW-TO.txt'
$Shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'FontHatch for Affinity.lnk'

# The engine's dependencies, without vsketch and the Qt stack it pulls in
# (only the legacy fonthatch-gui uses them).
$Dependencies = @(
  'vpype>=1.14', 'vpype-occult>=0.4', 'uharfbuzz>=0.40', 'fonttools>=4.50', 'shapely>=2.0',
  'lxml>=5.0', 'matplotlib>=3.8', 'click>=8.1', 'numpy>=1.24'
)

$AssumeYes = [bool]$env:FONTHATCH_YES
$Background = if ($env:FONTHATCH_NO_BACKGROUND) { 'no' } else { '' }
$Port = $env:FONTHATCH_PORT
for ($i = 0; $i -lt $args.Count; $i++) {
  switch -regex ($args[$i]) {
    '^-(Yes|y)$' { $AssumeYes = $true }
    '^-NoBackground$' { $Background = 'no' }
    '^-Port$' { $i++; $Port = $args[$i] }
    default { Write-Host "unknown option: $($args[$i]) (see the top of this file)"; return }
  }
}

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
# throw, not exit: run through `irm | iex`, exit would close the PowerShell window.
function Fail($text) { Write-Host "`nFontHatch could not be installed: $text" -ForegroundColor Red; throw 'FontHatch install failed' }

$Interactive = (-not $AssumeYes) -and [Environment]::UserInteractive -and ($Host.Name -eq 'ConsoleHost')
function Ask($question, $default) {
  if (-not $Interactive) { return $default }
  $suffix = if ($default) { " [$default]" } else { '' }
  $answer = Read-Host "$question$suffix"
  if ([string]::IsNullOrWhiteSpace($answer)) { return $default }
  return $answer.Trim()
}
function YesNo($question, $default) { return (Ask "$question (y/n)" $default) -match '^[YyOo]' }
function PortBusy($p) {
  return [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
}

# Where this script lives, if it was run from a copy of the project (not piped).
$Project = $null
if ($PSCommandPath) {
  $candidate = Resolve-Path (Join-Path (Split-Path $PSCommandPath) '..\..') -ErrorAction SilentlyContinue
  if ($candidate -and (Test-Path (Join-Path $candidate 'pyproject.toml')) -and (Test-Path (Join-Path $candidate 'affinity\FontHatch.js'))) {
    $Project = $candidate.Path
  }
}

# --- 0. what is about to happen ---------------------------------------------------

Write-Host ''
Write-Host 'FontHatch for Affinity - installer' -ForegroundColor White
Write-Host @"

FontHatch turns text in Affinity into pen-plotter strokes (hatch fill or a
single-stroke font). It has two parts:

  * a small Affinity script (FontHatch.js) that you run from Affinity's
    Scripts panel, and
  * FontHatch itself, a Python program that does the hatching. Affinity
    scripts can't run Python, so FontHatch runs next to Affinity on this
    computer and the script talks to it over localhost. Nothing goes online.

This installer sets up the second part and hands you the first:
  1. finds Python 3.10 or newer
  2. installs FontHatch into its own folder:
       $AppDir
  3. can start FontHatch automatically when you log in
  4. copies the Affinity script to your clipboard

You need: Affinity by Canva 3.2 or later, Python 3.10+ (python.org), and an
internet connection for the download (about 280 MB once installed).
No administrator rights are needed.

"@
if ($Interactive) { [void](Ask 'Press Enter to continue, or Ctrl+C to cancel.' '') }

# --- 1. questions -------------------------------------------------------------------

Step 'A few choices (press Enter to keep the suggestion)'
if (-not $Background) {
  Write-Host 'FontHatch has to be running whenever you use the script. It can start by'
  Write-Host 'itself at every login (uses no CPU while idle), or you can start it'
  Write-Host 'yourself when you need it.'
  $Background = if (YesNo 'Start FontHatch automatically at login?' 'Y') { 'yes' } else { 'no' }
}
while ($true) {
  if (-not $Port) {
    Write-Host ''
    Write-Host "The script finds FontHatch on a local port. Keep $DefaultPort unless another"
    Write-Host 'program already uses it.'
    $Port = Ask 'Port for FontHatch?' "$DefaultPort"
  }
  $n = 0
  if (-not [int]::TryParse("$Port", [ref]$n) -or $n -lt 1024 -or $n -gt 65535) {
    Write-Host "$Port isn't a port between 1024 and 65535." -ForegroundColor Red
    if (-not $Interactive) { Fail "invalid port $Port." }
    $Port = $null; continue
  }
  $Port = $n
  $ours = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
    Where-Object { $_.CommandLine -like '*fonthatch.web.server*' }
  if ((PortBusy $Port) -and -not $ours) {
    Write-Host "Port $Port is already in use by another program."
    if ($Interactive -and -not (YesNo 'Use it anyway? FontHatch takes over once that program is closed.' 'Y')) {
      $Port = $null; continue
    }
  }
  break
}
Write-Host ''
$SaveOnDesktop = YesNo 'Also put a copy of FontHatch.js on your Desktop?' 'N'

# --- 2. Python and FontHatch -----------------------------------------------------------

Step 'Looking for Python 3.10 or newer'
function Test-Python($exe, $extra) {
  try {
    & $exe @extra -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
  } catch { return $false }
}
$Python = $null; $PythonArgs = @()
if ($env:PYTHON) {
  if (Test-Python $env:PYTHON @()) { $Python = $env:PYTHON }
} else {
  foreach ($version in '3.13', '3.12', '3.11', '3.10') {
    if (Get-Command py -ErrorAction SilentlyContinue) {
      if (Test-Python 'py' @("-$version")) { $Python = 'py'; $PythonArgs = @("-$version"); break }
    }
  }
  if (-not $Python -and (Get-Command python -ErrorAction SilentlyContinue) -and (Test-Python 'python' @())) {
    $Python = 'python'
  }
}
if (-not $Python) {
  Fail "no Python 3.10 or newer was found.`nInstall Python 3.13 from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH') and run this installer again."
}
Write-Host ('Using ' + (& $Python @PythonArgs --version))

Step "Creating FontHatch's own Python environment (a few minutes the first time)"
New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
$Vpy = Join-Path $Venv 'Scripts\python.exe'
$Vpyw = Join-Path $Venv 'Scripts\pythonw.exe'
if (-not (Test-Path $Vpy)) {
  & $Python @PythonArgs -m venv $Venv
  if ($LASTEXITCODE -ne 0) { Fail "couldn't create a Python environment in $Venv." }
}
& $Vpy -m pip install --quiet --upgrade pip
& $Vpy -m pip install --quiet @Dependencies
if ($LASTEXITCODE -ne 0) { Fail "couldn't install FontHatch's libraries (is the computer online?)." }

Step 'Installing FontHatch'
if ($Project) {
  Write-Host "From this copy of the project: $Project"
  & $Vpy -m pip install --quiet --no-deps --force-reinstall $Project
} else {
  Write-Host "From GitHub: $Repo ($Ref)"
  & $Vpy -m pip install --quiet --no-deps --force-reinstall "https://github.com/$Repo/archive/$Ref.zip"
}
if ($LASTEXITCODE -ne 0) { Fail "couldn't install FontHatch." }
& $Vpy -c 'import fonthatch.web.affinity'
if ($LASTEXITCODE -ne 0) { Fail "FontHatch installed, but doesn't start (see the error above)." }

# --- 3. running in the background ------------------------------------------------------------

# Stop an earlier copy started by this installer, so the new one is used.
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*fonthatch.web.server*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
$Arguments = "-m fonthatch.web.server --no-browser --port $Port"
$Running = $false
if ($Background -eq 'yes') {
  Step "Starting FontHatch now and at every login (port $Port)"
  $shell = New-Object -ComObject WScript.Shell
  $link = $shell.CreateShortcut($Shortcut)
  $link.TargetPath = $Vpyw
  $link.Arguments = $Arguments
  $link.WorkingDirectory = $AppDir
  $link.WindowStyle = 7
  $link.Description = 'FontHatch for Affinity (background)'
  $link.Save()
  Start-Process -FilePath $Vpyw -ArgumentList $Arguments -WorkingDirectory $AppDir -WindowStyle Hidden
  Write-Host -NoNewline 'Waiting for FontHatch to start (the first start reads every installed font, up to a minute)'
  for ($i = 0; $i -lt 120 -and -not $Running; $i++) {
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://localhost:$Port/api/affinity/ping" | Out-Null; $Running = $true }
    catch { Write-Host -NoNewline '.'; Start-Sleep -Seconds 1 }
  }
  Write-Host ''
  if ($Running) { Write-Host 'FontHatch is running.' -ForegroundColor Green }
  else { Write-Host "FontHatch hasn't answered yet. See Troubleshooting below." -ForegroundColor Yellow }
} else {
  # An earlier install's login shortcut would otherwise keep starting it.
  Remove-Item -Force -ErrorAction SilentlyContinue $Shortcut
}

# --- 4. the Affinity script ------------------------------------------------------------------

Step 'Getting the Affinity script'
$Script = Join-Path $AppDir 'FontHatch.js'
if ($Project) {
  Copy-Item (Join-Path $Project 'affinity\FontHatch.js') $Script -Force
} else {
  Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/$Repo/$Ref/affinity/FontHatch.js" -OutFile $Script
}
$code = [IO.File]::ReadAllText($Script, [Text.Encoding]::UTF8)
if ($Port -ne $DefaultPort) {
  # The script looks for FontHatch on localhost:8765; point this copy at the chosen port.
  $code = $code.Replace("localhost:$DefaultPort", "localhost:$Port").Replace("--port $DefaultPort", "--port $Port")
  [IO.File]::WriteAllText($Script, $code, (New-Object Text.UTF8Encoding $false))
  Write-Host "This copy of the script looks for FontHatch on port $Port."
}
if ($SaveOnDesktop) {
  $desktopCopy = Join-Path ([Environment]::GetFolderPath('Desktop')) 'FontHatch.js'
  Copy-Item $Script $desktopCopy -Force
  Write-Host "Saved a copy as $desktopCopy"
}
$Copied = $true
try { Set-Clipboard -Value $code } catch { $Copied = $false }
if ($Copied) { Write-Host 'The script is on your clipboard.' }

# --- 5. the guide ------------------------------------------------------------------------------

if ($Background -eq 'yes') {
  $StartLine = 'FontHatch starts by itself at login. Nothing to do.'
  $Restart = "log out and in again, or run:  `"$Vpyw`" $Arguments"
} else {
  $StartLine = "Before using the script, start FontHatch: run`r`n     `"$Vpy`" $Arguments`r`n     and keep that window open."
  $Restart = 'close FontHatch and start it again as in step 0'
}
$PasteLine = if ($Copied) { 'paste (Ctrl+V - the script is already on your clipboard)' } else { "paste the contents of $Script" }

$GuideText = @"
FONTHATCH FOR AFFINITY - HOW TO
===============================

FontHatch is installed in:
  $AppDir
It listens on http://localhost:$Port (this computer only).

ONE-TIME SETUP IN AFFINITY (3.2 or later)
-----------------------------------------
0. $StartLine

1. Allow scripts. Affinity > Settings > Scripting:
   - turn on "Enable Affinity Scripting";
   - allow scripts to access files on your Desktop
     (the script exports your selection there, into Desktop\FontHatch);
   - allow scripts to access networks
     (the script talks to FontHatch on localhost - nothing goes online).
   On some versions these switches are under Settings > Model Context Protocol.

2. Add the script. Window > Scripting > Script Editor:
   - make a new script and $PasteLine;
   - save it to the library with the title "FontHatch".
   It then appears in Window > General > Scripts.
   (A copy of the script is kept at $Script)

USING IT
--------
1. Select text:
   - a whole text box (or several) with the Move tool, or
   - some characters inside a text box with the Text tool.
2. Click "FontHatch" in Window > General > Scripts.
3. In the dialog:
   - Apply to (only when characters are selected): those characters only, or
     the whole text box;
   - Mode: hatch fill, or a single-stroke (Hershey) font, with optional round
     corners;
   - Fill, pen width, spacing and angle - sizes in millimetres;
   - Outline: draw it, and on its own pen if you want a second colour;
   - Colours as #rrggbb (empty = black).
4. OK. The strokes appear as curves on top; the original text (or just the
   selected characters) is hidden. Undo brings everything back.
Export the document as SVG for your plotter software as usual.

TROUBLESHOOTING
---------------
"FontHatch needs Affinity scripts to be allowed to ..."
   Turn on the permission it names (step 1 above), then run the script again.
   If you just changed it, restart Affinity.

"Couldn't reach FontHatch on localhost:$Port"
   FontHatch isn't running, or is on another port.
   - Check it: open http://localhost:$Port/api/affinity/ping in a browser.
     It should answer {"fonthatch": true, ...}.
   - Restart it: $Restart
   - If another program took port $Port, run the installer again and pick
     another port (it updates the script copy; paste it into Affinity again).
   - A firewall prompt about Python: FontHatch only listens on this computer,
     so "Cancel" is fine.

"Couldn't export the selection as SVG"
   Scripts aren't allowed to write to the Desktop (step 1). If your Desktop is
   in OneDrive, make sure it is available offline.

"FontHatch found no text in the selection"
   Select a text box or characters in one. Shapes and text already
   converted to curves aren't hatched.

The strokes use a different typeface than the text
   FontHatch uses the fonts installed on this computer. Fonts that only
   Affinity or a cloud service provides can't be found: install the font
   (right-click > Install for all users) and restart FontHatch.

FontHatch isn't in the Scripts panel
   Save it to the library from the Script Editor (step 2), and make sure
   scripting is enabled.

The first run is slow
   The first start of FontHatch reads every installed font (up to a minute).

UPDATE / REMOVE
---------------
Update: run the installer again.
Remove: affinity\install\uninstall-windows.ps1
   (or delete $AppDir and the "FontHatch for Affinity" shortcut in your
   Startup folder), then delete the script from Affinity's Scripts panel.
"@
[IO.File]::WriteAllText($Guide, $GuideText, (New-Object Text.UTF8Encoding $false))

Step 'Done'
Write-Host 'FontHatch is installed.' -ForegroundColor Green
Write-Host ''
Write-Host ($GuideText.Substring($GuideText.IndexOf('ONE-TIME SETUP')))
Write-Host ''
Write-Host "This guide is saved as: $Guide"
if ($Interactive -and (YesNo 'Open the guide in Notepad now?' 'Y')) { Start-Process notepad.exe $Guide }

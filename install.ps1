$ErrorActionPreference = "Stop"

$InstallHome = Join-Path $HOME ".aether-pilot"
$VenvDir = Join-Path $InstallHome "venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$PythonwExe = Join-Path $VenvDir "Scripts\pythonw.exe"
$IconPath = Join-Path $InstallHome "icon.ico"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python 3.10+ is required. Install from https://www.python.org/downloads/"
}
# The Microsoft Store alias exists even when Python does not, so actually run it
python -c "import sys; sys.exit(sys.version_info < (3, 10))"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.10+ is required. Install from https://www.python.org/downloads/"
}

New-Item -ItemType Directory -Force -Path $InstallHome | Out-Null

Write-Host "[Aether Pilot] Creating virtual environment in $VenvDir..."
python -m venv $VenvDir
if ($LASTEXITCODE -ne 0) { throw "Could not create the virtual environment." }

Write-Host "[Aether Pilot] Installing Aether Pilot..."
& $PythonExe -m pip install -q --upgrade pip
if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot "pyproject.toml"))) {
    & $PythonExe -m pip install -q $PSScriptRoot
} else {
    # Source archive instead of git+https, so Git does not have to be installed
    & $PythonExe -m pip install -q "https://github.com/dromadi/aether-pilot/archive/refs/heads/main.zip"
}
if ($LASTEXITCODE -ne 0) { throw "Installation failed; see the pip output above." }

Write-Host "[Aether Pilot] Generating application icon..."
$IconScript = @"
from pathlib import Path
from PIL import Image, ImageDraw

size = 256
img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)
draw.ellipse((10, 10, size - 10, size - 10), fill=(15, 23, 42, 245))
draw.ellipse((36, 36, size - 36, size - 36), outline=(56, 189, 248, 255), width=12)
draw.ellipse((62, 62, size - 62, size - 62), fill=(14, 165, 233, 110))
draw.ellipse((88, 88, size - 88, size - 88), fill=(125, 211, 252, 255))

out = Path.home() / '.aether-pilot' / 'icon.ico'
img.save(out, format='ICO', sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
"@
& $PythonExe -c $IconScript

$WshShell = New-Object -ComObject WScript.Shell

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$DesktopLnk = Join-Path $DesktopDir "Aether Pilot.lnk"
$Shortcut = $WshShell.CreateShortcut($DesktopLnk)
$Shortcut.TargetPath = $PythonwExe
$Shortcut.Arguments = "-m aether_pilot"
$Shortcut.WorkingDirectory = $HOME
$Shortcut.IconLocation = $IconPath
$Shortcut.Description = "Aether Pilot - 1-Click AI Desktop Agent"
$Shortcut.Save()

$StartMenuDir = Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs"
$StartMenuLnk = Join-Path $StartMenuDir "Aether Pilot.lnk"
$StartShortcut = $WshShell.CreateShortcut($StartMenuLnk)
$StartShortcut.TargetPath = $PythonwExe
$StartShortcut.Arguments = "-m aether_pilot"
$StartShortcut.WorkingDirectory = $HOME
$StartShortcut.IconLocation = $IconPath
$StartShortcut.Description = "Aether Pilot - 1-Click AI Desktop Agent"
$StartShortcut.Save()

Write-Host "[Aether Pilot] Installed! Launch anytime from the 'Aether Pilot' Desktop or Start Menu shortcut."

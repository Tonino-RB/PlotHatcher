# Remove what install-windows.ps1 set up: the background FontHatch, its
# Startup shortcut and its private Python environment. The Affinity script
# itself stays in Affinity's script library; delete it there if you no longer
# want it.

$ErrorActionPreference = 'Continue'
$AppDir = Join-Path $env:LOCALAPPDATA 'FontHatch\affinity'
$Shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'FontHatch for Affinity.lnk'

Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*fonthatch.web.server*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
Remove-Item -Force -ErrorAction SilentlyContinue $Shortcut
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $AppDir
$parent = Split-Path $AppDir
if ((Test-Path $parent) -and -not (Get-ChildItem $parent)) { Remove-Item $parent }

Write-Host 'FontHatch for Affinity is removed.'
Write-Host "Delete the FontHatch script from Affinity's Scripts panel if you don't want it any more."

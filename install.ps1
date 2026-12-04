# Installs (or updates) SpotiStats for the current user. Run again after pulling new code.
#   1. creates the Python environment if missing        %USERPROFILE%\.spotistats\venv
#   2. builds songCollector.exe and SpotiStats.exe      %USERPROFILE%\.spotistats\bin
#   3. starts songCollector at every Windows login      (shortcut in your Startup folder)
#   4. adds a SpotiStats shortcut to your desktop
#   5. (re)starts songCollector now
# Your listening data (spotistats.db, covers, config.json) is never touched.
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:USERPROFILE '.spotistats'
$bin = Join-Path $root 'bin'
$python = Join-Path $root 'venv\Scripts\python.exe'

if (-not (Test-Path $python)) { & (Join-Path $PSScriptRoot 'setup.ps1') }

# Stop running copies (built or script versions) so files can be replaced.
Get-Process songCollector, SpotiStats -ErrorAction SilentlyContinue | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'songCollector\.py|\\app\.py' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 500

& (Join-Path $PSScriptRoot 'build.ps1') -Out $bin
$collector = Join-Path $bin 'songCollector\songCollector.exe'
$app = Join-Path $bin 'SpotiStats\SpotiStats.exe'

# Older installs ran the scripts from here; no longer needed.
Remove-Item (Join-Path $root 'app') -Recurse -Force -ErrorAction SilentlyContinue

$shell = New-Object -ComObject WScript.Shell
function New-Shortcut($path, $target, $description) {
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath = $target
    $lnk.WorkingDirectory = Split-Path $target
    $lnk.IconLocation = "$target,0"
    $lnk.Description = $description
    $lnk.Save()
}
$startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'SpotiStats songCollector.lnk'
New-Shortcut $startup $collector 'Records what Spotify plays for SpotiStats'
$desktop = Join-Path ([Environment]::GetFolderPath('Desktop')) 'SpotiStats.lnk'
New-Shortcut $desktop $app 'Your Spotify listening stats'

Start-Process -FilePath $collector -WorkingDirectory (Split-Path $collector)

Write-Host "songCollector runs now and at every login: $startup"
Write-Host "Desktop shortcut: $desktop"

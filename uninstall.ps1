# Stops songCollector, removes it from startup, removes the desktop shortcut and the built programs.
# Keeps your listening data in %USERPROFILE%\.spotistats (delete that folder yourself to remove it).
$root = Join-Path $env:USERPROFILE '.spotistats'
Get-Process songCollector, SpotiStats -ErrorAction SilentlyContinue | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'songCollector\.py|\\app\.py' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Remove-Item (Join-Path ([Environment]::GetFolderPath('Startup')) 'SpotiStats songCollector.lnk') -ErrorAction SilentlyContinue
Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) 'SpotiStats.lnk') -ErrorAction SilentlyContinue
Remove-Item (Join-Path $root 'bin'), (Join-Path $root 'app') -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "SpotiStats removed. Your data is still in $root"

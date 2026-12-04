# Builds songCollector.exe and SpotiStats.exe with PyInstaller, so Task Manager
# shows their own names, descriptions and icon instead of pythonw.exe.
#   .\build.ps1 [-Out <folder>]     default: %USERPROFILE%\.spotistats\bin
param([string]$Out = (Join-Path $env:USERPROFILE '.spotistats\bin'))
$ErrorActionPreference = 'Stop'
$py = Join-Path $env:USERPROFILE '.spotistats\venv\Scripts\python.exe'
$work = Join-Path $env:TEMP 'spotistats-build'
$src = $PSScriptRoot

& $py -m pip install --quiet pyinstaller
New-Item -ItemType Directory -Force $work | Out-Null

function Write-VersionFile($path, $name, $description) {
    @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=(1, 0, 0, 0), prodvers=(1, 0, 0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('FileDescription', '$description'),
      StringStruct('ProductName', 'SpotiStats'),
      StringStruct('InternalName', '$name'),
      StringStruct('OriginalFilename', '$name.exe'),
      StringStruct('FileVersion', '1.0.0'),
      StringStruct('ProductVersion', '1.0.0')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -Encoding utf8 $path
}

$icon = Join-Path $src 'static\icon.ico'
$common = @('--noconfirm', '--clean', '--onedir', '--windowed', '--log-level', 'WARN',
            '--icon', $icon, '--distpath', $Out, '--workpath', $work, '--specpath', $work)

Write-VersionFile (Join-Path $work 'v_collector.txt') 'songCollector' 'SpotiStats songCollector'
& $py -m PyInstaller @common --name songCollector --version-file (Join-Path $work 'v_collector.txt') `
    --collect-all winrt (Join-Path $src 'songCollector.py')
if ($LASTEXITCODE) { throw 'songCollector build failed' }

Write-VersionFile (Join-Path $work 'v_app.txt') 'SpotiStats' 'SpotiStats'
& $py -m PyInstaller @common --name SpotiStats --version-file (Join-Path $work 'v_app.txt') `
    --add-data "$(Join-Path $src 'static');static" --hidden-import clr (Join-Path $src 'app.py')
if ($LASTEXITCODE) { throw 'SpotiStats build failed' }

Write-Host "Built: $(Join-Path $Out 'songCollector\songCollector.exe')"
Write-Host "Built: $(Join-Path $Out 'SpotiStats\SpotiStats.exe')"

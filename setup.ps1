# Creates the Python environment in %USERPROFILE%\.spotistats\venv.
# (Kept outside the project folder: long folder paths break the Windows media DLL.)
# Called by install.ps1 (also installs any new requirements); you can run it on its own too.
$ErrorActionPreference = 'Stop'
$venv = Join-Path $env:USERPROFILE '.spotistats\venv'

function Find-Python {
    # 1. the py launcher (python.org installs), asking for 3.12 first
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        foreach ($v in '-3.12', '-3.13', '-3') {
            $exe = & $py.Source $v -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { return $exe.Trim() }
        }
    }
    # 2. the usual per-user / all-users install folders
    foreach ($dir in "$env:LOCALAPPDATA\Programs\Python\Python312", "$env:LOCALAPPDATA\Programs\Python\Python313",
                     "$env:ProgramFiles\Python312", "$env:ProgramFiles\Python313") {
        if (Test-Path "$dir\python.exe") { return "$dir\python.exe" }
    }
    return $null
}

if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) {
    $python = Find-Python
    if (-not $python) {
        throw "Python 3.12 was not found. Install it (e.g. 'winget install Python.Python.3.12' or python.org) and run this again."
    }
    $ver = & $python -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ([version]$ver -lt [version]'3.10') { throw "Python $ver is too old; SpotiStats needs 3.10 or newer (3.12 recommended)." }
    Write-Host "Creating environment with Python $ver ($python)"
    & $python -m venv $venv
    & (Join-Path $venv 'Scripts\python.exe') -m pip install --quiet --upgrade pip
}
& (Join-Path $venv 'Scripts\python.exe') -m pip install --quiet -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE) { throw 'Installing Python packages failed.' }
Write-Host "Environment ready: $venv"

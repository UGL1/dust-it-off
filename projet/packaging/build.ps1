# Build the Windows package of "Dust It Off!"
#   1. dist\DustItOff\            the app folder (PyInstaller)
#   2. dist\DustItOff-<v>-setup*  the installer (Inno Setup 6, if ISCC.exe is found)
# Run from anywhere:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

uv sync --group build
uv run --group build pyinstaller packaging\dust_it_off.spec --noconfirm --workpath build\pyinstaller --distpath dist
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$iscc = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source,
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

if ($iscc) {
    & $iscc packaging\dust_it_off.iss
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
} else {
    Write-Warning "Inno Setup 6 (ISCC.exe) not found: only dist\DustItOff was built"
}

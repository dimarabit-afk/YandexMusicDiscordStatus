$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".build-venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if ($uv) {
        & $uv.Source venv --seed --python 3.12 .build-venv
    }
    else {
        py -3.12 -m venv .build-venv
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the Python build environment."
    }
}

& $python -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install app and build dependencies."
}

& $python .\make_icon.py
if ($LASTEXITCODE -ne 0) {
    throw "Failed to create application icons."
}

& $python -m PyInstaller --clean --noconfirm --onefile --windowed --name YandexMusicDiscordStatus --icon app-icon.ico --add-data "app-icon.png;." --collect-submodules yandex_music --collect-submodules winrt.windows.media.control main.py
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed."
}

$exePath = Join-Path $PSScriptRoot "dist\YandexMusicDiscordStatus.exe"
$checksumPath = "$exePath.sha256"
$checksum = Get-FileHash -LiteralPath $exePath -Algorithm SHA256
"{0}  {1}" -f $checksum.Hash, (Split-Path -Leaf $exePath) |
    Set-Content -LiteralPath $checksumPath -Encoding ascii

Write-Host "Built: $exePath"
Write-Host "SHA-256: $checksumPath"

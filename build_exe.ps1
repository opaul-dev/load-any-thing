$ErrorActionPreference = "Stop"

# Builds dist\LAT.exe from lat.py in this folder.
$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$source = Join-Path $appDir "lat.py"
$buildDir = Join-Path $appDir ".build"
$distDir = Join-Path $appDir "dist"

if (!(Test-Path -LiteralPath $source)) {
    throw "Python source not found: $source"
}

$python = (Get-Command python -ErrorAction Stop).Source
& $python -c "import PyInstaller, yt_dlp" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "Install build dependencies first: python -m pip install -U -r requirements.txt pyinstaller"
}

$arguments = @(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "LAT", "--distpath", $distDir,
    "--workpath", (Join-Path $buildDir "work"),
    "--specpath", (Join-Path $buildDir "spec"),
    "--collect-all", "yt_dlp",
    $source
)

Push-Location $appDir
try {
    & $python @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
    $built = Join-Path $distDir "LAT.exe"
    if (!(Test-Path -LiteralPath $built)) {
        throw "PyInstaller did not create $built"
    }
    # LAT uses an ffmpeg.exe kept beside the app to merge video and audio.
    $ffmpeg = Join-Path $appDir "ffmpeg.exe"
    if (Test-Path -LiteralPath $ffmpeg) {
        Copy-Item -LiteralPath $ffmpeg -Destination $distDir -Force
    } else {
        Write-Warning "ffmpeg.exe not found beside this script. Put it next to dist\LAT.exe for best-quality video downloads."
    }
    Write-Output "Built $built"
}
finally {
    Pop-Location
}

# Build Night Shift AI for Windows 11: a standalone app folder, a portable zip, and a setup
# installer with Start menu shortcuts and an uninstaller.
#
#   $env:NIGHTSHIFT_BUILD_PYTHON   Python 3.12+ with pywebview and PyInstaller (default: py -3.12)
#   $env:NIGHTSHIFT_SIGN_CERT      Path to a .pfx code-signing certificate (optional)
#   $env:NIGHTSHIFT_SIGN_PASSWORD  Its password (optional)
#
# Needs Inno Setup 6 (iscc.exe) on PATH or in its default folder for the installer.
# Git, GitHub CLI, Aider, LM Studio or Ollama, the provider CLIs and model weights are separate.
$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$python = if ($env:NIGHTSHIFT_BUILD_PYTHON) { $env:NIGHTSHIFT_BUILD_PYTHON } else { "py" }
$pythonArgs = if ($env:NIGHTSHIFT_BUILD_PYTHON) { @() } else { @("-3.12") }
$version = & $python @pythonArgs -c "import tomllib; print(tomllib.load(open(r'$root\pyproject.toml','rb'))['project']['version'])"
$name = "Night Shift AI"
$output = Join-Path $root "dist\windows"
$build = Join-Path ([IO.Path]::GetTempPath()) ("nightshift-build-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path $output, $build | Out-Null

try {
    & $python @pythonArgs -c "import webview, PyInstaller"
    if ($LASTEXITCODE) { throw "Install the build dependencies: pip install -e .[bundle]" }

    & $python @pythonArgs -m PyInstaller --noconfirm --onedir --windowed --name $name `
        --icon "$root\packaging\icons\nightshift.ico" `
        --add-data "$root\LICENSE;." `
        --add-data "$root\src\nightshift\webapp\static;nightshift\webapp\static" `
        --paths "$root\src" --specpath $build --workpath "$build\work" --distpath $output `
        "$root\packaging\desktop_entry.py"
    if ($LASTEXITCODE) { throw "PyInstaller failed." }

    $app = Join-Path $output $name
    $exe = Join-Path $app "$name.exe"
    function Sign($path) {
        if (-not $env:NIGHTSHIFT_SIGN_CERT) { return }
        $signtool = Get-Command signtool.exe -ErrorAction SilentlyContinue
        if (-not $signtool) { Write-Warning "signtool.exe not found; leaving $path unsigned."; return }
        & $signtool.Source sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
            /f $env:NIGHTSHIFT_SIGN_CERT /p $env:NIGHTSHIFT_SIGN_PASSWORD $path
        if ($LASTEXITCODE) { throw "Signing $path failed." }
    }
    Sign $exe
    & $exe --help | Out-Null

    $zip = Join-Path $output "NightShift-AI-$version-Windows-x64-portable.zip"
    Remove-Item -Force -ErrorAction SilentlyContinue $zip
    Compress-Archive -Path $app -DestinationPath $zip

    $iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source
    if (-not $iscc) { $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
    if (Test-Path $iscc) {
        & $iscc "/DAppVersion=$version" "/DSourceDir=$app" "/DOutputDir=$output" "/DIconFile=$root\packaging\icons\nightshift.ico" `
            "$root\packaging\windows\nightshift.iss"
        if ($LASTEXITCODE) { throw "Inno Setup failed." }
        Sign (Join-Path $output "NightShift-AI-$version-Windows-x64-Setup.exe")
    } else {
        Write-Warning "Inno Setup 6 not found: built the portable zip only. Install it with: winget install JRSoftware.InnoSetup"
    }
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $output "SHA256SUMS.txt")
    Get-ChildItem $output -File | Get-FileHash -Algorithm SHA256 |
        ForEach-Object { "{0}  {1}" -f $_.Hash.ToLower(), (Split-Path $_.Path -Leaf) } |
        Set-Content (Join-Path $output "SHA256SUMS.txt")
    Get-Content (Join-Path $output "SHA256SUMS.txt")
} finally {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $build
}

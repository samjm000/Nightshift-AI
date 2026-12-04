param([string]$Distro = 'Ubuntu-24.04')

$ErrorActionPreference = 'Stop'
$wsl = (Get-Command wsl.exe).Source
& $wsl --distribution $Distro --cd $PSScriptRoot --exec /bin/sh ./install-wsl.sh
if ($LASTEXITCODE -ne 0) {
    throw 'NightShift installation failed. Check the output above and verify Ubuntu 24.04 is running under WSL 2.'
}

$programs = [Environment]::GetFolderPath('Programs')
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut((Join-Path $programs 'NightShift.lnk'))
$shortcut.TargetPath = $wsl
$shortcut.Arguments = '--distribution "' + $Distro + '" --cd ~ --exec ./.local/share/nightshift-app/current/bin/nightshift gui'
$shortcut.WindowStyle = 7
$shortcut.Description = 'Start NightShift'
$shortcut.Save()
Write-Host 'NightShift is installed. Open NightShift from the Start menu.'

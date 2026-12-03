; Inno Setup script for Night Shift AI. Built by packaging/build-windows.ps1, which passes
; AppVersion, SourceDir (the PyInstaller app folder), OutputDir and IconFile.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6C4A3B1E-7E43-4F0E-9B8B-4E2C1F7A9D21}
AppName=Night Shift AI
AppVersion={#AppVersion}
AppVerName=Night Shift AI {#AppVersion}
AppPublisher=Doctors that Code
AppPublisherURL=https://github.com/samjm000/nightshift-AI
AppSupportURL=https://github.com/samjm000/nightshift-AI/issues
DefaultDirName={autopf}\Night Shift AI
DefaultGroupName=Night Shift AI
DisableProgramGroupPage=yes
; Per-user install by default: no administrator prompt, and the app's data stays in the user's profile.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename=NightShift-AI-{#AppVersion}-Windows-x64-Setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\Night Shift AI.exe
LicenseFile={#SourceDir}\_internal\LICENSE
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.22000
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Night Shift AI"; Filename: "{app}\Night Shift AI.exe"
Name: "{group}\Uninstall Night Shift AI"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Night Shift AI"; Filename: "{app}\Night Shift AI.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Night Shift AI.exe"; Description: "{cm:LaunchProgram,Night Shift AI}"; Flags: nowait postinstall skipifsilent

; Uninstalling removes the program only. Tasks, ledgers, reports and benchmark history in
; %USERPROFILE%\.nightshift stay until the user deletes them (Setup → Privacy → Delete local history).

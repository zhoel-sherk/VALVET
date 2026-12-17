; VALVET Windows installer (Inno Setup 6).
;
; Build from the repo root after PyInstaller has produced dist\VALVET:
;   python tools/build_installer.py
; or invoke ISCC directly:
;   ISCC.exe /DMyAppVersion=0.5.5.3 /DMyAppSourceDir=..\dist\VALVET /DMyAppOutputDir=..\dist packaging\VALVET.iss
;
; Keep this an onedir installer: the portable zip remains the same PyInstaller
; folder, and the installed layout mirrors it exactly (Qt DLLs under _internal).

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#ifndef MyAppSourceDir
  #define MyAppSourceDir "..\dist\VALVET"
#endif
#ifndef MyAppOutputDir
  #define MyAppOutputDir ".."
#endif

#define MyAppName "VALVET"
#define MyAppExeName "VALVET.exe"
#define MyAppPublisher "Zhoel Sherk"
#define MyAppURL "https://github.com/zhoel-sherk/VALVET"
#define MyAppSupportURL MyAppURL + "/issues"
#define MyAppUpdatesURL MyAppURL + "/releases"

[Setup]
AppId={{8389B443-1C6D-4829-9D76-B0D6BB7A90B3}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppSupportURL}
AppUpdatesURL={#MyAppUpdatesURL}
AppCopyright=Copyright (c) 2023 Mariusz Midor and contributors
VersionInfoVersion={#MyAppVersion}
VersionInfoProductName={#MyAppName}
VersionInfoProductTextVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} installer
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
LicenseFile=..\LICENSE
OutputDir={#MyAppOutputDir}
OutputBaseFilename=VALVET-{#MyAppVersion}-windows-x64-setup
SetupIconFile=..\img\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#MyAppSourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\logs"

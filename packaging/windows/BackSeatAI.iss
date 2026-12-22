; Inno Setup 6 script para o BackSeatAI.
; Compile com: ISCC.exe "packaging\windows\BackSeatAI.iss" /DMyAppVersion=1.0.0
; Empacota o build PyInstaller (--onedir --windowed) em dist\BackseatAI\. 

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "BackSeatAI"
#define MyAppPublisher "BackSeatAI"
#define MyAppExeName "BackseatAI.exe"

[Setup]
; O GUID entre chaves; o "{{" escapa a chave de abertura no Inno Setup.
AppId={{9F4C2E7B-6D1A-4E8B-A3C5-72D9F0B4E612}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\BackSeatAI
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\..\dist\installer
OutputBaseFilename=BackSeatAI-Setup
SetupIconFile=..\..\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
; Fecha apenas processos do app (o instalador nunca deve tocar em outros .exe/.dll
; do sistema). O filtro restringe o encerramento automático aos binários do app.
CloseApplicationsFilter=*.exe,*.dll

[Languages]
Name: "portuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "Iniciar BackSeatAI com o Windows"; Flags: unchecked

[Files]
Source: "..\..\dist\BackseatAI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; AppUserModelID: "BackSeatAI.Desktop.App"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; AppUserModelID: "BackSeatAI.Desktop.App"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "BackSeatAI"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: autostart

[Run]
; Instalação interativa: oferece abrir o app na tela final (pulado em modo silencioso).
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,BackSeatAI}"; Flags: nowait postinstall skipifsilent
; Atualização silenciosa (auto-updater): reabre o app SOMENTE no modo silencioso,
; garantindo que o BackSeatAI volte automaticamente após ``/SILENT``.
Filename: "{app}\{#MyAppExeName}"; Flags: nowait skipifnotsilent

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
; force: em modo silencioso (auto-updater /SILENT) o Setup encerra à força os
; processos que seguram arquivos ANTES de copiá-los, sem pedir confirmação.
CloseApplications=force
; Mantém o filtro amplo de propósito: além do BackseatAI.exe, as DLLs nativas em
; _internal\* (onnxruntime, vosk, etc.) também precisam ser liberadas. Restringir
; para "BackSeatAI*.dll" quebraria a substituição dessas dependências.
CloseApplicationsFilter=*.exe,*.dll

[Languages]
Name: "portuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "Iniciar BackSeatAI com o Windows"; Flags: unchecked

[Files]
; ignoreversion em TODOS os arquivos força a substituição mesmo quando o
; FileVersion não muda (rebuild da mesma versão / tag), evitando arquivos velhos
; travados pelo processo antigo.
; 1) Executável principal.
Source: "..\..\dist\BackseatAI\BackseatAI.exe"; DestDir: "{app}"; Flags: ignoreversion
; 2) Dependências do build PyInstaller --onedir (inclui _internal\ com as DLLs
;    nativas e os modelos ONNX) — sempre substituídas.
Source: "..\..\dist\BackseatAI\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; 3) Catch-all para arquivos extras no nível raiz do build (exclui os já tratados
;    acima para não duplicar entradas).
Source: "..\..\dist\BackseatAI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "BackseatAI.exe,_internal\*"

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

[Code]
// Encerra qualquer instância residual do BackseatAI.exe ANTES da checagem de
// arquivos em uso e da extração. Isso garante que até usuários migrando da
// v1.0.0 (com o auto-updater antigo, que pode deixar o processo vivo segurando
// arquivos) atualizem em 1 clique, sem travas de "arquivo em uso".
// Exec é 100% Pascal Script válido no Inno Setup 6: aguarda o taskkill terminar
// (ewWaitUntilTerminated) e um curto Sleep libera os handles antes da cópia.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  Exec(
    ExpandConstant('{sys}\taskkill.exe'),
    '/F /T /IM {#MyAppExeName}',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode
  );
  Sleep(500);
end;


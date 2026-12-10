; GigaDict — установщик Windows (Inno Setup 6)
#ifndef AppVersion
  #define AppVersion "0.0.2"
#endif

#define AppName "GigaDict"
#define AppPublisher "Igor Chebotar"
#define AppExeName "GigaDict.exe"

[Setup]
AppId={{B7C0E5E2-9F3A-4D6B-8A1C-2E7F5D4A9C31}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppSupportURL=https://github.com/igorch-dev/GigaDict
DefaultDirName={autopf}\GigaDict
DefaultGroupName=GigaDict
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist_installer
OutputBaseFilename=GigaDict-windows-x64-setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
LicenseFile=..\LICENSE
MinVersion=10.0

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\GigaDict\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\GigaDict"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\GigaDict"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,GigaDict}"; Flags: nowait postinstall skipifsilent

[Code]
function VerPart(const S: String; Part: Integer): Integer;
var
  I, Cur, N: Integer;
begin
  Cur := 1;
  N := 0;
  for I := 1 to Length(S) do
  begin
    if S[I] = '.' then
    begin
      Inc(Cur);
      if Cur > Part then
        Break;
    end
    else if (Cur = Part) and (S[I] >= '0') and (S[I] <= '9') then
      N := N * 10 + (Ord(S[I]) - Ord('0'));
  end;
  Result := N;
end;

function CompareVer(const A, B: String): Integer;
var
  I, X, Y: Integer;
begin
  Result := 0;
  for I := 1 to 4 do
  begin
    X := VerPart(A, I);
    Y := VerPart(B, I);
    if X < Y then
    begin
      Result := -1;
      Exit;
    end;
    if X > Y then
    begin
      Result := 1;
      Exit;
    end;
  end;
end;

function InitializeSetup(): Boolean;
var
  ResultCode: Integer;
  Installed: String;
begin
  if RegQueryStringValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{B7C0E5E2-9F3A-4D6B-8A1C-2E7F5D4A9C31}_is1', 'DisplayVersion', Installed) or
     RegQueryStringValue(HKLM, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{B7C0E5E2-9F3A-4D6B-8A1C-2E7F5D4A9C31}_is1', 'DisplayVersion', Installed) then
  begin
    if CompareVer(Installed, '{#AppVersion}') >= 0 then
    begin
      SuppressibleMsgBox('GigaDict ' + Installed + ' уже установлен: установленная версия не старше.', mbInformation, MB_OK, IDOK);
      Result := False;
      Exit;
    end;
  end;

  // Закрыть уже запущенный экземпляр, иначе файлы заняты.
  Exec('taskkill.exe', '/f /im {#AppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ResultCode: Integer;
begin
  if CurUninstallStep = usUninstall then
  begin
    Exec('taskkill.exe', '/f /im {#AppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    if (not UninstallSilent) and (MsgBox('Удалить настройки и логи GigaDict?', mbConfirmation, MB_YESNO) = IDYES) then
      DelTree(ExpandConstant('{userappdata}\GigaDict'), True, True, True);
  end;
end;















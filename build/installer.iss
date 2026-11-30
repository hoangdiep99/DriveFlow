; DriveFlow Windows Installer Script (Inno Setup 6)
#ifndef MyAppVersion
  #define MyAppVersion "2.5.0"
#endif
#ifndef MyAppSource
  #define MyAppSource "..\dist\DriveFlow"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
AppId={{8E6B3A42-9D1C-4B7E-A915-7C2E4F1D6B80}}
AppName=DriveFlow
AppVersion={#MyAppVersion}
AppVerName=DriveFlow {#MyAppVersion}
AppPublisher=DriveFlow
AppPublisherURL=https://hoangdiep99.github.io/DriveFlow/
AppSupportURL=https://github.com/hoangdiep99/DriveFlow/issues
AppUpdatesURL=https://hoangdiep99.github.io/DriveFlow/
DefaultDirName={autopf}\DriveFlow
DefaultGroupName=DriveFlow
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir={#MyOutputDir}
OutputBaseFilename=DriveFlow-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\DriveFlow.exe
UninstallDisplayName=DriveFlow
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=DriveFlow.exe
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Tạo lối tắt DriveFlow ngoài màn hình nền (Desktop)"; GroupDescription: "Tuỳ chọn bổ sung:"
Name: "autostart"; Description: "Khởi động ẩn cùng Windows (chạy ngầm dưới khay hệ thống)"; GroupDescription: "Tuỳ chọn bổ sung:"

[Files]
Source: "{#MyAppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\DriveFlow"; Filename: "{app}\DriveFlow.exe"
Name: "{autoprograms}\Gỡ cài đặt DriveFlow"; Filename: "{uninstallexe}"
Name: "{autodesktop}\DriveFlow"; Filename: "{app}\DriveFlow.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "DriveFlow"; ValueData: """{app}\DriveFlow.exe"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\DriveFlow.exe"; Description: "Mở DriveFlow ngay"; Flags: nowait postinstall skipifsilent
Filename: "{app}\DriveFlow.exe"; Flags: nowait; Check: WizardSilent

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  { Give running DriveFlow a short grace period to exit cleanly, then ensure no lock remains }
  Sleep(500);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM DriveFlow.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(350);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if not WizardIsTaskSelected('autostart') then
    begin
      RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'DriveFlow');
    end;
  end;
end;
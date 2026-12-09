; Inno Setup script for "Dust It Off!" — packs dist\DustItOff (made by PyInstaller) into an installer.
; Build with packaging\build.ps1, or: ISCC.exe packaging\dust_it_off.iss
;
; Installs per user without admin rights by default (Program Files if the user chooses
; "install for all users"). Settings / queue (%APPDATA%\DustItOff), qaac
; (%LOCALAPPDATA%\Programs\qaac) and the models (%LOCALAPPDATA%\splifft) are outside the
; install folder: updates keep them; the uninstaller offers to remove them.

#define AppName "Dust It Off!"
#define AppVersion "0.3.0"
#define AppExe "DustItOff.exe"
#define Dist "..\dist\DustItOff"

[Setup]
AppId={{6B0D6F0E-3C2B-4D7A-9E57-0F3D1A2B7C41}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=ugli
AppPublisherURL=https://buymeacoffee.com/ugli
DefaultDirName={autopf}\Dust It Off
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=DustItOff-{#AppVersion}-setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2/ultra64
; compress in a separate 64-bit process: the compiler itself is 32-bit and runs out of memory
LZMAUseSeparateProcess=yes
LZMANumBlockThreads=4
SolidCompression=no
; torch makes the package several GB: split the setup into setup.exe + .bin files
DiskSpanning=yes
DiskSliceSize=max
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "french"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[InstallDelete]
; files of an older version that a new one may not have
Type: filesandordirs; Name: "{app}\_internal"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent then
    if MsgBox('Also remove the settings, the queue, the separation models (about 1 GB) '
              + 'and the AAC encoder (qaac) downloaded by Dust It Off!?',
              mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
    begin
      DelTree(ExpandConstant('{userappdata}\DustItOff'), True, True, True);
      DelTree(ExpandConstant('{localappdata}\splifft'), True, True, True);
      DelTree(ExpandConstant('{localappdata}\Programs\qaac'), True, True, True);
    end;
end;

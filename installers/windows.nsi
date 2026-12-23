Unicode true
Name "MeshCompute Worker"
OutFile "MeshComputeWorker.exe"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\MeshCompute"
!define REGKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\MeshComputeWorker"
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Section "MeshCompute Worker"
    SetShellVarContext current
    SetOutPath "$INSTDIR"
    File "mesh-service.pyz"
    File "mesh-service.cmd"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    WriteRegStr HKCU "${REGKEY}" "DisplayName" "MeshCompute Worker"
    WriteRegStr HKCU "${REGKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    CreateShortcut "$SMPROGRAMS\MeshCompute Worker.lnk" "$SYSDIR\cmd.exe" '/K ""$INSTDIR\mesh-service.cmd" install --help"'
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    IfFileExists "$LOCALAPPDATA\MeshCompute\Service\.meshcompute-service" 0 remove
    nsExec::ExecToLog 'py -3 -I -B "$INSTDIR\mesh-service.pyz" uninstall'
    Pop $0
    StrCmp $0 "0" remove
    MessageBox MB_OK|MB_ICONSTOP "Could not remove the background task and credential. Run mesh-service uninstall and retry." /SD IDOK
    SetErrorLevel 1
    Abort
    remove:
    Delete "$SMPROGRAMS\MeshCompute Worker.lnk"
    DeleteRegKey HKCU "${REGKEY}"
    Delete "$INSTDIR\mesh-service.cmd"
    Delete "$INSTDIR\mesh-service.pyz"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
SectionEnd

Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)

pythonExe = fso.GetParentFolderName(scriptDir) & "\.venv\Scripts\pythonw.exe"
scriptFile = scriptDir & "\server.py"

If Not fso.FileExists(pythonExe) Then
    MsgBox "Nao encontrei " & pythonExe & vbCrLf & vbCrLf & _
        "O painel usa o ambiente virtual do monitor (pasta de cima).", vbCritical, "Ofertas"
    WScript.Quit 1
End If

Set objShell = CreateObject("WScript.Shell")
objShell.CurrentDirectory = scriptDir
objShell.Run """" & pythonExe & """ """ & scriptFile & """", 0, False

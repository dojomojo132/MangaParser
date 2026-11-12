' Bezokonnyi zapusk paneli "Manga - pechat": open-print-ui.ps1 v skrytom PowerShell (bez okna konsoli).
' Yarlyk: wscript.exe "D:\Git\MangaParser\open-print-ui.vbs"
Option Explicit
Dim sh, fso, dir
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & dir & "\open-print-ui.ps1""", 0, False

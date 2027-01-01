' 静默启动福袋助手桌面小窗（不弹黑框）；桌面快捷方式指向本文件
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
ps = root & "\douyin_guaji-test\desktop_notifier.ps1"
stateDir = root & "\douyin_guaji-test"
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & ps & """ -StateDir """ & stateDir & """"
sh.Run cmd, 0, False

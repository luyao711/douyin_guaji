@echo off
chcp 65001 >nul
set "ROOT=%~dp0"
if not exist "%ROOT%douyin_guaji-test\desktop_notifier.ps1" (
    echo 未找到桌面助手脚本。
    pause
    exit /b 1
)
REM 固定使用系统自带 Windows PowerShell 5.1：桌面 Toast 依赖 WinRT，在 PowerShell 7(pwsh) 下不可用
start "福袋桌面助手" /D "%ROOT%douyin_guaji-test" powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%ROOT%douyin_guaji-test\desktop_notifier.ps1" -StateDir "%ROOT%douyin_guaji-test"
echo 福袋桌面助手已启动。关闭该窗口不会停止主程序。

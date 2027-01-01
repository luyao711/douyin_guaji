@echo off
chcp 65001 >nul
set "ROOT=%~dp0"
set "PATH=%ROOT%tools\platform-tools;%PATH%"

REM 防休眠/防关屏由主程序运行时通过系统 API 自行申请，退出即自动恢复，不修改系统电源计划

if not exist "%ROOT%tools\Python311\python.exe" (
    echo [错误] 缺少内置 Python：%ROOT%tools\Python311\python.exe
    echo 请重新完整解压整个压缩包，不要只复制单个文件。
    pause
    exit /b 1
)
if not exist "%ROOT%.venv\Scripts\python.exe" (
    echo [错误] 缺少运行环境：%ROOT%.venv\Scripts\python.exe
    echo 请重新完整解压整个压缩包，不要只复制单个文件。
    pause
    exit /b 1
)

REM 便携自适应：把 .venv\pyvenv.cfg 重写为当前解压路径（换电脑/换盘符/换目录都能直接用）
"%ROOT%tools\Python311\python.exe" -c "import os,sys; root=os.path.abspath(sys.argv[1]); py=os.path.join(root,'tools','Python311'); cfg=os.path.join(root,'.venv','pyvenv.cfg'); open(cfg,'w',encoding='utf-8').write('home = '+py+'\ninclude-system-site-packages = false\nversion = 3.11.9\nexecutable = '+os.path.join(py,'python.exe')+'\n')" "%ROOT%."
if errorlevel 1 (
    echo [警告] 自动更新 .venv\pyvenv.cfg 失败，将继续尝试启动...
)

cd /d "%ROOT%douyin_guaji-test"
REM 固定使用系统自带 Windows PowerShell 5.1：桌面 Toast 依赖 WinRT，在 PowerShell 7(pwsh) 下不可用
start "福袋桌面助手" /D "%ROOT%douyin_guaji-test" powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%ROOT%douyin_guaji-test\desktop_notifier.ps1" -StateDir "%ROOT%douyin_guaji-test"
"%ROOT%.venv\Scripts\python.exe" -u douyin_guaji.py
pause

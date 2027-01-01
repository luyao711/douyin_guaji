@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "ROOT=%~dp0"
set "ADB=%ROOT%tools\platform-tools\adb.exe"
if not exist "%ADB%" (
  echo 未找到内置 adb：%ADB%
  pause
  exit /b 1
)
echo ============================================
echo 抖音福袋助手 · 无线 ADB 配对引导（Android 11+）
echo 请先让手机与电脑连同一个 Wi-Fi，并在手机打开：
echo   开发者选项 → 无线调试 → 使用配对码配对设备
echo ============================================
echo.
set "PAIR_ADDR="
set /p "PAIR_ADDR=请输入配对弹窗里的 IP:端口（直接回车跳过配对）: "
if not "%PAIR_ADDR%"=="" (
  echo.
  echo 即将执行 adb pair，按提示输入手机屏幕上的 6 位配对码...
  "%ADB%" pair "%PAIR_ADDR%"
  echo.
)
set "CONN_ADDR="
set /p "CONN_ADDR=请输入无线调试主页面上的 IP:端口（如 192.168.1.20:37000）: "
if "%CONN_ADDR%"=="" (
  echo 未输入连接地址，已退出。
  pause
  exit /b 1
)
echo.
echo 正在连接 %CONN_ADDR% ...
"%ADB%" connect "%CONN_ADDR%"
echo.
echo ===== 当前设备列表 =====
"%ADB%" devices
echo.
echo 看到 设备地址 device 即可启动福袋助手；
echo 多设备时设置环境变量 DOUYIN_DEVICE_ID=该设备地址 指定操作哪一台。
echo 手机重启/切换 Wi-Fi/长时间休眠后需重新运行本脚本连接。
pause
endlocal

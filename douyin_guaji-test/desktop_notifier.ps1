param(
    [string]$StateDir = $PSScriptRoot,
    [switch]$NoSound,
    [switch]$Check,
    [switch]$InitialExpanded
)

$ErrorActionPreference = 'Stop'
$StatePath = Join-Path $StateDir 'ui_state.json'
$SettingsPath = Join-Path $StateDir 'ui_settings.json'
$RootDir = Split-Path -Parent $StateDir
$script:PythonExe = Join-Path $RootDir '.venv\Scripts\python.exe'
$script:AdbExe = Join-Path $RootDir 'tools\platform-tools\adb.exe'
$script:LaunchedProc = $null
$script:ManualStopped = $false
$script:LastProcCheck = 0
$script:MainAlive = $false
try { $env:PATH = (Join-Path $RootDir 'tools\platform-tools') + ';' + $env:PATH } catch { }

function Get-MainProcessIds {
    # 返回本项目主程序（douyin_guaji.py）的 python 进程 PID 列表
    $ids = New-Object System.Collections.ArrayList
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            $cmd = [string]$p.CommandLine
            $exe = [string]$p.ExecutablePath
            if (-not $cmd) { continue }
            if ($cmd -notmatch 'douyin_guaji\.py') { continue }
            if (($exe -like "$RootDir\*") -or ($cmd -like "*$RootDir*") -or ($cmd -like "*$StateDir*")) {
                [void]$ids.Add([int]$p.ProcessId)
            }
        }
    } catch { }
    if ($script:LaunchedProc -and -not $script:LaunchedProc.HasExited) {
        try {
            if ($ids -notcontains [int]$script:LaunchedProc.Id) { [void]$ids.Add([int]$script:LaunchedProc.Id) }
        } catch { }
    }
    return @($ids)
}

function Stop-MainProcesses {
    # 强制结束本项目主程序及其子进程（含 OCR 子进程，taskkill /T 杀进程树），并兜底清理残留
    $ids = @(Get-MainProcessIds)
    foreach ($procId in $ids) {
        try { & taskkill.exe /PID $procId /T /F 2>$null | Out-Null } catch { }
        try { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue } catch { }
    }
    try {
        $left = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $cmd = [string]$_.CommandLine
            $exe = [string]$_.ExecutablePath
            $cmd -and (
                ($cmd -like '*douyin_guaji.py*') -or
                (($cmd -match 'multiprocessing\.spawn|-c\s+from multiprocessing') -and (($exe -like "$RootDir\*") -or ($cmd -like "*$RootDir*")))
            ) -and (($exe -like "$RootDir\*") -or ($cmd -like "*$RootDir*") -or ($cmd -like "*$StateDir*"))
        }
        foreach ($p in @($left)) {
            $pid2 = [int]$p.ProcessId
            if ($ids -notcontains $pid2) {
                try { & taskkill.exe /PID $pid2 /T /F 2>$null | Out-Null } catch { }
            }
        }
    } catch { }
}

function Stop-DouyinApp {
    # 通过 adb 强制停止抖音（前台界面 + 后台进程一并结束），返回是否执行成功
    try {
        if (-not (Test-Path -LiteralPath $script:AdbExe)) { return $false }
        $out = @(& $script:AdbExe devices 2>$null)
        $serial = $null
        foreach ($line in $out) {
            if ([string]$line -match '^(\S+)\s+device\b') { $serial = $Matches[1]; break }
        }
        if (-not $serial) { return $false }
        & $script:AdbExe -s $serial shell am force-stop com.ss.android.ugc.aweme 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Read-State {
    try {
        if (Test-Path -LiteralPath $StatePath) {
            return Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        }
    } catch { }
    return $null
}

function Get-RunView($State) {
    if ($null -eq $State) { return @('尚未收到主程序状态', '#8E8E93') }
    if (-not $State.running) {
        $label = switch ($State.run_status) {
            'night_stop' { '夜间停跑' }; 'resting' { '分段休息' }; 'stopped' { '已停止' }; default { '已停止' }
        }
        return @($label, '#8E8E93')
    }
    $heartbeat = 0.0
    try { $heartbeat = [double]$State.heartbeat_at } catch { }
    # 注意：PS 5.1 的 Get-Date -UFormat %s 有时区偏差（+8h），必须用 ToUnixTimeSeconds() 计算真实时间差
    $nowSec = [DateTimeOffset]::Now.ToUnixTimeSeconds()
    if (($nowSec - $heartbeat) -gt 90) {
        return @('主程序无响应', '#FF3B30')
    }
    switch ($State.run_status) {
        'running' { return @('运行中', '#34C759') }
        'resting' { return @('分段休息', '#FF9500') }
        'night_stop' { return @('夜间停跑', '#FF9500') }
        'low_battery' { return @('低电量停跑', '#FF3B30') }
        'error' { return @('运行异常', '#FF3B30') }
        'device_lost' { return @('设备连接丢失', '#FF3B30') }
        'captcha' { return @('等待人工验证', '#FF9500') }
        'starting' { return @('启动中', '#FF9500') }
        default { return @([string]$State.run_status, '#FF9500') }
    }
}

function Get-LayoutView($State) {
    # 设备/布局摘要（来自 ui_state.json 的 device_layout；与 desktop_notifier.py layout_text 保持一致）
    if ($null -eq $State -or $null -eq $State.device_layout) {
        return @{ Text = '设备/布局：等待主程序上报'; Tip = '' }
    }
    $dl = $State.device_layout
    $resText = ''
    try {
        $resArr = @($dl.resolution)
        if ($resArr.Count -ge 2) { $resText = '{0}×{1}' -f [int]$resArr[0], [int]$resArr[1] }
    } catch { }
    if (-not $resText) { return @{ Text = '设备/布局：等待主程序上报'; Tip = '' } }
    $model = if ($dl.model) { [string]$dl.model } else { '未知机型' }
    $devParts = @($model, $resText)
    try { if ([int]$dl.density -gt 0) { $devParts += ('{0}dpi' -f [int]$dl.density) } } catch { }
    $navMap = @{ '0' = '三键导航'; '1' = '双键导航'; '2' = '手势导航' }
    if ($null -ne $dl.nav_mode) {
        $navKey = [string]$dl.nav_mode
        if ($navMap.ContainsKey($navKey)) { $devParts += $navMap[$navKey] }
    }
    $sourceText = if ([string]$dl.source -eq 'preset') { '预设布局' } else { '锚点换算' }
    if ([bool]$dl.calibrated) {
        $td = 0; $bd = 0
        try { $td = [int]$dl.top_delta } catch { }
        try { $bd = [int]$dl.bottom_delta } catch { }
        $calText = ('已校准(上{0:+0;-0;0}/下{1:+0;-0;0})' -f $td, $bd)
    } else {
        $calText = '未校准'
    }
    $statusMap = @{ 'ok' = '通过'; 'calibrated' = '已校准'; 'rejected' = '拒绝校准'; 'skipped' = '未完成'; 'error' = 'OCR异常' }
    $statusKey = [string]$dl.anchor_status
    if ($statusKey -and $statusMap.ContainsKey($statusKey)) {
        $checkText = '锚点自检' + $statusMap[$statusKey]
        try {
            if ($dl.anchor_checked_ts) {
                $checkText += ' ' + [DateTimeOffset]::FromUnixTimeSeconds([long]$dl.anchor_checked_ts).ToLocalTime().ToString('HH:mm:ss')
            }
        } catch { }
    } else {
        $checkText = '锚点自检待执行'
    }
    $tipParts = @()
    if ($dl.anchor_message) { $tipParts += [string]$dl.anchor_message }
    if ($dl.douyin_version) { $tipParts += ('抖音 ' + [string]$dl.douyin_version) }
    return @{
        Text = ('设备：' + ($devParts -join ' · ') + "`n" + '布局：' + $sourceText + ' · ' + $calText + ' · ' + $checkText)
        Tip = ($tipParts -join ' · ')
    }
}

function Get-LayoutDetail($State) {
    # 展开面板锚点明细（与 desktop_notifier.py layout_detail_text 保持一致）
    if ($null -eq $State -or $null -eq $State.device_layout) { return '锚点自检：等待主程序上报' }
    $dl = $State.device_layout
    if ($null -eq $dl.resolution) { return '锚点自检：等待主程序上报' }
    $parts = @()
    foreach ($pair in @(@('top', '顶部'), @('bottom', '底部'))) {
        $side = $pair[0]; $label = $pair[1]
        $info = $null
        try {
            if ($dl.anchors) {
                if ($side -eq 'top') { $info = $dl.anchors.top } else { $info = $dl.anchors.bottom }
            }
        } catch { }
        if ($null -ne $info -and [bool]$info.found) {
            $suffix = ''
            if ([string]$info.kind -eq 'alt') { $suffix = '/备用锚点' }
            $parts += ('{0}“{1}”y={2}/期望{3}(Δ{4:+0;-0;0}{5})' -f $label, [string]$info.text, [int]$info.actual_y, [int]$info.expected_y, [int]$info.delta, $suffix)
        } else {
            $parts += ($label + '未命中')
        }
    }
    $text = '锚点自检：' + ($parts -join ' · ')
    if ($dl.douyin_version) { $text += ' · 抖音 ' + [string]$dl.douyin_version }
    try {
        if ($dl.anchor_checked_ts) {
            $text += ' · ' + [DateTimeOffset]::FromUnixTimeSeconds([long]$dl.anchor_checked_ts).ToLocalTime().ToString('HH:mm:ss')
        }
    } catch { }
    return $text
}

if ($Check) {
    $state = Read-State
    $view = Get-RunView $state
    $layoutView = Get-LayoutView $state
    [pscustomobject]@{
        status = $view[0]
        pending = if ($null -eq $state) { 0 } else { @($state.pending | Where-Object { $null -ne $_ }).Count }
        results = if ($null -eq $state) { 0 } else { @($state.recent_results | Where-Object { $null -ne $_ }).Count }
        layout = ($layoutView.Text -replace "`n", ' · ')
        layout_detail = (Get-LayoutDetail $state)
        state_dir = $StateDir
    } | ConvertTo-Json -Compress
    exit 0
}

Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class EdgeDockNative {
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
}
"@

$settings = [pscustomobject]@{
    topmost = $true; sound = $true; notified_results = @(); left = 80; top = 80
    expanded = $false; collapsed_width = 400; expanded_width = 780; only_wins = $false
    edge_dock = ''
}
try {
    if (Test-Path -LiteralPath $SettingsPath) {
        $saved = Get-Content -LiteralPath $SettingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($name in @('topmost','sound','notified_results','left','top','expanded','collapsed_width','expanded_width','only_wins','edge_dock')) {
            if ($null -ne $saved.$name) { $settings.$name = $saved.$name }
        }
        if ($null -ne $saved.width -and [double]$saved.width -ge 380 -and [double]$saved.width -le 430 -and $null -eq $saved.collapsed_width) {
            $settings.collapsed_width = 400
        }
    }
} catch { }
if ($InitialExpanded) { $settings.expanded = $true }

$script:Notified = @{}
$script:NotifiedOrder = New-Object System.Collections.ArrayList
foreach ($id in @($settings.notified_results)) {
    $key = [string]$id
    if ($key -and -not $script:Notified.ContainsKey($key)) {
        $script:Notified[$key] = $true
        [void]$script:NotifiedOrder.Add($key)
    }
}
$script:CurrentResults = @()
$script:FilteredResults = @()
$script:LastResultKey = $null
$script:OnlyWins = [bool]$settings.only_wins
$script:LastAlertBucket = ''

[xml]$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="福袋助手 · 测试模式" Width="400" SizeToContent="Height" MinWidth="405" MinHeight="180"
        WindowStartupLocation="Manual" Left="80" Top="80"
        FontFamily="Segoe UI, Microsoft YaHei UI" Foreground="#1C1C1E" Background="#F2F2F7">
  <Window.Resources>
    <Style x:Key="ModernBtn" TargetType="Button">
      <Setter Property="Background" Value="#E9E9EE"/>
      <Setter Property="Foreground" Value="#1C1C1E"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="FontWeight" Value="SemiBold"/>
      <Setter Property="Padding" Value="12,6"/>
      <Setter Property="Margin" Value="0,0,7,0"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="BorderThickness" Value="0"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="bd" Background="{TemplateBinding Background}" CornerRadius="14" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True"><Setter TargetName="bd" Property="Opacity" Value="0.86"/></Trigger>
              <Trigger Property="IsPressed" Value="True"><Setter TargetName="bd" Property="Opacity" Value="0.66"/></Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
      <Style.Triggers>
        <Trigger Property="IsEnabled" Value="False"><Setter Property="Opacity" Value="0.35"/></Trigger>
      </Style.Triggers>
    </Style>
    <Style x:Key="StartBtn" TargetType="Button" BasedOn="{StaticResource ModernBtn}">
      <Setter Property="Background" Value="#34C759"/>
      <Setter Property="Foreground" Value="#FFFFFF"/>
      <Setter Property="Padding" Value="16,6"/>
    </Style>
    <Style x:Key="StopBtn" TargetType="Button" BasedOn="{StaticResource ModernBtn}">
      <Setter Property="Background" Value="#FF3B30"/>
      <Setter Property="Foreground" Value="#FFFFFF"/>
      <Setter Property="Padding" Value="16,6"/>
      <Setter Property="Margin" Value="0"/>
    </Style>
    <Style x:Key="IosListView" TargetType="ListView">
      <Setter Property="Background" Value="Transparent"/>
      <Setter Property="BorderThickness" Value="0"/>
      <Setter Property="Foreground" Value="#1C1C1E"/>
      <Setter Property="FontSize" Value="12"/>
    </Style>
    <Style x:Key="IosHeader" TargetType="GridViewColumnHeader">
      <Setter Property="Background" Value="Transparent"/>
      <Setter Property="Foreground" Value="#6C6C70"/>
      <Setter Property="FontSize" Value="11"/>
      <Setter Property="FontWeight" Value="SemiBold"/>
      <Setter Property="Padding" Value="8,5"/>
      <Setter Property="HorizontalContentAlignment" Value="Left"/>
      <Setter Property="BorderThickness" Value="0"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="GridViewColumnHeader">
            <Border Background="{TemplateBinding Background}" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="{TemplateBinding HorizontalContentAlignment}" VerticalAlignment="Center" RecognizesAccessKey="True"/>
            </Border>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="IosSwitch" TargetType="CheckBox">
      <Setter Property="Foreground" Value="#1C1C1E"/>
      <Setter Property="FontSize" Value="12"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="CheckBox">
            <StackPanel Orientation="Horizontal" Background="Transparent">
              <Border x:Name="track" Width="38" Height="22" CornerRadius="11" Background="#E3E3E8" VerticalAlignment="Center">
                <Ellipse x:Name="knob" Width="18" Height="18" Fill="#FFFFFF" HorizontalAlignment="Left" Margin="2,0,0,0"/>
              </Border>
              <ContentPresenter Margin="7,0,0,0" VerticalAlignment="Center" RecognizesAccessKey="True"/>
            </StackPanel>
            <ControlTemplate.Triggers>
              <Trigger Property="IsChecked" Value="True">
                <Setter TargetName="track" Property="Background" Value="#34C759"/>
                <Setter TargetName="knob" Property="HorizontalAlignment" Value="Right"/>
                <Setter TargetName="knob" Property="Margin" Value="0,0,2,0"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False"><Setter Property="Opacity" Value="0.4"/></Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
  </Window.Resources>

  <ScrollViewer x:Name="RootScroll" VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Disabled" Focusable="False">
  <Grid Margin="14">
    <Grid.RowDefinitions>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
    </Grid.RowDefinitions>

    <Grid Grid.Row="0">
      <Grid.ColumnDefinitions>
        <ColumnDefinition Width="*"/>
        <ColumnDefinition Width="Auto"/>
      </Grid.ColumnDefinitions>
      <Border Grid.Column="0" x:Name="RunBadge" Background="#EFEFF4" CornerRadius="16" Padding="12,6" HorizontalAlignment="Left" BorderBrush="#DCDCE1" BorderThickness="1">
        <StackPanel Orientation="Horizontal">
          <Ellipse x:Name="RunDot" Width="8" Height="8" Fill="#8E8E93" VerticalAlignment="Center" Margin="0,0,7,0"/>
          <TextBlock x:Name="RunLabel" Text="等待主程序状态" Foreground="#8E8E93" FontSize="13" FontWeight="SemiBold" VerticalAlignment="Center"/>
        </StackPanel>
      </Border>
      <StackPanel Grid.Column="1" Orientation="Horizontal">
        <Button x:Name="DockButton" Style="{StaticResource ModernBtn}" Content="贴边隐藏" ToolTip="贴到最近的屏幕边缘：鼠标移开后自动隐藏，移到边缘蓝色把手唤出" Margin="0,0,7,0"/>
        <Button x:Name="PinButton" Style="{StaticResource ModernBtn}" Content="取消置顶" Margin="0,0,7,0"/>
        <Button x:Name="ExpandButton" Style="{StaticResource ModernBtn}" Content="详情 ▾" Margin="0"/>
      </StackPanel>
    </Grid>

    <StackPanel Grid.Row="1" Orientation="Horizontal" Margin="0,11,0,0">
      <Button x:Name="StartButton" Style="{StaticResource StartBtn}" Content="▶ 打开" ToolTip="开始运行脚本（主程序）" Margin="0,0,7,0"/>
      <Button x:Name="StopButton" Style="{StaticResource StopBtn}" Content="■ 关闭" ToolTip="停止脚本、结束后台进程并退出抖音"/>
    </StackPanel>

    <Border Grid.Row="2" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="16" Padding="13,10" Margin="0,12,0,0">
      <StackPanel>
        <TextBlock x:Name="SummaryLabel" Foreground="#6C6C70" FontSize="12" TextTrimming="CharacterEllipsis" Text="本机时间 --:--:--"/>
        <TextBlock x:Name="DeviceLayoutLabel" Foreground="#8E8E93" FontSize="11.5" TextWrapping="Wrap" Margin="0,4,0,0" Text="设备/布局：等待主程序上报"/>
        <TextBlock FontSize="12.5" Margin="0,5,0,0">
          <Run Text="今日参与 " Foreground="#6C6C70"/>
          <Run x:Name="RunDailyJoin" Text="0/0" Foreground="#1C1C1E" FontWeight="SemiBold"/>
          <Run Text="    花钻 " Foreground="#6C6C70"/>
          <Run x:Name="RunFanClub" Text="0/20" Foreground="#B25000" FontWeight="SemiBold"/>
          <Run Text="    待开奖 " Foreground="#6C6C70"/>
          <Run x:Name="RunPendingCount" Text="0" Foreground="#007AFF" FontWeight="SemiBold"/>
        </TextBlock>
      </StackPanel>
    </Border>

    <Border Grid.Row="3" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="14" Padding="12,8" Margin="0,8,0,0">
      <TextBlock x:Name="ActionLabel" Text="当前：正在初始化" FontSize="12" Foreground="#6C6C70" TextWrapping="Wrap"/>
    </Border>

    <ScrollViewer Grid.Row="4" x:Name="CompactPendingBox" MaxHeight="250" VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Disabled" Margin="0,8,0,0">
      <ItemsControl x:Name="CompactPending">
        <ItemsControl.ItemTemplate>
          <DataTemplate>
            <Border CornerRadius="14" Padding="11,8" Margin="0,0,0,7" BorderBrush="#E5E5EA" BorderThickness="1">
              <Border.Style>
                <Style TargetType="Border">
                  <Setter Property="Background" Value="#FFFFFF"/>
                  <Style.Triggers>
                    <DataTrigger Binding="{Binding Urgency}" Value="1"><Setter Property="Background" Value="#FFF7E8"/><Setter Property="BorderBrush" Value="#FFD9A0"/></DataTrigger>
                    <DataTrigger Binding="{Binding Urgency}" Value="2"><Setter Property="Background" Value="#FFEFEE"/><Setter Property="BorderBrush" Value="#FFB4AE"/></DataTrigger>
                  </Style.Triggers>
                </Style>
              </Border.Style>
              <Grid>
                <Grid.ColumnDefinitions>
                  <ColumnDefinition Width="*"/>
                  <ColumnDefinition Width="Auto"/>
                </Grid.ColumnDefinitions>
                <StackPanel Grid.Column="0" VerticalAlignment="Center" Margin="0,0,8,0">
                  <TextBlock Text="{Binding Prize}" FontSize="13.5" FontWeight="SemiBold" Foreground="#1C1C1E" TextTrimming="CharacterEllipsis"/>
                  <StackPanel Orientation="Horizontal" Margin="0,4,0,0">
                    <Border Background="{Binding TagBg}" CornerRadius="6" Padding="6,1" Margin="0,0,6,0" VerticalAlignment="Center">
                      <TextBlock Text="{Binding Tag}" Foreground="{Binding TagFg}" FontSize="10" FontWeight="SemiBold"/>
                    </Border>
                    <TextBlock Text="{Binding Sub}" FontSize="11" Foreground="#6C6C70" TextTrimming="CharacterEllipsis"/>
                  </StackPanel>
                </StackPanel>
                <StackPanel Grid.Column="1" VerticalAlignment="Center">
                  <TextBlock Text="{Binding Countdown}" FontSize="20" FontWeight="SemiBold" Foreground="#1C1C1E" HorizontalAlignment="Right" FontFamily="Segoe UI, Microsoft YaHei UI"/>
                  <TextBlock Text="{Binding State}" FontSize="11" Foreground="#6C6C70" HorizontalAlignment="Right" Margin="0,1,0,0"/>
                </StackPanel>
              </Grid>
            </Border>
          </DataTemplate>
        </ItemsControl.ItemTemplate>
      </ItemsControl>
    </ScrollViewer>

    <Border Grid.Row="5" x:Name="CompactResultBox" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="14" Padding="12,9" Margin="0,2,0,0">
      <TextBlock x:Name="LatestResult" Foreground="#6C6C70" FontSize="12" TextWrapping="Wrap" MaxHeight="34" Text="最近：暂无开奖结果"/>
    </Border>

    <Grid Grid.Row="6" x:Name="ExpandedPanel" Visibility="Collapsed" Margin="0,12,0,0">
      <Grid.RowDefinitions>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
        <RowDefinition Height="Auto"/>
      </Grid.RowDefinitions>

      <TextBlock Grid.Row="0" Text="待开奖列表" FontWeight="SemiBold" FontSize="12" Foreground="#6C6C70"/>
      <Border Grid.Row="1" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="12" Padding="1" Margin="0,6,0,10">
        <ListView Grid.Row="1" x:Name="PendingList" Style="{StaticResource IosListView}" Height="150" ScrollViewer.HorizontalScrollBarVisibility="Disabled">
          <ListView.Resources>
            <Style TargetType="GridViewColumnHeader" BasedOn="{StaticResource IosHeader}"/>
          </ListView.Resources>
          <ListView.View><GridView>
            <GridViewColumn Header="剩余" Width="60" DisplayMemberBinding="{Binding Countdown}"/>
            <GridViewColumn Header="类型" Width="42" DisplayMemberBinding="{Binding Kind}"/>
            <GridViewColumn Header="奖池" Width="46" DisplayMemberBinding="{Binding Tag}"/>
            <GridViewColumn Header="人数/份数" Width="112" DisplayMemberBinding="{Binding PoolInfo}"/>
            <GridViewColumn Header="奖品" Width="280" DisplayMemberBinding="{Binding Prize}"/>
            <GridViewColumn Header="参与" Width="64" DisplayMemberBinding="{Binding Participation}"/>
            <GridViewColumn Header="直播间" Width="112" DisplayMemberBinding="{Binding Room}"/>
          </GridView></ListView.View>
          <ListView.ItemContainerStyle><Style TargetType="ListViewItem">
            <Setter Property="Foreground" Value="#1C1C1E"/>
            <Setter Property="Padding" Value="0,3"/>
            <Setter Property="HorizontalContentAlignment" Value="Stretch"/>
            <Setter Property="Template">
              <Setter.Value>
                <ControlTemplate TargetType="ListViewItem">
                  <Border Background="{TemplateBinding Background}" CornerRadius="8" Margin="5,1" Padding="3,2">
                    <GridViewRowPresenter Content="{TemplateBinding Content}" Columns="{Binding Path=(GridView.ColumnCollection), RelativeSource={RelativeSource TemplatedParent}}" VerticalAlignment="Center"/>
                  </Border>
                </ControlTemplate>
              </Setter.Value>
            </Setter>
            <Style.Triggers>
              <DataTrigger Binding="{Binding Urgency}" Value="1"><Setter Property="Background" Value="#FFF7E8"/><Setter Property="Foreground" Value="#8A5A00"/></DataTrigger>
              <DataTrigger Binding="{Binding Urgency}" Value="2"><Setter Property="Background" Value="#FFEFEE"/><Setter Property="Foreground" Value="#B25000"/></DataTrigger>
              <Trigger Property="IsSelected" Value="True"><Setter Property="Background" Value="#E5F1FF"/><Setter Property="Foreground" Value="#1C1C1E"/></Trigger>
            </Style.Triggers>
          </Style></ListView.ItemContainerStyle>
        </ListView>
      </Border>

      <Grid Grid.Row="2">
        <Grid.ColumnDefinitions><ColumnDefinition Width="*"/><ColumnDefinition Width="Auto"/></Grid.ColumnDefinitions>
        <StackPanel Grid.Column="0" Orientation="Horizontal">
          <TextBlock Text="最近结果" FontWeight="SemiBold" FontSize="12" Foreground="#6C6C70"/>
          <TextBlock Text="（双击查看详情原因；中奖记录永久保留）" Foreground="#8E8E93" FontSize="11" Margin="8,1,0,0"/>
        </StackPanel>
        <CheckBox Grid.Column="1" x:Name="OnlyWinsCheck" Style="{StaticResource IosSwitch}" Content="只看中奖" VerticalAlignment="Center"/>
      </Grid>
      <Border Grid.Row="3" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="12" Padding="1" Margin="0,6,0,8">
        <ListView Grid.Row="3" x:Name="ResultList" Style="{StaticResource IosListView}" Height="150" ScrollViewer.HorizontalScrollBarVisibility="Disabled">
          <ListView.Resources>
            <Style TargetType="GridViewColumnHeader" BasedOn="{StaticResource IosHeader}"/>
          </ListView.Resources>
          <ListView.View><GridView>
            <GridViewColumn Header="时间" Width="68" DisplayMemberBinding="{Binding Time}"/>
            <GridViewColumn Header="结果" Width="136" DisplayMemberBinding="{Binding Result}"/>
            <GridViewColumn Header="奖品" Width="314" DisplayMemberBinding="{Binding Prize}"/>
            <GridViewColumn Header="直播间" Width="195" DisplayMemberBinding="{Binding Room}"/>
          </GridView></ListView.View>
          <ListView.ItemContainerStyle><Style TargetType="ListViewItem">
            <Setter Property="Foreground" Value="#1C1C1E"/>
            <Setter Property="Padding" Value="0,3"/>
            <Setter Property="HorizontalContentAlignment" Value="Stretch"/>
            <Setter Property="Template">
              <Setter.Value>
                <ControlTemplate TargetType="ListViewItem">
                  <Border Background="{TemplateBinding Background}" CornerRadius="8" Margin="5,1" Padding="3,2">
                    <GridViewRowPresenter Content="{TemplateBinding Content}" Columns="{Binding Path=(GridView.ColumnCollection), RelativeSource={RelativeSource TemplatedParent}}" VerticalAlignment="Center"/>
                  </Border>
                </ControlTemplate>
              </Setter.Value>
            </Setter>
            <Style.Triggers>
              <DataTrigger Binding="{Binding IsWin}" Value="True"><Setter Property="Background" Value="#FFF7E0"/><Setter Property="Foreground" Value="#8A5A00"/></DataTrigger>
              <DataTrigger Binding="{Binding IsUnknown}" Value="True"><Setter Property="Background" Value="#FFF1E0"/><Setter Property="Foreground" Value="#B25000"/></DataTrigger>
              <Trigger Property="IsSelected" Value="True"><Setter Property="Background" Value="#E5F1FF"/><Setter Property="Foreground" Value="#1C1C1E"/></Trigger>
            </Style.Triggers>
          </Style></ListView.ItemContainerStyle>
        </ListView>
      </Border>

      <Border Grid.Row="4" Background="#FFFFFF" BorderBrush="#E5E5EA" BorderThickness="1" CornerRadius="12" Padding="10,7" Margin="0,0,0,8">
        <StackPanel>
          <TextBlock x:Name="SkipStatsLabel" Text="今日跳过统计：暂无数据" FontSize="11.5" Foreground="#6C6C70"/>
          <TextBlock x:Name="LayoutDetailLabel" Text="锚点自检：等待主程序上报" FontSize="11" Foreground="#8E8E93" TextWrapping="Wrap" Margin="0,4,0,0"/>
        </StackPanel>
      </Border>

      <Grid Grid.Row="5" Margin="0,0,0,4">
        <Grid.ColumnDefinitions><ColumnDefinition Width="*"/><ColumnDefinition Width="Auto"/></Grid.ColumnDefinitions>
        <StackPanel Grid.Column="0" Orientation="Horizontal">
          <Button x:Name="ScreenshotButton" Style="{StaticResource ModernBtn}" Content="查看选中截图"/>
          <Button x:Name="DetailButton" Style="{StaticResource ModernBtn}" Content="查看详情原因" Margin="4,0,0,0"/>
        </StackPanel>
        <TextBlock Grid.Column="1" Text="关闭此窗口不会停止主程序；停止请点上方「■ 关闭」" Foreground="#8E8E93" FontSize="11" VerticalAlignment="Center"/>
      </Grid>
    </Grid>

    <TextBlock Grid.Row="7" x:Name="Footer" Foreground="#8E8E93" FontSize="11" TextWrapping="Wrap" MaxHeight="32" Margin="2,6,0,0"/>
  </Grid>
  </ScrollViewer>
</Window>
'@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$window = [Windows.Markup.XamlReader]::Load($reader)
$RunBadge = $window.FindName('RunBadge')
$RunDot = $window.FindName('RunDot')
$RunLabel = $window.FindName('RunLabel')
$SummaryLabel = $window.FindName('SummaryLabel')
$DeviceLayoutLabel = $window.FindName('DeviceLayoutLabel')
$RunDailyJoin = $window.FindName('RunDailyJoin')
$RunFanClub = $window.FindName('RunFanClub')
$RunPendingCount = $window.FindName('RunPendingCount')
$ActionLabel = $window.FindName('ActionLabel')
$CompactPendingBox = $window.FindName('CompactPendingBox')
$RootScroll = $window.FindName('RootScroll')
$CompactPending = $window.FindName('CompactPending')
$CompactResultBox = $window.FindName('CompactResultBox')
$LatestResult = $window.FindName('LatestResult')
$ExpandedPanel = $window.FindName('ExpandedPanel')
$PendingList = $window.FindName('PendingList')
$ResultList = $window.FindName('ResultList')
$OnlyWinsCheck = $window.FindName('OnlyWinsCheck')
$SkipStatsLabel = $window.FindName('SkipStatsLabel')
$LayoutDetailLabel = $window.FindName('LayoutDetailLabel')
$Footer = $window.FindName('Footer')
$DockButton = $window.FindName('DockButton')
$PinButton = $window.FindName('PinButton')
$ExpandButton = $window.FindName('ExpandButton')
$ScreenshotButton = $window.FindName('ScreenshotButton')
$DetailButton = $window.FindName('DetailButton')
$StartButton = $window.FindName('StartButton')
$StopButton = $window.FindName('StopButton')
$StartButton.IsEnabled = $true
$StopButton.IsEnabled = $false

$window.Left = [double]$settings.left
$window.Top = [double]$settings.top
$window.Topmost = [bool]$settings.topmost
$PinButton.Content = if ($window.Topmost) { '取消置顶' } else { '窗口置顶' }

$script:IsExpanded = [bool]$settings.expanded
$script:CollapsedW = [Math]::Min(640, [Math]::Max(405, [double]$settings.collapsed_width))
$script:ExpandedW = [Math]::Min(1200, [Math]::Max(780, [double]$settings.expanded_width))
$OnlyWinsCheck.IsChecked = $script:OnlyWins
$brushConverter = New-Object System.Windows.Media.BrushConverter
$script:WorkArea = [System.Windows.SystemParameters]::WorkArea
# 限制内容最大高度（预留标题栏/边框约 46 DIP），保证窗口永远不超出屏幕工作区；内容超高时内部滚动
$RootScroll.MaxHeight = [Math]::Max(220.0, [double]$script:WorkArea.Height - 46.0)

# ── 贴边自动隐藏（停靠左/右屏幕边缘，鼠标移开自动收起为蓝色把手，悬停唤出）──
$script:DockSide = ''
$script:DockShown = $true
$script:DockSliding = $false
$script:DockOutsideSince = 0.0
$script:DockHideDelayMs = 900.0
$script:DockExpectedLeft = [double]$window.Left
$script:DockWorkArea = $script:WorkArea
$script:DockHandle = $null
$script:DockHandleScale = $null
$script:DockHandleVisible = $false
$script:DockHandleShowing = $false
$script:DockRevealRequested = $false
$script:DockHandleHwnd = [IntPtr]::Zero
$script:DockHandleRect = $null
$script:DockHandleHeight = 72.0
$script:DockHandleWidth = 8.0
$script:MainHwnd = [IntPtr]::Zero
$script:ModalOpen = $false

function Get-DockShownLeft {
    $wa = $script:DockWorkArea
    if ($script:DockSide -eq 'right') { return [double]($wa.Right - $window.Width) }
    return [double]$wa.Left
}

function Get-DockHiddenLeft {
    $wa = $script:DockWorkArea
    if ($script:DockSide -eq 'right') { return [double]$wa.Right }
    return [double]($wa.Left - $window.Width)
}

function Get-MainWindowRect {
    try {
        if ($script:MainHwnd -eq [IntPtr]::Zero) {
            $helper = New-Object System.Windows.Interop.WindowInteropHelper($window)
            $script:MainHwnd = [IntPtr]$helper.Handle
        }
        if ($script:MainHwnd -eq [IntPtr]::Zero) { return $null }
        $r = New-Object 'EdgeDockNative+RECT'
        if ([EdgeDockNative]::GetWindowRect($script:MainHwnd, [ref]$r)) { return $r }
    } catch { }
    return $null
}

function Test-CursorInRect($rect, [int]$padX, [int]$padY) {
    if ($null -eq $rect) { return $false }
    try {
        $pt = New-Object 'EdgeDockNative+POINT'
        if (-not [EdgeDockNative]::GetCursorPos([ref]$pt)) { return $false }
        return ($pt.X -ge ($rect.Left - $padX) -and $pt.X -le ($rect.Right + $padX) -and $pt.Y -ge ($rect.Top - $padY) -and $pt.Y -le ($rect.Bottom + $padY))
    } catch { return $false }
}

# 用 WPF 动画时钟驱动 Window.Left（约 60fps 逐帧插值），比脚本定时器步进顺滑
$script:DockAnimTarget = 0.0
$script:DockAnimTimer = New-Object System.Windows.Threading.DispatcherTimer
$script:DockAnimTimer.Add_Tick({
    $script:DockAnimTimer.Stop()
    try {
        $window.Left = [double]$script:DockAnimTarget
        $window.BeginAnimation([System.Windows.Window]::LeftProperty, $null)
    } catch { }
    $script:DockExpectedLeft = [double]$script:DockAnimTarget
    $script:DockSliding = $false
    # 收起动画完成的瞬间立即亮出边缘把手，避免中间空档
    if ($script:DockSide -and -not $script:DockShown) { Show-DockHandle }
})

function Move-MainWindowLeft([double]$target, [int]$durationMs = 240, [string]$ease = 'out') {
    $from = [double]$window.Left
    if ([Math]::Abs($from - $target) -lt 0.5) {
        $script:DockAnimTimer.Stop()
        try { $window.BeginAnimation([System.Windows.Window]::LeftProperty, $null) } catch { }
        $script:DockExpectedLeft = $target
        $window.Left = $target
        $script:DockSliding = $false
        return
    }
    $script:DockAnimTarget = $target
    $script:DockExpectedLeft = $target
    $script:DockSliding = $true
    try {
        $anim = New-Object System.Windows.Media.Animation.DoubleAnimation
        $anim.From = $from
        $anim.To = $target
        $anim.Duration = New-Object System.Windows.Duration -ArgumentList ([TimeSpan]::FromMilliseconds($durationMs))
        $anim.FillBehavior = [System.Windows.Media.Animation.FillBehavior]::HoldEnd
        if ($ease -eq 'spring') {
            # 唤出：缓出 + 极轻微回弹落位（约 3~4 DIP），更有弹性
            $easing = New-Object System.Windows.Media.Animation.BackEase
            $easing.Amplitude = 0.12
            $easing.EasingMode = [System.Windows.Media.Animation.EasingMode]::EaseOut
        } elseif ($ease -eq 'in') {
            # 收起：慢起加速滑出屏幕
            $easing = New-Object System.Windows.Media.Animation.QuarticEase
            $easing.EasingMode = [System.Windows.Media.Animation.EasingMode]::EaseIn
        } else {
            $easing = New-Object System.Windows.Media.Animation.CubicEase
            $easing.EasingMode = [System.Windows.Media.Animation.EasingMode]::EaseOut
        }
        $anim.EasingFunction = $easing
        $window.BeginAnimation([System.Windows.Window]::LeftProperty, $anim)
        $script:DockAnimTimer.Stop()
        $script:DockAnimTimer.Interval = [TimeSpan]::FromMilliseconds($durationMs + 60)
        $script:DockAnimTimer.Start()
    } catch {
        $script:DockAnimTimer.Stop()
        try { $window.BeginAnimation([System.Windows.Window]::LeftProperty, $null) } catch { }
        $window.Left = $target
        $script:DockSliding = $false
    }
}

function Ensure-DockHandle {
    if ($null -ne $script:DockHandle) { return $script:DockHandle }
    $hw = New-Object System.Windows.Window
    $hw.WindowStyle = [System.Windows.WindowStyle]::None
    $hw.AllowsTransparency = $true
    $hw.Background = [System.Windows.Media.Brushes]::Transparent
    $hw.ShowInTaskbar = $false
    $hw.Topmost = $true
    $hw.ResizeMode = [System.Windows.ResizeMode]::NoResize
    $hw.Width = $script:DockHandleWidth
    $hw.Height = $script:DockHandleHeight
    $hw.ShowActivated = $false
    $bd = New-Object System.Windows.Controls.Border
    $bd.CornerRadius = New-Object System.Windows.CornerRadius -ArgumentList ([double]4)
    $bd.Background = $brushConverter.ConvertFromString('#EB007AFF')
    $bd.RenderTransformOrigin = New-Object System.Windows.Point -ArgumentList ([double]0.5), ([double]0.5)
    $scale = New-Object System.Windows.Media.ScaleTransform -ArgumentList ([double]1), ([double]1)
    $bd.RenderTransform = $scale
    $hw.Content = $bd
    # 鼠标进入把手立即唤出（无需等轮询 tick），点击把手同样唤出
    $hw.Add_MouseEnter({ if ($script:DockHandleShowing) { $script:DockRevealRequested = $true } else { Invoke-DockReveal } })
    $hw.Add_MouseLeftButtonDown({ if ($script:DockHandleShowing) { $script:DockRevealRequested = $true } else { Invoke-DockReveal } })
    $script:DockHandle = $hw
    $script:DockHandleScale = $scale
    $script:DockHandleVisible = $false
    $script:DockHandleHwnd = [IntPtr]::Zero
    $script:DockHandleRect = $null
    return $hw
}

function Show-DockHandle {
    try {
        $hw = Ensure-DockHandle
        $wa = $script:DockWorkArea
        $hh = [double]$script:DockHandleHeight
        $mainH = 0.0
        try { $mainH = [double]$window.ActualHeight } catch { }
        $top = [double]$window.Top + ($mainH - $hh) / 2.0
        if ($top -lt ($wa.Top + 8)) { $top = $wa.Top + 8 }
        if (($top + $hh) -gt ($wa.Bottom - 8)) { $top = $wa.Bottom - 8 - $hh }
        $left = if ($script:DockSide -eq 'right') { [double]$wa.Right - $script:DockHandleWidth } else { [double]$wa.Left }
        $hw.Left = $left
        $hw.Top = [double]$top
        if (-not $script:DockHandleVisible) {
            $script:DockHandleVisible = $true
            $script:DockHandleShowing = $true
            $script:DockRevealRequested = $false
            try {
                $hw.BeginAnimation([System.Windows.Window]::OpacityProperty, $null)
                $hw.Opacity = 0.0
                $hw.Show()
                $fade = New-Object System.Windows.Media.Animation.DoubleAnimation
                $fade.From = 0.0
                $fade.To = 1.0
                $fade.Duration = New-Object System.Windows.Duration -ArgumentList ([TimeSpan]::FromMilliseconds(140))
                $hw.BeginAnimation([System.Windows.Window]::OpacityProperty, $fade)
                if ($null -ne $script:DockHandleScale) {
                    # 把手从中间纵向弹出（ScaleY 0.45 → 1，轻微回弹）
                    $pop = New-Object System.Windows.Media.Animation.DoubleAnimation
                    $pop.From = 0.45
                    $pop.To = 1.0
                    $pop.Duration = New-Object System.Windows.Duration -ArgumentList ([TimeSpan]::FromMilliseconds(300))
                    $popEase = New-Object System.Windows.Media.Animation.BackEase
                    $popEase.Amplitude = 0.22
                    $popEase.EasingMode = [System.Windows.Media.Animation.EasingMode]::EaseOut
                    $pop.EasingFunction = $popEase
                    $script:DockHandleScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $pop)
                }
            } catch {
                $hw.Opacity = 1.0
                $script:DockHandleShowing = $false
                $script:DockHandleVisible = $false
                return
            }
            $script:DockHandleShowing = $false
            if ($script:DockRevealRequested) {
                # 把手刚出现时鼠标就已停在边缘：直接唤出主窗口，不再显示把手
                $script:DockRevealRequested = $false
                Invoke-DockReveal
                return
            }
        }
        if ($script:DockHandleHwnd -eq [IntPtr]::Zero) {
            $helper = New-Object System.Windows.Interop.WindowInteropHelper($hw)
            $script:DockHandleHwnd = [IntPtr]$helper.Handle
        }
        $r = New-Object 'EdgeDockNative+RECT'
        if ([EdgeDockNative]::GetWindowRect($script:DockHandleHwnd, [ref]$r)) { $script:DockHandleRect = $r }
    } catch { }
}

function Hide-DockHandle {
    try {
        if ($script:DockHandleVisible -and $null -ne $script:DockHandle) {
            $script:DockHandle.BeginAnimation([System.Windows.Window]::OpacityProperty, $null)
            $script:DockHandle.Opacity = 1.0
            if ($null -ne $script:DockHandleScale) {
                $script:DockHandleScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $null)
                $script:DockHandleScale.ScaleY = 1.0
            }
            $script:DockHandle.Hide()
        }
    } catch { }
    $script:DockHandleVisible = $false
    $script:DockHandleRect = $null
    $script:DockRevealRequested = $false
}

function Invoke-DockReveal {
    if (-not $script:DockSide -or $script:DockShown -or $script:DockSliding) { return }
    $script:DockShown = $true
    $script:DockOutsideSince = 0
    Hide-DockHandle
    Move-MainWindowLeft (Get-DockShownLeft) 360 'spring'
}

function Update-DockButton {
    if ($script:DockSide) {
        $DockButton.Content = '已贴边'
        $DockButton.ToolTip = '已贴边自动隐藏：鼠标移开后自动收起到屏幕边缘，移到边缘蓝色把手可唤出；点击恢复普通窗口'
    } else {
        $DockButton.Content = '贴边隐藏'
        $DockButton.ToolTip = '贴到最近的屏幕边缘：鼠标移开后自动隐藏，移到边缘蓝色把手唤出'
    }
}

function Reset-DockState {
    $script:DockSide = ''
    $script:DockShown = $true
    $script:DockOutsideSince = 0.0
    Hide-DockHandle
    Update-DockButton
}

$script:DockTimer = New-Object System.Windows.Threading.DispatcherTimer
$script:DockTimer.Interval = [TimeSpan]::FromMilliseconds(100)
$script:DockTimer.Add_Tick({
    if (-not $script:DockSide -or $script:DockSliding) { return }
    if ($script:ModalOpen) { $script:DockOutsideSince = 0; return }
    if ($window.WindowState -ne [System.Windows.WindowState]::Normal) { return }
    $wr = Get-MainWindowRect
    if ($null -eq $wr) { return }
    $nowMs = [DateTime]::Now.Ticks / 10000.0
    if ($script:DockShown) {
        if ($script:DockHandleVisible) { Hide-DockHandle }
        if (Test-CursorInRect $wr 4 4) { $script:DockOutsideSince = 0; return }
        if ($script:DockOutsideSince -le 0) { $script:DockOutsideSince = $nowMs; return }
        if (($nowMs - $script:DockOutsideSince) -ge $script:DockHideDelayMs) {
            $script:DockShown = $false
            $script:DockOutsideSince = 0
            Move-MainWindowLeft (Get-DockHiddenLeft) 340 'in'
        }
    } else {
        Show-DockHandle
        if (Test-CursorInRect $script:DockHandleRect 12 10) { Invoke-DockReveal }
    }
})

function Apply-ExpandedView {
    if ($script:IsExpanded) {
        $ExpandedPanel.Visibility = 'Visible'
        $CompactPendingBox.Visibility = 'Collapsed'
        $CompactResultBox.Visibility = 'Collapsed'
        $ExpandButton.Content = '收起 ▴'
        $window.Width = [double]$script:ExpandedW
    } else {
        $ExpandedPanel.Visibility = 'Collapsed'
        $CompactPendingBox.Visibility = 'Visible'
        $CompactResultBox.Visibility = 'Visible'
        $ExpandButton.Content = '详情 ▾'
        $window.Width = [double]$script:CollapsedW
    }
    if ($script:DockSide) {
        $newLeft = Get-DockShownLeft
        $script:DockExpectedLeft = [double]$newLeft
        $window.Left = $newLeft
    }
}

Apply-ExpandedView

$script:DockSide = [string]$settings.edge_dock
if (@('left','right') -notcontains $script:DockSide) { $script:DockSide = '' }
Update-DockButton
if ($script:DockSide) {
    $wa = $script:DockWorkArea
    if ($window.Top -lt $wa.Top) { $window.Top = [double]$wa.Top }
    if (($window.Top + 160) -gt $wa.Bottom) { $window.Top = [double]$wa.Bottom - 220 }
    if ($window.Top -lt $wa.Top) { $window.Top = [double]$wa.Top }
    $script:DockExpectedLeft = Get-DockShownLeft
    $window.Left = $script:DockExpectedLeft
}
$script:DockTimer.Start()

function Show-ModalMessage([string]$Text, [string]$Title) {
    $script:ModalOpen = $true
    try { [System.Windows.MessageBox]::Show($Text, $Title) | Out-Null } finally { $script:ModalOpen = $false }
}

function Save-Settings {
    $settings.topmost = $window.Topmost
    $settings.left = $window.Left
    if ($script:DockSide -and -not $script:DockShown) { $settings.left = Get-DockShownLeft }
    $settings.top = $window.Top
    $settings.expanded = $script:IsExpanded
    $settings.only_wins = $script:OnlyWins
    $settings.edge_dock = $script:DockSide
    if ($script:IsExpanded) {
        $settings.expanded_width = [Math]::Max(780, $window.Width)
    } else {
        $settings.collapsed_width = [Math]::Max(405, $window.Width)
    }
    $settings.notified_results = @($script:NotifiedOrder | Select-Object -Last 100)
    try {
        $json = $settings | ConvertTo-Json -Depth 5
        $tmp = $SettingsPath + '.tmp'
        Set-Content -LiteralPath $tmp -Value $json -Encoding UTF8
        Move-Item -LiteralPath $tmp -Destination $SettingsPath -Force
    } catch { }
}

function Show-Toast([string]$Title, [string]$Message) {
    try {
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
        [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
        $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
        $texts = $xml.GetElementsByTagName('text')
        [void]$texts.Item(0).AppendChild($xml.CreateTextNode($Title))
        [void]$texts.Item(1).AppendChild($xml.CreateTextNode($Message))
        $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
        $app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
    } catch { }
}

function Format-Countdown($DrawTs, $Now) {
    try { $remaining = [int][Math]::Floor([double]$DrawTs - [double]$Now) } catch { return '--:--' }
    if ($remaining -le 0) { return '开奖确认中' }
    return '{0:D2}:{1:D2}' -f [int][Math]::Floor($remaining / 60), ($remaining % 60)
}

function Format-DrawClock($DrawTs) {
    try { return [DateTimeOffset]::FromUnixTimeSeconds([long][Math]::Floor([double]$DrawTs)).ToLocalTime().ToString('HH:mm:ss') } catch { return '--:--:--' }
}

function Format-TimeOrDash($Ts) {
    try { return [DateTimeOffset]::FromUnixTimeSeconds([long]$Ts).ToLocalTime().ToString('HH:mm:ss') } catch { return '--:--:--' }
}

function Get-ResultLabel($Status) {
    switch ([string]$Status) {
        'win' { return '已中奖（仅记录）' }
        'tuangou_win' { return '中奖/资格（未购买）' }
        'no_award' { return '未中奖' }
        default { return '结果未确认' }
    }
}

function Get-PoolMeta($record) {
    $pc = [string]$record.prize_class
    $type = [string]$record.type
    $prize = if ($record.prize) { [string]$record.prize } else { [string]$record.prize_raw }
    if ([string]::IsNullOrWhiteSpace($pc)) {
        if ($type -eq 'tuangou') { $pc = 'tuangou' }
        elseif ($prize -like '*钻石*') { $pc = 'diamond' }
        else { $pc = 'physical' }
    }
    $tag = switch ($pc) { 'physical' { '实物' } 'diamond' { '钻石' } 'tuangou' { '团购' } default { '待定' } }
    $tagBg = switch ($tag) { '实物' { '#F0EDFF' } '钻石' { '#FFF3D6' } '团购' { '#E1F7F0' } default { '#EFEFF4' } }
    $tagFg = switch ($tag) { '实物' { '#5856D6' } '钻石' { '#A66A00' } '团购' { '#0A7C66' } default { '#6C6C70' } }

    $jc = $record.joined_count
    $pcnt = $record.prize_count
    $td = $record.total_diamonds
    $pu = $record.per_unit_diamond
    $info = ''
    if ($tag -eq '钻石' -and $null -ne $td -and $null -ne $pcnt) {
        $info = ('{0}钻/{1}份' -f $td, $pcnt)
    } elseif ($null -ne $jc -and $null -ne $pcnt) {
        $info = ('{0}人/{1}份' -f $jc, $pcnt)
    } elseif ($null -ne $jc) {
        $info = ('{0}人参加' -f $jc)
    } elseif ($null -ne $pcnt) {
        $info = ('{0}份' -f $pcnt)
    }
    if ([string]::IsNullOrWhiteSpace($info)) { $info = '-' }
    $shortInfo = $(if ($info -eq '-') { '' } else { $info })
    return @{ Tag = $tag; TagBg = $tagBg; TagFg = $tagFg; PoolInfo = $info; CountShort = $shortInfo }
}

function Get-SelectedResult {
    $vis = @($ResultList.Items)
    if ($vis.Count -eq 0) { return $null }
    $idx = $ResultList.SelectedIndex
    if ($idx -lt 0) { $idx = 0; $ResultList.SelectedIndex = 0 }
    $full = $script:FilteredResults
    if ($null -eq $full -or $idx -ge $full.Count) { return $null }
    return $full[$idx]
}

function Open-ResultScreenshot {
    $rec = Get-SelectedResult
    if ($null -eq $rec) {
        Show-ModalMessage '当前列表没有可查看的记录。' '福袋助手'
        return
    }
    $path = [string]$rec.screenshot
    if ($path -and (Test-Path -LiteralPath $path)) {
        Invoke-Item -LiteralPath $path
    } else {
        Show-ModalMessage '该条记录没有本地截图文件（可能是超时未命中或重启错过）。' '提示'
    }
}

function Show-ResultDetail {
    $rec = Get-SelectedResult
    if ($null -eq $rec) {
        Show-ModalMessage '请先点击选中一条结果记录。' '福袋助手'
        return
    }
    [xml]$dx = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="开奖记录详情" Width="540" SizeToContent="Height" WindowStartupLocation="CenterOwner"
        Background="#F2F2F7" Foreground="#1C1C1E" FontFamily="Segoe UI, Microsoft YaHei UI">
  <Window.Resources>
    <Style x:Key="PillBtn" TargetType="Button">
      <Setter Property="Background" Value="#E9E9EE"/>
      <Setter Property="Foreground" Value="#1C1C1E"/>
      <Setter Property="FontSize" Value="12.5"/>
      <Setter Property="FontWeight" Value="SemiBold"/>
      <Setter Property="Padding" Value="16,7"/>
      <Setter Property="BorderThickness" Value="0"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="bd" Background="{TemplateBinding Background}" CornerRadius="14" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True"><Setter TargetName="bd" Property="Opacity" Value="0.86"/></Trigger>
              <Trigger Property="IsPressed" Value="True"><Setter TargetName="bd" Property="Opacity" Value="0.66"/></Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
  </Window.Resources>
  <Border Margin="18" Background="#FFFFFF" CornerRadius="16" Padding="16" BorderBrush="#E5E5EA" BorderThickness="1">
    <StackPanel>
      <TextBlock x:Name="DT" FontSize="15" FontWeight="SemiBold" Foreground="#1C1C1E" Margin="0,0,0,8"/>
      <TextBlock x:Name="DM" FontSize="12.5" Foreground="#6C6C70" TextWrapping="Wrap" Margin="0,0,0,10" LineHeight="19"/>
      <Border Background="#F2F2F7" CornerRadius="10" Padding="11" Margin="0,0,0,14">
        <TextBlock x:Name="DE" FontSize="12" Foreground="#B25000" TextWrapping="Wrap"/>
      </Border>
      <StackPanel Orientation="Horizontal" HorizontalAlignment="Right">
        <Button x:Name="DB" Style="{StaticResource PillBtn}" Content="打开证据截图" Background="#007AFF" Foreground="#FFFFFF" Margin="0,0,8,0"/>
        <Button x:Name="DC" Style="{StaticResource PillBtn}" Content="关闭"/>
      </StackPanel>
    </StackPanel>
  </Border>
</Window>
"@
    $dr = New-Object System.Xml.XmlNodeReader $dx
    $dlg = [Windows.Markup.XamlReader]::Load($dr)
    $dlg.Owner = $window
    $dlg.FindName('DT').Text = ('{0} · {1}' -f (Format-TimeOrDash $rec.result_ts), (Get-ResultLabel $rec.result_status))
    $ev = if ($rec.result_evidence) { [string]$rec.result_evidence } else { '无附加说明' }
    $partLabel = switch ([string]$rec.participation_status) { 'joined' { '已参与' } 'suspected' { '疑似参与' } default { [string]$rec.participation_status } }
    $dlg.FindName('DM').Text = ("奖品：{0}`n直播间：{1}`n预计开奖：{2} · 参与状态：{3}") -f `
        $(if ($rec.prize) { [string]$rec.prize } else { '-' }), `
        $(if ($rec.room_name) { [string]$rec.room_name } else { '-' }), `
        (Format-TimeOrDash $rec.draw_ts), `
        $partLabel
    $dlg.FindName('DE').Text = '结果依据：' + $ev
    $dlg.FindName('DB').Add_Click({ Open-ResultScreenshot })
    $dlg.FindName('DC').Add_Click({ $dlg.Close() })
    $script:ModalOpen = $true
    try { [void]$dlg.ShowDialog() } finally { $script:ModalOpen = $false }
}

$StartButton.Add_Click({
    $existing = @(Get-MainProcessIds)
    if ($existing.Count -gt 0) {
        $script:MainAlive = $true
        $StartButton.IsEnabled = $false
        $StopButton.IsEnabled = $true
        Show-Toast '福袋助手' '主程序已在运行中'
        return
    }
    if (-not (Test-Path -LiteralPath $script:PythonExe)) {
        Show-ModalMessage ('找不到运行环境：' + $script:PythonExe) '福袋助手'
        return
    }
    try {
        $script:ManualStopped = $false
        $outLog = Join-Path $StateDir 'desktop_launch_out.log'
        $errLog = Join-Path $StateDir 'desktop_launch_err.log'
        $script:LaunchedProc = Start-Process -FilePath $script:PythonExe -ArgumentList @('-u','douyin_guaji.py') -WorkingDirectory $StateDir -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
        $script:MainAlive = $true
        $script:LastProcCheck = 0
        $StartButton.IsEnabled = $false
        $StopButton.IsEnabled = $true
        Show-Toast '福袋助手' '已开始运行脚本'
    } catch {
        Show-ModalMessage ('启动主程序失败：' + $_.Exception.Message) '福袋助手'
    }
})
$StopButton.Add_Click({
    try { Stop-MainProcesses } catch { }
    $douyinClosed = $false
    try { $douyinClosed = Stop-DouyinApp } catch { }
    $script:LaunchedProc = $null
    $script:ManualStopped = $true
    $script:MainAlive = $false
    $script:LastProcCheck = 0
    $StartButton.IsEnabled = $true
    $StopButton.IsEnabled = $false
    $msg = if ($douyinClosed) { '已停止脚本并退出抖音（含后台）' } else { '已停止脚本（未检测到可退出的抖音设备，手机端可手动处理）' }
    Show-Toast '福袋助手' $msg
})
$DockButton.Add_Click({
    if ($script:DockSide) {
        # 取消贴边：恢复正常窗口（若正处于收起过程则先滑回屏幕内）
        $target = Get-DockShownLeft
        Reset-DockState
        Move-MainWindowLeft ([double]$target) 220 'out'
        Save-Settings
        return
    }
    $wa = $script:DockWorkArea
    $center = [double]$window.Left + [double]$window.Width / 2.0
    if ($center -le ([double]$wa.Left + [double]$wa.Width / 2.0)) { $script:DockSide = 'left' } else { $script:DockSide = 'right' }
    $script:DockShown = $true
    $script:DockOutsideSince = 0.0
    $target = Get-DockShownLeft
    $script:DockExpectedLeft = [double]$target
    Move-MainWindowLeft ([double]$target) 220 'out'
    Update-DockButton
    Save-Settings
})
$PinButton.Add_Click({
    $window.Topmost = -not $window.Topmost
    $PinButton.Content = if ($window.Topmost) { '取消置顶' } else { '窗口置顶' }
    Save-Settings
})
$ScreenshotButton.Add_Click({ Open-ResultScreenshot })
$DetailButton.Add_Click({ Show-ResultDetail })
$ResultList.Add_MouseDoubleClick({ Show-ResultDetail })
$OnlyWinsCheck.Add_Click({
    $script:OnlyWins = [bool]$OnlyWinsCheck.IsChecked
    $script:LastResultKey = $null
    Save-Settings
})
$ExpandButton.Add_Click({
    if (-not $script:IsExpanded) {
        $script:CollapsedW = [Math]::Min(640, [Math]::Max(405, $window.Width))
        $script:IsExpanded = $true
        Apply-ExpandedView
    } else {
        $script:ExpandedW = [Math]::Min(1200, [Math]::Max(780, $window.Width))
        $script:IsExpanded = $false
        Apply-ExpandedView
    }
    Save-Settings
})
$window.Add_Closing({
    Save-Settings
    try { $script:DockTimer.Stop() } catch { }
    try { $script:DockAnimTimer.Stop() } catch { }
    try { $window.BeginAnimation([System.Windows.Window]::LeftProperty, $null) } catch { }
    try { if ($null -ne $script:DockHandle) { $script:DockHandle.Close() } } catch { }
})

$timer = New-Object System.Windows.Threading.DispatcherTimer
$timer.Interval = [TimeSpan]::FromSeconds(1)
$timer.Add_Tick({
    $state = Read-State
    $now = [DateTimeOffset]::Now.ToUnixTimeSeconds()
    $nowClock = [DateTimeOffset]::Now.ToLocalTime().ToString('HH:mm:ss')
    if (($now - $script:LastProcCheck) -ge 2) {
        $script:LastProcCheck = $now
        try { $script:MainAlive = (@(Get-MainProcessIds).Count -gt 0) } catch { }
        try {
            $herzb = 0.0
            if ($null -ne $state) { $herzb = [double]$state.heartbeat_at }
            if ($script:MainAlive) { $script:ManualStopped = $false }
            $StartButton.IsEnabled = -not $script:MainAlive
            $StopButton.IsEnabled = ([bool]$script:MainAlive) -or (($null -ne $state) -and [bool]$state.running -and (($now - $herzb) -le 90))
        } catch { }
    }
    $view = Get-RunView $state
    if (-not $script:MainAlive -and ($script:ManualStopped -or $null -ne $state)) { $view = @('已停止', '#8E8E93') }
    $RunLabel.Text = $view[0]
    $RunLabel.Foreground = $brushConverter.ConvertFromString($view[1])
    $RunDot.Fill = $brushConverter.ConvertFromString($view[1])
    $RunBadge.BorderBrush = $brushConverter.ConvertFromString($view[1])
    $badgeBg = switch ($view[1]) { '#34C759' { '#E8F8ED' } '#FF9500' { '#FFF4E5' } '#FF3B30' { '#FFECEB' } default { '#EFEFF4' } }
    $RunBadge.Background = $brushConverter.ConvertFromString($badgeBg)

    if ($null -eq $state) {
        $SummaryLabel.Text = '{0} · 尚未收到 ui_state.json' -f $nowClock
        $DeviceLayoutLabel.Text = '设备/布局：等待主程序上报'
        $DeviceLayoutLabel.ToolTip = $null
        $LayoutDetailLabel.Text = '锚点自检：等待主程序上报'
        $ActionLabel.Text = '当前：等待主程序写入状态'
        $CompactPending.ItemsSource = @([pscustomobject]@{ Prize = '等待主程序状态'; Sub = '主程序启动后会显示待开奖福袋'; Tag = ''; TagBg = 'Transparent'; TagFg = '#CBD5E1'; Countdown = '--:--'; State = ''; Urgency = 0 })
        $LatestResult.Text = '最近：暂无开奖结果'
        $Footer.Text = '最近更新：--:--:--'
        return
    }

    $room = if ($state.current_room.name) { [string]$state.current_room.name } else { '未识别' }
    $pending = @($state.pending | Where-Object { $null -ne $_ } | Sort-Object { try { [double]$_.draw_ts } catch { 0 } })
    $limitText = '不限'
    try { if ([int]$state.daily_limit -gt 0) { $limitText = [string]$state.daily_limit } } catch { }
    $fanText = '0'
    try { $fanText = '{0}/{1}' -f $state.fanclub_spent, $state.fanclub_limit } catch { }
    $SummaryLabel.Text = '{0} · 当前：{1}' -f $nowClock, $room
    $layoutView = Get-LayoutView $state
    $DeviceLayoutLabel.Text = $layoutView.Text
    $DeviceLayoutLabel.ToolTip = $layoutView.Tip
    $LayoutDetailLabel.Text = Get-LayoutDetail $state
    $RunDailyJoin.Text = ('{0}/{1}' -f $state.daily_joined, $limitText)
    $RunFanClub.Text = $fanText
    $RunPendingCount.Text = [string]$pending.Count

    $actText = if ($state.last_action) { [string]$state.last_action } else { '' }
    if ($state.run_status -eq 'captcha') {
        $ActionLabel.Text = '当前：等待你在手机上手动完成验证（解完自动恢复）'
        $ActionLabel.Foreground = $brushConverter.ConvertFromString('#C93400')
    } else {
        $ActionLabel.Text = '当前：' + $(if ($actText) { $actText } else { '运行中' })
        $ActionLabel.Foreground = $brushConverter.ConvertFromString('#007AFF')
    }

    $PendingList.Items.Clear()
    $compactItems = New-Object System.Collections.ArrayList
    foreach ($record in $pending) {
        $drawTs = 0.0
        try { $drawTs = [double]$record.draw_ts } catch { $drawTs = 0.0 }
        $remaining = $drawTs - $now
        $participation = switch ($record.participation_status) { 'joined' { '已参与' } 'suspected' { '疑似参与' } default { '无法确认' } }
        $kind = switch ($record.type) { 'normal' { '普通' } 'super' { '超级' } 'tuangou' { '团购' } default { [string]$record.type } }
        $prizeText = if ($record.prize) { [string]$record.prize } else { [string]$record.prize_raw }
        $pm = Get-PoolMeta $record
        $subParts = @()
        if ($pm.CountShort) { $subParts += $pm.CountShort }
        $subParts += ('开奖 ' + (Format-DrawClock $drawTs))
        $subParts += ([string]$record.room_name)
        $countdownText = Format-Countdown $drawTs $now
        $urgency = if ($remaining -le 0) { 2 } elseif ($remaining -le 60) { 1 } else { 0 }
        [void]$PendingList.Items.Add([pscustomobject]@{
            Countdown = $countdownText; Kind = $kind; Tag = $pm.Tag; PoolInfo = $pm.PoolInfo
            Prize = $prizeText; Participation = $participation; Room = [string]$record.room_name
            Urgency = $urgency
        })
        [void]$compactItems.Add([pscustomobject]@{
            Prize = $prizeText; Tag = $pm.Tag; TagBg = $pm.TagBg; TagFg = $pm.TagFg
            Sub = ($subParts -join ' · ')
            Countdown = $countdownText; State = $participation; Urgency = $urgency
        })
    }
    if ($compactItems.Count -eq 0) {
        [void]$compactItems.Add([pscustomobject]@{ Prize = '暂无待开奖福袋'; Sub = '发现并参与福袋后会显示在这里'; Tag = ''; TagBg = 'Transparent'; TagFg = '#CBD5E1'; Countdown = '--:--'; State = ''; Urgency = 0 })
    }
    $CompactPending.ItemsSource = $compactItems

    $allResults = @($state.recent_results | Where-Object { $null -ne $_ })
    $script:FilteredResults = if ($script:OnlyWins) { @($allResults | Where-Object { @('win','tuangou_win') -contains [string]$_.result_status }) } else { $allResults }
    $latest = $allResults | Select-Object -First 1
    if ($null -ne $latest) {
        $latestTime = Format-TimeOrDash $latest.result_ts
        $latestLabel = switch ([string]$latest.result_status) { 'win' { '★ 已中奖' } 'tuangou_win' { '★ 中奖/资格' } 'no_award' { '未中奖' } default { '结果未确认（可查看详情原因）' } }
        $LatestResult.Text = '最近：{0}  {1} · {2}' -f $latestTime, $latestLabel, [string]$latest.prize
        $latestColor = switch ([string]$latest.result_status) { 'win' { '#B25000' } 'tuangou_win' { '#B25000' } default { if ([string]$latest.result_status -eq 'unknown') { '#B25000' } else { '#6C6C70' } } }
        $LatestResult.Foreground = $brushConverter.ConvertFromString($latestColor)
    } else {
        $LatestResult.Text = '最近：暂无开奖结果'
        $LatestResult.Foreground = $brushConverter.ConvertFromString('#6C6C70')
    }

    $resultKey = ($script:OnlyWins.ToString() + '::' + (@($script:FilteredResults | ForEach-Object {
        [string]$_.draw_id + '|' + [string]$_.result_status + '|' + [string]$_.result_ts
    }) -join '||'))
    if ($resultKey -ne $script:LastResultKey) {
        $prevDrawId = $null
        $sel = $ResultList.SelectedIndex
        if ($sel -ge 0 -and $script:FilteredResults.Count -gt $sel -and $null -ne $script:FilteredResults[$sel]) {
            $prevDrawId = [string]$script:FilteredResults[$sel].draw_id
        }
        $script:LastResultKey = $resultKey
        $ResultList.Items.Clear()
        $restoreIdx = -1
        for ($i = 0; $i -lt $script:FilteredResults.Count; $i++) {
            $record = $script:FilteredResults[$i]
            $isWin = @('win','tuangou_win') -contains [string]$record.result_status
            $isUnk = ([string]$record.result_status -eq 'unknown')
            [void]$ResultList.Items.Add([pscustomobject]@{
                Time = (Format-TimeOrDash $record.result_ts); Result = (Get-ResultLabel $record.result_status)
                Prize = [string]$record.prize; Room = [string]$record.room_name; IsWin = $isWin; IsUnknown = $isUnk
            })
            if ($prevDrawId -and [string]$record.draw_id -eq $prevDrawId) { $restoreIdx = $i }
        }
        if ($ResultList.Items.Count -gt 0) {
            $ResultList.SelectedIndex = if ($restoreIdx -ge 0) { $restoreIdx } else { 0 }
        }
    }

    $st = $state.today_stats
    if ($null -ne $st) {
        $SkipStatsLabel.Text = ('今日跳过统计：内容/小包 {0} 次 · 团购 {1} 次 · 时长/锁房 {2} 次 · 随机 {3} 次 · 任务条件 {4} 次') -f `
            $st.skipped_content, $st.skipped_tuangou, $st.skipped_time, $st.skipped_random, $st.skipped_condition
    }

    if ($state.running -and @('captcha','device_lost','low_battery') -contains [string]$state.run_status) {
        $bucket = [string]$state.run_status + ':' + [string][int][Math]::Floor($now / 300)
        if ($script:LastAlertBucket -ne $bucket) {
            $script:LastAlertBucket = $bucket
            $msg = $view[0] + $(if ($state.last_error) { "`n" + [string]$state.last_error } else { "`n请及时到电脑前查看" })
            Show-Toast '福袋助手 · 需要人工关注' $msg
            if (-not $NoSound -and $settings.sound) { [System.Media.SystemSounds]::Exclamation.Play() }
        }
    } elseif (-not $state.running -or [string]$state.run_status -eq 'running') {
        $script:LastAlertBucket = ''
    }

    foreach ($record in $allResults) {
        $isWin = @('win','tuangou_win') -contains [string]$record.result_status
        if ($isWin) {
            $eventId = [string]$record.draw_id + ':' + [string]$record.result_ts
            if (-not $script:Notified.ContainsKey($eventId)) {
                $script:Notified[$eventId] = $true
                [void]$script:NotifiedOrder.Add($eventId)
                Save-Settings
                Show-Toast '福袋中奖提醒' (($record.prize) + "`n" + ($record.room_name) + "`n仅截图记录，未自动领取或购买")
                if (-not $NoSound -and $settings.sound) { [System.Media.SystemSounds]::Exclamation.Play() }
            }
        }
    }

    $updated = Format-TimeOrDash $state.updated_at
    $lastIconCheck = $pending | Where-Object { $_.last_icon_check_ts } | Select-Object -First 1
    $iconText = if ($lastIconCheck) {
        $checkTime = Format-TimeOrDash $lastIconCheck.last_icon_check_ts
        "图标核对 $checkTime（$($lastIconCheck.last_icon_seconds)秒） · "
    } else { '' }
    $errText = if ($state.last_error -and $state.run_status -ne 'captcha') { ' · ' + [string]$state.last_error } else { '' }
    $Footer.Text = ($iconText + '最近更新：' + $updated + $errText).Trim()
})
$timer.Start()

$posTimer = New-Object System.Windows.Threading.DispatcherTimer
$posTimer.Interval = [TimeSpan]::FromSeconds(2)
$posTimer.Add_Tick({
    $posTimer.Stop()
    Save-Settings
})
$window.Add_LocationChanged({
    if ($script:DockSide -and -not $script:DockSliding) {
        $diff = [Math]::Abs([double]$window.Left - [double]$script:DockExpectedLeft)
        if ($diff -gt 8) {
            # 用户把窗口拖离了边缘：取消贴边
            Reset-DockState
            Save-Settings
        }
    }
    $posTimer.Stop(); $posTimer.Start()
})
$window.Add_SizeChanged({
    # 窗口尺寸变化（展开/收起/内容增减）后自动收进屏幕工作区：上/下不越界；未贴边时左/右也不越界
    try {
        $wa = $script:WorkArea
        $h = [double]$window.ActualHeight
        if ($h -gt 0) {
            $maxTop = [double]$wa.Bottom - $h
            if ($maxTop -lt [double]$wa.Top) { $maxTop = [double]$wa.Top }
            if ([double]$window.Top -gt $maxTop) { $window.Top = $maxTop }
            elseif ([double]$window.Top -lt [double]$wa.Top) { $window.Top = [double]$wa.Top }
        }
        if (-not $script:DockSide) {
            $w = [double]$window.ActualWidth
            if ($w -gt 0) {
                $maxLeft = [double]$wa.Right - $w
                if ($maxLeft -lt [double]$wa.Left) { $maxLeft = [double]$wa.Left }
                if ([double]$window.Left -gt $maxLeft) { $window.Left = $maxLeft }
                elseif ([double]$window.Left -lt [double]$wa.Left) { $window.Left = [double]$wa.Left }
            }
        }
    } catch { }
    $posTimer.Stop(); $posTimer.Start()
})

[void]$window.ShowDialog()

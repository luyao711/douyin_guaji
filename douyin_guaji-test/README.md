# 抖音福袋助手 · 测试版（douyin_guaji-test）

基于 **Windows PC + ADB 真机外部控制 + 本地 PaddleOCR 视觉识别** 的抖音直播间福袋自动参与工具。
本项目由作者独立开发，安全边界、持久化调度、奖池策略、开奖结果识别与桌面助手均为自行设计与实现。

> **测试模式硬边界（不可关闭）**
> - **绝不自动领奖、不勾选协议、不填写地址下单、不购买、不提现**。中奖后仅截图留证、安全关闭弹窗、写入记录并在电脑桌面弹通知。
> - **唯一允许的虚拟货币支出**：福袋面板内的粉丝团 **1 钻**加入（官方 1 钻确认/1 钻灯牌抽屉），受 **单包 1 次 + 每日总上限（持久化）+ 同主播冷却天数** 三重限制；绝不充值。**没有识别到明确的“1抖币/1钻石+确认加入”金额证据一律拒绝确认**；花钻记账先于点击（宁可额度多扣一次，不穿透日上限）。
> - **落点安全网关**：所有关闭类坐标点击前对整宽弹窗区做 OCR，按**禁词文字框坐标**判断落点是否压在“立即购买 / 立即领取 / 开心收下 / 确认支付 / 开通会员”等禁词上，命中即拒绝点击；OCR 校验异常时 **fail-closed（不点）**；首次读空会自动二值化补扫一次。
> - **多分辨率自适应**：内置 `1080×2160`（小米 MIX 2S）已验证预设；其他安卓机启动时自动读取有效分辨率/屏幕密度（Override 优先）/导航模式/状态栏与导航栏高度，按“锚点 + dp”换算全部点位与裁剪框，覆盖 16:9 / 18:9 / 19.5:9 / 20:9 / 21:9 等比例；读不到的参数用宽度比例兜底。
> - **进入直播间 OCR 锚点自检**：每次进房后用顶部“本场点赞/人看过”（品牌/活动房没有这行字时退回榜单行“带货总榜/人气榜/小时榜/直播广场”）和底部“说点什么”输入栏两个锚点文字框校验布局，偏差超过 5dp 自动按偏移校准并写入 `device_profiles.json`（按 机型+分辨率+密度+导航+抖音版本 建档，下次启动自动套用；偏差 >12% 屏高判为误识别拒绝校准；找不到锚点/OCR 异常保持原布局）。关键按钮（福袋图标、面板参与按钮、开奖/弹窗关闭确认按钮、进入直播间按钮）优先按 OCR 文字框中心定位，找不到才回退预设坐标；所有关闭/确认点击仍走落点安全网关。
> - **桌面小窗显示设备/布局状态**：主程序把机型、分辨率、密度、导航模式、布局来源（预设布局/锚点换算）、是否已校准及偏移、锚点自检结果（通过/已校准/拒绝校准/未完成/OCR异常 + 时间）与锚点明细写入 `ui_state.json` 的 `device_layout`，桌面小窗状态卡片直接显示两行摘要（悬停可看完整锚点自检说明与抖音版本号）；展开「详情 ▾」面板底部另显示锚点自检明细（顶部/底部命中文字、实际/期望 y、偏差、是否备用锚点、抖音版本、自检时间）。

---

## 1. 快速启动与停止

### 环境要求
- Windows 10/11（桌面小窗固定使用系统自带 Windows PowerShell 5.1 `powershell.exe`：桌面 Toast 依赖 WinRT，在 PowerShell 7 `pwsh.exe` 下不可用）。
- 安卓真机开启 USB 调试、连接电脑且 `adb devices` 能看到设备（项目内置 `tools/platform-tools/adb.exe`，启动脚本会自动加入 PATH）。
- 分辨率不再要求固定 1080×2160：启动时自动读取屏幕参数（1080×2160 走已验证预设，其他分辨率按锚点 + dp 换算），进房后再做 OCR 锚点自检并按需校准。

### 无线调试（Android 11+，可选，不用插线）
1. 手机与电脑连同一个 Wi-Fi；手机「设置 → 关于手机」连点版本号开启开发者选项。
2. 开发者选项 → **无线调试** → 打开；点「使用配对码配对设备」，记下屏幕上的 `IP:端口` 与 6 位配对码（配对端口和连接端口通常不同）。
3. 也可以直接双击父目录的 `连接无线ADB.bat`，按提示输入配对弹窗里的 `IP:端口`（配对码在命令行提示时输入）和无线调试主页面的 `IP:端口`，脚本会自动执行 `adb pair` / `adb connect` / `adb devices`。
4. 或手动在解压目录打开命令行（把 `adb` 换成 `tools\platform-tools\adb.exe` 的完整路径）：
   ```bat
   tools\platform-tools\adb.exe pair 手机IP:配对端口
   REM 按提示输入 6 位配对码，显示 Successfully paired 即配对成功
   tools\platform-tools\adb.exe connect 手机IP:连接端口
   tools\platform-tools\adb.exe devices
   ```
5. `adb devices` 出现 `手机IP:端口  device` 后即可启动主程序；电脑同时连着 USB 和多台设备时，用环境变量 `DOUYIN_DEVICE_ID=手机IP:端口` 指定操作哪一台。
6. 注意：手机重启、切换 Wi-Fi 或长时间休眠后无线连接可能断开，需要重新 `adb connect`；部分品牌还需在开发者选项里打开「无线调试」常驻/关闭「休眠时断开 ADB」。首次配网仍建议先用 USB 完成一次授权。

### 各品牌手机需要打开的开关/权限清单
| 品牌（系统） | 开发者选项里需要打开 | 其他注意 |
| --- | --- | --- |
| 小米 / 红米（MIUI / HyperOS） | USB 调试、**USB 调试（安全设置）**（需登录小米账号）、USB 安装；无线调试 | 不开“USB 调试（安全设置）”会出现能截图但点击被拒（INJECT_EVENTS 权限错误）；关闭「MIUI 优化」非必需 |
| 华为 / 荣耀（EMUI / MagicOS） | USB 调试、**仅充电模式下允许 ADB 调试**、监控 ADB 安装应用；支持无线调试的版本打开无线调试 | 关闭「纯净模式」或允许本工具安装/运行；部分机型需在弹窗中允许 USB 调试授权 |
| OPPO / 一加 / realme（ColorOS） | USB 调试、**禁止权限监控**（关闭）、安装未知应用；部分版本需“USB 调试（安全设置）” | 首次连接在手机弹窗点「允许」并勾选一律允许 |
| vivo / iQOO（OriginOS） | USB 调试、USB 安装；开发者选项里的「USB 调试（安全设置）」如存在需打开 | 部分机型需登录 vivo 账号并开启「开发者选项」二级确认 |
| 三星 / 其他安卓 | USB 调试、允许安装未知来源应用 | 无线调试在 Android 11+ 机型上位于开发者选项 |
| 通用 | 屏幕常亮/充电时不休眠、关闭“锁屏后断开 USB 调试”、关闭省电模式对抖音/ADB 的后台限制 | 手机设了锁屏密码/PIN 时程序只能唤醒和滑掉无密码锁屏，**无法解锁密码**，运行前请先手动解锁并保持亮屏；程序运行时请勿手动操作手机 |

> 若需要更细的换机步骤与重置说明，见父目录 `新电脑使用说明.txt`。

### 启动方式
- **桌面小窗按钮控制（推荐）**：双击桌面快捷方式「福袋助手」（或父目录 `..\启动桌面助手.bat` / `..\启动桌面助手.vbs`）只打开桌面小窗；小窗上方有两个按钮：
  - **「▶ 打开」**：开始运行脚本（后台启动 `.venv\Scripts\python.exe -u douyin_guaji.py`，输出写到 `desktop_launch_out.log` / `desktop_launch_err.log`）；
  - **「■ 关闭」**：停止脚本（结束主进程及其 OCR 等后台子进程，taskkill /T）并**通过 adb 强制停止手机上的抖音**（前台界面与后台进程一并结束）；
  - 关闭小窗本身**不会**停止主程序，需要停止请点「■ 关闭」。
- **一键启动主程序 + 桌面助手**：双击父目录 `..\启动测试版.bat`（旧方式，仍然可用）。
  - 运行期间主程序通过系统 API 申请阻止空闲休眠/关闭显示器，退出即自动恢复，**不修改 Windows 电源计划**；bat 同时拉起桌面 WPF 小窗并运行 `.venv\Scripts\python.exe -u douyin_guaji.py`。
- **只启动主程序**：在 `douyin_guaji-test` 目录运行 `..\.venv\Scripts\python.exe -u douyin_guaji.py`。
  - 内置 `runtime.lock` 单实例锁：重复启动第二个主程序会自动退出，防止两台脚本同时操作手机。

### 停止
- 结束主程序进程（或在任务管理器结束对应 python.exe）即停止自动操作；桌面小窗点右上角 X 关闭即可。
- 手机若拔线，主程序进入 `device_lost` 退避等待（每 30 秒尝试重连），插回后自动恢复，不会刷满失败截图。

---

## 2. 目录与模块结构

```text
douyin_guaji-test/
├─ douyin_guaji.py            # 程序入口 FudaiRunner：单实例锁 runtime.lock、设备选择循环、异常清理 close()
├─ fudai_engine.py            # 核心类 FudaiEngine：设备守护/直播间判定与恢复/参与动作执行（评论/粉丝团/看播）/
│                             #   面板打开与安全关闭/验证码处理/run_loop 主循环编排（约百行清晰循环）
├─ fudai_scheduler.py         # FudaiScheduler 类：候选评估 process_candidate、待开奖轮询 poll_pending、
│                             #   开奖结算 apply_draw_result、切房前复核与执行 try_switch_room
├─ panel_policy.py            # 纯规则模块（无 ADB/IO）：面板 OCR 文本框解析、奖池准入 P0~P4、跳过词逐行匹配、粉丝团弹窗判定
├─ scheduler_policy.py        # 纯去留决策函数：should_leave_room（有 pending 必不离房铁律）、同房配额与驻留、临近开奖禁开新福袋
├─ layout_profile.py          # 多分辨率布局：1080×2160 参考预设 + 锚点/dp 公式解析（顶部/居中/底部锚点；安全扫描区自动覆盖全部关闭点）；锚点自检偏移应用与 device_profiles.json 机型校准档案读写
├─ device_ops.py              # AdbDevice 设备驱动层：ADB 原语（截图/点击/滑动/前台/电量/亮屏）、screen_metrics 屏幕参数读取、PIL 裁剪与内存缓存、OCR 调用封装、倒计时解析
├─ config_store.py            # 配置读写层：config.json（schema v2）读取、旧键兼容迁移、设备偏移持久化
├─ ocr_worker.py              # RestartableOCR：独立 spawn 子进程跑 PaddleOCR，单次超时自动杀子进程重建，主控不被拖死
├─ runtime_store.py           # DrawStateStore（draw_state.json 原子写，中奖记录永久保留）+ UiStatePublisher（ui_state.json 投影）
├─ desktop_notifier.ps1       # 桌面助手正式界面（WPF iOS 浅色卡片小窗：设备/布局状态、置顶/详情表/详情弹窗/Toast/贴边自动隐藏/中奖截图查看）
├─ desktop_notifier.py        # 已停用 Tk 界面，仅保留状态文案映射、倒计时格式化与 --check 命令行自检（供测试复用）
├─ replay.py                  # 离线截图回放/诊断（inspect 单图诊断 / run 批量回归；支持 --metrics 多机型参数、anchor_check 锚点自检、--profile-dir 验证校准档案写盘；不连 ADB）
├─ replay_cases.example.json  # 回放 manifest 示例（复制为 <截图目录>\cases.json 后修改；支持 metrics 与 anchor_check 用例）
├─ 检查全部.bat               # 双击一键回归（语法编译检查 + 两套离线测试）
├─ config.json                # 运行配置 schema v2（participation 关键词/评论池、calibration 偏移、risk_control；修改后需重启主程序生效）
├─ tests/
│  ├─ run_all.py              # 一键回归入口（py_compile 全部模块 → test_layout → test_offline → test_scheduler，零依赖）
│  ├─ test_layout.py          # 多分辨率布局回归（1080×2160 预设逐像素一致；720p/1080p/1.5K/2K 各比例锚点不变量；screen_metrics 解析；OCR 锚点自检/自动标定/device_profiles.json；关键按钮 OCR 找框）
│  ├─ test_offline.py         # 主离线回归（mock，覆盖持久化/安全点击/奖池优先级/看播/粉丝团/调度纯函数等）
│  └─ test_scheduler.py       # FudaiScheduler 独立类直接单测（开奖防丢弹窗、临近开奖禁开新福袋、切房配额放行）
└─ 运行期生成文件（不进源码）：
   ├─ draw_state.json         # 业务唯一事实源：pending 待开奖 + history 历史（win 永久保留，普通最近 300 条）
   ├─ runtime_state.json      # 逻辑日参与计数、粉丝团花钻已用数、同主播花钻时间字典 fanclub_host_spend、今日 stats
   ├─ ui_state.json           # 给桌面小窗的只读投影快照（剥离头像数组，含 last_action、today_stats）
   ├─ ui_settings.json        # 桌面小窗自身设置（位置/置顶/展开/只看中奖/已通知事件 ID，桌面端独占写）
   ├─ device_profiles.json    # 各机型 OCR 锚点自检校准档案（按 机型+分辨率+密度+导航+抖音版本 分键保存 top/bottom 偏移；可删除后自动重建）
   ├─ YYYY-MM-DD.log          # 运行日志（跨零点自动切新文件，保留 7 天自动清理）
   └─ pic/、award_shots/、participation_shots/、_probe/fail/   # 截图与限流失败现场
```

### 进程与数据流简图
```text
手机抖音 ◄── ADB tap/swipe ── device_ops (AdbDevice) ◄── 决策/规则 ── FudaiEngine / FudaiScheduler / panel_policy
   │                             │                                        │
   └──── ADB screencap ──────────┴──► OCR 子进程 (Pipe) ──► OCR 文本与坐标    │
                                                                          ▼
                                                  draw_state.json / runtime_state.json / ui_state.json
                                                                                  │ (桌面每 1 秒只读)
                                                                          desktop_notifier.ps1 (WPF)
```

---

## 3. 当前生效的关键规则（与 config.json 对齐）

### 奖池准入优先级（`panel_policy.evaluate_prize_policy`）
0. **任务行硬条件**：逐条任务行剔除预填评论后匹配 `skip_conditions`（`开通店铺会员 / 钻石 / 绑定银行卡 / 下单`）。含“粉丝团/灯牌”的本行豁免“钻石”（1 钻入团允许），但其他行的花钻任务仍拦截。
1. **黑白名单**：`participation.target_keywords`（非空时必须命中奖品名）、`participation.skip_keywords`（命中奖品名即拒），默认皆空。
2. **看播可行性**：看播要求超过 `max_watch_task_minutes=10` 分钟跳过；开奖剩余时间须 ≥ 还需看播秒数 + `watch_time_buffer_sec=45` 秒缓冲。
3. **奖品价值门槛**：
   - 纯实物 `physical`：放行（不卡人数/份数比）。
   - 钻石币包 `diamond`：按**总钻石池**判定，`total_diamonds < min_diamond_pool_total`（默认 `11`，即“总10钻只抽1人”）拒；总钻 ≥11 的多人拼盘（如总100/10份、总500/50份）放行。
4. **锁房倒计时时长上限**：实物 ≤ `physical_max_remaining_sec=900` 秒（15 分钟）、钻石 ≤ `diamond_max_remaining_sec=240` 秒（4 分钟）。超上限只忽略到进入上限窗口再重评，不整场屏蔽。

### 同房去留与开奖调度（`scheduler_policy` + `FudaiScheduler`）
- **同房配额**：单次进入同一房间最多主动新参与 `max_joins_per_room=2` 次，或驻留 `room_max_dwell_min=15` 分钟到顶，等手头 pending 全部结算后切房；以后刷回同房计数清零可再抽 2 次。
- **铁律**：只要手头 `pending` 非空，绝不主动切房。
- **开奖窗口**：提前 `draw_poll_before_sec=25` 秒进入盯窗；**先看结果弹窗、后做房间三态校验（match / uncertain / mismatch）**，只有明确换房（名字和头像都不同）才拒收。
- **防丢弹窗**：首次命中结果立即存截图；固定 1 秒短延迟复核；复核时未中奖卡片已自动消失则直接采信首次明确结果记 `no_award`（中奖弹窗复核消失则保守继续观察）；固定小裁剪都没读到且已接近/超过开奖时间时，会用整宽弹窗区按关键词文字框兜底再识别一次（开奖前 25 秒窗口内不启用，防直播画面旧文字误报）。
- **房间身份**：强名称匹配（完全相等 / 短名≥长名×0.8 / 公共前缀≥4 且≥0.6）才直接判同房；弱包含（如矩阵号「示例甄选」vs「示例甄选美丽生活」）继续用头像签名二次确认，头像明显不同判 `mismatch` 防串房。

---

## 4. 离线测试

所有测试均设置 `DOUYIN_TEST_DATA_DIR` 指向临时目录，**不会修改真实 `draw_state.json` / `runtime_state.json`**（测试末尾校验正式文件哈希未变）。

在仓库 `douyin_guaji-test` 目录下执行（Windows）：

```bat
REM 一键全量回归：语法编译检查 + 两套离线测试（约 2 秒；也可直接双击本目录“检查全部.bat”）
..\.venv\Scripts\python.exe tests\run_all.py
REM 或分别执行
..\.venv\Scripts\python.exe tests\test_offline.py
..\.venv\Scripts\python.exe tests\test_scheduler.py
```

开发机可选体检（不随包安装）：如果本机装了 `ruff`，可在 `douyin_guaji-test` 目录执行
`ruff check --select F,E9 .` 查未使用导入、未定义名、语法等真问题（不做代码格式化）。

离线截图回放 / 诊断（`replay.py`，不连 ADB、不操作手机；用真实 PaddleOCR 子进程跑你提供的截图）：

```bat
REM 单图诊断：打印 布局解析 / 图标候选 / 福袋面板解析 / 奖池策略 / 开奖结果 / 是否在直播间 / 房间名 / 锚点自检
..\.venv\Scripts\python.exe replay.py inspect award_shots\20261228-xxxx.png
REM 指定其他机型屏幕参数回放（简写 WxH@density[,nav=2,status=24,navbar=48,model=..,ver=..] 或 JSON）；--profile-dir 验证校准档案写盘
..\.venv\Scripts\python.exe replay.py inspect replay_shots\live_room.png --metrics 1080x2400@440 --profile-dir .\tmp_profile
REM 批量回归：按 <截图目录>\cases.json 逐张断言（格式见 replay_cases.example.json）；没有 cases.json 时退化为报告模式
..\.venv\Scripts\python.exe replay.py run --dir replay_shots
..\.venv\Scripts\python.exe replay.py run --dir replay_shots --manifest cases.json --metrics 1080x2400@440 --verbose
REM 批量锚点偏差报告：每张图 × 多组屏幕参数（分号分隔）打印顶部/底部锚点命中文字、实际/期望 y、偏差与结论
..\.venv\Scripts\python.exe replay.py anchors --dir replay_shots --metrics "1080x2160@440;1080x2400@440"
```
- 多机型回放：manifest 顶层可写 `"metrics": "1080x2400@440"` 作为默认值，单条用例再写 `"metrics"` 覆盖；命令行 `--metrics` 优先级最高。`anchor_check` 用例支持断言 `status / top_delta / bottom_delta / top_found / bottom_found / top_text_contains / bottom_text_contains / calibrated`。
- 验证校准档案写盘/套用：`inspect --metrics ... --profile-dir <目录>` 会在自检触发校准时把 `device_profiles.json` 写到该目录（默认只写临时目录，不碰正式项目目录）；用同一 `--profile-dir` 与 `--metrics` 再跑一次即可看到自动套用后自检通过。

- 回放只“读”截图：每次运行使用系统临时目录作为 `DOUYIN_TEST_DATA_DIR`，结束时自动清理，不会修改正式状态文件。
- 真实截图含直播间昵称/评论等隐私，默认不随包提供；建议把自己实机抓到的关键现场（`_probe/fail/`、`award_shots/`、面板/图标/结果截图）放到本机 `replay_shots\`，按 `replay_cases.example.json` 写 `cases.json` 留作回归用例；抖音改版后先用 `inspect` 看各裁剪区读到了什么，再决定怎么调坐标。
- 回放验证的是“单帧识别与决策”，点击/滑动/切房/时序等完整闭环仍以实机验证为准。

桌面小窗自检（不开窗口只打印 JSON 状态摘要）：
```bat
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop_notifier.ps1 -Check
```

## 5. 排查速查
- **最新规则变更记录**：看父目录 `..\测试版说明.txt` 末尾各节（持续追加，按时间顺序）。
- **某条为什么是“结果未确认”**：在桌面小窗点“详情 ▾”，双击该条结果（或选中点“查看详情原因”）查看完整 `result_evidence` 与证据截图；失败现场图在 `_probe\fail\`。
- **为什么没参与某个福袋**：看桌面“当前：...”动作条，或展开面板底部的“今日跳过统计”；日志在当日 `YYYY-MM-DD.log`。

## 6. 第三方组件与许可
- 本包内置 Python 3.11、PaddleOCR / PaddlePaddle、OpenCV、NumPy、Pillow、SciPy 等第三方依赖及 OCR 模型，均按其各自开源许可分发；主要组件清单、版本锁定与许可说明见 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) 与 [requirements-lock.txt](requirements-lock.txt)。
- 本工具仅用于个人学习研究，使用需自行遵守抖音用户协议与相关法律法规，由此产生的账号风险由使用者自行承担。

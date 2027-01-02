# 抖音福袋助手（douyin-fudai-assistant）

基于 **Windows PC + ADB 真机外部控制 + 本地 PaddleOCR 视觉识别** 的抖音直播间福袋自动参与工具（测试模式）。

> 本仓库仅包含源码、测试与说明文档；内置 Python、PaddleOCR 依赖与 OCR 模型等大体积运行环境不随仓库分发。

## 下载（Windows 便携包）

不想自己搭环境：前往 [Releases · v1.0.0](https://github.com/luyao711/douyin-fudai-assistant/releases/tag/v1.0.0) 下载 `douyin_guaji_portable_clean.zip`（约 274.5 MB，已内置 Python 3.11、PaddleOCR 依赖与 OCR 模型、adb 工具）。解压到纯英文短路径（推荐 `D:\douyin_guaji`）后双击 `启动测试版.bat` 即可，详细步骤见 [新电脑使用说明.txt](新电脑使用说明.txt)。

> 只想看源码或自行搭建环境：继续往下看「快速开始」。

## 目录结构

```text
.
├─ 启动测试版.bat            # 一键启动主程序 + 桌面助手（旧方式，仍可用）
├─ 启动桌面助手.bat / .vbs   # 只打开桌面小窗（小窗内「打开 / 关闭」控制运行）
├─ 连接无线ADB.bat           # 无线调试配对辅助（Android 11+）
├─ 新电脑使用说明.txt        # 换机部署、品牌权限清单、常见问题
├─ 测试版说明.txt            # 规则口径与全部变更记录
└─ douyin_guaji-test/        # 主程序源码、配置、测试与详细 README
   ├─ douyin_guaji.py        # 程序入口
   ├─ fudai_engine.py        # 核心引擎
   ├─ fudai_scheduler.py     # 开奖调度
   ├─ panel_policy.py        # 面板解析与奖池准入规则
   ├─ scheduler_policy.py    # 去留决策纯函数
   ├─ layout_profile.py      # 多分辨率布局与锚点校准
   ├─ device_ops.py          # ADB 设备驱动层
   ├─ ocr_worker.py          # OCR 子进程管理
   ├─ runtime_store.py       # 状态持久化
   ├─ config_store.py        # 配置读写
   ├─ desktop_notifier.ps1   # 桌面小窗（WPF）
   ├─ replay.py              # 离线截图回放/诊断
   └─ tests/                 # 离线回归测试
```

## 快速开始

- 部署与启动步骤见 [新电脑使用说明.txt](新电脑使用说明.txt)。
- 模块说明、规则口径、配置项与离线回放用法见 [douyin_guaji-test/README.md](douyin_guaji-test/README.md)。
- 离线回归（不连手机，需 Python 3.11 + numpy + Pillow）：

```bat
cd douyin_guaji-test
python tests\run_all.py
```

## 安全边界（测试模式，不可关闭）

- 绝不自动领奖、不勾选协议、不填写地址下单、不购买、不提现；中奖后仅截图留证、安全关闭弹窗、写入记录并弹桌面通知。
- 唯一允许的虚拟货币支出：福袋面板内粉丝团 1 钻加入，受单包 1 次、每日总上限、同主播冷却天数限制，绝不充值。
- 所有关闭类点击前做落点 OCR 禁词校验，命中禁词或校验异常一律不点击。

## 免责声明

本工具仅用于个人学习研究，使用需自行遵守抖音用户协议与相关法律法规，由此产生的账号风险由使用者自行承担。

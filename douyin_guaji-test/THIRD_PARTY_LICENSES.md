# 第三方组件与许可说明

本工具（抖音福袋助手测试版）基于 Python 3.11 打包分发，内置了下列第三方运行库与工具。
各组件的版权归其各自作者所有，均按其自带的开源许可分发；完整许可文本见 `.venv\Lib\site-packages\<包名>\` 下的 `LICENSE*` / `*-dist-info\METADATA`。
精确版本清单见同目录 `requirements-lock.txt`。

| 组件 | 用途 | 许可（以包内文件为准） |
|---|---|---|
| Python 3.11（内置嵌入式/便携版） | 运行时 | PSF License 2.0 |
| PaddlePaddle | 深度学习推理框架（OCR 子进程） | Apache-2.0 |
| PaddleOCR | 文字识别（检测/识别/方向分类） | Apache-2.0 |
| PP-OCR 预训练模型（models/paddleocr） | 中文文字检测/识别权重 | Apache-2.0（PaddleOCR 官方模型） |
| OpenCV（opencv-python / contrib / headless） | 图像处理 | Apache-2.0（含部分第三方组件按其许可） |
| NumPy / SciPy / scikit-image / scikit-learn | 数值计算、图像/模型依赖 | BSD-3-Clause / BSD-3-Clause / BSD-3-Clause / BSD-3-Clause |
| Pillow | 图像读写与绘制 | HPND（Historical Permission Notice and Disclaimer） |
| lxml / beautifulsoup4 / python-docx | PaddleOCR 依赖的 XML/文档解析 | BSD-3-Clause / MIT / MIT |
| imgaug / albumentations / shapely / pyclipper / lmdb | PaddleOCR 数据增强与后处理依赖 | MIT / MIT / BSD-3-Clause / MIT / BSD |
| matplotlib（+ contourpy/cycler/fontTools 等） | PaddleOCR 声明依赖（本工具不直接使用） | PSF-based / BSD / MIT 等 |
| requests / httpx / anyio 等 | PaddleOCR 声明依赖 | Apache-2.0 / BSD-3-Clause / MIT |
| Android platform-tools（adb.exe） | 设备调试与输入注入 | Apache-2.0 |
| 桌面助手界面（desktop_notifier.ps1 / desktop_notifier.py） | 本项目自研（WPF + Tk 旧版） | 随本项目一同分发 |

## 说明
1. 上表为主要组件概览，不是法律意见；若用于再分发，请以各包内实际 `LICENSE` 文件为准并保留其版权声明。
2. 除上表列出的第三方组件外，本项目代码与文档均为独立开发，不包含其他开源项目的代码。
3. 本工具仅用于个人学习研究，使用需自行遵守抖音用户协议、平台规则与当地法律法规；因使用本工具导致的账号风控、限流、封禁等风险由使用者自行承担。

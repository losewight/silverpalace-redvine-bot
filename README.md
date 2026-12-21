# RedVine Auto (`《红藤秘弈》` Local Vision Automation)

纯本地视觉 + 确定性求解器的《红藤秘弈》（SilverPalace）自动化框架：**零大模型调用、零 Token 消耗、纯图像识别与正常模拟点击**（无内存读取/注入）。

## 核心特性

- **统一客户区坐标基准**（`coords.py`）：全链路统一 `1920×1080` 客户区坐标，自动适配带标题栏窗口并维护 `client_origin` / `chrome_y`。
- **双后端本地 OCR**（`ocr_backend.py`）：默认内存态 `onnxocr-ppocrv6`（零临时文件、零 PowerShell 管道），支持自动回退 Windows `WinRT` OCR（`--ocr {auto,ppocr,winrt}`）。
- **双后端输入驱动**（`driver.py`）：默认 `--driver auto`，检测到 `cua-driver` 时走 MCP/CLI 通道；未安装时自动切换到零外部依赖的原生 **`Win32Client`**（`EnumWindows` + `SetForegroundWindow` + `mss` + `SendInput`）。
- **动态 N 张手牌视觉识别**（`vision.py`）：纯像素 + 13 张点数模板（`templates/`），基于阴影竖缝动态定位任意张数手牌（支持 `8/9/10/11+` 张及抬牌状态）。
- **三阶段计分引擎 + 位掩码 MC 求解器**（`scoring.py` / `solver.py`）：
  - 完整三阶段槽位顺序结算（基础牌型 → 单牌阶段含 `奇数至上`/`偶数至上`/`安可` 联动重触发 → 知情者槽位从左至右含 `愉悦×1.5`）；
  - 覆盖 39 张知情者（含 `穷途之冠` 弃牌悬崖、`白银生长` 词条、`双射之冠`/`节律之冠`/`饱和集`/`孤行之冠` 永久成长、`双发` 含 `三二互证`、`最后一战`、`同盟`、`弃子之冠`、`辐射`、`群像`、`上流阶层` 等）；
  - `_FastHandScorer` 整型/位掩码快评器支持 128 采样 MC 弃牌，以及免费带废牌滤牌（`_attach_free_kickers()`）。
- **动态商店 ROI 估价**（`shop.py`）：按出场频率、当前构筑协同与边际收益 `/ price` 决策购买并自动跳过低频拉格；含购后与刷新滚动重读保护。
- **独立打包与一键启动**（`redvine_auto.spec` / `controller.py`）：无参数启动时提供中文交互菜单（回车即以保留体力 `80` 启动全自动推进），支持 `self-test` 离线自检。
- **安全边界**：硬拦截顶栏体力 `+`、左上角退出门图标与放弃进度的「结算」按钮；异常或连续未知界面自动落盘 `latest_anomaly.png` 并暂停。

## 目录结构

- `controller.py` — CLI 与双击一键启动交互入口（`run-campaign` / `auto` / `play-round` / `status` / `self-test` 等）
- `campaign.py` — 多关/多难度无人值守状态机（进关、结算、领奖/跳过、重试、切层）
- `pilot.py` — 单回合选牌、预览条校准、出牌与 `score_check` 对账、奖励弹窗处理
- `shop.py` — 商店识别、动态 `ΔEV/price` 自动购买与刷新逻辑
- `driver.py` — `CuaClient` / `Win32Client` 双输入后端与 `FastGrabber`（`mss`）
- `ocr_backend.py` / `ocr_daemon.py` / `win_ocr_daemon.ps1` / `win_ocr.ps1` — `PP-OCRv6` 主后端与 `WinRT` 兜底后端
- `coords.py` — `1920×1080` 客户区坐标、HUD ROI、商店槽位与安全黑名单
- `models.py` / `scoring.py` / `solver.py` / `state.py` — 数据结构、计分规则、218 组合求解器与持久化
- `vision.py` / `templates/` — 屏幕分类、动态读牌、HUD/商店解析与 13 张点数模板
- `telemetry.py` — 事件日志（`v: 5` schema）、异常落盘与 JSON 输出
- `verify_offline.py` / `replay_verify.py` / `bench_ocr.py` — 离线回归测试、日志回放与 OCR 基准
- `redvine_auto.spec` — PyInstaller `--onedir` 打包配置

## 快速开始

### 环境依赖（源码运行）

- Windows 10/11（64 位），游戏客户区保持 `1920×1080`
- Python 3.12+（测试环境：Python 3.14）
- 常用依赖：`numpy`、`pillow`、`mss`、`pywin32`、`onnxruntime`、`onnxocr-ppocrv6`、`opencv-python`、`shapely`、`pyclipper`

### 常用命令

```powershell
# 离线回归测试
py -3 replay_verify.py
py -3 verify_offline.py

# 离线自检（模板 / 求解器 / OCR）
py -3 controller.py self-test

# 零点击检查当前画面
py -3 controller.py status

# 启动全自动推进（默认自动选用 cua-driver 或原生 Win32，保留体力 80）
py -3 -u controller.py run-campaign --refresh-budget 1 --min-stamina 0 --max-rounds-total 500 --max-layers 6 --keep-stamina 80

# 强制使用原生 Win32 后端（免外部驱动）
py -3 -u controller.py --driver win32 run-campaign --keep-stamina 80
```

> 若游戏以**管理员身份**运行，使用原生 Win32 后端时请同步以管理员身份运行本程序，否则 Windows UIPI 会拦截模拟点击。

### 打包独立 `.exe`

```powershell
py -3 -m pip install pyinstaller
py -3 -m PyInstaller --noconfirm redvine_auto.spec
```

生成目录位于 `dist/redvine_auto/`，运行前请完整保留同级 `_internal/` 文件夹。

## 实测进度与说明

- 已实机通关 `01`–`05` 层全部已解锁关卡（`06 库拉蒂` 待解锁后适配 `26M+26F` 双花色牌组）。
- `v5`–`v5.2` 实局 `154` 次 `score_check` 结合 `v5.3`–`v5.4` 修复后达零误差，商店扣费核验 `167/167 (100%)`。
- `v5.5` 新增动态商店估价、11 张知情者与 `Win32Client` 已通过 `replay_verify.py` 及 `5,000` 组随机 Fuzz 校验；新卡与 `Win32Client` 实机点击待下一轮实局复核。
- 本项目仅使用 `REDVINE_SCREENSHOT_DIR` / `REDVINE_VICTORY_JPG` 环境变量读取可选离线测试图片（未设置时自动跳过）。

## 免责声明

本项目仅供本地视觉识别与算法研究学习使用，请自行遵守相关游戏服务条款。

# SilverPalace RedVine Bot

《红藤秘弈》（SilverPalace）Windows 自动化工具，基于本地图像识别、OCR 与蒙特卡洛求解器实现自动打牌、商店决策与多关推进。

## 特性

- **双后端 OCR**：默认内存态 `PP-OCRv6`（ONNX），可自动回退 Windows `WinRT` OCR
- **双输入驱动**：自动检测 `cua-driver`；未安装时切换为零依赖原生 **Win32**（`mss` + `SendInput`）
- **动态手牌识别**：纯像素 + 13 张点数模板，支持 `8/9/10/11+` 张动态布局与抬牌检测
- **三阶段计分与求解**：覆盖 41 张知情者与槽位顺序结算（含 `加冕` 槽位顺序、`跳跃`、`03 劳伦` 无人物牌、`06 库拉蒂` `26M+26F` 双副牌组与同族含对子判定），位掩码快评器与零分配 exact 模式支持 `cap` 早停、严格斩杀判断、MC 弃牌与免费滤牌
- **动态商店决策**：按出场频率、构筑协同与边际收益 `/ price` 选卡，跳过低频拉格并留钱刷新
- **安全边界**：硬拦截体力 `+`、退出门与放弃进度的「结算」；异常自动落盘 `latest_anomaly.png` 并暂停
- **便于接入大模型自动监控**：子命令均输出结构化 JSON 并持续写入 `unattended_log.jsonl`，方便外接大模型或脚本自动监控、诊断与接管

## 使用方法

### 前置条件

- Windows 10/11（64 位）
- **请使用管理员权限运行**（游戏通常以管理员身份启动；普通权限运行本程序时，模拟点击会被 Windows UIPI 拦截）
- 打开游戏并进入《红藤秘弈》界面，保持客户区 `1920×1080` 且无置顶窗口遮挡

### 方式一：运行打包版（免安装 Python）

1. 解压发布包（保留 `redvine_auto.exe` 同级的 `_internal/` 目录）
2. **右键 `redvine_auto.exe` →【以管理员身份运行】**：
   - **直接按回车（或输入 `1`）**：启动全自动推进，随后按提示输入保留体力数（输入 `300` 或直接回车默认不领取）
   - **输入 `2`**：仅检查当前游戏画面（零点击）
   - **输入 `3`**：离线自检 OCR、模板与求解器
3. 随时按 `Ctrl+C` 或关闭控制台窗口停止

### 方式二：源码运行

要求 Python 3.12+，先安装依赖：

```powershell
py -3 -m pip install numpy pillow mss pywin32 onnxruntime onnxocr-ppocrv6 opencv-python shapely pyclipper
```

启动与常用命令：

```powershell
# 一键交互菜单（无参数）
py -3 controller.py

# 全自动多关推进（推荐）
py -3 -u controller.py run-campaign --keep-stamina 80 --refresh-budget 1

# 未安装 cua-driver 时可显式指定原生 Win32 后端（默认 --driver auto 会自动切换）
py -3 -u controller.py --driver win32 run-campaign --keep-stamina 80

# 仅执行单回合 / 商店操作
py -3 controller.py play-round --allow-unverified
py -3 controller.py shop-buy 0
py -3 controller.py shop-refresh
py -3 controller.py shop-next

# 诊断与测试
py -3 controller.py status          # 零点击识别当前画面与建议出牌
py -3 controller.py self-test       # 离线自检 OCR / 模板 / 求解器
py -3 replay_verify.py              # 回归测试
py -3 verify_offline.py             # 计分公式校验
```

### 常用参数

| 参数 | 说明 | 默认值 |
|---|---|---|
| `--driver {auto,cua,win32}` | 输入后端（`auto` 优先 `cua-driver`，否则 Win32） | `auto` |
| `--ocr {auto,ppocr,winrt}` | OCR 后端（`auto` 优先 `PP-OCRv6`） | `auto` |
| `--keep-stamina N` | 奖励/失败页自动领奖时至少保留的体力 | `80` |
| `--refresh-budget N` | 单次商店最多刷新次数 | `1` |
| `--min-stamina N` | 低于该体力停机（`0` 表示忽略体力仅跳过领奖） | `0` |

### 打包独立 `.exe`

```powershell
py -3 -m pip install pyinstaller
py -3 -m PyInstaller --noconfirm redvine_auto.spec
```

输出位于 `dist/redvine_auto/`（使用时需保留同级 `_internal/` 目录）。

## 项目结构

| 模块 | 职责 |
|---|---|
| `controller.py` / `campaign.py` | CLI 与一键菜单、多关推进状态机 |
| `pilot.py` / `shop.py` | 单回合执行与对账、动态 ROI 商店购买与刷新 |
| `models.py` / `scoring.py` / `solver.py` / `state.py` | 数据结构、三阶段计分、MC 求解器与状态持久化 |
| `vision.py` / `coords.py` / `templates/` | 屏幕分类、动态读牌、客户区坐标与点数模板 |
| `driver.py` / `ocr_backend.py` / `ocr_daemon.py` | `cua-driver` / Win32 输入与 `PP-OCRv6` / `WinRT` OCR |
| `telemetry.py` / `replay_verify.py` / `verify_offline.py` | 日志与异常落盘、离线回归测试 |

## 说明

- 在高难度关卡中可能会多次重试挑战，属于正常现象，不是故障。
- 当前已实机通关 `01`–`06` 全部关卡（`06 库拉蒂` 3/3 实局回放校验 `35/35 = 100%` 零误差；管理员权限原生 Win32 点击 `--driver win32` 已实机复核：`L1-D3` `11/11` `score_check` 零误差、`10/10` 购卡精准、`0` 重试，5 张出牌整周期约 `9–10 s`）。
- 异常暂停时会在程序同级目录输出 `latest_anomaly.png` 与 `unattended_log.jsonl` 便于排查。
- 仅用于本地视觉与算法研究学习，请遵守相关游戏服务条款。

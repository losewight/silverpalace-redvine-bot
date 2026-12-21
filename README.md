# SilverPalace RedVine Bot

《红藤秘弈》（SilverPalace）纯本地视觉自动化工具：**零大模型调用、零 Token 消耗、纯图像识别与模拟点击**。

## 特性

- **双后端 OCR**：默认内存态 `PP-OCRv6`（ONNX），支持自动回退 Windows `WinRT` OCR
- **双输入驱动**：自动检测 `cua-driver`；未安装时切换为零依赖原生 **Win32**（`mss` + `SendInput`）
- **动态手牌识别**：纯像素 + 13 张点数模板，支持 `8/9/10/11+` 张动态布局与抬牌检测
- **三阶段计分与求解**：覆盖 39 张知情者与槽位顺序结算，位掩码快评器支持 128 采样 MC 弃牌与免费滤牌
- **动态商店决策**：按出场频率、构筑协同与边际收益 `/ price` 选卡，自动跳过低频拉格并留钱刷新
- **安全边界**：硬拦截体力 `+`、退出门与放弃进度的「结算」；异常自动落盘 `latest_anomaly.png` 并暂停

## 快速开始

### 环境要求

- Windows 10/11（64 位），游戏客户区保持 `1920×1080` 且无置顶窗口遮挡
- 源码运行需 Python 3.12+（`numpy`、`pillow`、`mss`、`pywin32`、`onnxruntime`、`onnxocr-ppocrv6`、`opencv-python`、`shapely`、`pyclipper`）

### 常用命令

```powershell
# 启动全自动推进（默认自动选驱动，保留体力 80）
py -3 -u controller.py run-campaign --keep-stamina 80

# 强制原生 Win32 后端（免外部驱动）
py -3 -u controller.py --driver win32 run-campaign --keep-stamina 80

# 零点击检查当前画面 / 离线自检
py -3 controller.py status
py -3 controller.py self-test

# 离线回归测试
py -3 replay_verify.py
py -3 verify_offline.py
```

无参数运行 `controller.py` 或打包后的 `redvine_auto.exe` 会进入中文交互菜单，直接按回车即可一键开跑。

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

## 注意事项

- 若游戏以**管理员身份**运行，使用 Win32 后端时请同步以管理员身份运行本程序，否则点击会被 UIPI 拦截。
- 当前已实机通关 `01`–`05` 层全部已解锁关卡；`06 库拉蒂`（`26M+26F`）待解锁后适配，部分 `v5.5` 新卡与原生 Win32 点击待下一轮实局复核。
- 仅用于本地视觉与算法研究学习，请遵守相关游戏服务条款。

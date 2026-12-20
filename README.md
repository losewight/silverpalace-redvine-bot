# RedVine Auto (`《红藤秘弈》` SilverPalace Local Framework)

纯视觉 + 常驻 `cua-driver mcp` 通道的高速本地自动化框架，将 LLM 抽离出单步截图循环。接手实局对局的 Agent 请直接阅读 **[AGENT_PLAYBOOK.md](file:///<REPO_ROOT>/AGENT_PLAYBOOK.md)**。

## 实测关键指标

- **工具通道**：`cua-driver mcp --socket \\.\pipe\cua-driver` 长连接守护进程（**~48 ms/次**，相比冷启 CLI `~1350 ms` 快 **28×**），配合 `move_cursor(desktop)+55ms+click` 消除帧轮询漏点；`--no-mcp` 仍可回退 CLI。
- **屏幕抓取**：DPI 感知 `mss.MSS()`（**~16–24 ms/帧**，受 `GetForegroundWindow()` 保护，非前台自动回退 `cua-driver` 无遮挡抓取）。
- **手牌识别**：纯像素 + 13 模板（**~6.5 ms/帧**，离线 46/47 稳定帧零警告，动画帧精准拦截；实机含印记卡 `J☾` 识别置信度 `0.965`）。
- **求解引擎**：枚举 218 种组合 + 52 张记牌器（**~1.6 ms/次**，优先最少点击斩杀）。
- **双语 OCR**：单进程常驻 WinRT OCR（`en-US` 读数字避免把 `15` 误识为 `巧`，`zh-Hans-CN` 读中文商品/回合），商店 4 格含价格 **~0.2s**。
- **自适应分辨率**：同时兼容 `1920×1237` (16:10) 与 `1920×1117` (16:9)。

## 文件结构

- [AGENT_PLAYBOOK.md](file:///<REPO_ROOT>/AGENT_PLAYBOOK.md) — 接手 Agent 操作手册与开场指令
- [HANDOFF_CAMPAIGN.md](file:///<REPO_ROOT>/HANDOFF_CAMPAIGN.md) — **最新交接文档**（2026-12-20 11:40 暂停：当前进度、恢复命令、本班次改动、遇到的问题、下一步任务）
- `controller.py` — 统一 CLI 入口（`run-campaign` 无人值守全通关 / `auto` / `status` / `speed-up` / `click-blank` / `ocr-click` / `play-round` / `shop-buy` / `shop-refresh` / `shop-next` / `state`）
- `state.py` — `run_state.json` 持久化（知情者/词条/牌型等级/记牌器/剩余弃牌/对局日志）
- `models.py` / `scoring.py` / `solver.py` — 数据结构、`ModifierRule` 注册表与精确计分引擎（已含 `连环 40/4`、`互斥集`、`默契之冠`/`顺与从`/`奇巧`/`偶合`/`饱和集`/`众者`/`镜中`/`同乐`/`流淌`/`霜雪`/`长风`/`二进`/`公信` 及通用词条解析）、218 组合求解器与同族/连环/成对弃牌期望
- `vision.py` / `templates/` — 屏幕分类、读牌、商店/HUD 解析、危险坐标黑名单与 13 张点数模板
- `win_ocr_daemon.ps1` / `ocr_daemon.py` — 单进程双语常驻 WinRT OCR（带硬超时）
- `verify_offline.py` / `replay_verify.py` — 离线回归测试与日志回放验证

## 快速验证

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$py = 'py -3'

& $py <REPO_ROOT>\verify_offline.py
& $py <REPO_ROOT>\controller.py --no-mcp status
```

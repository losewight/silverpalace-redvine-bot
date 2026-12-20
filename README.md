# RedVine Auto (`《红藤秘弈》` SilverPalace Local Framework)

纯视觉 + 常驻 `cua-driver mcp` 通道的高速本地自动化框架，将 LLM 抽离出单步截图循环。接手实局对局的 Agent 请直接阅读 **[AGENT_PLAYBOOK.md](file:///<REPO_ROOT>/AGENT_PLAYBOOK.md)** 与 **[HANDOFF_CAMPAIGN.md](file:///<REPO_ROOT>/HANDOFF_CAMPAIGN.md)**。

## v4 核心架构升级（分支 `refactor/v4-ppocr-modular`）

- **统一客户区坐标基准**：新增 `coords.py`，全链路统一为 `1920×1080` 客户区坐标（自动裁剪 `1920×1117` 窗口标题栏 `chrome_y=37`），`driver.py` 维护 `client_origin` 与 `chrome_y` 完成 hover（桌面坐标）与 click（窗口坐标）映射。
- **双后端 OCR（默认 `PP-OCRv6`）**：新增 `ocr_backend.py`（`--ocr {auto,ppocr,winrt}`），默认内存态 `onnxocr-ppocrv6`（零临时文件、零 PowerShell 管道）；初始化 `642 ms`（缓存命中），单图/整帧提速约 `1.7–1.8×`，且修正了 WinRT 与单数字模板把线索 `0` 误读为 `9` 的致命偏差。
- **模块化拆分**：将原 `1972` 行 `controller.py` 拆分为 `controller.py`（`216` 行 CLI）、`driver.py`（`412` 行）、`pilot.py`（`715` 行）、`shop.py`（`366` 行）、`campaign.py`（`373` 行）、`telemetry.py`（`55` 行）。

## v5 算法升级（`L4-D3` R1–R9 实测已验证）

- **三阶段槽位顺序结算**（`models.py` / `scoring.py` / `state.py` / `vision.py`）：新增 `insider_slots`、`rule_stacks` 与 `commit_play_growth()`，修复 `白银生长` 丢词条与 `愉悦×1.5` 槽位顺序，补全 `穷途之冠`、`双射之冠`、`节律之冠` 与永久成长型 `饱和集`。
- **`_FastHandScorer` 整型/位掩码快评器与 MC 重构**（`solver.py`）：默认采样 `16 → 128`，实测耗时 `69.2 ms → 3.8–10.0 ms`；多手剩余（`plays_left > 1`）改为以 `remaining_needed` 封顶最大化期望；量化 `穷途之冠` `discards_left 2→1` 弃牌悬崖；扩充候选 `keep` 集并禁止粗糙启发式覆盖 MC 拒绝。
- **启发式修复与免费带废牌滤牌**（`solver.py`）：修复 `flush`/`straight`/`pair` 启发式偏差，新增 `_attach_free_kickers()` 在非斩杀且 `plays_left >= 2` 时零弃牌附带死牌过牌。
- **验证结果**：`replay_verify.py` 第 6 节回归全过、`verify_offline.test_scoring_equations()` 12/12 全过、独立 `2,000` 组随机 Fuzz `0` 误差；`L4-D3` 实测 R1–R9（日志 `6689..6786`，`run_id=20261220_232428_7a7216`）：`18` 出牌 + `1` MC 弃牌、`score_check 9/9`（`exact=9, over=0, under=0`）、`4` 次免费带废牌滤牌全精确、`soft_retry=0` / `driver_error_retry=0` / `sel_fail=0` / `defeat=0`。

## 实测关键指标（`v4` 实机通关 `01 红蔷薇 8/8`）

- **工具通道**：`cua-driver mcp --socket \\.\pipe\cua-driver` 长连接守护进程（**~48 ms/次**），会话首次点击自动登记快照（`_snapshot_ready`），配合 `move_cursor(desktop)+55ms+click` 消除漏点。
- **屏幕抓取**：DPI 感知 `mss.MSS()` 直抓客户区 `1920×1080`（非前台自动回退 `cua-driver` 无遮挡抓取）。
- **手牌识别**：纯像素 + 13 模板（**~6.5 ms/帧**）。
- **求解引擎**：枚举 218 种组合 + 52 张记牌器（**~1.6 ms/次**，优先最少点击斩杀）。
- **实机对比（`v3` 净段 vs `v4` 通关段）**：
  - 动作间隔：`v4` **`avg=14.1s / med=10.0s / min=3.0s`**（`v3`: `avg=24.3s / med=29.5s / min=4.0s`）。
  - 购后线索核验：`v4` **`36/36 (100%)`**（`v3`: `46/47`，且曾误读 `0 → 9`）。
  - 稳定性：`paused=0`、`soft_retry=0`、`drv_retry=0`、`sel_fail=0`（两代均达成零中断）。
  - 进度：**`01 红蔷薇` 已通关 `8/8`**，剩余体力 **`85/300`**（严格守住 `--keep-stamina 80`）。

## 文件结构

- [AGENT_PLAYBOOK.md](file:///<REPO_ROOT>/AGENT_PLAYBOOK.md) — 接手 Agent 操作手册与开场指令
- [HANDOFF_CAMPAIGN.md](file:///<REPO_ROOT>/HANDOFF_CAMPAIGN.md) — **最新交接文档**（含 v4 重构与 `01 红蔷薇 8/8` 通关结果）
- `controller.py` — 精简 CLI 入口（`216` 行，`--ocr {auto,ppocr,winrt}` / `run-campaign` / `auto` / `status` 等）
- `coords.py` — 统一 `1920×1080` 客户区坐标、HUD ROI、商店槽位与安全黑名单
- `ocr_backend.py` / `ocr_daemon.py` / `win_ocr_daemon.ps1` / `bench_ocr.py` — `PP-OCRv6` 主后端 + `WinRT` 兜底后端与基准脚本
- `driver.py` — `CuaClient`（MCP/CLI + `_snapshot_ready` + 坐标换算）与 `FastGrabber`
- `telemetry.py` — 事件日志（`v: 4` schema）、异常落盘与 JSON 输出
- `pilot.py` / `shop.py` / `campaign.py` — 单回合执行与领奖、商店识别与自动购买、多关推进编排
- `models.py` / `scoring.py` / `solver.py` / `state.py` — 数据结构、`ModifierRule` 注册表、218 组合求解器与持久化
- `vision.py` / `templates/` — 屏幕分类、读牌、HUD/商店解析与 13 张点数模板
- `verify_offline.py` / `replay_verify.py` — 离线回归测试与日志回放验证

## 快速验证

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$py = 'py -3'

& $py <REPO_ROOT>\replay_verify.py
& $py <REPO_ROOT>\bench_ocr.py
& $py <REPO_ROOT>\controller.py status
```

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import mss
import numpy as np
import win32gui
from PIL import Image

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

from models import ModifierState
from ocr_daemon import WinOcrDaemon
from scoring import classify_hand, score_hand
from solver import DeckTracker, decide_move
from state import DEFAULT_STATE_PATH, RunState, load_state, save_state
from vision import (
    BLACKLIST_RECTS,
    EXPECTED_H,
    EXPECTED_W,
    SHOP_CATALOG,
    SUPPORTED_H_RANGE,
    classify_screen_rich,
    detect_screen,
    find_text_center,
    parse_cleared_progress,
    parse_hud_numbers,
    parse_item_edition,
    parse_lager_upgrade,
    parse_preview_bar,
    parse_shop_items,
    parse_stamina,
    read_hand,
    slot_click_point,
    ui_point,
)

CUA_EXE_DEFAULT = r"<LOCALAPPDATA>\Programs\Cua\cua-driver\bin\cua-driver.exe"
CUA_SOCKET_DEFAULT = r"\\.\pipe\cua-driver"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG_PATH = os.path.join(SCRIPT_DIR, "unattended_log.jsonl")


class SafetyBlockError(RuntimeError):
    pass


def append_event_log(log_path: Optional[str], event: Dict[str, Any]) -> None:
    if not log_path:
        return
    rec = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    rec.update(event)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


class CuaClient:
    """Fast persistent MCP stdio client for cua-driver 0.77.1 (~13ms/call vs ~1300ms cold CLI).

    Automatically falls back to CLI subprocess if MCP fails to start.
    """

    def __init__(
        self,
        exe: str = CUA_EXE_DEFAULT,
        session: str = "game",
        pid: Optional[int] = None,
        window_id: Optional[int] = None,
        use_mcp: bool = True,
        socket_path: Optional[str] = CUA_SOCKET_DEFAULT,
    ) -> None:
        self.exe = exe
        self.session = session
        self.pid = pid
        self.window_id = window_id
        self.window_bounds: Optional[Tuple[int, int, int, int]] = None
        self.use_mcp = use_mcp
        self.socket_path = socket_path
        self._proc: Optional[subprocess.Popen[str]] = None
        self._req_id = 1
        self.transport = "cli"

    def start(self) -> None:
        if not self.use_mcp or (self._proc is not None and self._proc.poll() is None):
            return
        try:
            cmd = [self.exe, "mcp"]
            if self.socket_path:
                cmd.extend(["--socket", self.socket_path])
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            init = self._rpc("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "redvine_auto", "version": "2.1"},
            })
            if "error" in init:
                raise RuntimeError(str(init["error"]))
            assert self._proc.stdin is not None
            self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            self._proc.stdin.flush()
            self.transport = "mcp"
        except Exception as exc:
            print(f"[warn] MCP start failed ({exc}), falling back to CLI", file=sys.stderr)
            self.close()
            self.use_mcp = False
            self.transport = "cli"

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            self._proc = None

    def __enter__(self) -> "CuaClient":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        rid = self._req_id
        self._req_id += 1
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        while True:
            line = self._proc.stdout.readline()
            if not line:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"cua-driver MCP EOF: {err}")
            obj = json.loads(line)
            if obj.get("id") == rid:
                return obj

    def call(self, tool: str, args: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
        payload = dict(args)
        if tool not in ("get_config", "set_config", "list_windows", "list_apps") and "session" not in payload:
            payload["session"] = self.session

        if self.use_mcp and (self._proc is None or self._proc.poll() is not None):
            self.start()
        if self.transport == "mcp" and self._proc is not None:
            try:
                resp = self._rpc("tools/call", {"name": tool, "arguments": payload})
                if "error" in resp:
                    raise RuntimeError(f"MCP {tool} error: {resp['error']}")
                result = resp.get("result") or {}
                if result.get("isError"):
                    text = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
                    raise RuntimeError(f"MCP {tool} failed: {text}")
                sc = result.get("structuredContent")
                if isinstance(sc, dict):
                    return sc
                for c in result.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "text":
                        txt = c.get("text", "").strip()
                        if txt.startswith("{") or txt.startswith("["):
                            try:
                                return json.loads(txt)
                            except json.JSONDecodeError:
                                pass
                return result
            except RuntimeError as exc:
                msg = str(exc).lower()
                # Fall back to CLI only for MCP transport/integrity errors (not normal foreground_unavailable retries)
                if any(k in msg for k in ("eof", "access is denied", "access_denied", "pipe", "transport", "closed", "elevation", "integrity")):
                    print(f"[warn] MCP {tool} failed ({exc}), falling back to CLI", file=sys.stderr)
                    self.close()
                    self.use_mcp = False
                    self.transport = "cli"
                else:
                    raise

        proc = subprocess.run(
            [self.exe, "call", tool],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"cua-driver call {tool} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        raw = proc.stdout.strip()
        return json.loads(raw) if raw else {}

    def optimize_driver(self) -> None:
        for tool, args in [
            ("set_agent_cursor_enabled", {"session": self.session, "enabled": False}),
            ("set_agent_cursor_motion", {"session": self.session, "dwell_after_click_ms": 0, "arc_size": 0}),
        ]:
            try:
                self.call(tool, args, timeout=5.0)
            except Exception as exc:
                print(f"[warn] {tool} skipped: {exc}", file=sys.stderr)

    def resolve_window(self, title_hint: str = "SilverPalace") -> Tuple[int, int]:
        res = self.call("list_windows", {})
        wins = res if isinstance(res, list) else res.get("windows", [])
        for w in wins:
            if title_hint.lower() in str(w.get("title", "")).lower():
                self.pid = int(w["pid"])
                self.window_id = int(w.get("window_id") or w.get("hwnd"))
                b = w.get("bounds")
                if isinstance(b, dict) and all(k in b for k in ("x", "y", "width", "height")):
                    if int(b["width"]) == EXPECTED_W and SUPPORTED_H_RANGE[0] <= int(b["height"]) <= SUPPORTED_H_RANGE[1]:
                        self.window_bounds = (int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"]))
                return self.pid, self.window_id
        raise RuntimeError(f"Window matching {title_hint!r} not found")

    def is_foreground(self) -> bool:
        if self.window_id is None:
            return False
        try:
            return int(win32gui.GetForegroundWindow()) == int(self.window_id)
        except Exception:
            return False

    def bring_to_front(self, force: bool = False) -> Dict[str, Any]:
        assert self.pid is not None and self.window_id is not None
        if not force and self.is_foreground():
            return {"skipped": "already_foreground"}
        last_exc: Optional[Exception] = None
        for _ in range(6):
            try:
                return self.call("bring_to_front", {"pid": self.pid, "window_id": self.window_id})
            except RuntimeError as exc:
                last_exc = exc
                if "foreground_unavailable" not in str(exc):
                    raise
                time.sleep(0.3)
        assert last_exc is not None
        raise last_exc

    def ensure_visible(self) -> bool:
        """Restore/bring window to front if minimized."""
        assert self.pid is not None and self.window_id is not None
        self.bring_to_front()
        time.sleep(0.25)
        try:
            res = self.call("list_windows", {})
            wins = res if isinstance(res, list) else res.get("windows", [])
            for w in wins:
                if int(w.get("window_id") or w.get("hwnd") or 0) == self.window_id:
                    b = w.get("bounds") or {}
                    if not w.get("minimized", False) and int(b.get("width", 0)) == EXPECTED_W:
                        self.window_bounds = (int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"]))
                        return True
        except Exception:
            pass
        return False

    def capture_window_png(self, out_path: str) -> Tuple[np.ndarray, Image.Image]:
        assert self.pid is not None and self.window_id is not None
        res = self.call("get_window_state", {
            "pid": self.pid,
            "window_id": self.window_id,
            "include_accessibility_tree": False,
            "max_image_dimension": 0,
            "screenshot_out_file": os.path.abspath(out_path),
        })
        wb = res.get("window_bounds")
        if isinstance(wb, dict) and all(k in wb for k in ("x", "y", "width", "height")):
            self.window_bounds = (int(wb["x"]), int(wb["y"]), int(wb["width"]), int(wb["height"]))
        im = Image.open(out_path).convert("RGB")
        return np.asarray(im), im

    @staticmethod
    def check_blacklist(x: int, y: int) -> None:
        for name, (x0, y0, x1, y1) in BLACKLIST_RECTS.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                raise SafetyBlockError(f"Blocked click at ({x},{y}) inside safety blacklist '{name}'")

    def _click_once(self, x: int, y: int, hover_ms: int = 55) -> Dict[str, Any]:
        """Move real OS cursor first so the game's frame-polled hit-test latches before clicking.

        Live A/B test on SilverPalace: bare SendInput click 5/8 (drops ~37%!),
        move_cursor(desktop) + 50-60ms + click 7/7 (100%).
        """
        assert self.pid is not None and self.window_id is not None
        self.check_blacklist(x, y)
        if self.window_bounds is not None:
            wb = self.window_bounds
            try:
                self.call("move_cursor", {"scope": "desktop", "x": int(wb[0] + x), "y": int(wb[1] + y)}, timeout=10.0)
                if hover_ms > 0:
                    time.sleep(hover_ms / 1000.0)
            except Exception:
                pass
        payload = {
            "pid": self.pid,
            "window_id": self.window_id,
            "x": int(x),
            "y": int(y),
            "delivery_mode": "foreground",
        }
        try:
            return self.call("click", payload, timeout=15.0)
        except RuntimeError as exc:
            if "foreground_unavailable" not in str(exc):
                raise
            self.bring_to_front(force=True)
            time.sleep(0.15)
            if self.window_bounds is not None:
                wb = self.window_bounds
                try:
                    self.call("move_cursor", {"scope": "desktop", "x": int(wb[0] + x), "y": int(wb[1] + y)}, timeout=10.0)
                    if hover_ms > 0:
                        time.sleep(hover_ms / 1000.0)
                except Exception:
                    pass
            return self.call("click", payload, timeout=15.0)

    def batch_clicks(self, points: List[Tuple[int, int]], delay_ms: int = 55) -> Dict[str, Any]:
        assert self.pid is not None and self.window_id is not None
        for x, y in points:
            self.check_blacklist(x, y)
        if self.window_bounds is None:
            self.ensure_visible()
        hover_ms = 55
        last_res: Dict[str, Any] = {"ok": True, "executed": 0}
        for idx, (x, y) in enumerate(points):
            last_res = self._click_once(x, y, hover_ms=hover_ms)
            if idx + 1 < len(points) and delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
        return last_res


class FastGrabber:
    """In-memory mss grabber (~16-24ms/frame) guarded by GetForegroundWindow(), with cua-driver fallback."""

    def __init__(self, client: CuaClient) -> None:
        self.client = client
        self._sct = mss.MSS()
        self._tmp_png = os.path.join(SCRIPT_DIR, "latest.png")

    def grab(self, prefer_mss: bool = True) -> Tuple[np.ndarray, Image.Image]:
        if prefer_mss and self.client.window_bounds is not None and self.client.window_id is not None:
            try:
                is_fg = (win32gui.GetForegroundWindow() == self.client.window_id)
            except Exception:
                is_fg = False
            left, top, w, h = self.client.window_bounds
            if is_fg and w == EXPECTED_W and SUPPORTED_H_RANGE[0] <= h <= SUPPORTED_H_RANGE[1]:
                shot = self._sct.grab({"left": left, "top": top, "width": w, "height": h})
                arr = np.asarray(shot)[:, :, :3][:, :, ::-1].copy()
                return arr, Image.fromarray(arr)
        return self.client.capture_window_png(self._tmp_png)

    def wait_until_settled(
        self,
        roi: Optional[Tuple[int, int, int, int]] = None,
        poll_sec: float = 0.08,
        diff_thresh: float = 1.2,
        max_wait: float = 3.0,
        stable_needed: int = 2,
    ) -> Tuple[np.ndarray, Image.Image]:
        prev: Optional[np.ndarray] = None
        stable = 0
        deadline = time.monotonic() + max_wait
        arr, im = self.grab()
        while time.monotonic() < deadline:
            h = arr.shape[0]
            if roi is None:
                db = h - EXPECTED_H
                x0, y0, x1, y1 = 500, 900 + db, 1430, 1150 + db
            else:
                x0, y0, x1, y1 = roi
            cur = arr[y0:y1, x0:x1, :].astype(np.float32)
            if prev is not None and cur.shape == prev.shape:
                diff = float(np.abs(cur - prev).mean())
                if diff <= diff_thresh:
                    stable += 1
                    if stable >= stable_needed:
                        return arr, im
                else:
                    stable = 0
            prev = cur
            time.sleep(poll_sec)
            arr, im = self.grab()
        return arr, im


def emit_json(obj: Dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def dump_anomaly(
    im: Image.Image,
    reason: str,
    state: RunState,
    extra: Optional[Dict[str, Any]] = None,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    out_path = os.path.join(SCRIPT_DIR, "latest_anomaly.png")
    im.save(out_path)
    report: Dict[str, Any] = {
        "status": "paused",
        "reason": reason,
        "screenshot": out_path,
        "difficulty": state.difficulty,
        "round": state.round,
        "clues": state.clues,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
    }
    if extra:
        report.update(extra)
    append_event_log(log_path, report)
    return report


def ensure_speed_up(client: CuaClient, grabber: FastGrabber, ocr: WinOcrDaemon, state: RunState) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=False)
    lines = ocr.recognize_roi(im, (168, 70, 240, 118), upscale=3, invert_gray=False, autocontrast=False, lang="en")
    txt = "".join(ln.compact for ln in lines).lower()
    toggled = False
    if "1.0" in txt or "1x" in txt:
        client.bring_to_front()
        time.sleep(0.15)
        client.batch_clicks([ui_point("speed_toggle", arr.shape[0])], delay_ms=0)
        time.sleep(0.25)
        _, im2 = grabber.grab(prefer_mss=False)
        lines2 = ocr.recognize_roi(im2, (168, 70, 240, 118), upscale=3, invert_gray=False, autocontrast=False, lang="en")
        txt = "".join(ln.compact for ln in lines2).lower()
        toggled = True
    state.speed_checked = ("2.0" in txt or "2x" in txt)
    return {"status": "ok", "toggled": toggled, "speed_text": txt}


def select_and_verify(
    client: CuaClient,
    grabber: FastGrabber,
    target_slots: List[int],
    max_retries: int = 5,
    diag: Optional[Dict[str, Any]] = None,
    initial_raised: Optional[set] = None,
    screen_h: Optional[int] = None,
) -> bool:
    target_set = set(target_slots)
    non_hand_streak = 0
    prev_missing: Optional[set] = None
    trace: List[Dict[str, Any]] = []
    if diag is not None:
        diag["trace"] = trace
    for attempt in range(max_retries):
        raised_set = None
        h = screen_h
        if attempt == 0 and initial_raised is not None and h is not None:
            # Fast path: reuse the already-settled clean read from play_current_round
            raised_set = set(initial_raised)
            if raised_set == target_set:
                return True
        else:
            prev_clean = None
            for _ in range(8):
                arr, _ = grabber.wait_until_settled(poll_sec=0.06, max_wait=1.5, stable_needed=2)
                scr = detect_screen(arr)
                if scr != "hand":
                    non_hand_streak += 1
                    if diag is not None:
                        diag["last_screen"] = scr
                        diag["attempt"] = attempt
                    if non_hand_streak >= 2:
                        return False
                    time.sleep(0.18)
                    continue
                non_hand_streak = 0
                h = arr.shape[0]
                cards, warns = read_hand(arr)
                soft_only = all((":rank=" in w or ":suit_dist=" in w) for w in warns) if warns else True
                if diag is not None:
                    diag["last_screen"] = scr
                    diag["last_warns"] = warns
                    diag["last_raised"] = [c.slot for c in cards if c.raised]
                    diag["attempt"] = attempt
                if soft_only:
                    cur = {c.slot for c in cards if c.raised}
                    if cur == prev_clean:
                        raised_set = cur
                        break
                    prev_clean = cur
                    time.sleep(0.12)
                    continue
                prev_clean = None
                time.sleep(0.15)
        if raised_set is None or h is None:
            continue
        if raised_set == target_set:
            return True

        extra = raised_set - target_set
        missing = target_set - raised_set
        force_reset = bool(extra) or (attempt >= 2 and prev_missing == missing)
        prev_missing = set(missing)
        trace.append({"a": attempt, "r": sorted(raised_set), "m": sorted(missing), "e": sorted(extra), "rst": force_reset})
        client.bring_to_front()
        click_delay = 45 if attempt == 0 else 90
        if force_reset:
            # Reset clears every raised card, then re-raise the full target set
            client.batch_clicks([ui_point("reset", h)], delay_ms=0)
            time.sleep(0.22 if attempt == 0 else 0.35)
            pts = [slot_click_point(s, raised=False, h=h) for s in sorted(target_set)]
        else:
            pts = [slot_click_point(s, raised=False, h=h) for s in sorted(missing)]
        if pts:
            client.batch_clicks(pts, delay_ms=click_delay)
        time.sleep(0.28 if attempt == 0 else 0.45)
    return False


def build_deck_tracker(state: RunState) -> DeckTracker:
    dt = DeckTracker()
    dt.seen = {(r, s) for r, s in state.deck_seen}
    return dt


def inspect_screen(
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    prefer_mss: bool = False,
    include_desc: bool = True,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=prefer_mss)
    screen, lines = classify_screen_rich(arr, im, ocr)
    info: Dict[str, Any] = {
        "status": "ok",
        "transport": grabber.client.transport,
        "resolution": [int(arr.shape[1]), int(arr.shape[0])],
        "screen": screen,
        "difficulty": state.difficulty,
        "state_round": state.round,
        "discards_left": state.discards_left,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
    }
    if screen == "hand":
        cards, warns = read_hand(arr)
        hud = parse_hud_numbers(im, "hand", ocr)
        info["hand"] = [str(c) for c in cards]
        info["raised_slots"] = [c.slot for c in cards if c.raised]
        info["warnings"] = warns
        info["hud"] = hud
        cur = hud.get("our_score")
        tgt = hud.get("opp_score")
        pl = hud.get("play_btn")
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        if cards and not warns and cur is not None and tgt is not None and pl is not None:
            deck = build_deck_tracker(state)
            plan = decide_move(cards, state.modifiers, cur, tgt, pl, state.discards_left, deck)
            info["plan"] = {
                "action": plan.action,
                "slots": plan.slots,
                "cards": [str(c) for c in plan.cards],
                "hand_name": plan.hand_name,
                "expected_score": round(plan.expected_score, 1),
                "is_lethal": plan.is_lethal,
                "reason": plan.reason,
                "verified": plan.verified,
            }
    elif screen == "shop":
        items, warns = parse_shop_items(im, ocr, include_desc=include_desc)
        hud = parse_hud_numbers(im, "shop", ocr)
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        info["hud"] = hud
        info["warnings"] = warns
        info["items"] = [
            {
                "index": it.index,
                "name": it.name,
                "desc_or_raw": it.raw_text,
                "price": it.price,
                "known": it.is_known,
                "buy_center": list(it.buy_center),
                "priority": int(SHOP_CATALOG.get(it.name, {}).get("priority", 0)),
                "auto_ok": bool(SHOP_CATALOG.get(it.name, {}).get("auto", False)),
            }
            for it in items
        ]
    elif screen in ("char_select", "stage_select", "reward"):
        info["stamina"] = parse_stamina(im, ocr, screen)
        if screen == "char_select":
            info["cleared"] = parse_cleared_progress(lines)
    return info


def pick_auto_shop_item(items: List[Any], state: RunState) -> Optional[Any]:
    clues = state.clues
    if clues is None:
        return None
    m = state.modifiers
    rules = m.owned_rules or {}
    has_straight_build = bool(rules.get("shun_yu_cong") or rules.get("liu_tang_crown") or m.inherit_crown)
    has_tp_build = bool(m.tacit_crown or rules.get("jing_zhong_crown"))
    has_flush_build = bool(m.bloodline_crown or rules.get("tong_le_crown"))
    best = None
    best_prio = 0
    for it in items:
        if not it.is_known or it.price is None or it.price > clues:
            continue
        meta = SHOP_CATALOG.get(it.name, {})
        if not meta.get("auto", False):
            continue
        if meta.get("kind") == "insider" and m.insider_count >= m.insider_cap:
            # Allow buying an insider with 狂热 (raises cap +1) even when currently full
            if "狂热" not in getattr(it, "raw_text", ""):
                continue
        # Early economy guard: don't burn last clues on weak 散证 upgrade while insider slots are still open
        if it.name == "孤独拉格" and m.insider_count < m.insider_cap and clues <= 6 and state.round <= 4:
            continue
        prio = int(meta.get("priority", 0))
        if has_straight_build and it.name in ("五月拉格", "流淌之冠", "承继之冠", "顺与从"):
            prio += 20
        if has_tp_build and it.name in ("双料拉格", "默契之冠", "镜中之冠"):
            prio += 18
        if has_flush_build and it.name in ("同心拉格", "同乐之冠", "血亲之冠"):
            prio += 18
        # Value useful random editions when choosing between similarly prioritized insiders
        if meta.get("kind") == "insider":
            desc = getattr(it, "raw_text", "")
            if "恐惧" in desc:
                prio += 6
            if "狡猾" in desc:
                prio += 8
            if "狂热" in desc:
                prio += 10
        if prio > best_prio:
            best_prio = prio
            best = it
    return best


_HAND_TYPE_NAMES = ("三二互证", "同花顺", "散证", "成对", "双发", "三条", "同族", "连环", "四条")


def _read_upgrade_banner(im: Image.Image, ocr: WinOcrDaemon) -> str:
    """OCR a genuine transient '「<牌型> 升级 <传闻>/<可信>」' banner (ignores shop card '提升…等级' text)."""
    box = (520, 220, 1400, 560)
    for inv, auto in ((False, True), (True, True), (False, False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=2, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
        except Exception:
            continue
        txt = "".join(getattr(l, "compact", "") for l in lines)
        if txt and "升级" in txt and "提升" not in txt and "购买" not in txt:
            return txt[:200]
    return ""


def _parse_upgrade_banner(txt: str) -> Optional[Tuple[str, int, int]]:
    """Parse '<牌型> 升级 <传闻>/<可信>' from the purchase animation text."""
    if not txt:
        return None
    m = re.search(r"(三二互证|同花顺|散证|成对|双发|三条|同族|连环|四条)[^\d]{0,8}?升级[^\d]{0,6}?(\d+)\s*[/／]\s*(\d+)", txt)
    if m:
        return m.group(1), int(m.group(2)), int(m.group(3))
    return None


def shop_buy_slot(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    slot_idx: int,
    skip_update: bool = False,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=True)
    if detect_screen(arr) != "shop":
        return dump_anomaly(im, "not_on_shop_screen", state, log_path=log_path)
    items, _ = parse_shop_items(im, ocr, include_desc=True)
    target = next((it for it in items if it.index == slot_idx), None)
    if target is None:
        return dump_anomaly(im, f"shop_slot_{slot_idx}_empty", state, {"items": [it.__dict__ for it in items]}, log_path=log_path)

    meta_pre = SHOP_CATALOG.get(target.name, {})
    kind_pre = str(meta_pre.get("kind", "unknown"))
    desc_up_pre = parse_lager_upgrade(target.raw_text) if kind_pre == "lager" else None
    need_banner = (kind_pre == "lager" and desc_up_pre is None)

    hud_before = parse_hud_numbers(im, "shop", ocr)
    clues_before = hud_before.get("clues_num")
    client.bring_to_front()
    time.sleep(0.08)
    client.batch_clicks([target.buy_center], delay_ms=0)
    anim_text = ""
    if need_banner:
        time.sleep(0.18)
        _, im_anim = grabber.grab(prefer_mss=True)
        try:
            im_anim.save(os.path.join(SCRIPT_DIR, "diag_upgrade.png"))
        except Exception:
            pass
        anim_text = _read_upgrade_banner(im_anim, ocr)
        time.sleep(0.22)
    else:
        time.sleep(0.32)

    arr2, im2 = grabber.grab(prefer_mss=True)
    scr2 = detect_screen(arr2)
    if need_banner and not anim_text and scr2 != "shop":
        anim_text = _read_upgrade_banner(im2, ocr)
    for _ in range(10):
        if scr2 == "shop":
            break
        time.sleep(0.4)
        arr2, im2 = grabber.grab(prefer_mss=True)
        scr2 = detect_screen(arr2)
    if scr2 != "shop":
        return dump_anomaly(im2, "shop_purchase_opened_modal", state, {"bought": target.name, "screen_after": scr2}, log_path=log_path)

    hud_after = parse_hud_numbers(im2, "shop", ocr)
    clues_after = hud_after.get("clues_num")
    if clues_after is None:
        # Counter digit can blink briefly right after buying -> re-read once cleanly
        time.sleep(0.25)
        _, im2_retry = grabber.grab(prefer_mss=True)
        if detect_screen(np.asarray(im2_retry)) == "shop":
            hud_r = parse_hud_numbers(im2_retry, "shop", ocr)
            if hud_r.get("clues_num") is not None:
                clues_after = hud_r["clues_num"]
                im2 = im2_retry
                hud_after = hud_r
    items_after, _ = parse_shop_items(im2, ocr, include_desc=True)
    item_gone = target.index not in {it.index for it in items_after}
    if clues_before is not None and clues_after is not None:
        bought_ok = clues_after < clues_before
    else:
        # Clue counter unreadable -> fall back to the slot disappearing from the shop
        bought_ok = item_gone
    edition_cred = 0
    edition_rumor = 0
    edition_euphoria = False
    insider_cap_bonus = 0
    if bought_ok and not skip_update:
        meta = SHOP_CATALOG.get(target.name, {})
        kind = str(meta.get("kind", "unknown"))
        ed = parse_item_edition(target.raw_text)
        edition_cred = int(ed.get("cred_flat", 0))
        edition_rumor = int(ed.get("rumor_flat", 0))
        edition_euphoria = bool(ed.get("euphoria", False))
        insider_cap_bonus = int(ed.get("insider_cap_bonus", 0))
        # Prefer the pre-purchase shop card description for lager upgrades (immune to title garbles & transient banners)
        desc_upgrade = parse_lager_upgrade(target.raw_text) if kind == "lager" else None
        catalog_upgrade = meta.get("upgrade") if kind == "lager" else None
        upgrade = desc_upgrade or catalog_upgrade
        calibrated = False
        parsed = _parse_upgrade_banner(anim_text) if anim_text else None
        if parsed is not None and kind == "lager":
            # Trust the game's own 「<牌型> 升级 <传闻>/<可信>」 banner over the OCR'd item name
            hname, nr, nc = parsed
            st = state.modifiers.hand_levels.get(hname)
            if st is not None:
                old = [st.base_rumor, st.base_cred]
                st.base_rumor, st.base_cred = nr, nc
                st.level += 1
                st.verified = True
                calibrated = True
                append_event_log(log_path, {"event": "upgrade_calibrated", "name": target.name, "hand": hname, "old": old, "new": [nr, nc],
                                            "catalog_hand": upgrade[0] if upgrade else None, "banner": anim_text})
                if upgrade and upgrade[0] != hname:
                    append_event_log(log_path, {"event": "catalog_mismatch", "name": target.name, "catalog_hand": upgrade[0], "actual_hand": hname})
        if not calibrated:
            if kind == "lager" and anim_text:
                append_event_log(log_path, {"event": "upgrade_banner_unparsed", "name": target.name, "banner": anim_text})
            state.apply_purchase(
                target.name,
                kind,
                upgrade=upgrade,
                edition_cred=edition_cred,
                edition_rumor=edition_rumor,
                edition_euphoria=edition_euphoria,
                insider_cap_bonus=insider_cap_bonus,
                price=target.price,
                desc=target.raw_text,
            )
        else:
            if edition_cred:
                state.modifiers.extra_cred_flat += edition_cred
            if edition_rumor:
                state.modifiers.extra_rumor_flat += edition_rumor
            if edition_euphoria:
                state.modifiers.euphoria_count += 1
            if insider_cap_bonus:
                state.modifiers.insider_cap = min(10, state.modifiers.insider_cap + insider_cap_bonus)
        if clues_after is not None:
            state.clues = clues_after
        buy_rec = {
            "name": target.name,
            "price": target.price,
            "clues_after": clues_after,
            "edition_cred": edition_cred,
            "edition_rumor": edition_rumor,
            "edition_euphoria": edition_euphoria,
            "insider_cap_bonus": insider_cap_bonus,
            "upgrade": list(upgrade) if upgrade else None,
        }
        state.log("buy", **buy_rec)
        append_event_log(log_path, {"event": "buy", **buy_rec, "desc": target.raw_text[:120] if target.raw_text else None,
                                    "banner": anim_text[:120] if anim_text else None})
    if hud_after.get("insiders_max") is not None:
        state.modifiers.insider_cap = int(hud_after["insiders_max"])
    if hud_after.get("insiders") is not None:
        state.modifiers.insider_count = int(hud_after["insiders"])
    if clues_after is not None:
        state.clues = clues_after
    return {
        "status": "ok" if bought_ok else "no_change",
        "bought": target.name,
        "price": target.price,
        "edition_cred_added": edition_cred,
        "edition_rumor_added": edition_rumor,
        "clues_before": clues_before,
        "clues_after": clues_after,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
        "remaining_items": [
            {"index": it.index, "name": it.name, "price": it.price, "known": it.is_known}
            for it in items_after
        ],
    }


def shop_refresh(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=True)
    if detect_screen(arr) != "shop":
        return dump_anomaly(im, "not_on_shop_screen", state, log_path=log_path)
    hud_before = parse_hud_numbers(im, "shop", ocr)
    clues_before = hud_before.get("clues_num")
    if clues_before is not None and clues_before < 4:
        return {"status": "no_clues", "clues": clues_before}
    items_before, _ = parse_shop_items(im, ocr, include_desc=False)
    sig_before = [(it.index, it.name) for it in items_before]
    client.bring_to_front()
    time.sleep(0.08)
    client.batch_clicks([ui_point("shop_refresh", arr.shape[0])], delay_ms=0)
    time.sleep(0.35)
    arr2, im2 = grabber.grab(prefer_mss=True)
    hud_after = parse_hud_numbers(im2, "shop", ocr)
    clues_after = hud_after.get("clues_num")
    if clues_after is not None:
        state.clues = clues_after
    items_after, warns = parse_shop_items(im2, ocr, include_desc=True)
    sig_after = [(it.index, it.name) for it in items_after]
    if clues_before is not None and clues_after is not None:
        ok = clues_after < clues_before
    else:
        # Clues OCR failed on single digit -> verify refresh via changed shop lineup
        ok = bool(sig_after) and (sig_after != sig_before)
    append_event_log(log_path, {"event": "shop_refresh", "ok": ok, "clues_before": clues_before, "clues_after": clues_after})
    return {
        "status": "ok" if ok else "no_change",
        "clues_before": clues_before,
        "clues_after": clues_after,
        "warnings": warns,
        "items": [
            {"index": it.index, "name": it.name, "price": it.price, "known": it.is_known, "desc_or_raw": it.raw_text}
            for it in items_after
        ],
    }


def _auto_shop_phase(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    refresh_budget: int,
    log_path: Optional[str],
) -> Dict[str, Any]:
    bought_any: List[Dict[str, Any]] = []
    unseen: List[str] = []
    refreshes_used = 0
    for _ in range(10):
        arr_s, im_s = grabber.grab(prefer_mss=True)
        if detect_screen(arr_s) != "shop":
            break
        hud_s = parse_hud_numbers(im_s, "shop", ocr)
        if hud_s.get("clues_num") is not None:
            state.clues = int(hud_s["clues_num"])
        if hud_s.get("insiders_max") is not None:
            state.modifiers.insider_cap = int(hud_s["insiders_max"])
        if hud_s.get("insiders") is not None:
            state.modifiers.insider_count = int(hud_s["insiders"])
        items, _ = parse_shop_items(im_s, ocr, include_desc=True)
        for it in items:
            if not it.is_known and it.name not in unseen:
                unseen.append(it.name)
                append_event_log(log_path, {"event": "unseen_shop_item", "name": it.name, "desc": it.raw_text, "price": it.price})
        pick = pick_auto_shop_item(items, state)
        if pick is not None:
            br = shop_buy_slot(client, grabber, ocr, state, pick.index, log_path=log_path)
            bought_any.append(br)
            if br.get("status") != "ok":
                # If modal opened or failed, stop shop phase immediately
                if br.get("status") == "paused":
                    return {"status": "paused", "detail": br, "bought": bought_any}
                break
            continue
        # Nothing whitelisted to buy: refresh if we still have open insider slots & spare clues
        if (
            refreshes_used < refresh_budget
            and state.modifiers.insider_count < state.modifiers.insider_cap
            and (state.clues or 0) >= 12
        ):
            rr = shop_refresh(client, grabber, ocr, state, log_path=log_path)
            refreshes_used += 1
            if rr.get("status") != "ok":
                break
            continue
        break
    return {"status": "ok", "bought": bought_any, "refreshes": refreshes_used, "unseen": unseen}


def advance_from_shop(client: CuaClient, grabber: FastGrabber, ocr: WinOcrDaemon, state: RunState) -> str:
    arr, _ = grabber.grab(prefer_mss=True)
    if detect_screen(arr) == "shop":
        client.bring_to_front()
        time.sleep(0.08)
        client.batch_clicks([ui_point("shop_next_round", arr.shape[0])], delay_ms=0)
        time.sleep(0.5)
    for _ in range(8):
        arr2, im2 = grabber.grab(prefer_mss=True)
        scr2, _ = classify_screen_rich(arr2, im2, ocr)
        if scr2 == "hand":
            state.reset_round(state.round + 1, state.round_total)
            return "hand"
        if scr2 == "settlement":
            client.batch_clicks([ui_point("blank_continue", arr2.shape[0])], delay_ms=0)
            time.sleep(0.4)
        else:
            time.sleep(0.25)
    state.reset_round(state.round + 1, state.round_total)
    return "unknown"


def ocr_click_target(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    target_text: str,
    allow_retry: bool = False,
    prefer_bottom: bool = False,
) -> Dict[str, Any]:
    if "重新挑战" in target_text and not allow_retry:
        raise SafetyBlockError("Refusing to click '重新挑战' without --allow-retry")
    if "结算" in target_text:
        raise SafetyBlockError("Refusing to click '结算' (would forfeit in-progress run)")
    if "+" in target_text:
        raise SafetyBlockError("Refusing to click stamina '+'")
    arr, im = grabber.grab(prefer_mss=False)
    _, lines = classify_screen_rich(arr, im, ocr)
    pt = find_text_center(lines, target_text, prefer_bottom=prefer_bottom)
    if pt is None:
        # Pixel path may have short-circuited (e.g. a 'settlement' guess on the defeat-reward screen)
        _, lines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
        pt = find_text_center(lines, target_text, prefer_bottom=prefer_bottom)
    if pt is None:
        return dump_anomaly(im, f"ocr_target_not_found:{target_text}", state)
    client.bring_to_front()
    time.sleep(0.15)
    client.batch_clicks([pt], delay_ms=0)
    time.sleep(0.8)
    return {"status": "ok", "clicked_text": target_text, "point": list(pt)}


def play_current_round(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    max_actions: int = 12,
    allow_unverified: bool = False,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    actions_done: List[Dict[str, Any]] = []
    unknown_frames = 0
    empty_streak = 0
    anim_streak = 0
    pending_play_check: Optional[Dict[str, Any]] = None
    for _ in range(max_actions * 3):
        arr, im = grabber.wait_until_settled(max_wait=4.0, stable_needed=2)
        screen = detect_screen(arr)
        if screen == "settlement":
            # The pixel settlement check also matches the defeat-reward screen (竞秘失败 / 获得道具 /
            # 退出 / 重新挑战 / 领取奖励) and the victory settlement modal (结算 / 红藤尽头).
            rich, rlines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
            if rich in ("defeat", "reward", "char_select", "stage_select"):
                append_event_log(log_path, {"event": f"round_ended_{rich}", "round": state.round, "actions": len(actions_done)})
                return {"status": f"screen_{rich}", "round": state.round, "actions": actions_done}
            rtxt = "".join(getattr(ln, "compact", "") for ln in rlines)
            if any(k in rtxt for k in ("红藤尽头", "竞秘成功", "胜利奖励", "内幕交换", "确定")) or ("结算" in rtxt and "回合" in rtxt):
                append_event_log(log_path, {"event": "round_ended_settlement", "round": state.round, "actions": len(actions_done)})
                return {"status": "screen_settlement", "round": state.round, "actions": actions_done}
            if rich == "loading":
                time.sleep(0.8)
                continue
            client.bring_to_front()
            time.sleep(0.15)
            client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
            time.sleep(0.6)
            continue
        if screen == "shop":
            hud = parse_hud_numbers(im, "shop", ocr)
            if hud.get("clues_num") is not None:
                state.clues = int(hud["clues_num"])
            if hud.get("insiders") is not None:
                state.modifiers.insider_count = int(hud["insiders"])
            items, warns = parse_shop_items(im, ocr, include_desc=True)
            append_event_log(log_path, {"event": "reached_shop", "round": state.round, "clues": state.clues, "insiders": state.modifiers.insider_count})
            return {
                "status": "reached_shop",
                "round": state.round,
                "clues": state.clues,
                "insiders": state.modifiers.insider_count,
                "actions": actions_done,
                "shop_items": [
                    {
                        "index": it.index,
                        "name": it.name,
                        "desc_or_raw": it.raw_text,
                        "price": it.price,
                        "known": it.is_known,
                        "auto_ok": bool(SHOP_CATALOG.get(it.name, {}).get("auto", False)),
                    }
                    for it in items
                ],
                "warnings": warns,
            }
        if screen != "hand":
            rich, lines = classify_screen_rich(arr, im, ocr)
            if rich in ("reward", "char_select", "stage_select", "defeat"):
                append_event_log(log_path, {"event": f"round_ended_{rich}", "round": state.round, "actions": len(actions_done)})
                return {"status": f"screen_{rich}", "round": state.round, "actions": actions_done}
            if rich == "settlement":
                # Pixel path missed this settlement frame (e.g. mid-transition); hand back to the
                # campaign loop, whose settlement branch clicks blank / verifies defeat-reward modals.
                append_event_log(log_path, {"event": "round_ended_settlement", "round": state.round, "actions": len(actions_done)})
                return {"status": "screen_settlement", "round": state.round, "actions": actions_done}
            if rich == "loading":
                time.sleep(1.0)
                continue
            # Transient animation frame (cards being dealt, score popup, banner slide-in):
            # wait and re-classify a few times before declaring an anomaly.
            unknown_frames += 1
            if unknown_frames <= 8:
                time.sleep(0.7)
                continue
            return dump_anomaly(im, f"unexpected_screen_{rich}", state, {"actions": actions_done}, log_path=log_path)
        unknown_frames = 0

        cards, warns = read_hand(arr)
        if warns:
            has_anim = any("animating(" in w for w in warns)
            if has_anim and anim_streak < 10:
                anim_streak += 1
                time.sleep(0.22)
                continue
            # Wait briefly once for transient low-conf frames before pausing
            time.sleep(0.25)
            arr, im = grabber.grab(prefer_mss=True)
            cards2, warns2 = read_hand(arr)
            if warns2:
                if any("animating(" in w for w in warns2) and anim_streak < 10:
                    anim_streak += 1
                    time.sleep(0.22)
                    continue
                # Stable low-confidence read (a card whose rank/suit template distance is just over the
                # threshold): if two reads apart give the identical hand signature and the only
                # complaints are rank/suit confidence, accept it instead of pausing.
                soft_only = all((":rank=" in w or ":suit_dist=" in w) for w in warns2)
                sig1 = [(c.slot, c.rank, c.suit) for c in cards]
                sig2 = [(c.slot, c.rank, c.suit) for c in cards2]
                if soft_only and len(sig2) >= 2 and sig1 == sig2:
                    append_event_log(log_path, {"event": "hand_read_accepted_low_conf", "warnings": warns2, "hand": [str(c) for c in cards2]})
                    cards, warns = cards2, []
                else:
                    return dump_anomaly(im, "hand_read_warning", state, {"warnings": warns2, "hand": [str(c) for c in cards2]}, log_path=log_path)
            else:
                cards, warns = cards2, warns2
        anim_streak = 0
        if not cards:
            # Mid-transition frame (cards being dealt / cleared / played): retry a few times before pausing
            empty_streak += 1
            if empty_streak <= 8:
                time.sleep(0.6)
                continue
            return dump_anomaly(im, "empty_hand_read", state, {"actions": actions_done}, log_path=log_path)
        empty_streak = 0
        hud = parse_hud_numbers(im, "hand", ocr)
        # Guard against truncated/zero opp_score on 5-digit+ boss rounds (targets never drop across rounds)
        opp_raw = hud.get("opp_score")
        prev_max_tgt = max(
            (int(v) for k, v in state.round_targets.items() if str(k).isdigit() and int(k) < state.round and int(v) >= 100),
            default=0,
        )
        if opp_raw is not None and (int(opp_raw) < 100 or (prev_max_tgt > 0 and int(opp_raw) < prev_max_tgt)):
            append_event_log(log_path, {"event": "opp_score_suspicious", "round": state.round, "raw": int(opp_raw), "prev_max": prev_max_tgt})
            hud["opp_score"] = prev_max_tgt if prev_max_tgt >= 100 else None
        if hud.get("opp_score") is None or hud.get("our_score") is None or hud.get("play_btn") is None:
            return dump_anomaly(im, "hud_ocr_incomplete", state, {"hud": hud}, log_path=log_path)

        cur_round = hud.get("round")
        hud_rt = hud.get("round_total")
        if cur_round is not None and cur_round != state.round:
            state.reset_round(cur_round, hud_rt or state.round_total)
        elif hud_rt is not None and int(hud_rt) != state.round_total:
            state.round_total = int(hud_rt)
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        if hud.get("insiders_max") is not None:
            state.modifiers.insider_cap = int(hud["insiders_max"])
        if hud.get("insiders") is not None:
            state.modifiers.insider_count = int(hud["insiders"])
        state.plays_left = int(hud["play_btn"])
        if hud.get("discard_btn") is not None:
            state.discards_left = int(hud["discard_btn"])
        state.round_targets[str(state.round)] = int(hud["opp_score"])
        # Compare the previous play's predicted score with the score the game actually awarded
        if pending_play_check is not None:
            if pending_play_check.get("round") == state.round and int(hud["our_score"]) > int(pending_play_check.get("score_before", 0)):
                actual = int(hud["our_score"]) - int(pending_play_check["score_before"])
                exp_val = float(pending_play_check.get("expected", 0.0))
                append_event_log(log_path, {"event": "score_check", "round": state.round, "hand_name": pending_play_check.get("hand_name"),
                                            "expected": round(exp_val, 1), "actual": actual,
                                            "diff": round(actual - exp_val, 1)})
                # If the game awarded a different score than modelled, back out what changed:
                #  - rumor hypothesis (only when no crown bonus is in play): actual / model_cred = true rumor
                #  - cred hypothesis (always): actual / model_rumor = true cred  -> global cred offset
                if abs(actual - exp_val) > 0.5 and pending_play_check.get("rumor_total") is not None:
                    hname_c = pending_play_check.get("hand_name")
                    st_c = state.modifiers.hand_levels.get(hname_c)
                    cred_c = float(pending_play_check.get("cred_total") or 0)
                    rumor_c = float(pending_play_check.get("rumor_total") or 0)
                    calibrated = False
                    crown_flags_c = pending_play_check.get("crown_flags") or []
                    crown_bonus_c = float(pending_play_check.get("crown_bonus") or 0)
                    if crown_flags_c and actual < exp_val and cred_c > 0:
                        # Only disable a single unambiguous crown flag (never wipe multiple crowns at once on 同花顺).
                        if len(crown_flags_c) == 1:
                            for k in range(0, 7):
                                cc = cred_c + k
                                if cc <= 0 or actual % cc != 0:
                                    continue
                                r_imp = actual / cc
                                if abs(r_imp - (rumor_c - crown_bonus_c)) < 1e-6:
                                    fl = crown_flags_c[0]
                                    try:
                                        setattr(state.modifiers, fl, False)
                                    except Exception:
                                        pass
                                    append_event_log(log_path, {"event": "crown_bonus_not_applied", "hand_name": hname_c,
                                                                "flags_disabled": [fl], "bonus": crown_bonus_c,
                                                                "implied_cred": cc, "expected": round(exp_val, 1), "actual": actual})
                                    calibrated = True
                                    break
                    # Cred hypothesis first: actual / model_rumor is an integer or half-integer cred
                    # (dynamic bonuses observed: +3/+6 cred, and x1.5 euphoria giving 7.5 etc.).
                    # These come and go per play, so never bake them into base_cred — only log.
                    cred_ratio = (actual / rumor_c) if rumor_c > 0 else 0.0
                    half_int_cred = rumor_c > 0 and abs(cred_ratio * 2 - round(cred_ratio * 2)) < 1e-6
                    if (not calibrated) and st_c is not None and rumor_c > 0 and half_int_cred:
                        delta_c = cred_ratio - cred_c
                        if abs(delta_c) > 1e-6:
                            append_event_log(log_path, {"event": "cred_bonus_observed", "hand_name": hname_c, "delta_cred": round(delta_c, 1),
                                                        "implied_cred": round(cred_ratio, 2), "expected": round(exp_val, 1), "actual": actual})
                            calibrated = True
                    # Crown bonus observed but not modelled: actual == (model_rumor + 50/60) * model_cred
                    # for a hand type matching a known crown pattern -> infer the flag (raises expected
                    # scores to match the game; the item name OCR is unreliable).
                    if (not calibrated) and (not pending_play_check.get("crown_affects")) and st_c is not None and cred_c > 0 and actual > exp_val and (not half_int_cred) and abs(actual / cred_c - round(actual / cred_c)) < 1e-6:
                        delta_r = round(actual / cred_c - rumor_c)
                        mm_i = state.modifiers
                        inferred = None
                        if delta_r == 50 and hname_c in ("成对", "双发", "三条", "三二互证", "四条") and not mm_i.twin_crown:
                            mm_i.twin_crown = True
                            inferred = "twin_crown"
                        elif delta_r == 60 and hname_c == "双发" and not mm_i.tacit_crown:
                            mm_i.tacit_crown = True
                            inferred = "tacit_crown"
                        elif delta_r == 60 and hname_c in ("同族", "同花顺") and not mm_i.bloodline_crown:
                            mm_i.bloodline_crown = True
                            inferred = "bloodline_crown"
                        elif delta_r == 60 and hname_c in ("连环", "同花顺") and not mm_i.inherit_crown:
                            mm_i.inherit_crown = True
                            inferred = "inherit_crown"
                        if inferred is not None:
                            calibrated = True
                            append_event_log(log_path, {"event": "crown_bonus_inferred", "hand_name": hname_c, "flag": inferred,
                                                        "delta_rumor": delta_r, "expected": round(exp_val, 1), "actual": actual})
                    if (not calibrated) and (not pending_play_check.get("crown_affects")) and st_c is not None and cred_c > 0 and (not half_int_cred) and abs(actual / cred_c - round(actual / cred_c)) < 1e-6:
                        delta_r = round(actual / cred_c - rumor_c)
                        if delta_r != 0:
                            # Log-only: trust the live preview bar as the sole authoritative base value source
                            # (prevents OCR score noise like 760->560 or 84->5 from corrupting base_rumor).
                            append_event_log(log_path, {"event": "score_drift_observed", "hand_name": hname_c,
                                                        "delta_rumor": delta_r, "expected": round(exp_val, 1), "actual": actual})
                pending_play_check = None
            elif pending_play_check.get("round") != state.round:
                pending_play_check = None

        deck = build_deck_tracker(state)
        plan = decide_move(
            cards, state.modifiers,
            int(hud["our_score"]), int(hud["opp_score"]),
            state.plays_left, state.discards_left, deck,
        )
        if plan.is_lethal and plan.action == "play":
            # Double-check the HUD scores before trusting a lethal call: a single noisy OCR read
            # (e.g. our_score too high / opp_score too low) can turn a non-lethal play into a phantom lethal.
            time.sleep(0.15)
            _, im_chk = grabber.grab(prefer_mss=True)
            hud2 = parse_hud_numbers(im_chk, "hand", ocr)
            if hud2.get("our_score") is not None and hud2.get("opp_score") is not None:
                our_v = min(int(hud["our_score"]), int(hud2["our_score"]))
                opp_v = max(int(hud["opp_score"]), int(hud2["opp_score"]))
                if our_v != int(hud["our_score"]) or opp_v != int(hud["opp_score"]):
                    append_event_log(log_path, {"event": "hud_lethal_recheck", "round": state.round,
                                                "our": [int(hud["our_score"]), int(hud2["our_score"])],
                                                "opp": [int(hud["opp_score"]), int(hud2["opp_score"])]})
                    hud["our_score"], hud["opp_score"] = our_v, opp_v
                    plan = decide_move(
                        cards, state.modifiers, our_v, opp_v,
                        state.plays_left, state.discards_left, deck,
                    )
        if not plan.verified and not allow_unverified:
            return dump_anomaly(im, "unverified_hand_type", state, {"plan": {
                "hand_name": plan.hand_name,
                "cards": [str(c) for c in plan.cards],
                "slots": plan.slots,
                "reason": plan.reason,
            }}, log_path=log_path)

        sel_diag: Dict[str, Any] = {}
        init_raised = {c.slot for c in cards if c.raised}
        ok = select_and_verify(client, grabber, plan.slots, diag=sel_diag, initial_raised=init_raised, screen_h=arr.shape[0])
        if not ok:
            if sel_diag.get("last_screen") and sel_diag["last_screen"] != "hand":
                # Screen transitioned mid-selection (shop/settlement/defeat) -> return to campaign loop instead of pausing
                append_event_log(log_path, {"event": "selection_aborted_screen_changed", "screen": sel_diag["last_screen"], "target_slots": plan.slots})
                return {"status": f"screen_{sel_diag['last_screen']}", "round": state.round, "actions": actions_done}
            return dump_anomaly(grabber.grab(prefer_mss=False)[1], "selection_verify_failed", state, {"target_slots": plan.slots, "diag": sel_diag}, log_path=log_path)

        # Read the live preview bar for the selected play: it shows the game's own (base 传闻, base 可信度)
        # for this hand type. Use it to self-calibrate hand levels from the game.
        if plan.action == "play":
            time.sleep(0.12)
            _, im_prev = grabber.grab(prefer_mss=True)
            pv = parse_preview_bar(im_prev, ocr)
            if pv is not None:
                hname, _ = classify_hand(plan.cards)
                st = state.modifiers.hand_levels.get(hname)
                if st is not None:
                    mm = state.modifiers
                    crown_affects = (
                        (mm.bloodline_crown and hname in ("同族", "同花顺"))
                        or (mm.twin_crown and hname in ("成对", "双发", "三条", "三二互证", "四条"))
                        or (mm.tacit_crown and hname == "双发")
                        or (mm.inherit_crown and hname in ("连环", "同花顺"))
                        or (mm.mutual_exclusion and hname in ("连环", "同族", "同花顺", "三二互证"))
                    )
                    # Hand levels only increase within a run: reject stale preview bar drops (e.g. 成对 60/6 -> 20/3)
                    is_regression = st.verified and (pv[0] < st.base_rumor or pv[1] < st.base_cred)
                    changed = (pv[0] != st.base_rumor or pv[1] != st.base_cred)
                    if changed and not is_regression:
                        # The preview bar shows the game's true base (lager-upgraded) values for the hand
                        # type; crown/dynamic bonuses are applied on top of it at scoring time.
                        old = [st.base_rumor, st.base_cred]
                        st.base_rumor, st.base_cred = pv[0], pv[1]
                        st.verified = True
                        append_event_log(log_path, {"event": "preview_calibrated", "hand_name": hname, "old": old, "new": [pv[0], pv[1]], "crown_affects": crown_affects})
                        try:
                            ev = score_hand(plan.cards, state.modifiers)
                            plan.expected_score = float(ev.score)
                        except Exception:
                            pass
                    elif changed and is_regression:
                        append_event_log(log_path, {"event": "preview_regression_ignored", "hand_name": hname, "cur": [st.base_rumor, st.base_cred], "preview": [pv[0], pv[1]]})
                    elif not plan.verified:
                        st.verified = True
                        append_event_log(log_path, {"event": "auto_calibrated_hand", "hand_name": hname, "base_rumor": pv[0], "base_cred": pv[1]})

        btn = ui_point("play" if plan.action == "play" else "discard", arr.shape[0])
        pre_sig = [(c.rank, c.suit) for c in cards]
        clicked = False
        im2 = im
        for attempt in range(4):
            if attempt > 0:
                # A swallowed click may have disturbed the selection -> re-raise intended cards
                if not select_and_verify(client, grabber, plan.slots):
                    break
            client.bring_to_front()
            time.sleep(0.05)
            client.batch_clicks([btn], delay_ms=0)
            time.sleep(0.65)
            arr2, im2 = grabber.grab(prefer_mss=True)
            if detect_screen(arr2) != "hand":
                clicked = True  # settlement / shop / transition animation
                break
            cards2, warns2 = read_hand(arr2)
            if warns2:
                time.sleep(0.35)
                arr2, im2 = grabber.grab(prefer_mss=True)
                if detect_screen(arr2) != "hand":
                    clicked = True
                    break
                cards2, warns2 = read_hand(arr2)
                if warns2:
                    clicked = True  # still animating -> treat as landed; next iteration re-reads
                    break
            if [(c.rank, c.suit) for c in cards2] != pre_sig:
                clicked = True  # hand changed -> the play/discard landed
                break
        if not clicked:
            return dump_anomaly(im2, "action_click_swallowed", state, {"action": plan.action, "slots": plan.slots, "attempts": 4, "actions": actions_done}, log_path=log_path)
        state.mark_seen([c.key() for c in cards])
        if plan.action == "discard":
            state.discards_left = max(0, state.discards_left - 1)
        else:
            state.plays_left = max(0, state.plays_left - 1)
        act_rec = {
            "action": plan.action,
            "hand_name": plan.hand_name,
            "cards": [str(c) for c in plan.cards],
            "expected": round(plan.expected_score, 1),
            "is_lethal": plan.is_lethal,
            "our_score": int(hud["our_score"]),
            "opp_score": int(hud["opp_score"]),
        }
        actions_done.append(act_rec)
        if plan.action == "play":
            try:
                ev_now = score_hand(plan.cards, state.modifiers)
                hn = ev_now.hand_name
                mm = state.modifiers
                crown_aff = (
                    (mm.bloodline_crown and hn in ("同族", "同花顺"))
                    or (mm.twin_crown and hn in ("成对", "双发", "三条", "三二互证", "四条"))
                    or (mm.tacit_crown and hn == "双发")
                    or (mm.inherit_crown and hn in ("连环", "同花顺"))
                    or (mm.mutual_exclusion and hn in ("连环", "同族", "同花顺", "三二互证"))
                )
                crown_flags = []
                crown_bonus = 0
                if mm.bloodline_crown and hn in ("同族", "同花顺"):
                    crown_flags.append("bloodline_crown"); crown_bonus += 60
                if mm.twin_crown and hn in ("成对", "双发", "三条", "三二互证", "四条"):
                    crown_flags.append("twin_crown"); crown_bonus += 50
                if mm.tacit_crown and hn == "双发":
                    crown_flags.append("tacit_crown"); crown_bonus += 60
                if mm.inherit_crown and hn in ("连环", "同花顺"):
                    crown_flags.append("inherit_crown"); crown_bonus += 60
                if mm.mutual_exclusion and hn in ("连环", "同族", "同花顺", "三二互证"):
                    crown_flags.append("mutual_exclusion"); crown_bonus += 60
                pending_play_check = {"round": state.round, "hand_name": hn, "expected": float(plan.expected_score), "score_before": int(hud["our_score"]),
                                      "rumor_total": ev_now.rumor_total, "cred_total": ev_now.cred_total, "crown_affects": crown_aff,
                                      "crown_flags": crown_flags, "crown_bonus": crown_bonus}
            except Exception:
                pending_play_check = {"round": state.round, "hand_name": plan.hand_name, "expected": float(plan.expected_score), "score_before": int(hud["our_score"])}
        state.log(plan.action, **act_rec)
        append_event_log(log_path, {"round": state.round, **act_rec})
        time.sleep(0.35)

    return dump_anomaly(grabber.grab(prefer_mss=False)[1], "max_actions_exceeded", state, {"actions": actions_done}, log_path=log_path)


def _read_reward_cost(im: Image.Image, ocr: WinOcrDaemon, h: int) -> Optional[int]:
    """Read the '消耗：N' stamina cost on the reward modal (center-anchored)."""
    dm = (h - EXPECTED_H) // 2
    box = (1150, 1000 + dm, 1460, 1066 + dm)
    for lang, inv in (("zh", False), ("zh", True), ("en", False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=10)
        except Exception:
            continue
        txt = "".join(getattr(ln, "compact", "") for ln in lines)
        m = re.search(r"(\d+)", txt)
        if m:
            v = int(m.group(1))
            if 0 <= v <= 200:
                return v
    return None


def _read_reward_chest_count(im: Image.Image, ocr: WinOcrDaemon, h: int) -> Optional[int]:
    """Read the selected chest count from the 'N/N' label on the reward modal (center-anchored)."""
    dm = (h - EXPECTED_H) // 2
    box = (900, 670 + dm, 1020, 730 + dm)
    for lang, inv in (("en", False), ("en", True), ("zh", False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=8)
        except Exception:
            continue
        txt = "".join(getattr(ln, "compact", "") for ln in lines)
        m = re.search(r"(\d+)\s*/\s*(\d+)", txt)
        if m:
            return int(m.group(1))
    return None


def _read_reward_claim_button(im: Image.Image, ocr: WinOcrDaemon, h: int) -> Tuple[bool, Optional[Tuple[int, int]]]:
    """Detect the gold '领取奖励' button (bottom-anchored). Returns (present, center)."""
    db = h - EXPECTED_H
    box = (1140, 1105 + db, 1480, 1185 + db)
    for inv, auto in ((False, False), (True, True)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
        except Exception:
            continue
        txt = "".join(getattr(ln, "compact", "") for ln in lines)
        if "领取" in txt:
            pt = find_text_center(lines, "领取奖励") or find_text_center(lines, "领取")
            if pt is None:
                pt = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
            return True, pt
    return False, None


def _valid_reward_cost(cost: Optional[int], n_chests: Optional[int]) -> Optional[int]:
    """Cross-check the stamina cost against the selected chest count to reject OCR truncation
    (e.g. '20' misread as '2'). Returns a trusted cost or None."""
    if cost is None or cost <= 0:
        return None
    if n_chests is not None and n_chests > 0:
        if cost % n_chests != 0:
            return None
        return cost
    # No chest count: only accept multiples of 5 (observed per-chest cost is 5 stamina)
    return cost if cost % 5 == 0 else None


def handle_reward_screen(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    kind: str,
    keep_stamina: int = 80,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    """On a defeat/victory reward modal: claim optional 竞秘奖励 chests with stamina while keeping
    at least keep_stamina stamina (stepping the chest count down with the '−' button), then click
    「重新挑战」 (defeat -> new attempt) or 「退出」 (victory -> stage select)."""
    claimed_chests_total = 0
    spent_total = 0
    prev_cost: Optional[int] = None
    stall = 0
    for _ in range(10):
        arr, im = grabber.grab(prefer_mss=False)
        h = im.height
        present, claim_pt = _read_reward_claim_button(im, ocr, h)
        if not present or claim_pt is None:
            break
        stamina = parse_stamina(im, ocr, "reward")
        cur = stamina[0] if stamina else None
        raw_cost = _read_reward_cost(im, ocr, h)
        n_chests = _read_reward_chest_count(im, ocr, h)
        cost = _valid_reward_cost(raw_cost, n_chests)
        if cur is None:
            append_event_log(log_path, {"event": "reward_claim_skipped", "kind": kind, "reason": "stamina_unreadable", "raw_cost": raw_cost, "chests": n_chests})
            break
        if cost is None:
            append_event_log(log_path, {"event": "reward_claim_skipped", "kind": kind, "reason": "cost_unreadable", "stamina": list(stamina), "raw_cost": raw_cost, "chests": n_chests})
            break
        budget = cur - keep_stamina
        if cost > budget:
            if budget < 5 or cost <= 5:
                append_event_log(log_path, {"event": "reward_skipped_low_stamina", "kind": kind, "stamina": list(stamina), "cost": cost, "keep": keep_stamina})
                break
            if prev_cost is not None and cost == prev_cost:
                stall += 1
            else:
                stall = 0
            if stall >= 3:
                append_event_log(log_path, {"event": "reward_minus_stalled", "kind": kind, "cost": cost, "stamina": list(stamina)})
                break
            prev_cost = cost
            client.bring_to_front()
            time.sleep(0.2)
            client.batch_clicks([ui_point("reward_minus", h)], delay_ms=0)
            time.sleep(0.45)
            continue
        # Cost fits the budget -> claim
        client.bring_to_front()
        time.sleep(0.2)
        client.batch_clicks([claim_pt], delay_ms=0)
        time.sleep(1.4)
        _, im2 = grabber.grab(prefer_mss=False)
        st_after = parse_stamina(im2, ocr, "reward")
        after_cur = st_after[0] if st_after else None
        if after_cur is not None and after_cur < cur:
            spent = cur - after_cur
            claimed_chests_total += spent // 5
            spent_total += spent
            prev_cost, stall = None, 0
            append_event_log(log_path, {"event": "reward_claimed", "kind": kind, "spent": spent, "cost": cost, "chests_selected": n_chests, "stamina_before": list(stamina), "stamina_after": list(st_after)})
            continue
        append_event_log(log_path, {"event": "reward_claim_unverified", "kind": kind, "cost": cost, "stamina_before": list(stamina), "stamina_after": list(st_after) if st_after else None})
        break
    # Leave the modal: 重新挑战 (defeat -> new attempt) or 退出/跳过 (victory reward -> stage select)
    targets = ["重新挑战"] if kind == "defeat" else ["退出", "跳过"]
    for _ in range(3):
        arr, im = grabber.grab(prefer_mss=False)
        _, lines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
        target, pt = targets[0], None
        for tgt in targets:
            pt = find_text_center(lines, tgt, prefer_bottom=True)
            if pt is not None:
                target = tgt
                break
        if pt is not None:
            client.bring_to_front()
            time.sleep(0.2)
            client.batch_clicks([pt], delay_ms=0)
            time.sleep(1.3)
            append_event_log(log_path, {"event": "reward_screen_done", "kind": kind, "clicked": target, "spent_stamina": spent_total, "chests": claimed_chests_total})
            return {"status": "ok", "clicked": target, "spent_stamina": spent_total, "chests": claimed_chests_total}
        time.sleep(0.8)
    return dump_anomaly(im, f"ocr_target_not_found:{target}", state, {"kind": kind, "spent_stamina": spent_total}, log_path=log_path)


def run_campaign(
    client: CuaClient,
    grabber: FastGrabber,
    ocr: WinOcrDaemon,
    state: RunState,
    refresh_budget: int = 1,
    min_stamina: int = 0,
    max_rounds_total: int = 500,
    max_unknown: int = 5,
    max_layers: int = 6,
    keep_stamina: int = 80,
    log_path: Optional[str] = DEFAULT_LOG_PATH,
    state_path: str = DEFAULT_STATE_PATH,
) -> Dict[str, Any]:
    """Unattended campaign loop across up to 6 layers x 8 difficulties each.

    - Defeat: claim optional 竞秘奖励 (keeping >= keep_stamina) and click 重新挑战 to start a fresh attempt.
    - Victory: claim optional rewards (keeping >= keep_stamina), click 退出, and start the next stage.
    - Non-fatal anomalies (bad hand read, selection verify, swallowed click, ...) are retried in place.
    """
    client.ensure_visible()
    rounds_cleared = 0
    stages_cleared = 0
    defeats = 0
    soft_streak = 0
    unknown_streak = 0
    layers_checked_cleared = 0

    def _handle_defeat() -> Optional[Dict[str, Any]]:
        nonlocal state, defeats, soft_streak
        soft_streak = 0
        defeats += 1
        append_event_log(log_path, {"event": "defeat", "difficulty": state.difficulty, "round": state.round, "defeats": defeats, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared})
        rr = handle_reward_screen(client, grabber, ocr, state, "defeat", keep_stamina=keep_stamina, log_path=log_path)
        if rr.get("status") != "ok":
            return rr
        # 重新挑战 starts a fresh attempt at round 1 with a clean modifier set
        state = RunState(difficulty=state.difficulty, speed_checked=state.speed_checked)
        save_state(state, state_path)
        time.sleep(2.0)
        return None

    def _handle_victory(im: Image.Image) -> Optional[Dict[str, Any]]:
        nonlocal stages_cleared, soft_streak
        soft_streak = 0
        stages_cleared += 1
        stamina = parse_stamina(im, ocr, "reward")
        append_event_log(log_path, {"event": "stage_cleared", "difficulty": state.difficulty, "stamina": list(stamina) if stamina else None})
        rr = handle_reward_screen(client, grabber, ocr, state, "reward", keep_stamina=keep_stamina, log_path=log_path)
        if rr.get("status") != "ok":
            return rr
        time.sleep(1.2)
        return None

    def _next_difficulty_label(cur: str, prev_round_total: Optional[int] = None) -> str:
        roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}
        m_std = re.match(r"L(\d+)-D(\d+)$", cur)
        if m_std:
            return f"L{m_std.group(1)}-D{int(m_std.group(2)) + 1}"
        if cur.startswith("next_after_"):
            # Historical bug: II was followed by 5-6 'next_after_' prefixes; prefer cleared/round_total hint
            if prev_round_total == 12:
                return "L1-D7"
            steps = cur.count("next_after_")
            base = cur.split("next_after_")[-1]
            idx = min(8, roman.get(base, 1) + steps)
            return f"L1-D{min(8, idx + 1)}"
        if cur in roman:
            return f"L1-D{roman[cur] + 1}"
        return f"{cur}_next"

    driver_err_streak = 0
    driver_err_since = time.monotonic()
    topmost_block_streak = 0
    victory_settle_streak = 0
    layer_switch_wait_until = 0.0
    last_cleared_sig: Optional[str] = None
    same_layer_presses = 0
    for _ in range(max_rounds_total * 2):
        try:
            arr, im = grabber.grab(prefer_mss=True)
            scr, lines = classify_screen_rich(arr, im, ocr)

            if scr == "loading":
                unknown_streak = 0
                time.sleep(1.5)
                continue

            if scr == "settlement":
                unknown_streak = 0
                # The pixel settlement check can also match the defeat-reward screen (竞秘失败 / 获得道具 /
                # 退出 / 重新挑战 / 领取奖励). Verify via OCR before clicking blank.
                rich, rlines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
                if rich == "defeat":
                    err = _handle_defeat()
                    if err is not None:
                        return err
                    continue
                if rich == "reward":
                    err = _handle_victory(im)
                    if err is not None:
                        return err
                    continue
                if rich == "loading":
                    time.sleep(0.8)
                    continue
                # Victory settlement screen (竞秘成功 … 「结算」 / 「红藤尽头」): the stage is already
                # cleared, so clicking 「结算」 here settles the cleared run (it is NOT the stage-select
                # 「结算」 that forfeits progress). 「红藤尽头」 is an optional extra round — skip it.
                rtxt = "".join(getattr(ln, "compact", "") for ln in rlines)
                settle_center = None
                if ("结算" in rtxt and ("竞秘成功" in rtxt or "红藤尽头" in rtxt or "回合" in rtxt)) and not any(
                    k in rtxt for k in ("退出", "重新挑战", "领取奖励", "获得道具")
                ):
                    for ln in rlines:
                        if "结算" in getattr(ln, "compact", ""):
                            settle_center = getattr(ln, "center", None)
                            break
                if settle_center is not None:
                    client.bring_to_front()
                    time.sleep(0.15)
                    cx, cy = int(settle_center[0]), int(settle_center[1])
                    client.batch_clicks([(cx, cy)], delay_ms=0)
                    append_event_log(log_path, {"event": "victory_settle_clicked", "point": [cx, cy], "round": state.round})
                    victory_settle_streak = 0
                    time.sleep(1.0)
                    continue
                # Generic confirmation popup (e.g. 「红藤秘弈-内幕交换」 tutorial after starting a new
                # difficulty) with a 「确定」 button: click it to dismiss.
                ok_center = None
                for ln in rlines:
                    ct = getattr(ln, "compact", "").replace(" ", "")
                    if "确定" in ct or "确认" in ct:
                        ok_center = getattr(ln, "center", None)
                        break
                if ok_center is None and ("内幕交换" in rtxt or "红藤秘弈" in rtxt):
                    # 内幕交换 tutorial popup: OCR often misses the small 「确定」 label; the button is
                    # bottom-center (bottom-anchored, 1237-base y=1166).
                    ok_center = (960, 1166 + (arr.shape[0] - EXPECTED_H))
                if ok_center is not None:
                    client.bring_to_front()
                    time.sleep(0.15)
                    px, py = int(ok_center[0]), int(ok_center[1])
                    client.batch_clicks([(px, py)], delay_ms=0)
                    append_event_log(log_path, {"event": "popup_confirm_clicked", "point": [px, py], "round": state.round})
                    victory_settle_streak = 0
                    time.sleep(1.0)
                    continue
                # Persistent pixel-settlement screen confirmed by OCR as a settlement screen (rich ==
                # "settlement": 竞秘成功 / 点击空白处继续 / 最高传闻价值) but whose 「结算」 text could not be
                # located: after a few no-op blank clicks, click the known bottom-anchored 「结算」
                # button position (1237-base y=1125, x=700). Never do this on rich == "unknown"
                # (e.g. a shop frame misdetected as settlement during a transition).
                if rich == "settlement" and detect_screen(arr) != "shop":
                    victory_settle_streak += 1
                    if victory_settle_streak >= 3:
                        cy = 1125 + (arr.shape[0] - EXPECTED_H)
                        client.bring_to_front()
                        time.sleep(0.15)
                        client.batch_clicks([(700, cy)], delay_ms=0)
                        append_event_log(log_path, {"event": "victory_settle_clicked", "point": [700, cy], "round": state.round, "via": "coord"})
                        victory_settle_streak = 0
                        time.sleep(1.0)
                        continue
                else:
                    victory_settle_streak = 0
                client.bring_to_front()
                time.sleep(0.15)
                client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
                time.sleep(0.7)
                continue

            if scr == "hand":
                unknown_streak = 0
                if not state.speed_checked:
                    ensure_speed_up(client, grabber, ocr, state)
                res = play_current_round(client, grabber, ocr, state, allow_unverified=True, log_path=log_path)
                save_state(state, state_path)
                if res.get("status") == "reached_shop":
                    soft_streak = 0
                    rounds_cleared += 1
                    continue
                if res.get("status", "").startswith("screen_"):
                    soft_streak = 0
                    continue
                # Non-fatal anomaly: recover in place instead of stopping
                reason = str(res.get("reason", ""))
                soft_recoverable = (
                    reason in ("hand_read_warning", "hud_ocr_incomplete", "selection_verify_failed", "action_click_swallowed", "max_actions_exceeded", "play_button_missing")
                    or reason.startswith("unexpected_screen")
                )
                if soft_recoverable:
                    soft_streak += 1
                    append_event_log(log_path, {"event": "soft_retry", "reason": reason, "streak": soft_streak, "round": state.round})
                    if soft_streak <= 6:
                        time.sleep(1.2)
                        continue
                return res

            if scr == "shop":
                unknown_streak = 0
                sp = _auto_shop_phase(client, grabber, ocr, state, refresh_budget=refresh_budget, log_path=log_path)
                save_state(state, state_path)
                if sp.get("status") == "paused":
                    return sp["detail"]
                advance_from_shop(client, grabber, ocr, state)
                save_state(state, state_path)
                continue

            if scr == "reward":
                unknown_streak = 0
                err = _handle_victory(im)
                if err is not None:
                    return err
                continue

            if scr == "defeat":
                unknown_streak = 0
                err = _handle_defeat()
                if err is not None:
                    return err
                continue

            if scr == "char_select":
                unknown_streak = 0
                cleared = parse_cleared_progress(lines)
                stamina = parse_stamina(im, ocr, "char_select")
                append_event_log(log_path, {"event": "char_select", "cleared": cleared, "stamina": stamina, "layers_cleared": layers_checked_cleared})
                if cleared is not None and cleared[0] >= cleared[1]:
                    now = time.monotonic()
                    if now < layer_switch_wait_until:
                        time.sleep(0.6)
                        continue
                    sig = "".join(getattr(ln, "compact", "") for ln in lines)[:120]
                    if sig and sig == last_cleared_sig:
                        same_layer_presses += 1
                        if same_layer_presses >= 3:
                            out = {"status": "next_layer_locked_or_unavailable", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                            append_event_log(log_path, out)
                            return out
                    else:
                        last_cleared_sig = sig
                        same_layer_presses = 1
                        layers_checked_cleared += 1
                    if layers_checked_cleared >= max_layers:
                        out = {"status": "all_cleared", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                        append_event_log(log_path, out)
                        return out
                    # Press 'E' to switch to the next layer/character (01..06) and debounce repeat frames
                    client.bring_to_front()
                    time.sleep(0.15)
                    client.call("press_key", {"pid": client.pid, "window_id": client.window_id, "key": "e", "delivery_mode": "foreground"})
                    layer_switch_wait_until = time.monotonic() + 2.0
                    time.sleep(1.0)
                    continue
                layer_switch_wait_until = 0.0
                last_cleared_sig = None
                same_layer_presses = 0
                if min_stamina > 0 and stamina is not None and stamina[0] < min_stamina:
                    out = {"status": "low_stamina", "stamina": list(stamina), "cleared": list(cleared) if cleared else None, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}
                    append_event_log(log_path, out)
                    return out
                # If the switched-to layer is still locked, 「挑战」 button won't appear -> stop cleanly
                if find_text_center(lines, "挑战", prefer_bottom=True) is None:
                    out = {"status": "next_layer_locked_or_unavailable", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                    append_event_log(log_path, out)
                    return out
                cr = ocr_click_target(client, grabber, ocr, state, "挑战", prefer_bottom=True)
                if cr.get("status") != "ok":
                    return cr
                time.sleep(1.0)
                continue

            if scr == "stage_select":
                unknown_streak = 0
                # Resume in-progress run FIRST (never click '结算' which forfeits!)
                if find_text_center(lines, "继续游戏", prefer_bottom=True) is not None:
                    cr = ocr_click_target(client, grabber, ocr, state, "继续游戏", prefer_bottom=True)
                    if cr.get("status") != "ok":
                        return cr
                    append_event_log(log_path, {"event": "resumed_in_progress_stage"})
                    time.sleep(2.5)
                    continue
                stamina = parse_stamina(im, ocr, "stage_select")
                if min_stamina > 0 and stamina is not None and stamina[0] < min_stamina:
                    out = {"status": "low_stamina", "stamina": list(stamina), "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}
                    append_event_log(log_path, out)
                    return out
                cr = ocr_click_target(client, grabber, ocr, state, "开始竞秘", prefer_bottom=True)
                if cr.get("status") != "ok":
                    return cr
                next_diff_idx = state.round_total
                state = RunState(difficulty=_next_difficulty_label(state.difficulty, prev_round_total=next_diff_idx), speed_checked=state.speed_checked)
                save_state(state, state_path)
                append_event_log(log_path, {"event": "started_next_stage", "prev_round_total": next_diff_idx, "stamina": stamina})
                time.sleep(2.5)
                continue

            unknown_streak += 1
            if unknown_streak <= 2:
                # Transient popup/banner: try one safe blank click at (300,300)
                client.bring_to_front()
                time.sleep(0.15)
                client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
                time.sleep(0.9)
                continue
            if unknown_streak >= max_unknown:
                return dump_anomaly(im, "unattended_unknown_screen", state, {"stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}, log_path=log_path)
            time.sleep(1.0)
        except Exception as exc:
            # Stop cleanly if an external WS_EX_TOPMOST window blocks foreground clicks repeatedly
            emsg = str(exc)
            m_hwnd = re.search(r"actual foreground HWND (0x[0-9a-fA-F]+)", emsg)
            if "foreground_unavailable" in emsg and m_hwnd:
                try:
                    fg_hwnd = int(m_hwnd.group(1), 16)
                    ex_style = win32gui.GetWindowLong(fg_hwnd, -20)  # GWL_EXSTYLE
                    if ex_style & 0x00000008:  # WS_EX_TOPMOST
                        topmost_block_streak += 1
                        if topmost_block_streak >= 3:
                            blocker = win32gui.GetWindowText(fg_hwnd)
                            return dump_anomaly(
                                grabber.grab(prefer_mss=False)[1],
                                "occluded_by_topmost_window",
                                state,
                                {"blocking_hwnd": m_hwnd.group(1), "blocking_title": blocker},
                                log_path=log_path,
                            )
                except Exception:
                    pass
            else:
                topmost_block_streak = 0
            # Transient driver/foreground failures (e.g. another window stealing focus) or one-off
            # runtime errors (e.g. a mid-animation frame): log and retry in place instead of stopping.
            now = time.monotonic()
            victory_settle_streak = 0
            if now - driver_err_since > 120:
                driver_err_since = now
                driver_err_streak = 0
            driver_err_streak += 1
            append_event_log(log_path, {"event": "driver_error_retry", "error_type": type(exc).__name__, "error": str(exc)[:300], "streak": driver_err_streak})
            if driver_err_streak > 30:
                raise
            time.sleep(1.0)
            continue

    return dump_anomaly(grabber.grab(prefer_mss=False)[1], "max_rounds_total_exceeded", state, {"stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}, log_path=log_path)


def _apply_state_kv(state: RunState, kvs: List[str]) -> None:
    for item in kvs:
        if "=" not in item:
            raise ValueError(f"Expected key=val, got {item!r}")
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "difficulty":
            setattr(state, k, v)
        elif k in ("round", "round_total", "plays_left", "discards_left"):
            setattr(state, k, int(v))
        elif k == "speed_checked":
            setattr(state, k, v.lower() in ("1", "true", "yes", "on"))
        elif k == "clues":
            state.clues = int(v)
        elif hasattr(state.modifiers, k):
            cur = getattr(state.modifiers, k)
            if isinstance(cur, bool):
                setattr(state.modifiers, k, v.lower() in ("1", "true", "yes", "on"))
            elif isinstance(cur, int):
                setattr(state.modifiers, k, int(v))
            else:
                setattr(state.modifiers, k, v)
        else:
            raise ValueError(f"Unknown state key: {k!r}")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Turnkey MCP-powered controller for 《红藤秘弈》")
    parser.add_argument("--state", type=str, default=DEFAULT_STATE_PATH)
    parser.add_argument("--log", type=str, default=DEFAULT_LOG_PATH)
    parser.add_argument("--session", type=str, default=f"rv_{os.getpid()}")
    parser.add_argument("--no-mcp", action="store_true")
    parser.add_argument("--dry-run", action="store_true")

    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Read current screen, HUD/shop, and recommended plan (zero clicks)")
    sub.add_parser("speed-up", help="Toggle [1.0x] -> [2.0x] if needed")
    sub.add_parser("click-blank", help="Click (300,300) to dismiss banner/settlement")

    p_oc = sub.add_parser("ocr-click", help="Locate text via WinRT OCR and click it safely")
    p_oc.add_argument("text")
    p_oc.add_argument("--allow-retry", action="store_true")
    p_oc.add_argument("--prefer-bottom", action="store_true")

    p_play = sub.add_parser("play-round", help="Play through current round until shop or anomaly")
    p_play.add_argument("--max-actions", type=int, default=12)
    p_play.add_argument("--allow-unverified", action="store_true")

    p_buy = sub.add_parser("shop-buy", help="Buy shop item at slot index 0..3 and update run_state.json")
    p_buy.add_argument("slot", type=int, choices=[0, 1, 2, 3])
    p_buy.add_argument("--skip-update", action="store_true")

    sub.add_parser("shop-refresh", help="Click 「更换(4)」 in shop and re-read items")
    sub.add_parser("shop-next", help="Click 「下一回合」 and dismiss next round-start banner")

    p_auto = sub.add_parser("auto", help="Run multiple rounds with optional whitelisted shop auto-buy")
    p_auto.add_argument("--shop-auto", action="store_true")
    p_auto.add_argument("--allow-unverified", action="store_true")
    p_auto.add_argument("--refresh-budget", type=int, default=0)
    p_auto.add_argument("--max-rounds", type=int, default=8)

    p_camp = sub.add_parser("run-campaign", help="Unattended continuous loop across up to 6 layers x 8 difficulties")
    p_camp.add_argument("--refresh-budget", type=int, default=1)
    p_camp.add_argument("--min-stamina", type=int, default=0, help="0 = ignore stamina (stamina is only for optional extra rewards)")
    p_camp.add_argument("--max-rounds-total", type=int, default=500)
    p_camp.add_argument("--max-layers", type=int, default=6)
    p_camp.add_argument("--keep-stamina", type=int, default=80, help="When auto-claiming 竞秘奖励 on reward/defeat screens, keep at least this much stamina")

    p_st = sub.add_parser("state", help="Inspect or modify run_state.json")
    p_st.add_argument("--reset", action="store_true")
    p_st.add_argument("--set", dest="sets", action="append", default=[])
    p_st.add_argument("--upgrade", dest="upgrades", action="append", default=[])

    args = parser.parse_args()
    cmd = args.cmd or "status"
    state = RunState() if (cmd == "state" and args.reset) else load_state(args.state)

    if cmd == "state":
        _apply_state_kv(state, args.sets)
        for u in args.upgrades:
            hname, vals = u.split("=", 1)
            dr, dc = [int(x) for x in vals.split(",")]
            state.modifiers.upgrade(hname.strip(), dr, dc)
        save_state(state, args.state)
        emit_json(state.to_dict())
        return

    with CuaClient(session=args.session, use_mcp=not args.no_mcp) as client, WinOcrDaemon() as ocr:
        client.resolve_window("SilverPalace")
        client.optimize_driver()
        grabber = FastGrabber(client)

        if cmd == "status" or args.dry_run:
            info = inspect_screen(grabber, ocr, state, prefer_mss=False, include_desc=True)
            save_state(state, args.state)
            emit_json(info)
            return

        if cmd == "speed-up":
            res = ensure_speed_up(client, grabber, ocr, state)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "click-blank":
            arr, _ = grabber.grab(prefer_mss=False)
            client.bring_to_front()
            time.sleep(0.15)
            client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
            time.sleep(0.5)
            emit_json(inspect_screen(grabber, ocr, state, prefer_mss=False))
            return

        if cmd == "ocr-click":
            emit_json(ocr_click_target(client, grabber, ocr, state, args.text, allow_retry=args.allow_retry, prefer_bottom=args.prefer_bottom))
            return

        if cmd == "shop-buy":
            res = shop_buy_slot(client, grabber, ocr, state, args.slot, skip_update=args.skip_update, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "shop-refresh":
            res = shop_refresh(client, grabber, ocr, state, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "shop-next":
            arr, im = grabber.grab(prefer_mss=False)
            if detect_screen(arr) != "shop":
                emit_json(dump_anomaly(im, "not_on_shop_screen", state, log_path=args.log))
                return
            advance_from_shop(client, grabber, ocr, state)
            info = inspect_screen(grabber, ocr, state, prefer_mss=False)
            save_state(state, args.state)
            emit_json(info)
            return

        if cmd == "play-round":
            res = play_current_round(client, grabber, ocr, state, max_actions=args.max_actions, allow_unverified=args.allow_unverified, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "auto":
            reports: List[Dict[str, Any]] = []
            for _ in range(args.max_rounds):
                r = play_current_round(client, grabber, ocr, state, allow_unverified=args.allow_unverified, log_path=args.log)
                save_state(state, args.state)
                reports.append(r)
                if r.get("status") != "reached_shop":
                    emit_json({"status": "paused", "rounds_run": len(reports), "last": r})
                    return
                if not args.shop_auto:
                    emit_json({"status": "paused_at_shop", "rounds_run": len(reports), "last": r})
                    return
                sp = _auto_shop_phase(client, grabber, ocr, state, refresh_budget=args.refresh_budget, log_path=args.log)
                save_state(state, args.state)
                r["shop_phase"] = sp
                if sp.get("status") == "paused":
                    emit_json({"status": "paused_shop", "rounds_run": len(reports), "detail": sp["detail"]})
                    return
                advance_from_shop(client, grabber, ocr, state)
                save_state(state, args.state)
            emit_json({"status": "max_rounds_reached", "rounds_run": len(reports), "state": state.to_dict()})
            return

        if cmd == "run-campaign":
            res = run_campaign(
                client, grabber, ocr, state,
                refresh_budget=args.refresh_budget,
                min_stamina=args.min_stamina,
                max_rounds_total=args.max_rounds_total,
                max_layers=args.max_layers,
                keep_stamina=args.keep_stamina,
                log_path=args.log,
                state_path=args.state,
            )
            emit_json(res)


if __name__ == "__main__":
    main()

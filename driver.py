from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import mss
import numpy as np
import win32con
import win32gui
import win32process
from PIL import Image

from coords import (
    BLACKLIST_RECTS,
    CLIENT_W,
    DEFAULT_WINDOW_CHROME_Y,
    SUPPORTED_CLIENT_H_RANGE,
    SUPPORTED_WINDOW_H_RANGE,
    dy_bot,
    to_client_frame,
)

CUA_EXE_DEFAULT = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Programs",
    "Cua",
    "cua-driver",
    "bin",
    "cua-driver.exe",
)
CUA_SOCKET_DEFAULT = r"\\.\pipe\cua-driver"
SCRIPT_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)


class SafetyBlockError(RuntimeError):
    pass


# --- Native Win32 SendInput structs (64-bit Windows sizeof(INPUT) == 40) ---
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_KEYEVENTF_KEYUP = 0x0002


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def _send_mouse_flags(flags: int) -> int:
    inp = _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, flags, 0, 0)))
    return int(ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))


def _send_vk(vk: int) -> int:
    down = _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, 0)))
    up = _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, _KEYEVENTF_KEYUP, 0, 0)))
    arr = (_INPUT * 2)(down, up)
    return int(ctypes.windll.user32.SendInput(2, arr, ctypes.sizeof(_INPUT)))


def find_cua_exe() -> Optional[str]:
    found = shutil.which("cua-driver")
    if found and os.path.exists(found):
        return found
    if os.path.exists(CUA_EXE_DEFAULT):
        return CUA_EXE_DEFAULT
    return None


def _is_process_elevated(pid: Optional[int]) -> Optional[bool]:
    if not pid:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TokenElevation = 20
    k32 = ctypes.windll.kernel32
    adv = ctypes.windll.advapi32
    hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        return None
    try:
        htok = wintypes.HANDLE()
        if not adv.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            return None
        try:
            elev = wintypes.DWORD(0)
            ret = wintypes.DWORD(0)
            if not adv.GetTokenInformation(htok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret)):
                return None
            return bool(elev.value)
        finally:
            k32.CloseHandle(htok)
    finally:
        k32.CloseHandle(hproc)


class CuaClient:
    """Persistent MCP client connected to the elevated cua-driver daemon via named pipe.

    All public click coordinates use canonical 1920x1080 client-area pixels; `chrome_y` translates
    them automatically to window-local coordinates for cua-driver and desktop coordinates for hover.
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
        self.client_origin: Optional[Tuple[int, int]] = None
        self.chrome_y: int = DEFAULT_WINDOW_CHROME_Y
        self.use_mcp = use_mcp
        self.socket_path = socket_path
        self._proc: Optional[subprocess.Popen[str]] = None
        self._req_id = 1
        self._snapshot_ready = False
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
                "clientInfo": {"name": "redvine_auto", "version": "4.0"},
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
            self._snapshot_ready = False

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

    def sync_client_geometry(self) -> None:
        if self.window_id is None:
            return
        try:
            ox, oy = win32gui.ClientToScreen(self.window_id, (0, 0))
            _, _, cw, ch = win32gui.GetClientRect(self.window_id)
            if cw == CLIENT_W and SUPPORTED_CLIENT_H_RANGE[0] <= ch <= SUPPORTED_CLIENT_H_RANGE[1]:
                self.client_origin = (int(ox), int(oy))
                if self.window_bounds is not None:
                    self.chrome_y = max(0, int(oy) - self.window_bounds[1])
        except Exception:
            pass

    def resolve_window(self, title_hint: str = "SilverPalace") -> Tuple[int, int]:
        res = self.call("list_windows", {})
        wins = res if isinstance(res, list) else res.get("windows", [])
        for w in wins:
            if title_hint.lower() in str(w.get("title", "")).lower():
                self.pid = int(w["pid"])
                self.window_id = int(w.get("window_id") or w.get("hwnd"))
                b = w.get("bounds")
                if isinstance(b, dict) and all(k in b for k in ("x", "y", "width", "height")):
                    if int(b["width"]) == CLIENT_W and SUPPORTED_WINDOW_H_RANGE[0] <= int(b["height"]) <= SUPPORTED_WINDOW_H_RANGE[1]:
                        self.window_bounds = (int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"]))
                self.sync_client_geometry()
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
                res = self.call("bring_to_front", {"pid": self.pid, "window_id": self.window_id})
                self.sync_client_geometry()
                return res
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
                    if not w.get("minimized", False) and int(b.get("width", 0)) == CLIENT_W:
                        self.window_bounds = (int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"]))
                        self.sync_client_geometry()
                        return True
        except Exception:
            pass
        return False

    def capture_client_png(self, out_path: str) -> Tuple[np.ndarray, Image.Image]:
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
        self._snapshot_ready = True
        self.sync_client_geometry()
        im_raw = Image.open(out_path).convert("RGB")
        arr_c, im_c, cy = to_client_frame(np.asarray(im_raw), im_raw)
        if cy > 0:
            self.chrome_y = cy
        return arr_c, im_c

    @staticmethod
    def check_blacklist(x: int, y: int) -> None:
        for name, (x0, y0, x1, y1) in BLACKLIST_RECTS.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                raise SafetyBlockError(f"Blocked click at client ({x},{y}) inside safety blacklist '{name}'")

    def _hover_desktop(self, cx: int, cy: int, hover_ms: int) -> None:
        if self.client_origin is not None:
            dx, dy = self.client_origin[0] + cx, self.client_origin[1] + cy
        elif self.window_bounds is not None:
            dx, dy = self.window_bounds[0] + cx, self.window_bounds[1] + cy + self.chrome_y
        else:
            return
        try:
            self.call("move_cursor", {"scope": "desktop", "x": int(dx), "y": int(dy)}, timeout=10.0)
            if hover_ms > 0:
                time.sleep(hover_ms / 1000.0)
        except Exception:
            pass

    def _click_once(self, cx: int, cy: int, hover_ms: int = 55) -> Dict[str, Any]:
        """Move real OS cursor to client (cx, cy) so frame-polled hit-test latches before click."""
        assert self.pid is not None and self.window_id is not None
        self.check_blacklist(cx, cy)
        if not self._snapshot_ready:
            self.capture_client_png(os.path.join(SCRIPT_DIR, "latest.png"))
        self._hover_desktop(cx, cy, hover_ms)
        payload = {
            "pid": self.pid,
            "window_id": self.window_id,
            "x": int(cx),
            "y": int(cy + self.chrome_y),
            "delivery_mode": "foreground",
        }
        try:
            return self.call("click", payload, timeout=15.0)
        except RuntimeError as exc:
            msg = str(exc)
            if "No screenshot of window" in msg:
                self.capture_client_png(os.path.join(SCRIPT_DIR, "latest.png"))
                payload["y"] = int(cy + self.chrome_y)
                self._hover_desktop(cx, cy, hover_ms)
                return self.call("click", payload, timeout=15.0)
            if "foreground_unavailable" not in msg:
                raise
            self.bring_to_front(force=True)
            time.sleep(0.15)
            self._hover_desktop(cx, cy, hover_ms)
            return self.call("click", payload, timeout=15.0)

    def batch_clicks(self, points: List[Tuple[int, int]], delay_ms: int = 55) -> Dict[str, Any]:
        assert self.pid is not None and self.window_id is not None
        for cx, cy in points:
            self.check_blacklist(cx, cy)
        if self.client_origin is None and self.window_bounds is None:
            self.ensure_visible()
        else:
            self.sync_client_geometry()
        last_res: Dict[str, Any] = {"ok": True, "executed": 0}
        for idx, (cx, cy) in enumerate(points):
            last_res = self._click_once(cx, cy, hover_ms=55)
            if idx + 1 < len(points) and delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
        return last_res


class FastGrabber:
    """In-memory mss grabber in exact 1920x1080 client-area space, with cua-driver fallback."""

    def __init__(self, client: CuaClient) -> None:
        self.client = client
        self._sct = mss.MSS()
        self._tmp_png = os.path.join(SCRIPT_DIR, "latest.png")

    def grab(self, prefer_mss: bool = True) -> Tuple[np.ndarray, Image.Image]:
        if prefer_mss and self.client.window_id is not None and self.client.is_foreground():
            try:
                ox, oy = win32gui.ClientToScreen(self.client.window_id, (0, 0))
                _, _, cw, ch = win32gui.GetClientRect(self.client.window_id)
                if cw == CLIENT_W and SUPPORTED_CLIENT_H_RANGE[0] <= ch <= SUPPORTED_CLIENT_H_RANGE[1]:
                    self.client.client_origin = (int(ox), int(oy))
                    if self.client.window_bounds is not None:
                        self.client.chrome_y = max(0, int(oy) - self.client.window_bounds[1])
                    shot = self._sct.grab({"left": int(ox), "top": int(oy), "width": int(cw), "height": int(ch)})
                    arr = np.asarray(shot)[:, :, :3][:, :, ::-1].copy()
                    return arr, Image.fromarray(arr)
            except Exception:
                pass
        return self.client.capture_client_png(self._tmp_png)


class Win32Client:
    """Zero-dependency native Win32 input/window backend for standalone GitHub Release builds."""

    def __init__(self) -> None:
        self.pid: Optional[int] = None
        self.window_id: Optional[int] = None
        self.window_bounds: Optional[Tuple[int, int, int, int]] = None
        self.client_origin: Optional[Tuple[int, int]] = None
        self.chrome_y: int = 0
        self.transport = "win32"
        self._sct = mss.MSS()
        self._elevation_warned = False

    def start(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __enter__(self) -> "Win32Client":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def optimize_driver(self) -> None:
        return None

    @staticmethod
    def check_blacklist(x: int, y: int) -> None:
        CuaClient.check_blacklist(x, y)

    def sync_client_geometry(self) -> None:
        if self.window_id is None:
            return
        try:
            wl, wt, wr, wb = win32gui.GetWindowRect(self.window_id)
            ox, oy = win32gui.ClientToScreen(self.window_id, (0, 0))
            _, _, cw, ch = win32gui.GetClientRect(self.window_id)
            if wr > wl and wb > wt:
                self.window_bounds = (int(wl), int(wt), int(wr - wl), int(wb - wt))
            if cw == CLIENT_W and SUPPORTED_CLIENT_H_RANGE[0] <= ch <= SUPPORTED_CLIENT_H_RANGE[1]:
                self.client_origin = (int(ox), int(oy))
                self.chrome_y = max(0, int(oy) - int(wt))
        except Exception:
            pass

    def resolve_window(self, title_hint: str = "SilverPalace") -> Tuple[int, int]:
        matches: List[Tuple[int, int, int, str]] = []
        hint = title_hint.lower()

        def _enum_cb(hwnd: int, _arg: object) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd) or ""
            if hint in title.lower():
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    _, _, cw, ch = win32gui.GetClientRect(hwnd)
                    score = 1 if (cw >= 1280 and ch >= 720) else 0
                    matches.append((score, int(pid), int(hwnd), title))
                except Exception:
                    pass
            return True

        win32gui.EnumWindows(_enum_cb, None)
        if not matches:
            raise RuntimeError(f"Window matching {title_hint!r} not found")
        matches.sort(key=lambda x: x[0], reverse=True)
        _, self.pid, self.window_id, _ = matches[0]
        self.sync_client_geometry()
        if not self._elevation_warned:
            self._elevation_warned = True
            target_elev = _is_process_elevated(self.pid)
            self_elev = bool(ctypes.windll.shell32.IsUserAnAdmin())
            if target_elev and not self_elev:
                print(
                    "[warn] 目标游戏窗口正以管理员权限运行，当前进程为普通权限；"
                    "若点击无效，请右键【以管理员身份运行】本程序。",
                    file=sys.stderr,
                )
        return self.pid, self.window_id

    def is_foreground(self) -> bool:
        if self.window_id is None:
            return False
        try:
            return int(win32gui.GetForegroundWindow()) == int(self.window_id)
        except Exception:
            return False

    def bring_to_front(self, force: bool = False) -> Dict[str, Any]:
        assert self.window_id is not None
        if not force and self.is_foreground():
            return {"skipped": "already_foreground"}
        last_fg = 0
        for _ in range(6):
            try:
                if win32gui.IsIconic(self.window_id):
                    win32gui.ShowWindow(self.window_id, win32con.SW_RESTORE)
                # Gentle foreground unlock via Alt tap when Windows blocks background focus stealing.
                win32gui.SetForegroundWindow(self.window_id)
            except Exception:
                try:
                    _send_vk(0x12)  # VK_MENU
                    win32gui.SetForegroundWindow(self.window_id)
                except Exception:
                    pass
            time.sleep(0.12)
            last_fg = int(win32gui.GetForegroundWindow() or 0)
            if last_fg == int(self.window_id):
                self.sync_client_geometry()
                return {"ok": True, "transport": "win32"}
            time.sleep(0.2)
        raise RuntimeError(f"foreground_unavailable: actual foreground HWND 0x{last_fg:x}")

    def ensure_visible(self) -> bool:
        assert self.window_id is not None
        if win32gui.IsIconic(self.window_id):
            win32gui.ShowWindow(self.window_id, win32con.SW_RESTORE)
            time.sleep(0.25)
        self.bring_to_front()
        self.sync_client_geometry()
        return self.client_origin is not None

    def capture_client_png(self, out_path: str) -> Tuple[np.ndarray, Image.Image]:
        assert self.window_id is not None
        self.sync_client_geometry()
        ox, oy = win32gui.ClientToScreen(self.window_id, (0, 0))
        _, _, cw, ch = win32gui.GetClientRect(self.window_id)
        if cw <= 0 or ch <= 0:
            raise RuntimeError("Target window client area is empty or minimized")
        shot = self._sct.grab({"left": int(ox), "top": int(oy), "width": int(cw), "height": int(ch)})
        arr = np.asarray(shot)[:, :, :3][:, :, ::-1].copy()
        im = Image.fromarray(arr)
        try:
            im.save(out_path)
        except Exception:
            pass
        arr_c, im_c, cy = to_client_frame(arr, im)
        if cy > 0:
            self.chrome_y = cy
        return arr_c, im_c

    def call(self, tool: str, args: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
        if tool == "press_key":
            key = str(args.get("key", "")).upper()
            if len(key) == 1 and "A" <= key <= "Z":
                self.bring_to_front()
                time.sleep(0.05)
                sent = _send_vk(ord(key))
                if sent == 0:
                    raise RuntimeError("SendInput press_key failed (check administrator elevation / UIPI)")
                return {"ok": True, "key": key, "transport": "win32"}
        raise RuntimeError(f"Unsupported Win32Client call: {tool}")

    def _click_once(self, cx: int, cy: int, hover_ms: int = 55) -> Dict[str, Any]:
        assert self.window_id is not None
        self.check_blacklist(cx, cy)
        if not self.is_foreground():
            self.bring_to_front(force=True)
            time.sleep(0.1)
        self.sync_client_geometry()
        if self.client_origin is not None:
            dx, dy = self.client_origin[0] + int(cx), self.client_origin[1] + int(cy)
        else:
            ox, oy = win32gui.ClientToScreen(self.window_id, (0, 0))
            dx, dy = int(ox) + int(cx), int(oy) + int(cy)
        ctypes.windll.user32.SetCursorPos(dx, dy)
        if hover_ms > 0:
            time.sleep(hover_ms / 1000.0)
        if _send_mouse_flags(_MOUSEEVENTF_LEFTDOWN) == 0:
            raise RuntimeError("SendInput mouse down failed (check administrator elevation / UIPI)")
        time.sleep(0.025)
        _send_mouse_flags(_MOUSEEVENTF_LEFTUP)
        return {"ok": True, "x": dx, "y": dy, "transport": "win32"}

    def batch_clicks(self, points: List[Tuple[int, int]], delay_ms: int = 55) -> Dict[str, Any]:
        for cx, cy in points:
            self.check_blacklist(cx, cy)
        last_res: Dict[str, Any] = {"ok": True, "executed": 0}
        for idx, (cx, cy) in enumerate(points):
            last_res = self._click_once(cx, cy, hover_ms=55)
            if idx + 1 < len(points) and delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
        return last_res


def create_input_client(driver_mode: str = "auto", session: str = "game", use_mcp: bool = True):
    """Select cua-driver when available, or zero-dependency native Win32Client."""
    mode = (driver_mode or "auto").strip().lower()
    if mode == "win32":
        return Win32Client()
    cua_exe = find_cua_exe()
    if mode == "cua":
        return CuaClient(exe=cua_exe or CUA_EXE_DEFAULT, session=session, use_mcp=use_mcp)
    if cua_exe:
        return CuaClient(exe=cua_exe, session=session, use_mcp=use_mcp)
    return Win32Client()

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
                db = dy_bot(h)
                x0, y0, x1, y1 = 500, 743 + db, 1430, 993 + db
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

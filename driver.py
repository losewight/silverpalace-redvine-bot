from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import mss
import numpy as np
import win32gui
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

CUA_EXE_DEFAULT = r"<LOCALAPPDATA>\Programs\Cua\cua-driver\bin\cua-driver.exe"
CUA_SOCKET_DEFAULT = r"\\.\pipe\cua-driver"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class SafetyBlockError(RuntimeError):
    pass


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

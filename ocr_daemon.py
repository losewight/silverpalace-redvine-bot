from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

from PIL import Image, ImageOps

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RESOURCE_DIR = str(getattr(sys, "_MEIPASS", SCRIPT_DIR)) if getattr(sys, "frozen", False) else SCRIPT_DIR
DAEMON_PS1 = os.path.join(_RESOURCE_DIR, "win_ocr_daemon.ps1")


@dataclass(frozen=True)
class OcrLine:
    text: str
    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def compact(self) -> str:
        return re.sub(r"\s+", "", self.text)

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.x0 + self.x1) // 2, (self.y0 + self.y1) // 2)


class WinOcrDaemon:
    """Persistent Windows WinRT OCR worker (avoids ~1.1s PowerShell cold start)."""

    def __init__(self, lang: str = "zh-Hans-CN", timeout: float = 10.0) -> None:
        self.lang = lang
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen[str]] = None
        self._stdout_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None
        self._tmp_idx = 0
        self._tmp_paths = [
            os.path.join(tempfile.gettempdir(), f"redvine_ocr_roi_{i}.png")
            for i in range(4)
        ]

    def _start_reader(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stdout_q = q
        stream = self._proc.stdout

        def _pump() -> None:
            try:
                for line in stream:
                    q.put(line)
            finally:
                q.put(None)

        t = threading.Thread(target=_pump, daemon=True)
        t.start()
        self._reader_thread = t

    def _readline_timeout(self, timeout: float) -> str:
        try:
            line = self._stdout_q.get(timeout=timeout)
        except queue.Empty as exc:
            self.close()
            raise TimeoutError(f"OCR daemon timed out after {timeout:.1f}s") from exc
        if line is None:
            return ""
        return line

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            DAEMON_PS1,
            "-Lang",
            self.lang,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        assert self._proc.stdout is not None
        self._start_reader()
        ready = self._readline_timeout(max(self.timeout, 15.0))
        if not ready:
            err = self._proc.stderr.read() if self._proc and self._proc.stderr else ""
            raise RuntimeError(f"OCR daemon failed to start: {err}")
        data = json.loads(ready)
        if not data.get("ready"):
            raise RuntimeError(f"OCR daemon bad handshake: {ready}")

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.poll() is None and self._proc.stdin is not None:
                self._proc.stdin.write("__QUIT__\n")
                self._proc.stdin.flush()
                self._proc.wait(timeout=2)
        except Exception:
            self._proc.kill()
        finally:
            self._proc = None

    def __enter__(self) -> "WinOcrDaemon":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def recognize_path(self, image_path: str, lang: Optional[str] = None) -> List[OcrLine]:
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        prefix = f"{lang}|" if lang else ""
        self._proc.stdin.write(prefix + os.path.abspath(image_path) + "\n")
        self._proc.stdin.flush()
        raw = self._readline_timeout(self.timeout)
        if not raw:
            err = self._proc.stderr.read() if self._proc and self._proc.stderr else ""
            raise RuntimeError(f"OCR daemon terminated unexpectedly: {err}")
        payload = json.loads(raw)
        if not payload.get("ok"):
            raise RuntimeError(f"OCR error: {payload.get('error')}")
        out: List[OcrLine] = []
        for item in payload.get("lines") or []:
            out.append(OcrLine(
                text=item["text"],
                x0=int(item["x0"]),
                y0=int(item["y0"]),
                x1=int(item["x1"]),
                y1=int(item["y1"]),
            ))
        return out

    def recognize_roi(
        self,
        image: Image.Image,
        box: Tuple[int, int, int, int],
        upscale: int = 3,
        invert_gray: bool = True,
        autocontrast: bool = True,
        lang: Optional[str] = None,
        pad: int = 0,
    ) -> List[OcrLine]:
        """Crop `box` from PIL image, preprocess for dark-UI OCR, return coords mapped back to full frame."""
        crop = image.crop(box)
        if invert_gray:
            crop = crop.convert("L")
            if autocontrast:
                crop = ImageOps.autocontrast(crop)
            crop = ImageOps.invert(crop)
        if upscale > 1:
            crop = crop.resize((crop.width * upscale, crop.height * upscale), Image.BICUBIC)
        if pad > 0:
            fill = 255 if invert_gray else (0, 0, 0)
            crop = ImageOps.expand(crop, border=pad, fill=fill)
        tmp_path = self._tmp_paths[self._tmp_idx]
        self._tmp_idx = (self._tmp_idx + 1) % len(self._tmp_paths)
        crop.save(tmp_path)
        lines = self.recognize_path(tmp_path, lang=lang)
        ox, oy = box[0], box[1]
        mapped: List[OcrLine] = []
        for ln in lines:
            mapped.append(OcrLine(
                text=ln.text,
                x0=ox + max(0, ln.x0 - pad) // max(1, upscale),
                y0=oy + max(0, ln.y0 - pad) // max(1, upscale),
                x1=ox + max(0, ln.x1 - pad) // max(1, upscale),
                y1=oy + max(0, ln.y1 - pad) // max(1, upscale),
            ))
        return mapped

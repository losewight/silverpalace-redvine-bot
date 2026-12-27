from __future__ import annotations

import logging
import os
import sys
import tempfile
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps

from ocr_daemon import OcrLine, WinOcrDaemon

SCRIPT_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)


def _resolve_writable_cache_root() -> str:
    """Return a guaranteed-writable root directory for onnxocr's relative 'cache/onnxruntime' path.

    Prevents PermissionError when launched via 'Run as Administrator' or Scheduled Task
    where Windows defaults CWD to C:\\Windows\\System32.
    """
    candidates = [SCRIPT_DIR, os.path.join(tempfile.gettempdir(), "redvine_auto")]
    for root in candidates:
        try:
            probe_dir = os.path.join(root, "cache", "onnxruntime")
            os.makedirs(probe_dir, exist_ok=True)
            probe_file = os.path.join(probe_dir, f".write_test_{os.getpid()}")
            with open(probe_file, "wb") as f:
                f.write(b"1")
            os.remove(probe_file)
            return root
        except OSError:
            continue
    return tempfile.gettempdir()


def _preprocess_crop(
    image: Image.Image,
    box: Tuple[int, int, int, int],
    upscale: int = 1,
    invert_gray: bool = False,
    autocontrast: bool = False,
    pad: int = 0,
) -> Image.Image:
    crop = image.crop(box)
    if invert_gray:
        crop = crop.convert("L")
        if autocontrast:
            crop = ImageOps.autocontrast(crop)
        crop = ImageOps.invert(crop)
    elif autocontrast:
        crop = ImageOps.autocontrast(crop)
    if upscale > 1:
        crop = crop.resize((crop.width * upscale, crop.height * upscale), Image.BICUBIC)
    if pad > 0:
        fill = 255 if invert_gray else (0, 0, 0)
        crop = ImageOps.expand(crop, border=pad, fill=fill)
    return crop


def _pil_to_bgr(img: Image.Image) -> np.ndarray:
    rgb = np.asarray(img.convert("RGB"))
    return rgb[:, :, ::-1].copy()


class PPOCRv6Backend:
    """In-memory ONNX PP-OCRv6 (small) backend: zero temp files, zero PowerShell pipes."""

    name = "ppocrv6"

    def __init__(self, drop_score: float = 0.35, use_angle_cls: bool = False) -> None:
        self.drop_score = drop_score
        self.use_angle_cls = use_angle_cls
        self._engine = None

    def start(self) -> None:
        if self._engine is not None:
            return
        import onnxruntime as ort
        try:
            ort.set_default_logger_severity(3)
        except Exception:
            pass
        from onnxocr.onnx_paddleocr import ONNXPaddleOcr

        logger = logging.getLogger("redvine.onnxocr")
        logger.setLevel(logging.WARNING)
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())
        cache_root = _resolve_writable_cache_root()
        try:
            prev_cwd: Optional[str] = os.getcwd()
        except OSError:
            prev_cwd = None
        try:
            os.chdir(cache_root)
            self._engine = ONNXPaddleOcr(
                use_angle_cls=self.use_angle_cls,
                drop_score=self.drop_score,
                logger=logger,
            )
        finally:
            if prev_cwd:
                try:
                    os.chdir(prev_cwd)
                except OSError:
                    pass

    def close(self) -> None:
        self._engine = None

    def __enter__(self) -> "PPOCRv6Backend":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _run_bgr(self, bgr: np.ndarray, det: bool = True) -> List[OcrLine]:
        self.start()
        assert self._engine is not None
        res = self._engine.ocr(bgr, det=det, rec=True, cls=False)
        out: List[OcrLine] = []
        if not res or not res[0]:
            return out
        if not det:
            # rec-only returns [[(text, score), ...]]
            for item in res[0]:
                text, score = str(item[0]), float(item[1])
                if text and score >= self.drop_score:
                    h, w = bgr.shape[:2]
                    out.append(OcrLine(text=text, x0=0, y0=0, x1=w, y1=h))
            return out
        for entry in res[0]:
            box, info = entry[0], entry[1]
            text, score = str(info[0]), float(info[1])
            if not text or score < self.drop_score:
                continue
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            out.append(OcrLine(
                text=text,
                x0=int(min(xs)),
                y0=int(min(ys)),
                x1=int(max(xs)),
                y1=int(max(ys)),
            ))
        return out

    def recognize_image(self, image: Image.Image, lang: Optional[str] = None) -> List[OcrLine]:
        return self._run_bgr(_pil_to_bgr(image), det=True)

    def recognize_path(self, image_path: str, lang: Optional[str] = None) -> List[OcrLine]:
        im = Image.open(image_path).convert("RGB")
        return self.recognize_image(im, lang=lang)

    def recognize_roi(
        self,
        image: Image.Image,
        box: Tuple[int, int, int, int],
        upscale: int = 2,
        invert_gray: bool = False,
        autocontrast: bool = False,
        lang: Optional[str] = None,
        pad: int = 6,
        det: bool = True,
    ) -> List[OcrLine]:
        # PP-OCRv6 natively handles light-on-dark game UI text cleanly without harsh grayscale inversion;
        # gentle upscale + small dark padding preserves color contrast for colored labels/prices.
        eff_up = min(max(1, upscale), 2)
        eff_pad = 2 if not det else min(max(0, pad), 8)
        crop = _preprocess_crop(
            image,
            box,
            upscale=eff_up,
            invert_gray=False,
            autocontrast=False,
            pad=eff_pad,
        )
        lines = self._run_bgr(_pil_to_bgr(crop), det=det)
        ox, oy = box[0], box[1]
        if not det:
            return [OcrLine(text=ln.text, x0=ox, y0=oy, x1=box[2], y1=box[3]) for ln in lines]
        mapped: List[OcrLine] = []
        for ln in lines:
            mapped.append(OcrLine(
                text=ln.text,
                x0=ox + max(0, ln.x0 - eff_pad) // max(1, eff_up),
                y0=oy + max(0, ln.y0 - eff_pad) // max(1, eff_up),
                x1=ox + max(0, ln.x1 - eff_pad) // max(1, eff_up),
                y1=oy + max(0, ln.y1 - eff_pad) // max(1, eff_up),
            ))
        return mapped


class WinOcrBackend(WinOcrDaemon):
    """Legacy Windows WinRT OCR backend (PowerShell daemon fallback)."""

    name = "winrt"

    def recognize_image(self, image: Image.Image, lang: Optional[str] = None) -> List[OcrLine]:
        tmp_full = os.path.join(tempfile.gettempdir(), "redvine_ocr_full.png")
        image.save(tmp_full)
        return self.recognize_path(tmp_full, lang=lang)


def create_ocr_backend(mode: str = "auto"):
    """Create an OCR backend: 'ppocr' (default when installed), 'winrt', or 'auto'."""
    m = (mode or "auto").strip().lower()
    if m in ("winrt", "win", "legacy"):
        return WinOcrBackend()
    if m in ("ppocr", "ppocrv6", "onnx"):
        return PPOCRv6Backend()
    try:
        import onnxocr  # noqa: F401
        import onnxruntime  # noqa: F401
        return PPOCRv6Backend()
    except Exception:
        return WinOcrBackend()

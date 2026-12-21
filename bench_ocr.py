from __future__ import annotations

import os
import sys
import time
from typing import Dict, List, Tuple

import numpy as np
from PIL import Image

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from coords import HUD_ROIS, SHOP_SLOTS, to_client_frame
from ocr_backend import PPOCRv6Backend, WinOcrBackend

VICTORY_JPG = os.environ.get("REDVINE_VICTORY_JPG", "")


def _bench_backend(backend, label: str) -> None:
    print(f"\n================ {label} ================")
    t_init = time.perf_counter()
    backend.start()
    print(f"init: {(time.perf_counter() - t_init) * 1000:.0f} ms")

    # Warm-up
    p_latest = os.path.join(SCRIPT_DIR, "latest.png")
    _, im_w, _ = to_client_frame(np.asarray(Image.open(p_latest).convert("RGB")), Image.open(p_latest).convert("RGB"))
    _ = backend.recognize_roi(im_w, HUD_ROIS["round_hdr"], upscale=2, invert_gray=True, autocontrast=True, lang="zh", pad=4)

    # 1. Hand frames (latest.png, latest_anomaly.png)
    for fn in ("latest.png", "latest_anomaly.png"):
        p = os.path.join(SCRIPT_DIR, fn)
        if not os.path.exists(p):
            continue
        im_raw = Image.open(p).convert("RGB")
        _, im, cy = to_client_frame(np.asarray(im_raw), im_raw)
        t0 = time.perf_counter()
        res: Dict[str, str] = {}
        for k in ("round_hdr", "our_score", "opp_score", "clues_num_hand", "insiders_hand", "play_btn", "disc_btn", "speed_btn"):
            inv = k in ("round_hdr", "play_btn", "disc_btn", "insiders_hand")
            lang = "en" if k in ("our_score", "opp_score", "clues_num_hand", "speed_btn") else "zh"
            lns = backend.recognize_roi(im, HUD_ROIS[k], upscale=3 if label == "winrt" else 2, invert_gray=inv, autocontrast=inv, lang=lang, pad=8)
            res[k] = "".join(ln.compact for ln in lns)
        dt = (time.perf_counter() - t0) * 1000
        print(f"  {fn} (chrome_y={cy}, {dt:.0f} ms): {res}")

    # 2. Shop frames (diag_upgrade.png, latest_shop.png, diag_shop.png)
    for fn in ("diag_upgrade.png", "latest_shop.png", "diag_shop.png"):
        p = os.path.join(SCRIPT_DIR, fn)
        if not os.path.exists(p):
            continue
        im_raw = Image.open(p).convert("RGB")
        _, im, cy = to_client_frame(np.asarray(im_raw), im_raw)
        t0 = time.perf_counter()
        clues = "".join(ln.compact for ln in backend.recognize_roi(im, HUD_ROIS["clues_num_shop"], upscale=3 if label == "winrt" else 2, invert_gray=False, autocontrast=False, lang="en", pad=8))
        ins = "".join(ln.compact for ln in backend.recognize_roi(im, HUD_ROIS["insiders_shop"], upscale=2, invert_gray=False, autocontrast=False, lang="zh", pad=4))
        slots = []
        for idx, (tb, bb, _) in enumerate(SHOP_SLOTS):
            tbox = (tb[0], tb[1] - 5, tb[2] + 20, tb[3] + 5)
            dbox = (tb[0] + 5, tb[3] - 2, bb[2] + 5, bb[1] - 2)
            tn = "".join(ln.compact for ln in backend.recognize_roi(im, tbox, upscale=3 if label == "winrt" else 2, invert_gray=False, autocontrast=False, lang="zh", pad=8))
            pr = "".join(ln.compact for ln in backend.recognize_roi(im, bb, upscale=3 if label == "winrt" else 2, invert_gray=True, autocontrast=True, lang="zh", pad=8))
            ds = "".join(ln.compact for ln in backend.recognize_roi(im, dbox, upscale=2, invert_gray=False, autocontrast=False, lang="zh", pad=6))
            slots.append((idx, tn, pr, ds[:32]))
        dt = (time.perf_counter() - t0) * 1000
        print(f"  {fn} ({dt:.0f} ms) clues={clues!r} ins={ins!r}")
        for s in slots:
            print(f"    slot{s[0]}: title={s[1]!r} buy={s[2]!r} desc={s[3]!r}")

    # 3. Full-frame victory settlement screenshot (1920x1080 client)
    if os.path.exists(VICTORY_JPG):
        im_v = Image.open(VICTORY_JPG).convert("RGB").resize((1920, 1080))
        t0 = time.perf_counter()
        lns = backend.recognize_image(im_v, lang="zh")
        dt = (time.perf_counter() - t0) * 1000
        joined = " | ".join(ln.compact for ln in lns)
        print(f"  victory_settlement ({dt:.0f} ms): {joined[:180]}")

    backend.close()


if __name__ == "__main__":
    _bench_backend(WinOcrBackend(), "winrt")
    _bench_backend(PPOCRv6Backend(), "ppocrv6")

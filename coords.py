from __future__ import annotations

from typing import Dict, Optional, Tuple

import numpy as np
from PIL import Image

# Canonical client-area coordinate basis (1920x1080, 16:9).
# Windowed 1920x1117 captures carry a 37px bright title bar; cropping it yields exact 1920x1080.
# 16:10 client captures (1920x1200, from 1920x1237 windows) shift bottom-anchored UI by +120 and
# center-anchored modals by +60.
CLIENT_W = 1920
CLIENT_H = 1080
SUPPORTED_CLIENT_H_RANGE = (1040, 1240)
SUPPORTED_WINDOW_H_RANGE = (1040, 1280)
DEFAULT_WINDOW_CHROME_Y = 37


def dy_bot(h: int) -> int:
    return h - CLIENT_H


def dy_mid(h: int) -> int:
    return (h - CLIENT_H) // 2


def detect_window_chrome_y(arr: np.ndarray) -> int:
    """Detect the Windows title-bar height (0 for fullscreen/client captures, 37 for windowed)."""
    h, w = arr.shape[:2]
    if w != CLIENT_W:
        return 0
    if h in (1080, 1200):
        return 0
    if h in (1117, 1237):
        top_mean = float(arr[:20, 400:1500, :].mean())
        body_mean = float(arr[37:55, 400:1500, :].mean())
        if top_mean > 180 and body_mean < 120:
            return DEFAULT_WINDOW_CHROME_Y
    # Generic bright caption bar probe (handles non-standard DPI title bars)
    row_means = arr[:60, 400:1500, :].mean(axis=(1, 2))
    if len(row_means) >= 25 and float(row_means[:12].mean()) > 180:
        dark = np.where(row_means < 120)[0]
        if len(dark) and 20 <= int(dark[0]) <= 55:
            return int(dark[0])
    return 0


def to_client_frame(
    arr: np.ndarray,
    image: Optional[Image.Image] = None,
    chrome_y: Optional[int] = None,
) -> Tuple[np.ndarray, Image.Image, int]:
    """Normalize a window or client screenshot to canonical client-area space."""
    cy = detect_window_chrome_y(arr) if chrome_y is None else max(0, int(chrome_y))
    if cy > 0 and arr.shape[0] > cy:
        arr_c = arr[cy:, :, :]
        im_c = image.crop((0, cy, image.width, image.height)) if image is not None else Image.fromarray(arr_c)
        return arr_c, im_c, cy
    return arr, (image if image is not None else Image.fromarray(arr)), 0


def shift_box(box: Tuple[int, int, int, int], dy: int) -> Tuple[int, int, int, int]:
    return (box[0], box[1] + dy, box[2], box[3] + dy)


# Exact 8 right-aligned card slot X boundaries (width=110px, pitch=110.5px) in 1920x1080 client space
SLOT_STARTS: Tuple[int, ...] = (527, 638, 748, 858, 969, 1079, 1190, 1300)
SLOT_W = 110
UNRAISED_Y0 = 805
UNRAISED_Y1 = 974
RAISED_Y0 = 753
RAISED_Y1 = 932
RAISED_TOP_Y = 743
CARD_INTERIOR_Y = 883

# UI click points in 1920x1080 client-area pixels
UI_POINTS: Dict[str, Tuple[int, int]] = {
    "play": (1220, 693),
    "discard": (655, 691),
    "reset": (325, 818),
    "sort": (325, 888),
    "speed_toggle": (206, 58),
    "blank_continue": (300, 263),
    "shop_next_round": (1205, 968),
    "shop_refresh": (748, 967),
    "shop_buy_0": (858, 476),
    "shop_buy_1": (1398, 476),
    "shop_buy_2": (858, 698),
    "shop_buy_3": (1398, 698),
    "reward_minus": (795, 529),
    "reward_plus": (1128, 529),
    "popup_confirm_fallback": (960, 1009),
    "victory_settle_fallback": (700, 968),
    "char_next_layer": (1854, 533),
    "char_card_next": (1250, 420),
}

# Safety blacklist rectangles (x0, y0, x1, y1) in 1920x1080 client space
BLACKLIST_RECTS: Dict[str, Tuple[int, int, int, int]] = {
    "exit_door_icon": (40, 28, 110, 83),
    "stamina_plus": (1820, 38, 1885, 88),
}

# Shop 4-card title / buy button ROIs (center-anchored in 1920x1080 client space)
SHOP_SLOTS: Tuple[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int]], ...] = (
    ((595, 291, 760, 331), (775, 456, 935, 497), (858, 476)),
    ((1135, 291, 1300, 331), (1315, 456, 1475, 497), (1398, 476)),
    ((595, 513, 760, 553), (775, 678, 935, 719), (858, 698)),
    ((1135, 513, 1300, 553), (1315, 678, 1475, 719), (1398, 698)),
)

# HUD & modal ROIs in 1920x1080 client space
HUD_ROIS: Dict[str, Tuple[int, int, int, int]] = {
    "round_hdr": (1640, 31, 1790, 103),
    "our_score": (1515, 138, 1695, 178),
    "opp_score": (1745, 138, 1915, 178),
    "clues_num": (342, 35, 445, 81),
    "clues_num_hand": (378, 39, 450, 81),
    "clues_num_shop": (342, 45, 420, 85),
    "insiders_hand": (265, 128, 385, 161),
    "insiders_shop": (265, 218, 385, 251),
    "play_btn": (1135, 668, 1300, 718),
    "disc_btn": (615, 668, 755, 718),
    "speed_btn": (168, 33, 240, 81),
    "preview_rumor": (755, 125, 920, 168),
    "preview_cred": (1020, 127, 1140, 165),
    "stamina_bar": (1480, 28, 1890, 91),
    "upgrade_banner": (520, 183, 1400, 523),
    "classify_title": (60, 31, 470, 109),
    "classify_primary_btn": (1400, 948, 1905, 1028),
    "classify_reward_btns": (600, 948, 1320, 1028),
    "classify_defeat_banner": (700, 143, 1250, 233),
    "reward_cost": (1150, 903, 1460, 969),
    "reward_chest_count": (900, 573, 1020, 633),
    "reward_claim_btn": (1140, 948, 1480, 1028),
}


def slot_click_point(slot: int, raised: bool = False, h: int = CLIENT_H) -> Tuple[int, int]:
    sx = SLOT_STARTS[slot]
    cx = sx + SLOT_W // 2
    cy = (848 if raised else 898) + dy_bot(h)
    return (cx, cy)


def ui_point(name: str, h: int = CLIENT_H) -> Tuple[int, int]:
    x, y = UI_POINTS[name]
    if name in (
        "play", "discard", "reset", "sort", "shop_next_round", "shop_refresh",
        "popup_confirm_fallback", "victory_settle_fallback",
    ):
        return (x, y + dy_bot(h))
    if name.startswith("shop_buy_") or name in ("reward_minus", "reward_plus"):
        return (x, y + dy_mid(h))
    return (x, y)

from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from models import Card, ShopItem

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(SCRIPT_DIR, "templates")

# Reference window capture size from cua-driver (1920x1237, 16:10).
# At 1920x1117 (16:9), top-anchored UI is identical, bottom-anchored UI shifts by dy_bot = h - 1237 (-120px),
# and center-anchored modals (e.g. shop) shift by dy_mid = (h - 1237) // 2 (-60px).
EXPECTED_W = 1920
EXPECTED_H = 1237
SUPPORTED_H_RANGE = (1080, 1280)


def _dy_bot(h: int) -> int:
    return h - EXPECTED_H


def _dy_mid(h: int) -> int:
    return (h - EXPECTED_H) // 2

# Exact 8 right-aligned card slot X boundaries measured on s67.png (width = 110px, pitch = 110.5px)
SLOT_STARTS: Tuple[int, ...] = (527, 638, 748, 858, 969, 1079, 1190, 1300)
SLOT_W = 110
UNRAISED_Y0 = 962
UNRAISED_Y1 = 1131
RAISED_Y0 = 910
RAISED_Y1 = 1089

# Verified suit RGB centroids across 266 unraised cards (zero overlap, std < 4.3)
SUIT_CENTROIDS: Dict[str, np.ndarray] = {
    "R": np.array([146.3, 80.1, 83.2], dtype=np.float32),   # 蔷薇 Rose (dark red)
    "S": np.array([69.2, 86.2, 121.2], dtype=np.float32),   # 雪花 Snowflake (dark blue)
    "F": np.array([98.5, 136.0, 126.0], dtype=np.float32),  # 羽毛 Feather (teal)
    "M": np.array([210.5, 180.5, 108.5], dtype=np.float32), # 月牙 Moon (gold)
}

# Verified UI button coordinates (1920x1237 window-local pixels)
UI_POINTS: Dict[str, Tuple[int, int]] = {
    "play": (1220, 850),
    "discard": (655, 848),
    "reset": (325, 975),
    "sort": (325, 1045),
    "speed_toggle": (206, 95),
    "blank_continue": (300, 300),
    "shop_next_round": (1205, 1125),
    "shop_refresh": (748, 1124),
    "shop_buy_0": (858, 573),
    "shop_buy_1": (1398, 573),
    "shop_buy_2": (858, 795),
    "shop_buy_3": (1398, 795),
    # Defeat / victory reward modal chest selector (center-anchored, 1237-base)
    "reward_minus": (795, 626),
    "reward_plus": (1128, 626),
}

# Safety blacklist rectangles (x0, y0, x1, y1) — never click unless explicitly overridden
BLACKLIST_RECTS: Dict[str, Tuple[int, int, int, int]] = {
    "exit_door_icon": (40, 65, 110, 120),
    "stamina_plus": (1820, 75, 1885, 125),
}

# Shop 4-card title/price ROIs (measured on s50.png)
SHOP_SLOTS: Tuple[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int], Tuple[int, int]], ...] = (
    # (title_box, buy_btn_box, buy_center)
    ((595, 388, 760, 428), (775, 553, 935, 594), (858, 573)),
    ((1135, 388, 1300, 428), (1315, 553, 1475, 594), (1398, 573)),
    ((595, 610, 760, 650), (775, 775, 935, 816), (858, 795)),
    ((1135, 610, 1300, 650), (1315, 775, 1475, 816), (1398, 795)),
)

# HUD ROIs for OCR parsing
HUD_ROIS: Dict[str, Tuple[int, int, int, int]] = {
    "round_hdr": (1640, 68, 1790, 140),
    "our_score": (1545, 178, 1680, 212),
    "opp_score": (1780, 178, 1898, 212),
    "clues_num": (342, 72, 445, 118),
    "clues_num_hand": (378, 76, 450, 118),
    "clues_num_shop": (342, 82, 420, 122),
    "insiders_hand": (265, 165, 385, 198),
    "insiders_shop": (265, 315, 385, 348),
    "play_btn": (1135, 825, 1300, 875),
    "disc_btn": (615, 825, 755, 875),
    "speed_btn": (168, 70, 240, 118),
}

# Known shop items catalog (priority order, higher = buy first; auto=False = interactive/untested).
SHOP_CATALOG: Dict[str, Dict[str, object]] = {
    "孪生之冠": {"kind": "insider", "priority": 100, "auto": True},
    "顺与从":   {"kind": "insider", "priority": 96,  "auto": True},  # 连环 x3 可信度
    "同谋":     {"kind": "insider", "priority": 95,  "auto": True},
    "互斥集":   {"kind": "insider", "priority": 88,  "auto": True},
    "默契之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 双发 +60 传闻
    "镜中之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 双发 +10 可信度
    "同乐之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 同族 +10 可信度
    "众者之冠": {"kind": "insider", "priority": 84,  "auto": True},  # 三条 +12 可信度
    "流淌之冠": {"kind": "insider", "priority": 82,  "auto": True},  # 连环 +12 可信度
    "双射之冠": {"kind": "insider", "priority": 82,  "auto": True},  # 成对成长 +8 可信度
    "血亲之冠": {"kind": "insider", "priority": 80,  "auto": True},
    "琥珀拉格": {"kind": "lager",   "priority": 75,  "auto": True, "upgrade": ("成对", 15, 2)},
    "双料拉格": {"kind": "lager",   "priority": 74,  "auto": True, "upgrade": ("双发", 20, 2)},
    "同心拉格": {"kind": "lager",   "priority": 72,  "auto": True, "upgrade": ("同族", 15, 3)},
    "三花拉格": {"kind": "lager",   "priority": 70,  "auto": True, "upgrade": ("三条", 20, 2)},
    # OCR garble alias: seen desc 「方等级，20传闻+2可信」(三花拉格 -> 三条, NOT 双发!). Keep upgrade=None so
    # shop description parsing determines the true hand type at buy time.
    "过花拉粕": {"kind": "lager",   "priority": 70,  "auto": True, "upgrade": None},
    "公信之冠": {"kind": "insider", "priority": 68,  "auto": True},  # 牌型等级总和 x2 加至可信度
    "双子之冠": {"kind": "insider", "priority": 66,  "auto": True},  # +8 可信度
    "穷途之冠": {"kind": "insider", "priority": 64,  "auto": True},  # 剩余弃牌>=2 时 +15 可信度
    "二进之冠": {"kind": "insider", "priority": 62,  "auto": True},  # 仅2张计分时 +15 可信度
    "五月拉格": {"kind": "lager",   "priority": 60,  "auto": True, "upgrade": ("连环", 30, 3)},
    "五目拉":   {"kind": "lager",   "priority": 60,  "auto": True, "upgrade": ("连环", 30, 3)},  # OCR-truncated 五月拉格
    "白银生长": {"kind": "economy", "priority": 60,  "auto": True},
    "承继之冠": {"kind": "insider", "priority": 60,  "auto": True},
    "霜雪之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 雪花花色 +3 可信度
    "长风之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 羽毛花色 +3 可信度
    "奇巧之冠": {"kind": "insider", "priority": 55,  "auto": True},  # 奇数传闻 +31 传闻
    "偶合之冠": {"kind": "insider", "priority": 55,  "auto": True},  # 偶数传闻 +4 可信度
    "饱和集":   {"kind": "insider", "priority": 55,  "auto": True},  # 5张均计分 +4 可信度
    "烟熏拉格": {"kind": "lager",   "priority": 52,  "auto": True, "upgrade": ("三二互证", 25, 3)},
    # Log banners show 「提升四家族等级，+40传闻+4可信度」; preview bar confirms base mapping.
    "四彩拉格": {"kind": "lager",   "priority": 50,  "auto": True, "upgrade": ("四条", 40, 4)},
    "完美拉格": {"kind": "lager",   "priority": 45,  "auto": True, "upgrade": ("同花顺", 40, 5)},
    "孤独拉格": {"kind": "lager",   "priority": 40,  "auto": True, "upgrade": ("散证", 10, 2)},
    # Untested / interactive card-selection items — do not auto-buy without selection workflow
    "威慑":     {"kind": "select",  "priority": 0,   "auto": False},
    "取悦":     {"kind": "select",  "priority": 0,   "auto": False},
    "矫饰":     {"kind": "select",  "priority": 0,   "auto": False},
    "结晶":     {"kind": "select",  "priority": 0,   "auto": False},
    "嬗变":     {"kind": "select",  "priority": 0,   "auto": False},
    "赋权":     {"kind": "select",  "priority": 0,   "auto": False},
    "机遇":     {"kind": "select",  "priority": 0,   "auto": False},
    "背叛者":   {"kind": "insider", "priority": 0,   "auto": False},
}

# Explicit short/truncated OCR aliases (avoids generic 2-char suffix matches like "之冠" -> 孪生之冠).
_GENERIC_SUFFIX_WORDS = frozenset({"之冠", "拉格", "拉粕", "传闻", "印记", "效果", "类型", "普通", "等级"})
_SHOP_ALIASES: Dict[str, str] = {
    "五目拉": "五月拉格",
    "众之冠": "众者之冠",
    "尾之冠": "衔尾之冠",
}
_DESC_HAND_MAP: Tuple[Tuple[str, str], ...] = (
    ("三二互证", "三二互证"),
    ("族中秘闻", "同花顺"),
    ("同花顺", "同花顺"),
    ("四家族", "四条"),
    ("四条", "四条"),
    ("散证", "散证"),
    ("成对", "成对"),
    ("双发", "双发"),
    ("三方", "三条"),
    ("三条", "三条"),
    ("同族", "同族"),
    ("连环", "连环"),
)
_DESC_LAGER_BY_HAND: Dict[str, str] = {
    "散证": "孤独拉格",
    "成对": "琥珀拉格",
    "双发": "双料拉格",
    "三条": "三花拉格",
    "同族": "同心拉格",
    "连环": "五月拉格",
    "三二互证": "烟熏拉格",
    "四条": "四彩拉格",
    "同花顺": "完美拉格",
}


def parse_lager_upgrade(desc: str) -> Optional[Tuple[str, int, int]]:
    """Parse lager upgrade '(hand_name, rumor_delta, cred_delta)' from a shop card description."""
    if not desc:
        return None
    norm = desc.replace(" ", "").replace("十", "+").replace("巧", "5")
    hand = None
    for pat, canon in _DESC_HAND_MAP:
        if f"{pat}等级" in norm or f"升{pat}" in norm or (pat == "三方" and "方等级" in norm):
            hand = canon
            break
    if hand is None:
        return None
    mr = re.search(r"\+?(\d+)\s*传闻", norm)
    mc = re.search(r"\+?(\d+)\s*可信", norm)
    if mr and mc:
        return (hand, int(mr.group(1)), int(mc.group(1)))
    # Fall back to canonical deltas from catalog when OCR drops one number
    lname = _DESC_LAGER_BY_HAND.get(hand)
    if lname and lname in SHOP_CATALOG and SHOP_CATALOG[lname].get("upgrade"):
        return SHOP_CATALOG[lname]["upgrade"]  # type: ignore[return-value]
    return None


def parse_item_edition(desc: str) -> Dict[str, object]:
    """Parse random card editions appended to insider shop cards."""
    if not desc:
        return {}
    out: Dict[str, object] = {}
    if "狡猾" in desc:
        out["cred_flat"] = 10
    if "恐惧" in desc:
        out["rumor_flat"] = 50
    if "愉悦" in desc or "怵悦" in desc:
        out["euphoria"] = True
    if "狂热" in desc:
        out["insider_cap_bonus"] = 1
    return out


_DESC_KEYWORD_NAMES: Tuple[Tuple[str, str], ...] = (
    ("偶数传闻", "偶数至上"),
    ("奇数传闻", "奇数至上"),
    ("摧毁最多2张选定传闻", "衰变"),
    ("添加献身印记", "献礼"),
    ("添加劫夺印记", "升格"),
    ("添加形变印记", "炼金"),
    ("添加恐惧效果", "威慑"),
    ("添加契机印记", "机遇"),
    ("添加蛰伏印记", "熄迹"),
    ("添加挟持印记", "枷锁"),
    ("转换为羽毛", "振翅"),
    ("转换为毛花色", "振翅"),
    ("转换为月牙", "趋光"),
    ("连环类型x3可信度", "顺与从"),
    ("连环类型十12可信度", "流淌之冠"),
    ("同族类型十10可信度", "同乐之冠"),
    ("双发类型十10可信度", "镜中之冠"),
    ("双发类型十60传闻", "默契之冠"),
    ("三方类型十12可信度", "众者之冠"),
    ("秘密线索数量加倍", "溢流"),
)


def match_shop_catalog(raw_name: str, desc: str = "") -> Tuple[str, bool]:
    """Safely match an OCR'd shop title (and optional description) to SHOP_CATALOG.

    Never lets a generic 2-char suffix like '之冠' or '拉格' match the first dict entry.
    """
    cleaned = re.sub(r"^[，,。!！「『【\s]+|[上～．《人丿亠廴宀，,。!！？」』】\s]+$", "", raw_name or "").strip()
    # Wait: preserve legitimate '至上' / '奇数至上' / '偶数至上' / '弃子之冠' when stripping trailing noise
    if raw_name and "至上" in raw_name and not cleaned.endswith("至上"):
        cleaned = re.sub(r"(至上).*$", r"\1", raw_name.strip())
    # Resolve garbled/ambiguous lager titles from their description text first when available
    if cleaned in ("过花拉粕", "五目拉", "") or cleaned not in SHOP_CATALOG:
        up = parse_lager_upgrade(desc)
        if up is not None:
            lname = _DESC_LAGER_BY_HAND.get(up[0])
            if lname and lname in SHOP_CATALOG:
                return lname, True
    if cleaned in _SHOP_ALIASES and _SHOP_ALIASES[cleaned] in SHOP_CATALOG:
        return _SHOP_ALIASES[cleaned], True
    if cleaned in SHOP_CATALOG:
        return cleaned, True
    # Full catalog key contained in OCR text (prefer longest match so e.g. 过花拉粕 stays distinct)
    containing = [k for k in SHOP_CATALOG if k in cleaned]
    if containing:
        containing.sort(key=len, reverse=True)
        best = containing[0]
        return (_SHOP_ALIASES.get(best, best), True)
    # Truncated OCR substring match: only >=3 chars, never generic suffixes, and must match uniquely
    if len(cleaned) >= 3 and cleaned not in _GENERIC_SUFFIX_WORDS:
        hits = [k for k in SHOP_CATALOG if cleaned in k]
        if len(hits) == 1:
            return hits[0], True
    # Description keyword fallback (cleans up garbled titles like 衮父->衰变, 偶数至上上～->偶数至上)
    dnorm = re.sub(r"\s+", "", (desc or "").replace("+", "十"))
    if dnorm:
        for pat, canon in _DESC_KEYWORD_NAMES:
            if pat in dnorm:
                return canon, canon in SHOP_CATALOG
    return cleaned or raw_name, False


def load_rank_templates(tpl_dir: str = TEMPLATE_DIR) -> Dict[str, Tuple[np.ndarray, float]]:
    meta_path = os.path.join(tpl_dir, "meta.json")
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    out: Dict[str, Tuple[np.ndarray, float]] = {}
    for rk, info in meta.items():
        p = os.path.join(tpl_dir, f"rank_{rk}.png")
        arr = np.asarray(Image.open(p).convert("L"), dtype=np.float32) / 255.0
        out[rk] = (arr, float(info["aspect"]))
    return out


_TEMPLATES_CACHE: Optional[Dict[str, Tuple[np.ndarray, float]]] = None


def get_templates() -> Dict[str, Tuple[np.ndarray, float]]:
    global _TEMPLATES_CACHE
    if _TEMPLATES_CACHE is None:
        _TEMPLATES_CACHE = load_rank_templates()
    return _TEMPLATES_CACHE


def slot_click_point(slot: int, raised: bool = False, h: int = EXPECTED_H) -> Tuple[int, int]:
    sx = SLOT_STARTS[slot]
    cx = sx + SLOT_W // 2
    cy = (1005 if raised else 1055) + _dy_bot(h)
    return (cx, cy)


def ui_point(name: str, h: int = EXPECTED_H) -> Tuple[int, int]:
    x, y = UI_POINTS[name]
    if name in ("play", "discard", "reset", "sort", "shop_next_round", "shop_refresh"):
        return (x, y + _dy_bot(h))
    if name.startswith("shop_buy_") or name in ("reward_minus", "reward_plus"):
        return (x, y + _dy_mid(h))
    return (x, y)


def detect_screen(arr: np.ndarray) -> str:
    """Fast pure-pixel screen classifier (< 1ms).

    Returns one of: 'hand', 'shop', 'settlement', 'unknown'.
    """
    h, w, _ = arr.shape
    if w != EXPECTED_W or not (SUPPORTED_H_RANGE[0] <= h <= SUPPORTED_H_RANGE[1]):
        return "unknown"
    db = _dy_bot(h)
    dm = _dy_mid(h)

    # 1. Hand screen: bright white cards across y=1040+db, x=520..1420.
    #    Must be vertically continuous (a single bright row can come from bright illustration
    #    art on stage-select screens at 16:9, where db=-120 lands on the character's dress)
    #    and span at least 2 card slots.
    y_card = 1040 + db

    def _white_row(y: int) -> int:
        r = arr[y, 520:1420, :]
        return int(((r[:, 0] > 210) & (r[:, 1] > 210) & (r[:, 2] > 210)).sum())

    white_hand = _white_row(y_card)
    if white_hand > 80 and _white_row(y_card - 12) > 80 and _white_row(y_card + 12) > 80:
        slots_white = 0
        for sx in SLOT_STARTS:
            seg = arr[y_card, sx : sx + SLOT_W, :]
            if int(((seg[:, 0] > 210) & (seg[:, 1] > 210) & (seg[:, 2] > 210)).sum()) > 20:
                slots_white += 1
        if slots_white >= 2:
            return "hand"

    # 2. Shop screen: bright ivory 「下一回合」 button AND bright white header text in 「桌边服务」
    next_btn = arr[1095 + db : 1150 + db, 1040:1380, :].mean()
    shop_hdr = arr[320 + dm : 370 + dm, 380:590, :]
    shop_hdr_bright = int(((shop_hdr[:, :, 0] > 210) & (shop_hdr[:, :, 1] > 210) & (shop_hdr[:, :, 2] > 210)).sum())
    if next_btn > 165 and shop_hdr_bright > 300:
        return "shop"

    # 3. Settlement / Reward "点击空白处继续" text around bottom center
    cont_band = arr[1135 + db : 1180 + db, 850:1070, :]
    cont_bright = int(((cont_band[:, :, 0] > 180) & (cont_band[:, :, 1] > 180) & (cont_band[:, :, 2] > 180)).sum())
    if cont_bright > 150 and arr[700 + dm : 900 + dm, 480:1450, :].mean() < 75:
        return "settlement"

    return "unknown"


def _detect_card_rect(arr: np.ndarray, slot: int) -> Tuple[Optional[Tuple[int, int, int, int, bool]], str]:
    """Detect card bounding box for slot 0..7. Returns (rect, status)."""
    h_img = arr.shape[0]
    db = _dy_bot(h_img)
    sx = SLOT_STARTS[slot]
    # Check card interior at y=1040+db
    row = arr[1040 + db, sx + 10 : sx + SLOT_W - 10, :]
    if ((row[:, 0] > 210) & (row[:, 1] > 210) & (row[:, 2] > 210)).sum() < 20:
        return None, "empty"

    # Check exact card top+bottom pure-white bars (completely immune to suit icons and background skin highlights!)
    def _white_frac(y_a: int, y_b: int, x_a: int, x_b: int) -> float:
        sub = arr[y_a:y_b, x_a:x_b, :]
        return float(((sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215)).mean())

    uy0, uy1 = UNRAISED_Y0 + db, UNRAISED_Y1 + db
    ry0, ry1 = RAISED_Y0 + db, RAISED_Y1 + db
    top_u = _white_frac(uy0 + 3, uy0 + 11, sx + 40, sx + 96)
    bot_u = _white_frac(uy1 - 10, uy1 - 3, sx + 12, sx + 70)
    top_r = _white_frac(ry0 + 3, ry0 + 11, sx + 40, sx + 96)
    bot_r = _white_frac(ry1 - 10, ry1 - 3, sx + 12, sx + 70)
    # Also ensure card center band has bright white edges (avoids non-hand screens)
    edge_u = _white_frac(1035 + db, 1050 + db, sx + 8, sx + 22)

    if top_r >= 0.85 and bot_r >= 0.80:
        y0, y1, raised = 900 + db, ry1, True
    elif (top_u >= 0.85 and bot_u >= 0.80 and edge_u >= 0.50) or (
        top_r < 0.45 and top_u >= 0.88 and bot_u >= 0.76 and edge_u >= 0.55
    ):
        y0, y1, raised = uy0, uy1, False
    else:
        return None, f"animating(tr={top_r:.2f},br={bot_r:.2f},tu={top_u:.2f},bu={bot_u:.2f})"
    if raised:
        # Fixed scaled geometry measured on s68.png (dx0=-7, dx1=+7, top=900+db, bot=1089+db)
        x0, x1 = sx - 7, sx + SLOT_W + 7
    else:
        x0, x1 = sx, sx + SLOT_W
    return (x0, y0, x1, y1, raised), "ok"


def _classify_suit(arr: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> Tuple[str, float]:
    w, h = x1 - x0, y1 - y0
    su = arr[y0 + int(h * 0.26) : y0 + int(h * 0.77), x0 + int(w * 0.18) : x0 + int(w * 0.82), :].astype(np.float32)
    sat = su.max(axis=2) - su.min(axis=2)
    mask = sat > 25
    if int(mask.sum()) < 100:
        return "?", 999.0
    rgb = su[mask].mean(axis=0)
    best_suit, best_dist = "?", 999.0
    for s, c in SUIT_CENTROIDS.items():
        d = float(np.linalg.norm(rgb - c))
        if d < best_dist:
            best_dist = d
            best_suit = s
    return best_suit, best_dist


def _classify_rank(arr: np.ndarray, x0: int, y0: int, x1: int, y1: int, templates: Dict[str, Tuple[np.ndarray, float]]) -> Tuple[str, float, float]:
    w, h = x1 - x0, y1 - y0
    rx0 = x0 + int(round(w * 0.04))
    rx1 = x0 + int(round(w * 0.34))
    ry0 = y0 + int(round(h * 0.01))
    ry1 = y0 + int(round(h * 0.21))
    crop = arr[ry0:ry1, rx0:rx1, :].mean(axis=2)
    mask = crop < 140
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return "?", 999.0, 0.0
    sub = crop[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    asp = sub.shape[1] / max(1, sub.shape[0])
    ink = np.clip((255.0 - sub) / 255.0, 0.0, 1.0)
    norm = np.asarray(
        Image.fromarray((ink * 255.0).astype(np.uint8)).resize((24, 28), Image.BILINEAR),
        dtype=np.float32,
    ) / 255.0

    scores = []
    for rk, (tpl, t_asp) in templates.items():
        d = float(np.abs(norm - tpl).mean()) + 0.15 * abs(asp - t_asp)
        scores.append((d, rk))
    scores.sort()
    best_d, best_rk = scores[0]
    margin = scores[1][0] - best_d if len(scores) > 1 else 1.0
    return best_rk, best_d, margin


def read_hand(arr: np.ndarray, templates: Optional[Dict[str, Tuple[np.ndarray, float]]] = None) -> Tuple[List[Card], List[str]]:
    """Read all visible cards in hand slots 0..7.

    Returns (cards, warnings). Any mid-animation slot, low rank confidence, or unknown suit
    produces an explicit warning so the live loop waits or triggers a circuit breaker.
    """
    if templates is None:
        templates = get_templates()
    cards: List[Card] = []
    warnings: List[str] = []

    for i in range(8):
        rect, status = _detect_card_rect(arr, i)
        if status == "empty":
            continue
        if status != "ok" or rect is None:
            warnings.append(f"slot{i}:{status}")
            continue
        x0, y0, x1, y1, raised = rect
        suit, suit_dist = _classify_suit(arr, x0, y0, x1, y1)
        rank, rank_dist, rank_margin = _classify_rank(arr, x0, y0, x1, y1, templates)
        if suit_dist > 28.0:
            warnings.append(f"slot{i}:suit_dist={suit_dist:.1f}")
        if rank_dist > 0.16 or rank_margin < 0.015:
            warnings.append(f"slot{i}:rank={rank}(d={rank_dist:.3f},m={rank_margin:.3f})")
        cards.append(Card(
            rank=rank,
            suit=suit,
            slot=i,
            raised=raised,
            rank_conf=max(0.0, 1.0 - rank_dist),
            suit_dist=suit_dist,
            rect=(x0, y0, x1, y1),
        ))
    return cards, warnings


def parse_shop_items(image: Image.Image, ocr, include_desc: bool = False) -> Tuple[List[ShopItem], List[str]]:
    """Parse all 4 shop items using WinRT OCR daemon on fixed title/price/desc ROIs."""
    dm = _dy_mid(image.height)
    items: List[ShopItem] = []
    warnings: List[str] = []
    for idx, (tbox0, bbox0, bcenter0) in enumerate(SHOP_SLOTS):
        tbox = (tbox0[0], tbox0[1] + dm - 5, tbox0[2] + 20, tbox0[3] + dm + 5)
        bbox = (bbox0[0], bbox0[1] + dm, bbox0[2], bbox0[3] + dm)
        bcenter = (bcenter0[0], bcenter0[1] + dm)
        dbox = (tbox0[0] + 5, tbox0[3] + dm - 2, bbox0[2] + 5, bbox0[1] + dm - 2)

        raw_name = ""
        for up, inv, auto, pd in ((3, False, False, 16), (3, True, True, 16), (4, False, False, 16)):
            t_lines = ocr.recognize_roi(image, tbox, upscale=up, invert_gray=inv, autocontrast=auto, lang="zh", pad=pd)
            cand = "".join(ln.compact for ln in t_lines)
            if cand:
                raw_name = cand
                _, is_k = match_shop_catalog(cand)
                if is_k:
                    break
        desc = ""
        if include_desc or not raw_name:
            d_lines = ocr.recognize_roi(image, dbox, upscale=3, invert_gray=False, autocontrast=False, lang="zh", pad=12)
            desc = " ".join(ln.compact for ln in d_lines)
            if not desc:
                d_lines2 = ocr.recognize_roi(image, dbox, upscale=3, invert_gray=True, autocontrast=True, lang="zh", pad=12)
                desc = " ".join(ln.compact for ln in d_lines2)
        if ("暂无道具" in raw_name) or (not raw_name and (not desc or "暂无道具" in desc)):
            # Slot is empty / already purchased
            continue
        matched_name, is_known = match_shop_catalog(raw_name, desc)
        if not raw_name and is_known:
            raw_name = matched_name

        price: Optional[int] = None
        last_btext = ""
        for lang, up, inv, auto in (
            ("zh", 4, True, True),
            ("zh", 4, False, False),
            ("en", 4, True, True),
            ("en", 3, True, True),
        ):
            b_lines = ocr.recognize_roi(image, bbox, upscale=up, invert_gray=inv, autocontrast=auto, lang=lang, pad=12)
            b_text = "".join(ln.compact for ln in b_lines)
            if b_text:
                last_btext = b_text
            # Prefer digits immediately before '| 购买' so '|' is not merged into '101'
            m = re.search(r"(\d{1,2})\s*[|｜丨/／lI]?\s*购买", b_text) or re.search(r"(\d{1,2})(?!\d)", b_text)
            if m:
                val = int(m.group(1))
                if 1 <= val <= 30:
                    price = val
                    break
        if price is None and not raw_name:
            # Empty / already-purchased slot (e.g. background icon OCRs as noise in desc box)
            continue
        if price is None:
            warnings.append(f"shop{idx}:no_price({last_btext})")
        item = ShopItem(
            index=idx,
            name=matched_name,
            raw_text=desc if include_desc and desc else raw_name,
            price=price,
            buy_center=bcenter,
            ocr_box=tbox,
            is_known=is_known,
        )
        items.append(item)
    return items, warnings


def classify_screen_rich(arr: np.ndarray, image: Image.Image, ocr, skip_pixel: bool = False) -> Tuple[str, List[object]]:
    """Extended screen classifier used by unattended campaign loop.

    Fast pixel path handles hand / shop / settlement (<1ms). When pixel path returns
    'unknown' (or skip_pixel=True, to double-check a pixel 'settlement' guess against the
    defeat-reward screen), falls back to targeted upscaled ROI OCR passes plus a full-frame
    OCR pass to identify:
      - 'reward' (获得道具 + 退出/重新挑战)
      - 'char_select' (红藤秘弈 + 挑战 + 已通关 X/8)
      - 'stage_select' (关卡选择 + 开始竞秘)
      - 'loading' (loading %)
      - 'defeat' (失败)
      - 'settlement' (点击空白处继续 / 竞秘成功)
      - 'unknown'
    """
    if not skip_pixel:
        scr = detect_screen(arr)
        if scr != "unknown":
            return scr, []

    h = image.height
    db = _dy_bot(h)

    # --- Targeted upscaled ROI passes ---
    # Full-frame OCR on 16:9 windows (1920x1117) is too small/blurry for CJK UI labels
    # (e.g. it misreads 开始竞秘 / 关卡选择), so the primary action button and the top-left
    # title are read from tight upscaled crops first.
    def _roi(box: Tuple[int, int, int, int], variants) -> List[object]:
        for inv, auto in variants:
            lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh")
            if lines:
                return list(lines)
        return []

    # Top-left title (top-anchored, identical across heights)
    title_lines = _roi((60, 68, 470, 146), ((True, True), (False, True)))
    title_txt = "".join(ln.compact for ln in title_lines)
    # Bottom-right primary action button (bottom-anchored: 开始竞秘 / 继续游戏 / 挑战)
    btn_lines = _roi((1400, 1105 + db, 1905, 1185 + db), ((False, False), (True, True)))
    btn_txt = "".join(ln.compact for ln in btn_lines)
    roi_lines: List[object] = list(title_lines) + list(btn_lines)

    if "开始竞秘" in btn_txt or "继续游戏" in btn_txt or "关卡选择" in title_txt:
        return "stage_select", roi_lines
    if "挑战" in btn_txt:
        return "char_select", roi_lines
    # Reward / defeat modal bottom buttons (退出 / 重新挑战, bottom-anchored)
    rew_lines = _roi((600, 1105 + db, 1320, 1185 + db), ((False, False), (True, True)))
    rew_txt = "".join(ln.compact for ln in rew_lines)
    if "退出" in rew_txt or "重新挑战" in rew_txt:
        # Distinguish defeat from reward via the big top banner (竞秘失败 vs 竞功). The banner is
        # top-anchored (same y at 1237 and 1117); full-frame OCR can misread 失 as 尖, so read the
        # banner ROI upscaled as well.
        banner_lines = _roi((700, 180, 1250, 270), ((False, True), (True, True)))
        banner_txt = "".join(ln.compact for ln in banner_lines)
        import tempfile
        tmp_full = os.path.join(tempfile.gettempdir(), "redvine_ocr_full.png")
        image.save(tmp_full)
        lines = ocr.recognize_path(tmp_full, lang="zh")
        joined = "".join(ln.compact for ln in lines)
        merged: List[object] = list(rew_lines) + list(banner_lines) + list(lines) + roi_lines
        if "失败" in banner_txt or "尖败" in banner_txt or "失败" in joined or "尖败" in joined:
            return "defeat", merged
        return "reward", merged

    import tempfile
    tmp_full = os.path.join(tempfile.gettempdir(), "redvine_ocr_full.png")
    image.save(tmp_full)
    lines = ocr.recognize_path(tmp_full, lang="zh")
    joined = "".join(ln.compact for ln in lines)
    if "获得道具" in joined or ("退出" in joined and "重新挑战" in joined):
        if "失败" in joined or "尖败" in joined:
            return "defeat", lines
        return "reward", lines
    if "开始竞秘" in joined or "关卡选择" in joined or "继续游戏" in joined or "当前进度" in joined:
        return "stage_select", lines
    if "已通关" in joined or "进行中" in joined or ("挑战" in joined and "红藤漫游" in joined):
        return "char_select", lines
    if (
        "点击空白处继续" in joined
        or "竞秘成功" in joined
        or "最高传闻价值" in joined
        or "红藤尽头" in joined
        or ("结算" in joined and ("胜利奖励" in joined or "回合" in joined))
    ):
        return "settlement", lines
    if "红藤秘弈" in joined and "在没有硝烟的对局中" in joined:
        return "loading", lines
    if "失败" in joined and ("退出" in joined or "重新挑战" in joined):
        return "defeat", lines
    return "unknown", lines


def find_text_center(
    lines: List[object],
    target: str,
    prefer_bottom: bool = False,
) -> Optional[Tuple[int, int]]:
    matches = [ln for ln in lines if target in getattr(ln, "compact", "")]
    if not matches:
        return None
    if prefer_bottom:
        matches.sort(key=lambda ln: getattr(ln, "y0", 0), reverse=True)
    # Exact match beats longer substring match
    matches.sort(key=lambda ln: (0 if getattr(ln, "compact", "") == target else 1, len(getattr(ln, "compact", ""))))
    return matches[0].center


def parse_preview_bar(image: Image.Image, ocr) -> Optional[Tuple[int, int]]:
    """Read (base_rumor, base_cred) from the top preview bar after cards are raised."""
    def _read_bar_num(box: Tuple[int, int, int, int]) -> Optional[int]:
        for lang, inv in (("en", False), ("zh", False), ("en", True)):
            lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=16)
            txt = "".join(ln.compact for ln in lines)
            m = re.search(r"(\d+)", txt)
            if m:
                return int(m.group(1))
        # Single isolated serif digit fallback (WinRT OCR often drops lone "1".."9"!)
        arr = np.asarray(image.crop(box))
        lum = arr.mean(axis=2)
        sat = arr.max(axis=2) - arr.min(axis=2)
        mask = (lum > 180) & (sat < 55)
        ys, xs = np.where(mask)
        if len(xs) >= 30:
            sub = mask[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1].astype(np.float32)
            asp = sub.shape[1] / max(1, sub.shape[0])
            if 0.3 <= asp <= 1.0:
                norm = np.asarray(
                    Image.fromarray((sub * 255.0).astype(np.uint8)).resize((24, 28), Image.BILINEAR),
                    dtype=np.float32,
                ) / 255.0
                tpls = get_templates()
                best_d, best_rk = 999.0, None
                for rk in ("2", "3", "4", "5", "6", "7", "8", "9"):
                    if rk not in tpls:
                        continue
                    tpl, t_asp = tpls[rk]
                    d = float(np.abs(norm - tpl).mean()) + 0.15 * abs(asp - t_asp)
                    if d < best_d:
                        best_d, best_rk = d, rk
                if best_rk is not None and best_d < 0.25:
                    return int(best_rk)
        return None

    rumor = _read_bar_num((755, 162, 920, 205))
    cred = _read_bar_num((1020, 164, 1140, 202))
    if rumor is not None and cred is not None:
        return (rumor, cred)
    return None


def parse_stamina(image: Image.Image, ocr, screen: str) -> Optional[Tuple[int, int]]:
    """Read (current_stamina, max_stamina) from top-right stamina counter."""
    # Single wide top-right band covers char_select, stage_select (shifted left of back arrow), and reward screens
    box = (1480, 65, 1890, 128)
    for lang, inv in (("en", False), ("en", True), ("zh", False)):
        lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=12)
        txt = "".join(ln.compact for ln in lines)
        m = re.search(r"(\d+)\s*/\s*(\d+)", txt)
        if m:
            cur, mx = int(m.group(1)), int(m.group(2))
            if 0 <= cur <= 500 and mx in (240, 300, 360):
                return (cur, mx)
    return None


def parse_cleared_progress(lines: List[object]) -> Optional[Tuple[int, int]]:
    for ln in lines:
        m = re.search(r"已通关(\d+)/(\d+)", getattr(ln, "compact", ""))
        if m:
            return (int(m.group(1)), int(m.group(2)))
    return None


def _read_single_digit(image: Image.Image, box: Tuple[int, int, int, int]) -> Optional[int]:
    """Template-match a lone bright digit (WinRT OCR drops isolated single digits like '5'/'9'/'7')."""
    arr = np.asarray(image.crop(box))
    lum = arr.mean(axis=2)
    sat = arr.max(axis=2) - arr.min(axis=2)
    mask = (lum > 140) & (sat < 80)
    ys, xs = np.where(mask)
    if len(xs) < 20:
        return None
    sub = mask[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1].astype(np.float32)
    sh, sw = sub.shape
    asp = sw / max(1, sh)
    # Very narrow vertical stroke in the single-digit clue box is '1'
    if sh >= 10 and 0.14 <= asp <= 0.34 and sub.mean() >= 0.32:
        return 1
    if not (0.3 <= asp <= 1.05):
        return None
    norm = np.asarray(
        Image.fromarray((sub * 255.0).astype(np.uint8)).resize((24, 28), Image.BILINEAR),
        dtype=np.float32,
    ) / 255.0
    tpls = get_templates()
    scores: List[Tuple[float, str]] = []
    for rk in ("2", "3", "4", "5", "6", "7", "8", "9"):
        if rk not in tpls:
            continue
        tpl, t_asp = tpls[rk]
        d = float(np.abs(norm - tpl).mean()) + 0.15 * abs(asp - t_asp)
        scores.append((d, rk))
    if not scores:
        return None
    scores.sort()
    best_d, best_rk = scores[0]
    margin = scores[1][0] - best_d if len(scores) > 1 else 1.0
    # HUD serif digits (e.g. '5' d=0.267, m=0.017) sit slightly further from card rank templates than '9' (0.185)
    if best_d < 0.30 and margin >= 0.015:
        return int(best_rk)
    # Check ring-shaped '0' (hollow center, relatively high border ink) when templates don't match strongly
    if 0.55 <= asp <= 0.90 and sh >= 10 and sw >= 6:
        cy0, cy1 = sh // 3, (2 * sh) // 3
        cx0, cx1 = sw // 3, (2 * sw) // 3
        inner_ink = float(sub[cy0:cy1, cx0:cx1].mean())
        if inner_ink < 0.15 and float(sub.mean()) >= 0.35 and best_d >= 0.25:
            return 0
    return None


def parse_hud_numbers(image: Image.Image, screen: str, ocr) -> Dict[str, Optional[int]]:
    """Read key numeric HUD values using dual-language WinRT OCR (en for digits, zh for labels)."""
    db = _dy_bot(image.height)
    dm = _dy_mid(image.height)
    out: Dict[str, Optional[int]] = {}

    def _read_int(box: Tuple[int, int, int, int]) -> Optional[int]:
        # Try en-US first (avoids zh-Hans-CN misreading '15' as '巧'!), with white padding for single digits.
        # Collect all variants and take a majority vote: a single noisy variant can prepend/garble digits
        # (observed: our_score '480' read as '1480' -> phantom lethal), so never trust one variant alone.
        vals: List[Tuple[str, bool, int]] = []
        for lang, inv in (("en", True), ("en", False), ("zh", True), ("zh", False)):
            lines = ocr.recognize_roi(image, box, upscale=4, invert_gray=inv, autocontrast=inv, lang=lang, pad=16)
            txt = "".join(ln.compact for ln in lines)
            m = re.search(r"(\d+)", txt)
            if m:
                vals.append((lang, inv, int(m.group(1))))
        if not vals:
            return None
        counts = Counter(v[2] for v in vals)
        best, cnt = counts.most_common(1)[0]
        if cnt >= 2 or len(vals) == 1:
            return best
        # No consensus: prefer the zh/no-invert read (label-aware, e.g. "我方：480")
        for lang, inv, v in vals:
            if lang == "zh" and not inv:
                return v
        return best

    def _read_insiders(box: Tuple[int, int, int, int]) -> Tuple[Optional[int], Optional[int]]:
        for up, inv, auto in ((3, True, True), (2, False, False), (3, False, True)):
            lines = ocr.recognize_roi(image, box, upscale=up, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
            txt = "".join(ln.compact for ln in lines)
            m = re.search(r"(\d+)\s*/\s*(\d+)", txt)
            if m:
                cur_i, max_i = int(m.group(1)), int(m.group(2))
                if 0 <= cur_i <= 10 and 4 <= max_i <= 10:
                    return cur_i, max_i
        return None, None

    def _read_clues(box: Tuple[int, int, int, int]) -> Optional[int]:
        val = _read_int(box)
        if val is not None:
            return val
        return _read_single_digit(image, box)

    if screen == "hand":
        for key in ("our_score", "opp_score"):
            out[key] = _read_int(HUD_ROIS[key])
        # A real round target is always >= 100 (OCR reading 0 on 5-digit boss targets caused single-card 散证 throws)
        if out.get("opp_score") is not None and int(out["opp_score"]) < 100:
            out["opp_score"] = None
        out["clues_num"] = _read_clues(HUD_ROIS["clues_num_hand"])

        # Play button reads "出牌(4)" — use zh-Hans-CN and match digits inside parens (avoids en-US reading "出" as "11"!)
        # invert+autocontrast occasionally returns nothing on 16:9 frames, so try several preprocessing variants.
        pbox = HUD_ROIS["play_btn"]
        pbox = (pbox[0], pbox[1] + db, pbox[2], pbox[3] + db)
        out["play_btn"] = None
        for inv, auto in ((True, True), (True, False), (False, True), (False, False)):
            pl_lines = ocr.recognize_roi(image, pbox, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
            pl_txt = "".join(ln.compact for ln in pl_lines)
            pm = re.search(r"[（(](\d+)[）)]", pl_txt) or re.search(r"(\d+)\s*[）)]?$", pl_txt)
            if pm:
                out["play_btn"] = int(pm.group(1))
                break

        # Discard button reads "弃牌(3)" (dark button: invert is required)
        dbox = HUD_ROIS["disc_btn"]
        dbox = (dbox[0], dbox[1] + db, dbox[2], dbox[3] + db)
        out["discard_btn"] = None
        for inv, auto in ((True, True), (True, False), (False, True), (False, False)):
            dl_lines = ocr.recognize_roi(image, dbox, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
            dl_txt = "".join(ln.compact for ln in dl_lines)
            dm_ = re.search(r"[（(](\d+)[）)]", dl_txt) or re.search(r"(\d+)\s*[）)]?$", dl_txt)
            if dm_:
                out["discard_btn"] = int(dm_.group(1))
                break

        # Round x/y
        lines = ocr.recognize_roi(image, HUD_ROIS["round_hdr"], upscale=3, invert_gray=True, autocontrast=True, lang="zh")
        txt = "".join(ln.compact for ln in lines)
        m = re.search(r"(\d+)/(\d+)", txt)
        out["round"] = int(m.group(1)) if m else None
        out["round_total"] = int(m.group(2)) if m else None

        # Insiders (cur / max)
        ins_c, ins_m = _read_insiders(HUD_ROIS["insiders_hand"])
        out["insiders"] = ins_c
        out["insiders_max"] = ins_m
    elif screen == "shop":
        out["clues_num"] = _read_clues(HUD_ROIS["clues_num_shop"])

        sbox = HUD_ROIS["insiders_shop"]
        sbox = (sbox[0], sbox[1] + dm, sbox[2], sbox[3] + dm)
        ins_c, ins_m = _read_insiders(sbox)
        out["insiders"] = ins_c
        out["insiders_max"] = ins_m
    return out

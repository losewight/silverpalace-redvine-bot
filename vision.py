from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from coords import (
    BLACKLIST_RECTS,
    CARD_INTERIOR_Y,
    CLIENT_H,
    CLIENT_W,
    HUD_ROIS,
    RAISED_TOP_Y,
    RAISED_Y0,
    RAISED_Y1,
    SHOP_SLOTS,
    SLOT_STARTS,
    SLOT_W,
    SUPPORTED_CLIENT_H_RANGE,
    UI_POINTS,
    UNRAISED_Y0,
    UNRAISED_Y1,
    dy_bot,
    dy_mid,
    shift_box,
    slot_click_point,
    to_client_frame,
    ui_point,
)
from models import Card, ShopItem

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RESOURCE_DIR = str(getattr(sys, "_MEIPASS", SCRIPT_DIR)) if getattr(sys, "frozen", False) else SCRIPT_DIR
TEMPLATE_DIR = os.path.join(_RESOURCE_DIR, "templates")

# Backward-compatible aliases (canonical space is 1920x1080 client area)
EXPECTED_W = CLIENT_W
EXPECTED_H = CLIENT_H
SUPPORTED_H_RANGE = SUPPORTED_CLIENT_H_RANGE

# Verified suit RGB centroids across 266 unraised cards (zero overlap, std < 4.3)
SUIT_CENTROIDS: Dict[str, np.ndarray] = {
    "R": np.array([146.3, 80.1, 83.2], dtype=np.float32),   # 蔷薇 Rose (dark red)
    "S": np.array([69.2, 86.2, 121.2], dtype=np.float32),   # 雪花 Snowflake (dark blue)
    "F": np.array([98.5, 136.0, 126.0], dtype=np.float32),  # 羽毛 Feather (teal)
    "M": np.array([210.5, 180.5, 108.5], dtype=np.float32), # 月牙 Moon (gold)
}

# Known shop items catalog (priority order, higher = buy first; auto=False = interactive/untested).
SHOP_CATALOG: Dict[str, Dict[str, object]] = {
    "孪生之冠": {"kind": "insider", "priority": 100, "auto": True},
    "亲与爱":   {"kind": "insider", "priority": 97,  "auto": True},  # 同族 x2 可信度
    "顺与从":   {"kind": "insider", "priority": 96,  "auto": True},  # 连环 x3 可信度
    "最后一战": {"kind": "insider", "priority": 96,  "auto": True},  # 每回合最后一次出牌 x3 可信度
    "苦修":     {"kind": "insider", "priority": 96,  "auto": True},  # 至高：回合结束剩余弃牌>=3 永久 x0.3 可信度（06 库拉蒂实测）
    "同谋":     {"kind": "insider", "priority": 95,  "auto": True},
    "同盟":     {"kind": "insider", "priority": 95,  "auto": True},  # 月牙=蔷薇、雪花=羽毛
    "加冕":     {"kind": "insider", "priority": 92,  "auto": True},  # 计分时 K 与 Q x2 可信度
    "互斥集":   {"kind": "insider", "priority": 88,  "auto": True},
    "默契之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 双发/三二互证 +60 传闻
    "镜中之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 双发/三二互证 +10 可信度
    "同乐之冠": {"kind": "insider", "priority": 85,  "auto": True},  # 同族 +10 可信度
    "众者之冠": {"kind": "insider", "priority": 84,  "auto": True},  # 三条 +12 可信度
    "孤行之冠": {"kind": "insider", "priority": 84,  "auto": True},  # 未计分牌永久 +4 可信度（初始 +5）
    "流淌之冠": {"kind": "insider", "priority": 82,  "auto": True},  # 连环 +12 可信度
    "双射之冠": {"kind": "insider", "priority": 82,  "auto": True},  # 成对成长 +8 可信度
    "血亲之冠": {"kind": "insider", "priority": 80,  "auto": True},
    "首秀":     {"kind": "insider", "priority": 80,  "auto": True},  # 计分时人物传闻 +6 可信度
    "挑剔":     {"kind": "insider", "priority": 78,  "auto": True},  # 弃牌次数 +1
    "弃子之冠": {"kind": "insider", "priority": 78,  "auto": True},  # 每张不计分牌 +20 传闻
    "群像":     {"kind": "insider", "priority": 78,  "auto": True},  # 所有传闻均视为人物传闻
    "特权":     {"kind": "insider", "priority": 78,  "auto": True},  # 手牌上限 +1
    "偏爱之冠": {"kind": "insider", "priority": 76,  "auto": True},  # 每打出4次双发类型升1级
    "辐射":     {"kind": "insider", "priority": 76,  "auto": True},  # 每张打出牌均计分
    "上流阶层": {"kind": "insider", "priority": 74,  "auto": True},  # 人物传闻 +30 传闻
    "节俭":     {"kind": "insider", "priority": 74,  "auto": True},  # 每有 1 次剩余弃牌次数 +25 传闻（06 库拉蒂 9/9 实测）
    "储君之冠": {"kind": "insider", "priority": 76,  "auto": True},  # 每张未强化传闻 +3 传闻 +2 可信度
    "奇数至上": {"kind": "insider", "priority": 76,  "auto": True},  # 奇数传闻(A,9,7,5,3)额外触发1次
    "偶数至上": {"kind": "insider", "priority": 74,  "auto": True},  # 偶数传闻(10,8,6,4,2)额外触发1次
    "溢流":     {"kind": "economy", "priority": 0,   "auto": False},  # 实测 15:20:50 扣 4 后未即时翻倍，暂停自动购买待核实
    "琥珀拉格": {"kind": "lager",   "priority": 75,  "auto": True, "upgrade": ("成对", 15, 2)},
    "双料拉格": {"kind": "lager",   "priority": 74,  "auto": True, "upgrade": ("双发", 20, 2)},
    "同心拉格": {"kind": "lager",   "priority": 72,  "auto": True, "upgrade": ("同族", 15, 3)},
    "三位之冠": {"kind": "insider", "priority": 72,  "auto": True},  # 包含三方类型 +80 传闻
    "节律之冠": {"kind": "insider", "priority": 72,  "auto": True},  # 连环成长 +15 传闻
    "三花拉格": {"kind": "lager",   "priority": 70,  "auto": True, "upgrade": ("三条", 20, 2)},
    "安可":     {"kind": "insider", "priority": 70,  "auto": True},  # 人物传闻额外触发 1 次
    # OCR garble alias: resolved by description text at buy time.
    "过花拉粕": {"kind": "lager",   "priority": 70,  "auto": True, "upgrade": None},
    "公信之冠": {"kind": "insider", "priority": 68,  "auto": True},  # 牌型等级总和 x2 加至可信度
    "幸运之冠": {"kind": "insider", "priority": 68,  "auto": True},  # 25% 概率提升打出牌型等级
    "双子之冠": {"kind": "insider", "priority": 66,  "auto": True},  # +8 可信度
    "高等教育": {"kind": "insider", "priority": 65,  "auto": True},  # 打出牌型每1级 +15 传闻
    "穷途之冠": {"kind": "insider", "priority": 64,  "auto": True},  # 剩余弃牌>=2 时 +15 可信度
    "职业酒客": {"kind": "insider", "priority": 62,  "auto": True},  # 饮用拉格回合末产线索
    "二进之冠": {"kind": "insider", "priority": 62,  "auto": True},  # 仅2张计分时 +15 可信度
    "五月拉格": {"kind": "lager",   "priority": 60,  "auto": True, "upgrade": ("连环", 30, 3)},
    "五目拉":   {"kind": "lager",   "priority": 60,  "auto": True, "upgrade": ("连环", 30, 3)},
    "白银生长": {"kind": "insider", "priority": 60, "auto": True},
    "承继之冠": {"kind": "insider", "priority": 60,  "auto": True},
    "霜雪之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 雪花花色 +3 可信度
    "长风之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 羽毛花色 +3 可信度
    "血蔷之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 蔷薇花色 +3 可信度
    "金月之冠": {"kind": "insider", "priority": 58,  "auto": True},  # 月牙花色 +3 可信度
    "奇巧之冠": {"kind": "insider", "priority": 55,  "auto": True},  # 奇数传闻 +31 传闻
    "偶合之冠": {"kind": "insider", "priority": 55,  "auto": True},  # 偶数传闻 +4 可信度
    "饱和集":   {"kind": "insider", "priority": 55,  "auto": True},  # 5张均计分 +4 可信度
    "烟熏拉格": {"kind": "lager",   "priority": 52,  "auto": True, "upgrade": ("三二互证", 25, 3)},
    "四彩拉格": {"kind": "lager",   "priority": 50,  "auto": True, "upgrade": ("四条", 40, 4)},
    "完美拉格": {"kind": "lager",   "priority": 45,  "auto": True, "upgrade": ("同花顺", 40, 5)},
    "孤独拉格": {"kind": "lager",   "priority": 40,  "auto": True, "upgrade": ("散证", 10, 2)},
    # Untested / interactive card-selection items
    "威慑":     {"kind": "select",  "priority": 0,   "auto": False},
    "取悦":     {"kind": "select",  "priority": 0,   "auto": False},
    "矫饰":     {"kind": "select",  "priority": 0,   "auto": False},
    "结晶":     {"kind": "select",  "priority": 0,   "auto": False},
    "嬗变":     {"kind": "select",  "priority": 0,   "auto": False},
    "赋权":     {"kind": "select",  "priority": 0,   "auto": False},
    "机遇":     {"kind": "select",  "priority": 0,   "auto": False},
    "衰变":     {"kind": "select",  "priority": 0,   "auto": False},  # 摧毁最多2张选定传闻
    "枷锁":     {"kind": "select",  "priority": 0,   "auto": False},  # 挟持印记：回合结束留手牌 +3 线索
    "炼金":     {"kind": "select",  "priority": 0,   "auto": False},  # 形变印记：任意花色
    "振翅":     {"kind": "select",  "priority": 0,   "auto": False},  # 最多3张转羽毛
    "趋光":     {"kind": "select",  "priority": 0,   "auto": False},  # 最多3张转月牙
    "生息":     {"kind": "select",  "priority": 0,   "auto": False},  # 最多3张转蔷薇
    "献礼":     {"kind": "select",  "priority": 0,   "auto": False},  # 献身印记：x2可信度，打出25%概率摧毁
    "强盗":     {"kind": "insider", "priority": 0,   "auto": False},  # 摧毁成长，自动不买衰变故跳过
    "刺客":     {"kind": "insider", "priority": 0,   "auto": False},  # 当前牌组每比完整牌组少1张 +10可信度（未自动摧毁牌）
    "蛰伏者":   {"kind": "insider", "priority": 0,   "auto": False},  # 牌组每有2张印记传闻 x0.15可信度（未自动贴印记）
    "跳跃":     {"kind": "insider", "priority": 0,   "auto": False},  # 连环可相隔一个点数，待 solver 支持
    "熄迹":     {"kind": "select",  "priority": 0,   "auto": False},  # 蛰伏印记：留手牌 x1.5 可信度
    "升格":     {"kind": "select",  "priority": 0,   "auto": False},  # 劫夺印记：+30 传闻
    "混沌召唤": {"kind": "insider", "priority": 0,   "auto": False},  # 塞混沌牌会稀释牌组
    "混沌之冠": {"kind": "insider", "priority": 0,   "auto": False},  # 牌组中每有1张混沌印记传闻 +25传闻（未自动拿混沌牌）
    "奸细":     {"kind": "insider", "priority": 0,   "auto": False},  # 每摧毁一张人物传闻 x0.3可信度（需配合摧毁牌组）
    "背叛者":   {"kind": "insider", "priority": 0,   "auto": False},
}

_GENERIC_SUFFIX_WORDS = frozenset({"之冠", "拉格", "拉粕", "传闻", "印记", "效果", "类型", "普通", "等级"})
_SHOP_ALIASES: Dict[str, str] = {
    "五目拉": "五月拉格",
    "众之冠": "众者之冠",
    "尾之冠": "衔尾之冠",
    "李生之冠": "孪生之冠",
    "，奇数至上": "奇数至上",
    "强盜": "强盗",
    "「强盗": "强盗",
    "首秀：宀，乛": "首秀",
    "!最后一战": "最后一战",
    "，幸运之冠": "幸运之冠",
    "上流阶层i：宀，乛": "上流阶层",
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
    ("转换为蔷薇", "生息"),
    ("剩余弃牌次数大于等于3", "苦修"),
    ("获得x0.3可信度", "苦修"),
    ("每有1次剩余弃牌", "节俭"),
    ("每比完整牌组少1张", "刺客"),
    ("每有2张印记传闻", "蛰伏者"),
    ("混沌印记传闻", "混沌之冠"),
    ("每摧毁一张人物传闻", "奸细"),
    ("连环类型x3可信度", "顺与从"),
    ("连环类型十12可信度", "流淌之冠"),
    ("连环类型+12可信度", "流淌之冠"),
    ("同族类型十10可信度", "同乐之冠"),
    ("同族类型+10可信度", "同乐之冠"),
    ("双发类型十10可信度", "镜中之冠"),
    ("双发类型+10可信度", "镜中之冠"),
    ("双发类型十60传闻", "默契之冠"),
    ("双发类型+60传闻", "默契之冠"),
    ("三方类型十12可信度", "众者之冠"),
    ("三方类型+12可信度", "众者之冠"),
    ("给予x2可", "亲与爱"),
    ("给予2可", "亲与爱"),
    ("包含三方类型", "三位之冠"),
    ("未强化的传闻", "储君之冠"),
    ("人物传闻将额外触发1次", "安可"),
    ("弃牌次数+1", "挑剔"),
    ("弃牌次数十1", "挑剔"),
    ("每有1级", "高等教育"),
    ("蔷薇花色传闻", "血蔷之冠"),
    ("月牙花色传闻", "金月之冠"),
    ("K与Q", "加冕"),
    ("秘密线索数量加倍", "溢流"),
    ("最后一次出牌", "最后一战"),
    ("视为同一花色", "同盟"),
    ("月牙和口硭", "同盟"),
    ("双发类型传闻", "偏爱之冠"),
    ("出4次双发", "偏爱之冠"),
    ("不计分的传闻", "弃子之冠"),
    ("1弓不讠", "弃子之冠"),
    ("未被计分的传闻", "孤行之冠"),
    ("每丁13被讠", "孤行之冠"),
    ("都会被计分", "辐射"),
    ("专闻都被计", "辐射"),
    ("人物传闻+30传闻", "上流阶层"),
    ("人物传闻十30传闻", "上流阶层"),
    ("均视为人物传闻", "群像"),
    ("手牌上限+1", "特权"),
    ("手牌上限十1", "特权"),
    ("饮用过1瓶拉格", "职业酒客"),
    ("提升打出的传闻类型等级", "幸运之冠"),
    ("升打出的传闻类型等级", "幸运之冠"),
)


def _is_ppocr(ocr) -> bool:
    return getattr(ocr, "name", "") == "ppocrv6"


def _ocr_full_image(ocr, image: Image.Image, lang: str = "zh") -> List[object]:
    if hasattr(ocr, "recognize_image"):
        return ocr.recognize_image(image, lang=lang)
    import tempfile
    tmp_full = os.path.join(tempfile.gettempdir(), "redvine_ocr_full.png")
    image.save(tmp_full)
    return ocr.recognize_path(tmp_full, lang=lang)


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
    if "宿命" in desc:
        out["fated"] = True
    return out


def match_shop_catalog(raw_name: str, desc: str = "") -> Tuple[str, bool]:
    """Safely match an OCR'd shop title (and optional description) to SHOP_CATALOG."""
    cleaned = re.sub(r"^[，,。!！「『【\s]+|[上～．《人丿亠廴宀，,。!！？」』】\s]+$", "", raw_name or "").strip()
    if raw_name and "至上" in raw_name and not cleaned.endswith("至上"):
        cleaned = re.sub(r"(至上).*$", r"\1", raw_name.strip())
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
    containing = [k for k in SHOP_CATALOG if k in cleaned]
    if containing:
        containing.sort(key=len, reverse=True)
        best = containing[0]
        return (_SHOP_ALIASES.get(best, best), True)
    if len(cleaned) >= 3 and cleaned not in _GENERIC_SUFFIX_WORDS:
        hits = [k for k in SHOP_CATALOG if cleaned in k]
        if len(hits) == 1:
            return hits[0], True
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


def detect_screen(arr: np.ndarray) -> str:
    """Fast pure-pixel screen classifier (< 1ms) in canonical 1920x1080 client-area space."""
    arr, _, _ = to_client_frame(arr)
    h, w, _ = arr.shape
    if w != CLIENT_W or not (SUPPORTED_CLIENT_H_RANGE[0] <= h <= SUPPORTED_CLIENT_H_RANGE[1]):
        return "unknown"
    db = dy_bot(h)
    dm = dy_mid(h)

    y_card = CARD_INTERIOR_Y + db

    def _white_row(y: int) -> int:
        r = arr[y, 520:1420, :]
        return int(((r[:, 0] > 210) & (r[:, 1] > 210) & (r[:, 2] > 210)).sum())

    if _white_row(y_card) > 80 and _white_row(y_card - 12) > 80 and _white_row(y_card + 12) > 80:
        slots_white = 0
        for sx in SLOT_STARTS:
            seg = arr[y_card, sx : sx + SLOT_W, :]
            if int(((seg[:, 0] > 210) & (seg[:, 1] > 210) & (seg[:, 2] > 210)).sum()) > 20:
                slots_white += 1
        if slots_white >= 2:
            return "hand"

    next_btn = arr[938 + db : 993 + db, 1040:1380, :].mean()
    shop_hdr = arr[223 + dm : 273 + dm, 380:590, :]
    shop_hdr_bright = int(((shop_hdr[:, :, 0] > 210) & (shop_hdr[:, :, 1] > 210) & (shop_hdr[:, :, 2] > 210)).sum())
    if next_btn > 165 and shop_hdr_bright > 300:
        return "shop"

    cont_band = arr[978 + db : 1023 + db, 850:1070, :]
    cont_bright = int(((cont_band[:, :, 0] > 180) & (cont_band[:, :, 1] > 180) & (cont_band[:, :, 2] > 180)).sum())
    if cont_bright > 150 and arr[603 + dm : 803 + dm, 480:1450, :].mean() < 75:
        return "settlement"

    return "unknown"


def _detect_card_rect(arr: np.ndarray, slot: int) -> Tuple[Optional[Tuple[int, int, int, int, bool]], str]:
    h_img = arr.shape[0]
    db = dy_bot(h_img)
    sx = SLOT_STARTS[slot]
    row = arr[CARD_INTERIOR_Y + db, sx + 10 : sx + SLOT_W - 10, :]
    if ((row[:, 0] > 210) & (row[:, 1] > 210) & (row[:, 2] > 210)).sum() < 20:
        return None, "empty"

    def _white_frac(y_a: int, y_b: int, x_a: int, x_b: int) -> float:
        sub = arr[y_a:y_b, x_a:x_b, :]
        return float(((sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215)).mean())

    def _pure_white_frac(y_a: int, y_b: int, x_a: int, x_b: int) -> float:
        sub = arr[y_a:y_b, x_a:x_b, :].astype(np.int16)
        sat = sub.max(axis=2) - sub.min(axis=2)
        return float(((sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215) & (sat < 22)).mean())

    uy0, uy1 = UNRAISED_Y0 + db, UNRAISED_Y1 + db
    ry0, ry1 = RAISED_Y0 + db, RAISED_Y1 + db
    top_u = _white_frac(uy0 + 3, uy0 + 11, sx + 40, sx + 96)
    bot_u = _white_frac(uy1 - 10, uy1 - 3, sx + 12, sx + 70)
    top_r = _pure_white_frac(ry0 + 3, ry0 + 11, sx + 40, sx + 96)
    bot_r = _white_frac(ry1 - 10, ry1 - 3, sx + 12, sx + 70)
    # Raised cards lift to y=932 leaving dark wood below; unraised cards stay solid white at y=945..970.
    bot_deep = _pure_white_frac(945 + db, 970 + db, sx + 12, sx + SLOT_W - 12)
    edge_u = _white_frac(878 + db, 893 + db, sx + 8, sx + 22)

    if top_r >= 0.72 and bot_r >= 0.78 and bot_deep < 0.30:
        y0, y1, raised = RAISED_TOP_Y + db, ry1, True
    elif (top_u >= 0.85 and bot_u >= 0.80 and edge_u >= 0.50 and bot_deep >= 0.60) or (
        top_r < 0.45 and top_u >= 0.88 and bot_u >= 0.76 and edge_u >= 0.55 and bot_deep >= 0.60
    ):
        y0, y1, raised = uy0, uy1, False
    else:
        return None, f"animating(tr={top_r:.2f},br={bot_r:.2f},tu={top_u:.2f},bu={bot_u:.2f},bd={bot_deep:.2f})"
    x0, x1 = (sx - 7, sx + SLOT_W + 7) if raised else (sx, sx + SLOT_W)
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


def detect_hand_slots(arr: np.ndarray) -> List[Tuple[int, int]]:
    """Dynamically locate visible (x0, x1) card strips for any hand size (e.g. 8, 9, 10, 11 cards).

    Handles both unraised cards (y=805..974) and raised cards (y=753..932) via sharp left-border
    shadow seams (dark border -> bright white interior across >=45% of card height).
    """
    h = arr.shape[0]
    db = dy_bot(h)
    x_min, x_max = 450, 1500
    g_u = arr[812 + db : 965 + db, x_min:x_max, :].mean(axis=2)
    g_r = arr[760 + db : 922 + db, x_min:x_max, :].mean(axis=2)
    white_u = (arr[820 + db : 920 + db, x_min:x_max, :] > 205).all(axis=2).mean(axis=0)
    white_r = (arr[768 + db : 868 + db, x_min:x_max, :] > 205).all(axis=2).mean(axis=0)
    xs = np.where((white_u > 0.5) | (white_r > 0.5))[0] + x_min
    if len(xs) == 0:
        return []
    x_l, x_r = int(xs[0]), int(xs[-1])
    if x_r - x_l < 50:
        return []
    score_u = ((g_u[:, :-4] < g_u[:, 4:] - 12) & (g_u[:, 4:] > 210)).mean(axis=0)
    score_r = ((g_r[:, :-4] < g_r[:, 4:] - 12) & (g_r[:, 4:] > 210)).mean(axis=0)
    comb_s = np.maximum(score_u, score_r)
    peaks: List[int] = []
    lo = max(0, x_l + 40 - x_min)
    hi = min(len(comb_s), x_r - 40 - x_min)
    for i in range(lo, hi):
        v = float(comb_s[i])
        if v >= 0.45 and v == float(comb_s[max(0, i - 12) : min(len(comb_s), i + 13)].max()):
            px = x_min + i
            if not peaks or px - peaks[-1] >= 40:
                peaks.append(px)
            elif v > float(comb_s[peaks[-1] - x_min]):
                peaks[-1] = px
    edges = [x_l] + [p - 1 for p in peaks] + [x_r]
    return [(a, b) for a, b in zip(edges[:-1], edges[1:]) if b - a >= 50]


def _detect_card_rect_span(arr: np.ndarray, sx: int, ex: int) -> Tuple[Optional[Tuple[int, int, int, int, bool]], str]:
    h_img = arr.shape[0]
    db = dy_bot(h_img)
    vw = ex - sx
    if vw < 50:
        return None, "empty"

    def _white_frac(y_a: int, y_b: int, x_a: int, x_b: int) -> float:
        sub = arr[y_a:y_b, x_a:x_b, :]
        if sub.size == 0:
            return 0.0
        return float(((sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215)).mean())

    def _pure_white_frac(y_a: int, y_b: int, x_a: int, x_b: int) -> float:
        sub = arr[y_a:y_b, x_a:x_b, :].astype(np.int16)
        if sub.size == 0:
            return 0.0
        sat = sub.max(axis=2) - sub.min(axis=2)
        return float(((sub[:, :, 0] > 215) & (sub[:, :, 1] > 215) & (sub[:, :, 2] > 215) & (sat < 22)).mean())

    uy0, uy1 = UNRAISED_Y0 + db, UNRAISED_Y1 + db
    ry0, ry1 = RAISED_Y0 + db, RAISED_Y1 + db
    tx_a = sx + min(32, vw // 4)
    tx_b = sx + min(80, max(tx_a - sx + 8, vw - 10))
    bx_a = sx + 10
    bx_b = max(bx_a + 8, ex - 10)
    top_u = _white_frac(uy0 + 3, uy0 + 11, tx_a, tx_b)
    bot_u = _white_frac(uy1 - 10, uy1 - 3, bx_a, bx_b)
    top_r = _pure_white_frac(ry0 + 3, ry0 + 11, tx_a, tx_b)
    bot_r = _white_frac(ry1 - 10, ry1 - 3, bx_a, bx_b)
    bot_deep = _pure_white_frac(945 + db, 970 + db, bx_a, bx_b)

    if top_r >= 0.72 and bot_r >= 0.78 and bot_deep < 0.30:
        y0, y1, raised = RAISED_TOP_Y + db, ry1, True
    elif (top_u >= 0.85 and bot_u >= 0.80 and bot_deep >= 0.60) or (
        top_r < 0.45 and top_u >= 0.85 and bot_u >= 0.76 and bot_deep >= 0.60
    ):
        y0, y1, raised = uy0, uy1, False
    else:
        return None, f"animating(tr={top_r:.2f},br={bot_r:.2f},tu={top_u:.2f},bu={bot_u:.2f},bd={bot_deep:.2f})"
    return (sx, y0, ex, y1, raised), "ok"


def read_hand(arr: np.ndarray, templates: Optional[Dict[str, Tuple[np.ndarray, float]]] = None) -> Tuple[List[Card], List[str]]:
    arr, _, _ = to_client_frame(arr)
    if templates is None:
        templates = get_templates()
    cards: List[Card] = []
    warnings: List[str] = []

    spans = detect_hand_slots(arr)
    if spans:
        for i, (sx, ex) in enumerate(spans):
            rect, status = _detect_card_rect_span(arr, sx, ex)
            if status == "empty":
                continue
            if status != "ok" or rect is None:
                warnings.append(f"slot{i}:{status}")
                continue
            x0, y0, x1, y1, raised = rect
            suit, suit_dist = _classify_suit(arr, x0, y0, x1, y1)
            # Card graphic keeps ~110px natural width even when overlapped by its right neighbor.
            rank, rank_dist, rank_margin = _classify_rank(arr, x0, y0, x0 + max(x1 - x0, 108), y1, templates)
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
    """Parse all 4 shop items in client-area space (fast PP-OCRv6 path + WinRT fallback)."""
    _, image, _ = to_client_frame(np.asarray(image), image)
    dm = dy_mid(image.height)
    ppocr = _is_ppocr(ocr)
    items: List[ShopItem] = []
    warnings: List[str] = []

    for idx, (tbox0, bbox0, bcenter0) in enumerate(SHOP_SLOTS):
        tbox = shift_box(tbox0, dm)
        bbox = shift_box(bbox0, dm)
        bcenter = (bcenter0[0], bcenter0[1] + dm)
        dbox = (tbox0[0] + 5, tbox0[3] + dm - 2, bbox0[2] + 5, bbox0[1] + dm - 2)

        raw_name = ""
        if ppocr:
            t_lines = ocr.recognize_roi(image, tbox, upscale=2, pad=4, det=True)
            raw_name = "".join(ln.compact for ln in t_lines)
            if not raw_name:
                t_lines2 = ocr.recognize_roi(image, (tbox[0], tbox[1] - 4, tbox[2] + 20, tbox[3] + 4), upscale=2, pad=6, det=True)
                raw_name = "".join(ln.compact for ln in t_lines2)
        else:
            tbox_w = (tbox[0], tbox[1] - 5, tbox[2] + 20, tbox[3] + 5)
            for up, inv, auto, pd in ((3, False, False, 16), (3, True, True, 16), (4, False, False, 16)):
                t_lines = ocr.recognize_roi(image, tbox_w, upscale=up, invert_gray=inv, autocontrast=auto, lang="zh", pad=pd)
                cand = "".join(ln.compact for ln in t_lines)
                if cand:
                    raw_name = cand
                    _, is_k = match_shop_catalog(cand)
                    if is_k:
                        break

        desc = ""
        if include_desc or not raw_name:
            if ppocr:
                d_lines = ocr.recognize_roi(image, dbox, upscale=2, pad=6, det=True)
                desc = " ".join(ln.compact for ln in d_lines)
            else:
                d_lines = ocr.recognize_roi(image, dbox, upscale=3, invert_gray=False, autocontrast=False, lang="zh", pad=12)
                desc = " ".join(ln.compact for ln in d_lines)
                if not desc:
                    d_lines2 = ocr.recognize_roi(image, dbox, upscale=3, invert_gray=True, autocontrast=True, lang="zh", pad=12)
                    desc = " ".join(ln.compact for ln in d_lines2)

        if ("暂无道具" in raw_name) or (not raw_name and (not desc or "暂无道具" in desc or "斩无道" in desc)):
            continue
        matched_name, is_known = match_shop_catalog(raw_name, desc)
        if not raw_name and is_known:
            raw_name = matched_name

        price: Optional[int] = None
        last_btext = ""
        if ppocr:
            if not raw_name:
                # Skip empty background slot before probing price
                b_chk = ocr.recognize_roi(image, bbox, upscale=2, pad=4, det=True)
                if not any("购买" in ln.compact for ln in b_chk):
                    continue
            p_box = (bbox[0] + 22, bbox[1] + 4, bbox[0] + 82, bbox[3] - 4)
            p_lines = ocr.recognize_roi(image, p_box, upscale=2, pad=2, det=False)
            p_txt = "".join(ln.compact for ln in p_lines)
            last_btext = p_txt
            m = re.search(r"(\d{1,2})", p_txt)
            if m and 1 <= int(m.group(1)) <= 30:
                price = int(m.group(1))
            else:
                b_lines = ocr.recognize_roi(image, bbox, upscale=2, pad=4, det=True)
                b_txt = "".join(ln.compact for ln in b_lines)
                last_btext = b_txt or last_btext
                m2 = re.search(r"(\d{1,2})\s*[|｜丨/／lI]?\s*购买", b_txt) or re.search(r"(\d{1,2})(?!\d)", b_txt)
                if m2 and 1 <= int(m2.group(1)) <= 30:
                    price = int(m2.group(1))
        else:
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
                m = re.search(r"(\d{1,2})\s*[|｜丨/／lI]?\s*购买", b_text) or re.search(r"(\d{1,2})(?!\d)", b_text)
                if m and 1 <= int(m.group(1)) <= 30:
                    price = int(m.group(1))
                    break

        if price is None and not raw_name:
            continue
        if price is None:
            warnings.append(f"shop{idx}:no_price({last_btext})")
        items.append(ShopItem(
            index=idx,
            name=matched_name,
            raw_text=desc if include_desc and desc else raw_name,
            price=price,
            buy_center=bcenter,
            ocr_box=tbox,
            is_known=is_known,
        ))
    return items, warnings


def classify_screen_rich(arr: np.ndarray, image: Image.Image, ocr, skip_pixel: bool = False) -> Tuple[str, List[object]]:
    """Extended screen classifier in canonical 1920x1080 client-area space."""
    arr, image, _ = to_client_frame(arr, image)
    if not skip_pixel:
        scr = detect_screen(arr)
        if scr != "unknown":
            return scr, []

    h = image.height
    db = dy_bot(h)
    ppocr = _is_ppocr(ocr)

    def _roi(box: Tuple[int, int, int, int], variants) -> List[object]:
        if ppocr:
            return list(ocr.recognize_roi(image, box, upscale=2, pad=6, det=True))
        for inv, auto in variants:
            lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh")
            if lines:
                return list(lines)
        return []

    title_lines = _roi(HUD_ROIS["classify_title"], ((True, True), (False, True)))
    title_txt = "".join(ln.compact for ln in title_lines)
    btn_lines = _roi(shift_box(HUD_ROIS["classify_primary_btn"], db), ((False, False), (True, True)))
    btn_txt = "".join(ln.compact for ln in btn_lines)
    roi_lines: List[object] = list(title_lines) + list(btn_lines)

    if "开始竞秘" in btn_txt or "继续游戏" in btn_txt or "关卡选择" in title_txt:
        return "stage_select", roi_lines
    if "挑战" in btn_txt:
        return "char_select", roi_lines

    rew_lines = _roi(shift_box(HUD_ROIS["classify_reward_btns"], db), ((False, False), (True, True)))
    rew_txt = "".join(ln.compact for ln in rew_lines)
    if "退出" in rew_txt or "重新挑战" in rew_txt:
        banner_lines = _roi(HUD_ROIS["classify_defeat_banner"], ((False, True), (True, True)))
        banner_txt = "".join(ln.compact for ln in banner_lines)
        lines = _ocr_full_image(ocr, image, lang="zh")
        joined = "".join(ln.compact for ln in lines)
        merged: List[object] = list(rew_lines) + list(banner_lines) + list(lines) + roi_lines
        if "失败" in banner_txt or "尖败" in banner_txt or "失败" in joined or "尖败" in joined:
            return "defeat", merged
        return "reward", merged

    lines = _ocr_full_image(ocr, image, lang="zh")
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
    matches.sort(key=lambda ln: (0 if getattr(ln, "compact", "") == target else 1, len(getattr(ln, "compact", ""))))
    return matches[0].center


def _read_single_digit(image: Image.Image, box: Tuple[int, int, int, int]) -> Optional[int]:
    """Template-match fallback for a lone bright digit (used primarily on WinRT OCR)."""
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
    if best_d < 0.30 and margin >= 0.015:
        return int(best_rk)
    if 0.55 <= asp <= 0.90 and sh >= 10 and sw >= 6:
        cy0, cy1 = sh // 3, (2 * sh) // 3
        cx0, cx1 = sw // 3, (2 * sw) // 3
        inner_ink = float(sub[cy0:cy1, cx0:cx1].mean())
        if inner_ink < 0.15 and float(sub.mean()) >= 0.35 and best_d >= 0.25:
            return 0
    return None


def parse_preview_bar(image: Image.Image, ocr) -> Optional[Tuple[int, int]]:
    """Read (base_rumor, base_cred) from the top preview bar after cards are raised."""
    _, image, _ = to_client_frame(np.asarray(image), image)
    ppocr = _is_ppocr(ocr)

    def _read_bar_num(box: Tuple[int, int, int, int]) -> Optional[int]:
        if ppocr:
            lines = ocr.recognize_roi(image, box, upscale=2, pad=4, det=True)
            txt = "".join(ln.compact for ln in lines)
            m = re.search(r"(\d+)", txt)
            if m:
                return int(m.group(1))
            lines2 = ocr.recognize_roi(image, box, upscale=2, pad=2, det=False)
            m2 = re.search(r"(\d+)", "".join(ln.compact for ln in lines2))
            if m2:
                return int(m2.group(1))
            return _read_single_digit(image, box)
        for lang, inv in (("en", False), ("zh", False), ("en", True)):
            lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=16)
            m = re.search(r"(\d+)", "".join(ln.compact for ln in lines))
            if m:
                return int(m.group(1))
        return _read_single_digit(image, box)

    rumor = _read_bar_num(HUD_ROIS["preview_rumor"])
    cred = _read_bar_num(HUD_ROIS["preview_cred"])
    if rumor is not None and cred is not None:
        return (rumor, cred)
    return None


def parse_stamina(image: Image.Image, ocr, screen: str) -> Optional[Tuple[int, int]]:
    """Read (current_stamina, max_stamina) from top-right stamina counter."""
    _, image, _ = to_client_frame(np.asarray(image), image)
    box = HUD_ROIS["stamina_bar"]
    if _is_ppocr(ocr):
        lines = ocr.recognize_roi(image, box, upscale=2, pad=6, det=True)
        m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(ln.compact for ln in lines))
        if m:
            cur, mx = int(m.group(1)), int(m.group(2))
            if 0 <= cur <= 500 and mx in (240, 300, 360):
                return (cur, mx)
    for lang, inv in (("en", False), ("en", True), ("zh", False)):
        lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=inv, lang=lang, pad=12)
        m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(ln.compact for ln in lines))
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


def parse_hud_numbers(image: Image.Image, screen: str, ocr) -> Dict[str, Optional[int]]:
    """Read key numeric HUD values in client-area space (fast PP-OCRv6 path + WinRT fallback)."""
    _, image, _ = to_client_frame(np.asarray(image), image)
    db = dy_bot(image.height)
    dm = dy_mid(image.height)
    ppocr = _is_ppocr(ocr)
    out: Dict[str, Optional[int]] = {}

    def _extract_int(txt: str) -> Optional[int]:
        mc = re.search(r"[:：]\s*(\d+)", txt)
        if mc:
            return int(mc.group(1))
        m = re.search(r"(\d+)", txt)
        return int(m.group(1)) if m else None

    def _read_int(box: Tuple[int, int, int, int]) -> Optional[int]:
        if ppocr:
            lines = ocr.recognize_roi(image, box, upscale=2, pad=6, det=True)
            txt = "".join(ln.compact for ln in lines)
            v = _extract_int(txt)
            if v is not None:
                return v
            lines2 = ocr.recognize_roi(image, box, upscale=2, pad=2, det=False)
            return _extract_int("".join(ln.compact for ln in lines2))
        vals: List[Tuple[str, bool, int]] = []
        for lang, inv in (("en", True), ("en", False), ("zh", True), ("zh", False)):
            lines = ocr.recognize_roi(image, box, upscale=4, invert_gray=inv, autocontrast=inv, lang=lang, pad=16)
            v = _extract_int("".join(ln.compact for ln in lines))
            if v is not None:
                vals.append((lang, inv, v))
        if not vals:
            return None
        counts = Counter(v[2] for v in vals)
        best, cnt = counts.most_common(1)[0]
        if cnt >= 2 or len(vals) == 1:
            return best
        for lang, inv, v in vals:
            if lang == "zh" and not inv:
                return v
        return best

    def _read_insiders(box: Tuple[int, int, int, int]) -> Tuple[Optional[int], Optional[int]]:
        if ppocr:
            lines = ocr.recognize_roi(image, box, upscale=2, pad=4, det=True)
            m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(ln.compact for ln in lines))
            if m:
                cur_i, max_i = int(m.group(1)), int(m.group(2))
                if 0 <= cur_i <= 10 and 4 <= max_i <= 10:
                    return cur_i, max_i
            return None, None
        for up, inv, auto in ((3, True, True), (2, False, False), (3, False, True)):
            lines = ocr.recognize_roi(image, box, upscale=up, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
            m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(ln.compact for ln in lines))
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

    def _read_btn_count(box: Tuple[int, int, int, int]) -> Optional[int]:
        if ppocr:
            lines = ocr.recognize_roi(image, box, upscale=2, pad=6, det=True)
            txt = "".join(ln.compact for ln in lines)
            pm = re.search(r"[（(](\d+)[）)]", txt) or re.search(r"(\d+)\s*[）)]?$", txt)
            if pm:
                return int(pm.group(1))
            return None
        for inv, auto in ((True, True), (True, False), (False, True), (False, False)):
            lines = ocr.recognize_roi(image, box, upscale=3, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
            txt = "".join(ln.compact for ln in lines)
            pm = re.search(r"[（(](\d+)[）)]", txt) or re.search(r"(\d+)\s*[）)]?$", txt)
            if pm:
                return int(pm.group(1))
        return None

    if screen == "hand":
        for key in ("our_score", "opp_score"):
            out[key] = _read_int(HUD_ROIS[key])
        if out.get("opp_score") is not None and int(out["opp_score"]) < 100:
            out["opp_score"] = None
        out["clues_num"] = _read_clues(HUD_ROIS["clues_num_hand"])
        out["play_btn"] = _read_btn_count(shift_box(HUD_ROIS["play_btn"], db))
        out["discard_btn"] = _read_btn_count(shift_box(HUD_ROIS["disc_btn"], db))

        if ppocr:
            r_lines = ocr.recognize_roi(image, HUD_ROIS["round_hdr"], upscale=2, pad=6, det=True)
        else:
            r_lines = ocr.recognize_roi(image, HUD_ROIS["round_hdr"], upscale=3, invert_gray=True, autocontrast=True, lang="zh")
        m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(ln.compact for ln in r_lines))
        out["round"] = int(m.group(1)) if m else None
        out["round_total"] = int(m.group(2)) if m else None

        ins_c, ins_m = _read_insiders(HUD_ROIS["insiders_hand"])
        out["insiders"] = ins_c
        out["insiders_max"] = ins_m
    elif screen == "shop":
        out["clues_num"] = _read_clues(HUD_ROIS["clues_num_shop"])
        ins_c, ins_m = _read_insiders(shift_box(HUD_ROIS["insiders_shop"], dm))
        out["insiders"] = ins_c
        out["insiders_max"] = ins_m
    return out

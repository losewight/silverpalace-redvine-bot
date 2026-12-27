from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

SUITS: Tuple[str, ...] = ("R", "S", "F", "M")
SUIT_CN: Dict[str, str] = {
    "R": "蔷薇",
    "S": "雪花",
    "F": "羽毛",
    "M": "月牙",
}
SUIT_SYMBOL: Dict[str, str] = {
    "R": "🌹",
    "S": "❄",
    "F": "🪶",
    "M": "☾",
}

RANKS: Tuple[str, ...] = ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
RANK_ORDER: Dict[str, int] = {
    "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8,
    "9": 9, "10": 10, "J": 11, "Q": 12, "K": 13, "A": 14,
}
RANK_POINTS: Dict[str, int] = {
    "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8,
    "9": 9, "10": 10, "J": 10, "Q": 10, "K": 10, "A": 11,
}


@dataclass(frozen=True)
class Card:
    rank: str
    suit: str
    slot: int = -1
    raised: bool = False
    rank_conf: float = 1.0
    suit_dist: float = 0.0
    rect: Optional[Tuple[int, int, int, int]] = None

    @property
    def points(self) -> int:
        return RANK_POINTS[self.rank]

    @property
    def order(self) -> int:
        return RANK_ORDER[self.rank]

    def __str__(self) -> str:
        return f"{self.rank}{SUIT_SYMBOL.get(self.suit, self.suit)}"

    def key(self) -> Tuple[str, str]:
        return (self.rank, self.suit)


@dataclass
class HandTypeStats:
    name: str
    base_rumor: int
    base_cred: int
    level: int = 1
    verified: bool = True


@dataclass
class ModifierState:
    bloodline_crown: bool = False     # 血亲之冠: 同族 +60 传闻
    twin_crown: bool = False          # 孪生之冠: 含成对类型(成对/双发/三条等) +50 传闻, 全局愉悦 ×1.5
    tacit_crown: bool = False         # 默契之冠: 含双发类型 +60 传闻
    inherit_crown: bool = False       # 承继之冠: 含连环类型 +60 传闻
    conspirator: bool = False         # 同谋: 每名知情者 +3 可信度 (全局, ×1.5 之后加)
    mutual_exclusion: bool = False    # 互斥集: 可计分牌>=2张且点数各不相同 +60 传闻 (如连环/同族无重复点数)
    silver_growth: int = 0            # 白银生长份数 (每回合结束 +4 线索)
    insider_count: int = 0            # 当前知情者数量 (0..insider_cap)
    insider_cap: int = 5              # 知情者上限 (狂热词条可 +1，以 HUD x/y 为准)
    global_euphoria: bool = False     # 愉悦全局 ×1.5 — NOT granted by 孪生之冠 (live-verified); only set if confirmed
    euphoria_count: int = 0           # 记录带愉悦/怵悦词条的知情者数（不直接假定全局 ×1.5）
    extra_rumor_flat: int = 0
    extra_cred_flat: int = 0          # 例如 狡猾 词条带来的常驻 +10 可信度 (需首手出牌核验是否全局常驻!)
    owned_rules: Dict[str, int] = field(default_factory=dict)  # ModifierRule id -> stack count (e.g. shun_yu_cong: 1)
    rule_stacks: Dict[str, int] = field(default_factory=dict)  # Growing insider counters (cred/rumor accumulated)
    insider_slots: List[Dict[str, Any]] = field(default_factory=list)  # Ordered insider slots for Balatro-order eval
    hand_levels: Dict[str, HandTypeStats] = field(default_factory=lambda: {
        "散证": HandTypeStats("散证", 10, 1, 1, verified=True),
        "成对": HandTypeStats("成对", 30, 2, 1, verified=True),
        "双发": HandTypeStats("双发", 40, 2, 1, verified=True),
        "三条": HandTypeStats("三条", 40, 3, 1, verified=True),
        "同族": HandTypeStats("同族", 50, 6, 1, verified=True),
        "连环": HandTypeStats("连环", 40, 4, 1, verified=True),  # 实测预览 40/4 (Difficulty II Round 1)
        # 三二互证 默认 (60,6) — 预览条多次实测 (04:53 / 05:34 / 07:31 / 09:12 / 11:29)
        "三二互证": HandTypeStats("三二互证", 60, 6, 1, verified=True),
        # 四条 默认 (80,8) — 预览条与 06 库拉蒂 6 次四彩拉格 (+40/+4) 实测确认
        "四条": HandTypeStats("四条", 80, 8, 1, verified=True),
        # 同花顺 (族中秘闻) 默认 (100,10) — 难度 V 预览条与 06 库拉蒂 4 次完美拉格 (+40/+5) 及 R13 实测确认
        "同花顺": HandTypeStats("同花顺", 100, 10, 1, verified=True),
    })

    def upgrade(self, hand_name: str, rumor_delta: int, cred_delta: int) -> None:
        st = self.hand_levels[hand_name]
        st.base_rumor += rumor_delta
        st.base_cred += cred_delta
        st.level += 1

    def commit_play_growth(
        self,
        hand_name: str,
        scoring_cards: List[Card],
        played_cards: Optional[List[Card]] = None,
    ) -> None:
        """Persist permanent growth for scaling insiders after a real play executes."""
        rules = self.owned_rules or {}
        rc_vals = list(Counter(c.rank for c in scoring_cards).values()) if scoring_cards else []
        has_pair = hand_name in ("成对", "双发", "三条", "三二互证", "四条") or any(v >= 2 for v in rc_vals)
        has_two_pair = hand_name in ("双发", "三二互证") or sum(1 for v in rc_vals if v >= 2) >= 2
        if rules.get("shuang_she_crown", 0) > 0 and has_pair:
            inc = 8 * int(rules["shuang_she_crown"])
            self.rule_stacks["shuang_she_crown"] = int(self.rule_stacks.get("shuang_she_crown", 0)) + inc
        if rules.get("jie_lv_crown", 0) > 0 and hand_name in ("连环", "同花顺"):
            inc = 15 * int(rules["jie_lv_crown"])
            self.rule_stacks["jie_lv_crown"] = int(self.rule_stacks.get("jie_lv_crown", 0)) + inc
        if rules.get("bao_he_ji", 0) > 0 and len(scoring_cards) == 5:
            inc = 4 * int(rules["bao_he_ji"])
            self.rule_stacks["bao_he_ji"] = int(self.rule_stacks.get("bao_he_ji", 0)) + inc
        if rules.get("gu_xing_crown", 0) > 0 and played_cards is not None and not rules.get("fu_she"):
            unscored = max(0, len(played_cards) - len(scoring_cards))
            if unscored > 0:
                inc = 4 * unscored * int(rules["gu_xing_crown"])
                self.rule_stacks["gu_xing_crown"] = int(self.rule_stacks.get("gu_xing_crown", 0)) + inc
        if rules.get("pian_ai_crown", 0) > 0 and has_two_pair:
            self.rule_stacks["pian_ai_crown"] = int(self.rule_stacks.get("pian_ai_crown", 0)) + int(rules["pian_ai_crown"])

    def commit_round_end(self, discards_left: int) -> None:
        """Persist end-of-round growth for insiders like 苦修 (discards_left >= 3 -> +0.3x cred)."""
        rules = self.owned_rules or {}
        if rules.get("ku_xiu", 0) > 0 and discards_left >= 3:
            self.rule_stacks["ku_xiu"] = int(self.rule_stacks.get("ku_xiu", 0)) + 1


@dataclass
class HandEval:
    hand_name: str
    scoring_cards: List[Card]
    base_rumor: int
    base_cred: int
    rumor_total: int
    cred_total: float
    score: int
    verified: bool


@dataclass
class MovePlan:
    action: str  # "play" or "discard"
    slots: List[int]
    cards: List[Card]
    expected_score: float
    hand_name: str
    is_lethal: bool
    reason: str
    verified: bool = True


@dataclass
class ShopItem:
    index: int
    name: str
    raw_text: str
    price: Optional[int]
    buy_center: Tuple[int, int]
    ocr_box: Tuple[int, int, int, int]
    is_known: bool = False

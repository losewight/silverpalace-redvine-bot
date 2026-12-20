from __future__ import annotations

from collections import Counter
from typing import Callable, Dict, List, Tuple

from models import Card, HandEval, ModifierState

_ODD_RANKS = frozenset({"A", "9", "7", "5", "3"})
_EVEN_RANKS = frozenset({"10", "8", "6", "4", "2"})
_FACE_RANKS = frozenset({"J", "Q", "K"})

# Item name -> declarative ModifierRule id (keeps scoring conservative and extensible).
ITEM_TO_RULE: Dict[str, str] = {
    "亲与爱": "qin_yu_ai",            # 同族 ×2 可信度
    "顺与从": "shun_yu_cong",         # 连环 ×3 可信度
    "加冕": "jia_mian",               # K 与 Q ×2 可信度
    "奇数至上": "ji_shu_zhi_shang",   # 奇数牌额外触发 1 次（保守按基础点数再计）
    "偶数至上": "ou_shu_zhi_shang",   # 偶数牌额外触发 1 次（保守按基础点数再计）
    "众者之冠": "zhong_zhe_crown",    # 三条 +12 可信度
    "镜中之冠": "jing_zhong_crown",   # 双发 +10 可信度
    "同乐之冠": "tong_le_crown",      # 同族 +10 可信度
    "流淌之冠": "liu_tang_crown",     # 连环 +12 可信度
    "三位之冠": "san_wei_crown",      # 三条/三二互证 +80 传闻
    "储君之冠": "chu_jun_crown",      # 每张未强化传闻 +3 传闻 +2 可信度
    "首秀": "shou_xiu",               # 每张人物传闻 +6 可信度
    "安可": "an_ke",                  # 人物传闻额外触发 1 次（保守 +10 传闻/张）
    "高等教育": "gao_deng_jiao_yu",   # 打出牌型每 1 级 +15 传闻
    "奇巧之冠": "qi_qiao_crown",      # 每张奇数计分牌 +31 传闻
    "偶合之冠": "ou_he_crown",        # 每张偶数计分牌 +4 可信度
    "霜雪之冠": "shuang_xue_crown",   # 每张雪花计分牌 +3 可信度
    "长风之冠": "chang_feng_crown",   # 每张羽毛计分牌 +3 可信度
    "血蔷之冠": "xue_qiang_crown",    # 每张蔷薇计分牌 +3 可信度
    "金月之冠": "jin_yue_crown",      # 每张月牙计分牌 +3 可信度
    "饱和集": "bao_he_ji",            # 5张均参与计分 +4 可信度
    "二进之冠": "er_jin_crown",       # 仅2张参与计分 +15 可信度
    "公信之冠": "gong_xin_crown",     # 牌型等级总和 ×2 加至可信度
    "双子之冠": "shuang_zi_crown",    # 成对类型 +8 可信度（16:05 实测 + cards.json 验证）
    "穷途之冠": "qiong_tu_crown",     # 剩余弃牌>=2 时 +15 可信度（标记规则，供 solver 保留弃牌）
}

# Each rule receives (hand_name, scoring_cards, mods, count) and returns (rumor_add, cred_add, cred_mult).
RuleFn = Callable[[str, List[Card], ModifierState, int], Tuple[int, float, float]]


def _rule_qin_yu_ai(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 0.0, 2.0 ** cnt) if hn in ("同族", "同花顺") else (0, 0.0, 1.0)


def _rule_san_wei(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (80 * cnt, 0.0, 1.0) if hn in ("三条", "三二互证") else (0, 0.0, 1.0)


def _rule_chu_jun(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    n = len(sc)
    return (3 * n * cnt, 2.0 * n * cnt, 1.0)


def _rule_shou_xiu(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 6.0 * sum(1 for c in sc if c.rank in _FACE_RANKS) * cnt, 1.0)


def _rule_an_ke(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    # Conservative retrigger estimate: J/Q/K each score 10 base points again (ignores card editions).
    return (10 * sum(1 for c in sc if c.rank in _FACE_RANKS) * cnt, 0.0, 1.0)


def _rule_gao_deng(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    st = mods.hand_levels.get(hn)
    lv = st.level if st is not None else 1
    return (15 * lv * cnt, 0.0, 1.0)


def _rule_jia_mian(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    kq = sum(1 for c in sc if c.rank in ("K", "Q"))
    return (0, 0.0, 2.0 ** (kq * cnt)) if kq > 0 else (0, 0.0, 1.0)


def _rule_ji_shu_zhi_shang(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (sum(c.points for c in sc if c.rank in _ODD_RANKS) * cnt, 0.0, 1.0)


def _rule_ou_shu_zhi_shang(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (sum(c.points for c in sc if c.rank in _EVEN_RANKS) * cnt, 0.0, 1.0)


def _rule_xue_qiang(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 3.0 * sum(1 for c in sc if c.suit == "R") * cnt, 1.0)


def _rule_jin_yue(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 3.0 * sum(1 for c in sc if c.suit == "M") * cnt, 1.0)


def _rule_shun_yu_cong(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 0.0, 3.0 ** cnt) if hn in ("连环", "同花顺") else (0, 0.0, 1.0)


def _rule_zhong_zhe(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 12.0 * cnt, 1.0) if hn in ("三条", "三二互证") else (0, 0.0, 1.0)


def _rule_jing_zhong(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 10.0 * cnt, 1.0) if hn == "双发" else (0, 0.0, 1.0)


def _rule_tong_le(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 10.0 * cnt, 1.0) if hn in ("同族", "同花顺") else (0, 0.0, 1.0)


def _rule_liu_tang(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 12.0 * cnt, 1.0) if hn in ("连环", "同花顺") else (0, 0.0, 1.0)


def _rule_qi_qiao(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (31 * sum(1 for c in sc if c.rank in _ODD_RANKS) * cnt, 0.0, 1.0)


def _rule_ou_he(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 4.0 * sum(1 for c in sc if c.rank in _EVEN_RANKS) * cnt, 1.0)


def _rule_shuang_xue(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 3.0 * sum(1 for c in sc if c.suit == "S") * cnt, 1.0)


def _rule_chang_feng(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 3.0 * sum(1 for c in sc if c.suit == "F") * cnt, 1.0)


def _rule_bao_he(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 4.0 * cnt, 1.0) if len(sc) == 5 else (0, 0.0, 1.0)


def _rule_er_jin(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 15.0 * cnt, 1.0) if len(sc) == 2 else (0, 0.0, 1.0)


def _rule_shuang_zi(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 8.0 * cnt, 1.0) if hn in ("成对", "双发", "三条", "三二互证", "四条") else (0, 0.0, 1.0)


def _rule_gong_xin(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    total_lv = sum(st.level for st in mods.hand_levels.values())
    return (0, float(2 * total_lv * cnt), 1.0)


MODIFIER_RULES: Dict[str, RuleFn] = {
    "qin_yu_ai": _rule_qin_yu_ai,
    "shun_yu_cong": _rule_shun_yu_cong,
    "jia_mian": _rule_jia_mian,
    "ji_shu_zhi_shang": _rule_ji_shu_zhi_shang,
    "ou_shu_zhi_shang": _rule_ou_shu_zhi_shang,
    "xue_qiang_crown": _rule_xue_qiang,
    "jin_yue_crown": _rule_jin_yue,
    "zhong_zhe_crown": _rule_zhong_zhe,
    "jing_zhong_crown": _rule_jing_zhong,
    "tong_le_crown": _rule_tong_le,
    "liu_tang_crown": _rule_liu_tang,
    "san_wei_crown": _rule_san_wei,
    "chu_jun_crown": _rule_chu_jun,
    "shou_xiu": _rule_shou_xiu,
    "an_ke": _rule_an_ke,
    "gao_deng_jiao_yu": _rule_gao_deng,
    "qi_qiao_crown": _rule_qi_qiao,
    "ou_he_crown": _rule_ou_he,
    "shuang_xue_crown": _rule_shuang_xue,
    "chang_feng_crown": _rule_chang_feng,
    "bao_he_ji": _rule_bao_he,
    "er_jin_crown": _rule_er_jin,
    "gong_xin_crown": _rule_gong_xin,
    "shuang_zi_crown": _rule_shuang_zi,
}


def _is_straight(orders: List[int]) -> bool:
    if len(orders) != 5:
        return False
    uniq = sorted(set(orders))
    if len(uniq) != 5:
        return False
    if uniq[-1] - uniq[0] == 4:
        return True
    # A-2-3-4-5 wheel
    return uniq == [2, 3, 4, 5, 14]


def classify_hand(cards: List[Card]) -> Tuple[str, List[Card]]:
    """Classify 1..5 selected cards into game hand name and scoring cards.

    Verified against HANDOFF.md §3.3 & §3.4:
      - 4 cards of same suit is still 散证 (flush requires 5).
      - Pair/Two-pair/Trips score their matched cards + bonuses.
      - Wait: HANDOFF.md §3.4 verifies:
          成对 10: (30 + 10 + 10) * 2 = 100
          双发 Q Q 4 4: (40 + 50 + 10 + 10 + 4 + 4) * (2 * 1.5) = 354
          (Note: HANDOFF line 111 wrote 12+12 by typo, sum is 118 = 40+50+10+10+4+4? Wait: 40+50+10+10+4+4=118! Yes! Q=10!)
          三条 7: (40 + 50 + 21) * (3 * 1.5) = 499.5 -> 499
          同族 A K J 5 3: (50 + 60 + 11 + 10 + 10 + 5 + 3) * 6 = 894
          同族 A K J 9 7: (50 + 60 + 47) * 9 = 1413
          双发2级 10 10 9 9: (60 + 50 + 38) * (4 * 1.5 + 15) = 3108
    """
    if not cards:
        raise ValueError("Cannot classify empty hand")
    n = len(cards)
    rank_counts = Counter(c.rank for c in cards)
    suit_counts = Counter(c.suit for c in cards)
    counts_sorted = sorted(rank_counts.values(), reverse=True)

    is_flush = (n == 5 and len(suit_counts) == 1)
    is_straight = _is_straight([c.order for c in cards])

    if is_flush and is_straight:
        return "同花顺", list(cards)
    if counts_sorted[0] == 4:
        r4 = next(r for r, cnt in rank_counts.items() if cnt == 4)
        return "四条", [c for c in cards if c.rank == r4]
    if counts_sorted[:2] == [3, 2]:
        return "三二互证", list(cards)
    if is_flush:
        return "同族", list(cards)
    if is_straight:
        return "连环", list(cards)
    if counts_sorted[0] == 3:
        r3 = next(r for r, cnt in rank_counts.items() if cnt == 3)
        return "三条", [c for c in cards if c.rank == r3]
    if counts_sorted[:2] == [2, 2]:
        pair_ranks = {r for r, cnt in rank_counts.items() if cnt == 2}
        return "双发", [c for c in cards if c.rank in pair_ranks]
    if counts_sorted[0] == 2:
        r2 = next(r for r, cnt in rank_counts.items() if cnt == 2)
        return "成对", [c for c in cards if c.rank == r2]

    # 散证: highest card scores? In HANDOFF.md §3.3 only base 10/1 was tested.
    # Conservative fallback: highest single card counts for card points.
    high = max(cards, key=lambda c: (c.points, c.order))
    return "散证", [high]


def score_hand(cards: List[Card], mods: ModifierState) -> HandEval:
    hand_name, scoring_cards = classify_hand(cards)
    st = mods.hand_levels[hand_name]

    rumor_bonus = mods.extra_rumor_flat
    has_flush_type = hand_name in ("同族", "同花顺")
    has_pair_type = hand_name in ("成对", "双发", "三条", "三二互证", "四条")
    has_straight_type = hand_name in ("连环", "同花顺")

    if mods.bloodline_crown and has_flush_type:
        rumor_bonus += 60
    if mods.twin_crown and has_pair_type:
        rumor_bonus += 50
    if mods.tacit_crown and hand_name == "双发":
        rumor_bonus += 60
    if mods.inherit_crown and has_straight_type:
        rumor_bonus += 60
    if mods.mutual_exclusion and len(scoring_cards) >= 2 and len({c.rank for c in scoring_cards}) == len(scoring_cards):
        rumor_bonus += 60

    rule_rumor = 0
    rule_cred_add = 0.0
    rule_cred_mult = 1.0
    for rid, cnt in (mods.owned_rules or {}).items():
        if cnt <= 0:
            continue
        fn = MODIFIER_RULES.get(rid)
        if fn is None:
            continue
        dr, dc, cm = fn(hand_name, scoring_cards, mods, cnt)
        rule_rumor += dr
        rule_cred_add += dc
        rule_cred_mult *= cm

    card_pts = sum(c.points for c in scoring_cards)
    rumor_total = st.base_rumor + card_pts + rumor_bonus + rule_rumor

    # Conservative ordering: multiply base_cred before flat insider cred additions (prevents overestimating lethals)
    cred = float(st.base_cred) * rule_cred_mult
    if mods.global_euphoria:
        # Only when an item is confirmed to grant a true global 愉悦 ×1.5 (孪生之冠 does NOT).
        cred *= 1.5
    cred += rule_cred_add
    if mods.conspirator:
        cred += 3 * mods.insider_count
    cred += mods.extra_cred_flat

    # Truncate toward zero (499.5 -> 499 verified in Round 4)
    score = int(rumor_total * cred + 1e-9)
    return HandEval(
        hand_name=hand_name,
        scoring_cards=scoring_cards,
        base_rumor=st.base_rumor,
        base_cred=st.base_cred,
        rumor_total=rumor_total,
        cred_total=cred,
        score=score,
        verified=st.verified,
    )

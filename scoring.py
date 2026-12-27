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
    "奇数至上": "ji_shu_zhi_shang",   # 奇数牌额外触发 1 次（联动重触发 Phase 2 单牌效果）
    "偶数至上": "ou_shu_zhi_shang",   # 偶数牌额外触发 1 次（联动重触发 Phase 2 单牌效果）
    "众者之冠": "zhong_zhe_crown",    # 三条 +12 可信度
    "镜中之冠": "jing_zhong_crown",   # 双发/三二互证 +10 可信度
    "同乐之冠": "tong_le_crown",      # 同族 +10 可信度
    "流淌之冠": "liu_tang_crown",     # 连环 +12 可信度
    "三位之冠": "san_wei_crown",      # 三条/三二互证 +80 传闻
    "储君之冠": "chu_jun_crown",      # 每张未强化传闻 +3 传闻 +2 可信度
    "首秀": "shou_xiu",               # 每张人物传闻 +6 可信度
    "安可": "an_ke",                  # 人物传闻额外触发 1 次（联动重触发 Phase 2 单牌效果）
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
    "双射之冠": "shuang_she_crown",   # 成对类型永久成长 +8 可信度（日志 19:24..19:28 实测）
    "节律之冠": "jie_lv_crown",       # 连环类型永久成长 +15 传闻
    "穷途之冠": "qiong_tu_crown",     # 剩余弃牌>=2 时 +15 可信度（日志 19:57..19:58 实测）
    "最后一战": "zui_hou_yi_zhan",    # 每回合最后一次出牌 ×3 可信度
    "同盟": "tong_meng",              # 月牙=蔷薇、雪花=羽毛
    "弃子之冠": "qi_zi_crown",        # 每张不计分的打出牌 +20 传闻
    "孤行之冠": "gu_xing_crown",      # 每张不计分的打出牌永久 +4 可信度（初始 +5）
    "辐射": "fu_she",                 # 每张打出的牌均计分
    "上流阶层": "shang_liu_jie_ceng", # 计分时每张人物传闻 +30 传闻
    "群像": "qun_xiang",              # 所有传闻均视为人物传闻
    "偏爱之冠": "pian_ai_crown",      # 每打出 4 次双发类型提升 1 级
    "特权": "te_quan",                # 手牌上限 +1
    "职业酒客": "zhi_ye_jiu_ke",      # 饮用拉格汽水回合末产线索
    "幸运之冠": "xing_yun_crown",     # 25% 概率提升打出牌型等级
    "节俭": "jie_jian",               # 每有 1 次剩余弃牌次数 +25 传闻（06 库拉蒂 9/9 实测验证）
    "苦修": "ku_xiu",                 # 回合结束剩余弃牌 >=3 永久获得 x0.3 可信度（06 库拉蒂 10/10 实测验证）
    "跳跃": "tiao_yue",               # 连环/同花顺允许相邻点数最多相隔 1 档
}

# Rules that trigger during card scoring (Phase 2), BEFORE insider slot phase (Phase 3, incl. 愉悦 x1.5).
CARD_PHASE_RULES = frozenset({
    "ji_shu_zhi_shang",
    "ou_shu_zhi_shang",
    "an_ke",
    "chu_jun_crown",
    "shou_xiu",
    "jia_mian",
    "qi_qiao_crown",
    "ou_he_crown",
    "shuang_xue_crown",
    "chang_feng_crown",
    "xue_qiang_crown",
    "jin_yue_crown",
    "shang_liu_jie_ceng",
})

_SMEARED_SUIT = {"R": "R", "M": "R", "S": "S", "F": "S"}

_PAIR_HANDS = frozenset({"成对", "双发", "三条", "三二互证", "四条"})
_TWO_PAIR_HANDS = frozenset({"双发", "三二互证"})  # 实测 6034/6045/6055/7413(镜中之冠) 与 6614(默契之冠)
_FLUSH_HANDS = frozenset({"同族", "同花顺"})
_STRAIGHT_HANDS = frozenset({"连环", "同花顺"})


def hand_contains_pair(hand_name: str, scoring_cards: List[Card]) -> bool:
    """True when hand contains a Pair — including 06 库拉蒂 two-copy Flushes with duplicate ranks (live L998/L1183/L1196)."""
    if hand_name in _PAIR_HANDS:
        return True
    if hand_name == "同族" and len(scoring_cards) >= 2:
        return max(Counter(c.rank for c in scoring_cards).values()) >= 2
    return False


def hand_contains_two_pair(hand_name: str, scoring_cards: List[Card]) -> bool:
    """True when hand contains Two Pair (双发/三二互证, or 06 库拉蒂 Flush with two distinct pairs); excludes 成对 & 四条."""
    if hand_name in _TWO_PAIR_HANDS:
        return True
    if hand_name == "同族" and len(scoring_cards) >= 4:
        return sum(1 for v in Counter(c.rank for c in scoring_cards).values() if v >= 2) >= 2
    return False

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
    return (0, 10.0 * cnt, 1.0) if hand_contains_two_pair(hn, sc) else (0, 0.0, 1.0)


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
    # Permanent growing insider: +4 cred per 5-card scoring play (triggers before scoring the hand).
    stack = int(mods.rule_stacks.get("bao_he_ji", 0))
    cur = stack + (4 * cnt if len(sc) == 5 else 0)
    return (0, float(cur), 1.0)


def _rule_shuang_she(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    # Permanent growing insider (verified live 19:24..19:28): +8 cred per pair-type hand, always applied.
    stack = int(mods.rule_stacks.get("shuang_she_crown", 0))
    cur = stack + (8 * cnt if hand_contains_pair(hn, sc) else 0)
    return (0, float(cur), 1.0)


def _rule_jie_lv(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    # Permanent growing insider: +15 rumor per straight-type hand, always applied.
    stack = int(mods.rule_stacks.get("jie_lv_crown", 0))
    cur = stack + (15 * cnt if hn in _STRAIGHT_HANDS else 0)
    return (cur, 0.0, 1.0)


def _rule_er_jin(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 15.0 * cnt, 1.0) if len(sc) == 2 else (0, 0.0, 1.0)


def _rule_shuang_zi(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    return (0, 8.0 * cnt, 1.0) if hand_contains_pair(hn, sc) else (0, 0.0, 1.0)


def _rule_shang_liu(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    all_face = bool((mods.owned_rules or {}).get("qun_xiang", 0) > 0)
    n_face = len(sc) if all_face else sum(1 for c in sc if c.rank in _FACE_RANKS)
    return (30 * n_face * cnt, 0.0, 1.0)


def _rule_gu_xing(hn: str, sc: List[Card], mods: ModifierState, cnt: int) -> Tuple[int, float, float]:
    # Stack seeded at +5/copy in state.apply_purchase; unscored delta handled directly in score_hand.
    return (0, float(int(mods.rule_stacks.get("gu_xing_crown", 0))), 1.0)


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
    "shuang_she_crown": _rule_shuang_she,
    "jie_lv_crown": _rule_jie_lv,
    "shang_liu_jie_ceng": _rule_shang_liu,
    "gu_xing_crown": _rule_gu_xing,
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


def _is_jump_straight(orders: List[int]) -> bool:
    """跳跃：五张不同点数、相邻点数最多相隔 1 档（如 3 5 6 8 9）。"""
    if len(orders) != 5:
        return False
    uniq = sorted(set(orders))
    if len(uniq) != 5:
        return False
    return all(1 <= b - a <= 2 for a, b in zip(uniq, uniq[1:]))


def classify_hand(cards: List[Card], smeared: bool = False, jump: bool = False) -> Tuple[str, List[Card]]:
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

    if smeared:
        is_flush = (n == 5 and len({_SMEARED_SUIT.get(c.suit, c.suit) for c in cards}) == 1)
    else:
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
        if jump and _is_jump_straight([c.order for c in cards]):
            return "同花顺", list(cards)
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
    if jump and n == 5 and _is_jump_straight([c.order for c in cards]):
        return "连环", list(cards)

    # 散证: highest card scores? In HANDOFF.md §3.3 only base 10/1 was tested.
    # Conservative fallback: highest single card counts for card points.
    high = max(cards, key=lambda c: (c.points, c.order))
    return "散证", [high]


def _eval_growing_slot_delta(
    rid: str,
    hn: str,
    sc: List[Card],
    mods: ModifierState,
    seen_growth: Dict[str, int],
    unscored: int = 0,
    plays_left: int | None = None,
) -> Tuple[int, float, float]:
    """Evaluate a single copy of a growing or context-dependent rule inside slot-order scoring."""
    if rid == "bao_he_ji":
        first = seen_growth.get(rid, 0) == 0
        seen_growth[rid] = seen_growth.get(rid, 0) + 1
        base = int(mods.rule_stacks.get(rid, 0)) if first else 0
        return (0, float(base + (4 if len(sc) == 5 else 0)), 1.0)
    if rid == "shuang_she_crown":
        first = seen_growth.get(rid, 0) == 0
        seen_growth[rid] = seen_growth.get(rid, 0) + 1
        base = int(mods.rule_stacks.get(rid, 0)) if first else 0
        return (0, float(base + (8 if hand_contains_pair(hn, sc) else 0)), 1.0)
    if rid == "ku_xiu":
        first = seen_growth.get(rid, 0) == 0
        seen_growth[rid] = seen_growth.get(rid, 0) + 1
        stacks = int(mods.rule_stacks.get(rid, 0)) if first else 0
        return (0, 0.0, round(1.0 + 0.3 * stacks, 4) if stacks > 0 else 1.0)
    if rid == "jie_lv_crown":
        first = seen_growth.get(rid, 0) == 0
        seen_growth[rid] = seen_growth.get(rid, 0) + 1
        base = int(mods.rule_stacks.get(rid, 0)) if first else 0
        return (base + (15 if hn in _STRAIGHT_HANDS else 0), 0.0, 1.0)
    if rid == "gu_xing_crown":
        first = seen_growth.get(rid, 0) == 0
        seen_growth[rid] = seen_growth.get(rid, 0) + 1
        base = int(mods.rule_stacks.get(rid, 0)) if first else 0
        return (0, float(base + 4 * unscored), 1.0)
    if rid == "qi_zi_crown":
        return (20 * unscored, 0.0, 1.0)
    if rid == "zui_hou_yi_zhan":
        return (0, 0.0, 3.0 if plays_left == 1 else 1.0)
    fn = MODIFIER_RULES.get(rid)
    if fn is None:
        return (0, 0.0, 1.0)
    return fn(hn, sc, mods, 1)


def _eval_card_phase(
    scoring_cards: List[Card],
    cp_counts: Dict[str, int],
    all_face: bool = False,
) -> Tuple[int, float, float]:
    """Evaluate Phase 2 per-card scoring with Balatro-style retriggers.

    Retrigger insiders (奇数至上/偶数至上/安可) replay each matching card's entire
    Phase 2 trigger (base points + all per-card insider effects). Verified live on
    奇数至上+血蔷之冠 (L5-D3), 偶数至上+血蔷之冠 (L3-D2), and 奇数至上+长风之冠 (L3-D3).
    """
    r_ji = cp_counts.get("ji_shu_zhi_shang", 0)
    r_ou = cp_counts.get("ou_shu_zhi_shang", 0)
    r_ak = cp_counts.get("an_ke", 0)
    r_cj = cp_counts.get("chu_jun_crown", 0)
    r_sx = cp_counts.get("shou_xiu", 0)
    r_jm = cp_counts.get("jia_mian", 0)
    r_qq = cp_counts.get("qi_qiao_crown", 0)
    r_oh = cp_counts.get("ou_he_crown", 0)
    r_sl = cp_counts.get("shang_liu_jie_ceng", 0)
    suit_add = {
        "R": 3.0 * cp_counts.get("xue_qiang_crown", 0),
        "S": 3.0 * cp_counts.get("shuang_xue_crown", 0),
        "F": 3.0 * cp_counts.get("chang_feng_crown", 0),
        "M": 3.0 * cp_counts.get("jin_yue_crown", 0),
    }

    rumor_add = 0
    cred_add = 0.0
    kq_exp = 0
    for c in scoring_cards:
        odd = c.rank in _ODD_RANKS
        even = c.rank in _EVEN_RANKS
        face = all_face or (c.rank in _FACE_RANKS)
        trig = 1 + (r_ji if odd else 0) + (r_ou if even else 0) + (r_ak if face else 0)
        rumor_add += trig * (
            c.points
            + 3 * r_cj
            + (31 * r_qq if odd else 0)
            + (30 * r_sl if face else 0)
        )
        cred_add += trig * (
            2.0 * r_cj
            + (6.0 * r_sx if face else 0.0)
            + (4.0 * r_oh if even else 0.0)
            + suit_add.get(c.suit, 0.0)
        )
        if r_jm and c.rank in ("K", "Q"):
            kq_exp += trig * r_jm
    cred_mult = (2.0 ** kq_exp) if kq_exp else 1.0
    return rumor_add, cred_add, cred_mult


def _eval_card_phase_slots(
    scoring_cards: List[Card],
    slot_rids: List[str],
    base_cred: float,
    all_face: bool = False,
) -> Tuple[int, float]:
    """按知情者槽位从左到右逐张结算计分牌阶段，避免早期的加冕×2误乘后方槽位的平加可信度。"""
    r_ji = sum(1 for r in slot_rids if r == "ji_shu_zhi_shang")
    r_ou = sum(1 for r in slot_rids if r == "ou_shu_zhi_shang")
    r_ak = sum(1 for r in slot_rids if r == "an_ke")
    effect_rids = [
        r for r in slot_rids
        if r not in ("ji_shu_zhi_shang", "ou_shu_zhi_shang", "an_ke")
    ]
    rumor_add = 0
    cred = float(base_cred)
    for c in scoring_cards:
        odd = c.rank in _ODD_RANKS
        even = c.rank in _EVEN_RANKS
        face = all_face or (c.rank in _FACE_RANKS)
        is_kq = c.rank in ("K", "Q")
        suit = c.suit
        trig = 1 + (r_ji if odd else 0) + (r_ou if even else 0) + (r_ak if face else 0)
        for _ in range(trig):
            rumor_add += c.points
            for rid in effect_rids:
                if rid == "chu_jun_crown":
                    rumor_add += 3
                    cred += 2.0
                elif rid == "ou_he_crown":
                    if even:
                        cred += 4.0
                elif rid == "shou_xiu":
                    if face:
                        cred += 6.0
                elif rid == "shang_liu_jie_ceng":
                    if face:
                        rumor_add += 30
                elif rid == "qi_qiao_crown":
                    if odd:
                        rumor_add += 31
                elif rid == "jia_mian":
                    if is_kq:
                        cred *= 2.0
                elif rid == "xue_qiang_crown":
                    if suit == "R":
                        cred += 3.0
                elif rid == "shuang_xue_crown":
                    if suit == "S":
                        cred += 3.0
                elif rid == "chang_feng_crown":
                    if suit == "F":
                        cred += 3.0
                elif rid == "jin_yue_crown":
                    if suit == "M":
                        cred += 3.0
    return rumor_add, cred


def score_hand(
    cards: List[Card],
    mods: ModifierState,
    discards_left: int | None = None,
    plays_left: int | None = None,
) -> HandEval:
    slots = mods.insider_slots or []
    if slots:
        slot_rules = {sl.get("rule") for sl in slots if sl.get("rule")}
        has_tong_meng = "tong_meng" in slot_rules
        has_fu_she = "fu_she" in slot_rules
        has_qun_xiang = "qun_xiang" in slot_rules
        has_jump = bool(getattr(mods, "jump", False)) or ("tiao_yue" in slot_rules)
    else:
        owned0 = mods.owned_rules or {}
        has_tong_meng = int(owned0.get("tong_meng", 0)) > 0
        has_fu_she = int(owned0.get("fu_she", 0)) > 0
        has_qun_xiang = int(owned0.get("qun_xiang", 0)) > 0
        has_jump = bool(getattr(mods, "jump", False)) or (int(owned0.get("tiao_yue", 0)) > 0)

    hand_name, scoring_cards = classify_hand(cards, smeared=has_tong_meng, jump=has_jump)
    if has_fu_she:
        scoring_cards = list(cards)
    unscored = max(0, len(cards) - len(scoring_cards))
    st = mods.hand_levels[hand_name]

    has_flush_type = hand_name in _FLUSH_HANDS
    has_pair_type = hand_contains_pair(hand_name, scoring_cards)
    has_two_pair_type = hand_contains_two_pair(hand_name, scoring_cards)
    has_straight_type = hand_name in _STRAIGHT_HANDS
    qiong_tu_active = (discards_left is not None and discards_left >= 2)
    distinct_scoring = len(scoring_cards) >= 2 and len({c.rank for c in scoring_cards}) == len(scoring_cards)

    if slots:
        # Exact Balatro-style 3-phase ordering (verified live 2026-12-20 19:32..19:39):
        # Phase 1: Base hand -> Phase 2: Scoring cards + CARD_PHASE_RULES L->R (with retriggers) -> Phase 3: Insider slots L->R.
        cp_rids = [sl.get("rule") for sl in slots if sl.get("rule") in CARD_PHASE_RULES]
        cp_rumor, cred = _eval_card_phase_slots(scoring_cards, cp_rids, float(st.base_cred), all_face=has_qun_xiang)
        rumor_total = st.base_rumor + cp_rumor

        seen_growth: Dict[str, int] = {}
        flag_applied = set()
        for slot in slots:
            nm = slot.get("name", "")
            rid = slot.get("rule")
            if nm == "血亲之冠" and mods.bloodline_crown and has_flush_type and nm not in flag_applied:
                rumor_total += 60
                flag_applied.add(nm)
            elif nm == "孪生之冠" and mods.twin_crown and has_pair_type and nm not in flag_applied:
                rumor_total += 50
                flag_applied.add(nm)
            elif nm == "默契之冠" and mods.tacit_crown and has_two_pair_type and nm not in flag_applied:
                rumor_total += 60
                flag_applied.add(nm)
            elif nm == "承继之冠" and mods.inherit_crown and has_straight_type and nm not in flag_applied:
                rumor_total += 60
                flag_applied.add(nm)
            elif nm == "互斥集" and mods.mutual_exclusion and distinct_scoring and nm not in flag_applied:
                rumor_total += 60
                flag_applied.add(nm)
            elif nm == "同谋" and mods.conspirator:
                cred += 3 * mods.insider_count
                flag_applied.add(nm)
            elif rid == "qiong_tu_crown":
                if qiong_tu_active:
                    cred += 15.0
            elif rid == "jie_jian":
                if discards_left is not None and discards_left > 0:
                    rumor_total += 25 * discards_left
            elif rid and rid not in CARD_PHASE_RULES:
                dr, dc, cm = _eval_growing_slot_delta(
                    rid, hand_name, scoring_cards, mods, seen_growth,
                    unscored=unscored, plays_left=plays_left,
                )
                rumor_total += dr
                cred += dc
                if cm != 1.0:
                    cred *= cm
            # Slot edition applies immediately after that slot's own trigger.
            rumor_total += int(slot.get("edition_rumor", 0) or 0)
            cred += float(slot.get("edition_cred", 0) or 0)
            if slot.get("edition_euphoria"):
                cred *= 1.5
        # Pick up any crown flags inferred dynamically after slot capture (e.g. crown_bonus_inferred).
        if mods.bloodline_crown and has_flush_type and "血亲之冠" not in flag_applied:
            rumor_total += 60
        if mods.twin_crown and has_pair_type and "孪生之冠" not in flag_applied:
            rumor_total += 50
        if mods.tacit_crown and has_two_pair_type and "默契之冠" not in flag_applied:
            rumor_total += 60
        if mods.inherit_crown and has_straight_type and "承继之冠" not in flag_applied:
            rumor_total += 60
        if mods.mutual_exclusion and distinct_scoring and "互斥集" not in flag_applied:
            rumor_total += 60
        if mods.conspirator and "同谋" not in flag_applied:
            cred += 3 * mods.insider_count
        if mods.global_euphoria:
            cred *= 1.5
    else:
        rumor_bonus = mods.extra_rumor_flat
        if mods.bloodline_crown and has_flush_type:
            rumor_bonus += 60
        if mods.twin_crown and has_pair_type:
            rumor_bonus += 50
        if mods.tacit_crown and has_two_pair_type:
            rumor_bonus += 60
        if mods.inherit_crown and has_straight_type:
            rumor_bonus += 60
        if mods.mutual_exclusion and distinct_scoring:
            rumor_bonus += 60

        owned = mods.owned_rules or {}
        cp_counts = {k: int(v) for k, v in owned.items() if int(v) > 0 and k in CARD_PHASE_RULES}
        cp_rumor, cp_cred, cp_mult = _eval_card_phase(scoring_cards, cp_counts, all_face=has_qun_xiang)
        rule_rumor = cp_rumor
        rule_cred_add = cp_cred
        rule_cred_mult = cp_mult
        for rid, cnt in owned.items():
            if cnt <= 0 or rid in CARD_PHASE_RULES:
                continue
            if rid == "qiong_tu_crown":
                if qiong_tu_active:
                    rule_cred_add += 15.0 * cnt
                continue
            if rid == "jie_jian":
                if discards_left is not None and discards_left > 0:
                    rule_rumor += 25 * discards_left * cnt
                continue
            if rid == "ku_xiu":
                stacks = int(mods.rule_stacks.get("ku_xiu", 0))
                if stacks > 0:
                    rule_cred_mult *= round(1.0 + 0.3 * stacks, 4)
                continue
            if rid == "zui_hou_yi_zhan":
                if plays_left == 1:
                    rule_cred_mult *= 3.0 ** cnt
                continue
            if rid == "qi_zi_crown":
                rule_rumor += 20 * unscored * cnt
                continue
            if rid == "gu_xing_crown":
                rule_cred_add += float(int(mods.rule_stacks.get("gu_xing_crown", 0)) + 4 * unscored * cnt)
                continue
            fn = MODIFIER_RULES.get(rid)
            if fn is None:
                continue
            dr, dc, cm = fn(hand_name, scoring_cards, mods, cnt)
            rule_rumor += dr
            rule_cred_add += dc
            rule_cred_mult *= cm

        rumor_total = st.base_rumor + rumor_bonus + rule_rumor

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

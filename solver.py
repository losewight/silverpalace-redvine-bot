from __future__ import annotations

from collections import Counter
from itertools import combinations, product
from math import comb
import random
from typing import Dict, Iterable, List, Optional, Set, Tuple

from models import Card, HandEval, ModifierState, MovePlan, RANKS, SUITS
from scoring import CARD_PHASE_RULES, score_hand

_RANK_ORDER_LIST: Tuple[str, ...] = ("2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A")
_RANK_TO_IDX: Dict[str, int] = {r: i for i, r in enumerate(_RANK_ORDER_LIST)}
_SUIT_TO_IDX: Dict[str, int] = {s: i for i, s in enumerate(SUITS)}

_R_PTS: Tuple[int, ...] = (2, 3, 4, 5, 6, 7, 8, 9, 10, 10, 10, 10, 11)
_R_ODD: Tuple[int, ...] = (0, 1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 1)
_R_EVEN: Tuple[int, ...] = (1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0)
_R_FACE: Tuple[int, ...] = (0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 0)
_R_KQ: Tuple[int, ...] = (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 0)

# Hand type indices for _FastHandScorer
_HT_NAMES: Tuple[str, ...] = ("散证", "成对", "双发", "三条", "同族", "连环", "三二互证", "四条", "同花顺")
_HT_IS_PAIR: Tuple[bool, ...] = (False, True, True, True, False, False, True, True, False)
_HT_IS_TWO_PAIR: Tuple[bool, ...] = (False, False, True, False, False, False, True, False, False)
_HT_IS_FLUSH: Tuple[bool, ...] = (False, False, False, False, True, False, False, False, True)
_HT_IS_STRAIGHT: Tuple[bool, ...] = (False, False, False, False, False, True, False, False, True)

_STRAIGHT_WINDOWS: Tuple[Tuple[int, Tuple[int, ...]], ...] = (
    (0b1000000001111, (12, 0, 1, 2, 3)),
) + tuple(
    (0b11111 << s, (s, s + 1, s + 2, s + 3, s + 4))
    for s in range(9)
)
_STRAIGHT_MASKS_SET = frozenset(m for m, _ in _STRAIGHT_WINDOWS)
# 牌桌手牌花色从左到右顺序：月牙(M=3) < 蔷薇(R=0) < 雪花(S=1) < 羽毛(F=2)。
_GAME_SUIT_ORDER: Tuple[int, ...] = (1, 2, 3, 0)

# 跳跃（tiao_yue）：五张不同点数、相邻点数差 1~2 的窗口。
_JUMP_WINDOWS: Tuple[Tuple[int, Tuple[int, ...]], ...] = tuple(
    (sum(1 << i for i in combo), combo)
    for combo in combinations(range(13), 5)
    if all(1 <= b - a <= 2 for a, b in zip(combo, combo[1:]))
)
_JUMP_ONLY_WINDOWS: Tuple[Tuple[int, Tuple[int, ...]], ...] = tuple(
    (m, w) for m, w in _JUMP_WINDOWS if m not in _STRAIGHT_MASKS_SET
)
_STRAIGHT_ORDER_MASKS: Tuple[Tuple[int, Tuple[int, ...]], ...] = tuple(
    (m, tuple(ri + 2 for ri in w)) for m, w in _STRAIGHT_WINDOWS
)
_JUMP_ONLY_ORDER_MASKS: Tuple[Tuple[int, Tuple[int, ...]], ...] = tuple(
    (m, tuple(ri + 2 for ri in w)) for m, w in _JUMP_ONLY_WINDOWS
)
_JUMP_MASKS_SET = frozenset(m for m, _ in _JUMP_WINDOWS)
_STRAIGHT_MATCH_CACHE: Dict[int, Tuple[Tuple[int, ...], ...]] = {}
_JUMP_MATCH_CACHE: Dict[int, Tuple[Tuple[int, ...], ...]] = {}


def _straight_matches(mask: int) -> Tuple[Tuple[int, ...], ...]:
    res = _STRAIGHT_MATCH_CACHE.get(mask)
    if res is not None:
        return res
    if mask.bit_count() < 5:
        out: Tuple[Tuple[int, ...], ...] = ()
    else:
        out = tuple(w for m, w in _STRAIGHT_WINDOWS if (mask & m) == m)
    _STRAIGHT_MATCH_CACHE[mask] = out
    return out


def _jump_matches(mask: int) -> Tuple[Tuple[int, ...], ...]:
    """返回 mask 中所有非连续跳跃顺子（差值 1~2 且跨度 >4），按 gap<=2 分段剪枝并缓存。"""
    res = _JUMP_MATCH_CACHE.get(mask)
    if res is not None:
        return res
    if mask.bit_count() < 5:
        out: Tuple[Tuple[int, ...], ...] = ()
    else:
        ranks = [i for i in range(13) if (mask >> i) & 1]
        found: List[Tuple[int, ...]] = []
        seg_start = 0
        n_r = len(ranks)
        while seg_start < n_r:
            seg_end = seg_start + 1
            while seg_end < n_r and ranks[seg_end] - ranks[seg_end - 1] <= 2:
                seg_end += 1
            seg = ranks[seg_start:seg_end]
            seg_len = len(seg)
            if seg_len >= 5:
                if seg_len == 5:
                    if seg[4] - seg[0] > 4:
                        found.append((seg[0], seg[1], seg[2], seg[3], seg[4]))
                else:
                    def _dfs(idx: int, path: List[int]) -> None:
                        rem = 5 - len(path)
                        if rem == 0:
                            if path[4] - path[0] > 4:
                                found.append((path[0], path[1], path[2], path[3], path[4]))
                            return
                        prev = path[-1]
                        limit = seg_len - rem + 1
                        for j in range(idx, limit):
                            rv = seg[j]
                            if rv - prev > 2:
                                break
                            path.append(rv)
                            _dfs(j + 1, path)
                            path.pop()
                    for i0 in range(seg_len - 4):
                        _dfs(i0 + 1, [seg[i0]])
            seg_start = seg_end
        out = tuple(found)
    _JUMP_MATCH_CACHE[mask] = out
    return out

_COMBOS_5: Dict[int, Tuple[Tuple[int, int, int, int, int], ...]] = {
    n: tuple(combinations(range(n), 5)) for n in range(5, 14)
}

_SUIT_RULE_IDS = ("xue_qiang_crown", "shuang_xue_crown", "chang_feng_crown", "jin_yue_crown")
_RULE_TO_SUIT_IDX = {
    "xue_qiang_crown": 0,   # R
    "shuang_xue_crown": 1,  # S
    "chang_feng_crown": 2,  # F
    "jin_yue_crown": 3,     # M
}
_SMEARED_SUIT_IDX: Tuple[int, ...] = (0, 1, 1, 0)  # R/M -> 0, S/F -> 1
_SMEARED_SUIT_STR: Dict[str, str] = {"R": "R", "M": "R", "S": "S", "F": "S"}


def _card_to_cid(c: Card) -> int:
    return (_RANK_TO_IDX[c.rank] << 2) | _SUIT_TO_IDX[c.suit]


class _FastHandScorer:
    """Exact integer/bitmask mirror of scoring.score_hand for high-speed Monte-Carlo evaluation.

    Evaluates only non-dominated unique scoring-card subsets (typically 8-20 vs 218 brute force)
    while staying mathematically identical to scoring.score_hand for all modeled rules and slots.
    """

    def __init__(
        self,
        mods: ModifierState,
        discards_left: Optional[int] = None,
        plays_left: Optional[int] = None,
    ) -> None:
        self.base_rumor: Tuple[int, ...] = tuple(int(mods.hand_levels[nm].base_rumor) for nm in _HT_NAMES)
        self.base_cred: Tuple[float, ...] = tuple(float(mods.hand_levels[nm].base_cred) for nm in _HT_NAMES)
        self.levels: Tuple[int, ...] = tuple(int(mods.hand_levels[nm].level) for nm in _HT_NAMES)
        self.total_level: int = sum(self.levels)
        self.discards_left: Optional[int] = discards_left
        self.qiong_tu_active: bool = (discards_left is not None and discards_left >= 2)
        self.zui_hou_active: bool = (plays_left == 1)
        self.insider_count: int = int(mods.insider_count)
        self.global_euphoria: bool = bool(mods.global_euphoria)

        slots = mods.insider_slots or []
        self.use_slots: bool = bool(slots)
        self.rules: Dict[str, int] = {k: int(v) for k, v in (mods.owned_rules or {}).items() if int(v) > 0}
        self.stacks: Dict[str, int] = {k: int(v) for k, v in (mods.rule_stacks or {}).items()}

        # Precompute per-cid (0..51) card-phase increments.
        cp_slot_rids: List[str] = []
        if self.use_slots:
            cp_counts: Dict[str, int] = {}
            slot_rids: Set[str] = set()
            for sl in slots:
                rid = sl.get("rule")
                if rid:
                    slot_rids.add(rid)
                if rid in CARD_PHASE_RULES:
                    cp_counts[rid] = cp_counts.get(rid, 0) + 1
                    cp_slot_rids.append(rid)
            self.card_rules = cp_counts
            self.has_tong_meng: bool = ("tong_meng" in slot_rids)
            self.has_fu_she: bool = ("fu_she" in slot_rids)
            self.has_qun_xiang: bool = ("qun_xiang" in slot_rids)
            self.jump: bool = bool(getattr(mods, "jump", False)) or ("tiao_yue" in slot_rids)
            self.has_unscored_rule: bool = (not self.has_fu_she) and (
                "qi_zi_crown" in slot_rids or "gu_xing_crown" in slot_rids
            )
            self.has_pair_or_tp_rule: bool = bool(
                mods.twin_crown or mods.tacit_crown
                or ("shuang_zi_crown" in slot_rids)
                or ("shuang_she_crown" in slot_rids)
                or ("jing_zhong_crown" in slot_rids)
            )
        else:
            self.card_rules = {k: v for k, v in self.rules.items() if k in CARD_PHASE_RULES}
            self.has_tong_meng = self.rules.get("tong_meng", 0) > 0
            self.has_fu_she = self.rules.get("fu_she", 0) > 0
            self.has_qun_xiang = self.rules.get("qun_xiang", 0) > 0
            self.jump = bool(getattr(mods, "jump", False)) or (self.rules.get("tiao_yue", 0) > 0)
            self.has_unscored_rule = (not self.has_fu_she) and (
                self.rules.get("qi_zi_crown", 0) > 0 or self.rules.get("gu_xing_crown", 0) > 0
            )
            self.has_pair_or_tp_rule = bool(
                mods.twin_crown or mods.tacit_crown
                or self.rules.get("shuang_zi_crown", 0) > 0
                or self.rules.get("shuang_she_crown", 0) > 0
                or self.rules.get("jing_zhong_crown", 0) > 0
            )
        self.straight_masks = (_STRAIGHT_MASKS_SET | _JUMP_MASKS_SET) if self.jump else _STRAIGHT_MASKS_SET

        r_ji = self.card_rules.get("ji_shu_zhi_shang", 0)
        r_ou = self.card_rules.get("ou_shu_zhi_shang", 0)
        r_ak = self.card_rules.get("an_ke", 0)
        r_cj = self.card_rules.get("chu_jun_crown", 0)
        r_sx = self.card_rules.get("shou_xiu", 0)
        r_jm = self.card_rules.get("jia_mian", 0)
        r_qq = self.card_rules.get("qi_qiao_crown", 0)
        r_oh = self.card_rules.get("ou_he_crown", 0)
        r_sl = self.card_rules.get("shang_liu_jie_ceng", 0)
        suit_add = [
            3.0 * self.card_rules.get("xue_qiang_crown", 0),
            3.0 * self.card_rules.get("shuang_xue_crown", 0),
            3.0 * self.card_rules.get("chang_feng_crown", 0),
            3.0 * self.card_rules.get("jin_yue_crown", 0),
        ]

        c_rumor = [0] * 52
        c_cred = [0.0] * 52
        c_kq_exp = [0] * 52
        c_prio = [0.0] * 52
        c_cred_mul = [1.0] * 52
        c_cred_add = [0.0] * 52
        eff_rids = [r for r in cp_slot_rids if r not in ("ji_shu_zhi_shang", "ou_shu_zhi_shang", "an_ke")]
        for ri in range(13):
            pt = _R_PTS[ri]
            odd = _R_ODD[ri]
            ev = _R_EVEN[ri]
            fc = 1 if (self.has_qun_xiang or _R_FACE[ri]) else 0
            kq = _R_KQ[ri]
            trig = 1 + (r_ji if odd else 0) + (r_ou if ev else 0) + (r_ak if fc else 0)
            rum = trig * (pt + 3 * r_cj + (31 * r_qq if odd else 0) + (30 * r_sl if fc else 0))
            crd_base = trig * (2.0 * r_cj + (6.0 * r_sx if fc else 0.0) + (4.0 * r_oh if ev else 0.0))
            kq_e = trig * r_jm if kq else 0
            for si in range(4):
                cid = (ri << 2) | si
                sa = trig * suit_add[si]
                c_rumor[cid] = rum
                c_cred[cid] = crd_base + sa
                c_kq_exp[cid] = kq_e
                c_prio[cid] = (kq_e * 1000.0) + (crd_base + sa) * 10.0 + rum + ri * 0.01
                if self.use_slots and r_jm:
                    m, b = 1.0, 0.0
                    for _ in range(trig):
                        for rid in eff_rids:
                            if rid == "chu_jun_crown":
                                b += 2.0
                            elif rid == "ou_he_crown":
                                if ev:
                                    b += 4.0
                            elif rid == "shou_xiu":
                                if fc:
                                    b += 6.0
                            elif rid == "jia_mian":
                                if kq:
                                    m *= 2.0
                                    b *= 2.0
                            elif rid == "xue_qiang_crown":
                                if si == 0:
                                    b += 3.0
                            elif rid == "shuang_xue_crown":
                                if si == 1:
                                    b += 3.0
                            elif rid == "chang_feng_crown":
                                if si == 2:
                                    b += 3.0
                            elif rid == "jin_yue_crown":
                                if si == 3:
                                    b += 3.0
                    c_cred_mul[cid] = m
                    c_cred_add[cid] = b

        self.c_rumor: Tuple[int, ...] = tuple(c_rumor)
        self.c_cred: Tuple[float, ...] = tuple(c_cred)
        self.c_kq_exp: Tuple[int, ...] = tuple(c_kq_exp)
        self.c_prio: Tuple[float, ...] = tuple(c_prio)
        self.c_cred_mul: Tuple[float, ...] = tuple(c_cred_mul)
        self.c_cred_add: Tuple[float, ...] = tuple(c_cred_add)
        self.has_card_cred: bool = any(x != 0.0 for x in c_cred)
        self.has_kq_mult: bool = r_jm > 0
        self.has_ordered_card_phase: bool = bool(self.use_slots and self.has_kq_mult and self.has_card_cred)
        self.has_suit_rule: bool = any(x > 0.0 for x in suit_add)
        self.has_odd_even_or_face_bonus: bool = bool(r_ji or r_ou or r_ak or r_sx or r_jm or r_qq or r_oh or r_sl)

        # Precompute Phase 3 per-hand-type flat bonuses (or ordered slot ops for insider_slots mode).
        if self.use_slots:
            ops: List[Tuple] = []
            seen_g: Set[str] = set()
            flag_applied: Set[str] = set()
            for sl in slots:
                nm = sl.get("name", "")
                rid = sl.get("rule")
                if nm == "血亲之冠" and mods.bloodline_crown and nm not in flag_applied:
                    ops.append(("flag_r_flush", 60))
                    flag_applied.add(nm)
                elif nm == "孪生之冠" and mods.twin_crown and nm not in flag_applied:
                    ops.append(("flag_r_pair", 50))
                    flag_applied.add(nm)
                elif nm == "默契之冠" and mods.tacit_crown and nm not in flag_applied:
                    ops.append(("flag_r_tp", 60))
                    flag_applied.add(nm)
                elif nm == "承继之冠" and mods.inherit_crown and nm not in flag_applied:
                    ops.append(("flag_r_str", 60))
                    flag_applied.add(nm)
                elif nm == "互斥集" and mods.mutual_exclusion and nm not in flag_applied:
                    ops.append(("flag_r_mutex", 60))
                    flag_applied.add(nm)
                elif nm == "同谋" and mods.conspirator:
                    ops.append(("c_add", 3.0 * self.insider_count))
                    flag_applied.add(nm)
                elif rid == "qiong_tu_crown":
                    if self.qiong_tu_active:
                        ops.append(("c_add", 15.0))
                elif rid == "jie_jian":
                    if discards_left is not None and discards_left > 0:
                        ops.append(("r_add", 25 * discards_left))
                elif rid and rid not in CARD_PHASE_RULES:
                    if rid == "qin_yu_ai":
                        ops.append(("cm_flush", 2.0))
                    elif rid == "ku_xiu":
                        first = rid not in seen_g
                        seen_g.add(rid)
                        k_st = int(self.stacks.get(rid, 0)) if first else 0
                        if k_st > 0:
                            ops.append(("c_mul", round(1.0 + 0.3 * k_st, 4)))
                    elif rid == "shun_yu_cong":
                        ops.append(("cm_str", 3.0))
                    elif rid == "san_wei_crown":
                        ops.append(("r_trips_fh", 80))
                    elif rid == "gao_deng_jiao_yu":
                        ops.append(("r_gd", 15))
                    elif rid == "zhong_zhe_crown":
                        ops.append(("c_trips_fh", 12.0))
                    elif rid == "jing_zhong_crown":
                        ops.append(("c_tp", 10.0))
                    elif rid == "tong_le_crown":
                        ops.append(("c_flush", 10.0))
                    elif rid == "liu_tang_crown":
                        ops.append(("c_str", 12.0))
                    elif rid == "er_jin_crown":
                        ops.append(("c_len2", 15.0))
                    elif rid == "gong_xin_crown":
                        ops.append(("c_add", float(2 * self.total_level)))
                    elif rid == "shuang_zi_crown":
                        ops.append(("c_pair", 8.0))
                    elif rid == "bao_he_ji":
                        first = rid not in seen_g
                        seen_g.add(rid)
                        base = float(self.stacks.get(rid, 0)) if first else 0.0
                        ops.append(("c_bao_he", base))
                    elif rid == "shuang_she_crown":
                        first = rid not in seen_g
                        seen_g.add(rid)
                        base = float(self.stacks.get(rid, 0)) if first else 0.0
                        ops.append(("c_shuang_she", base))
                    elif rid == "jie_lv_crown":
                        first = rid not in seen_g
                        seen_g.add(rid)
                        base = int(self.stacks.get(rid, 0)) if first else 0
                        ops.append(("r_jie_lv", base))
                    elif rid == "gu_xing_crown":
                        first = rid not in seen_g
                        seen_g.add(rid)
                        base = float(self.stacks.get(rid, 0)) if first else 0.0
                        ops.append(("c_gu_xing", base))
                    elif rid == "qi_zi_crown":
                        ops.append(("r_unsc", 20))
                    elif rid == "zui_hou_yi_zhan":
                        if self.zui_hou_active:
                            ops.append(("c_mul", 3.0))
                er = int(sl.get("edition_rumor", 0) or 0)
                ec = float(sl.get("edition_cred", 0) or 0)
                if er:
                    ops.append(("r_add", er))
                if ec:
                    ops.append(("c_add", ec))
                if sl.get("edition_euphoria"):
                    ops.append(("c_mul", 1.5))

            if mods.bloodline_crown and "血亲之冠" not in flag_applied:
                ops.append(("flag_r_flush", 60))
            if mods.twin_crown and "孪生之冠" not in flag_applied:
                ops.append(("flag_r_pair", 50))
            if mods.tacit_crown and "默契之冠" not in flag_applied:
                ops.append(("flag_r_tp", 60))
            if mods.inherit_crown and "承继之冠" not in flag_applied:
                ops.append(("flag_r_str", 60))
            if mods.mutual_exclusion and "互斥集" not in flag_applied:
                ops.append(("flag_r_mutex", 60))
            if mods.conspirator and "同谋" not in flag_applied:
                ops.append(("c_add", 3.0 * self.insider_count))
            if self.global_euphoria:
                ops.append(("c_mul", 1.5))
            self.slot_ops: Tuple[Tuple, ...] = tuple(ops)
            self._legacy_r_by_ht: Tuple[int, ...] = ()
            self._legacy_c_add_by_ht: Tuple[float, ...] = ()
            self._legacy_c_mult_by_ht: Tuple[float, ...] = ()
            self._legacy_unsc_r: int = 0
            self._legacy_unsc_c: float = 0.0
            self._legacy_er_jin_c: float = 0.0
            self._legacy_bao_he_c: float = 0.0
            self._legacy_pair_extra_r: int = 0
            self._legacy_pair_extra_c: float = 0.0
            self._legacy_tp_extra_r: int = 0
            self._legacy_tp_extra_c: float = 0.0
        else:
            self.slot_ops = ()
            r_list = []
            ca_list = []
            cm_list = []
            unsc_r = 0
            unsc_c = 0.0
            er_jin_c = 0.0
            bao_he_c = 0.0
            for rid, cnt in self.rules.items():
                if rid == "qi_zi_crown":
                    unsc_r += 20 * cnt
                elif rid == "gu_xing_crown":
                    unsc_c += 4.0 * cnt
                elif rid == "er_jin_crown":
                    er_jin_c += 15.0 * cnt
                elif rid == "bao_he_ji":
                    bao_he_c += 4.0 * cnt
            self._legacy_unsc_r = unsc_r
            self._legacy_unsc_c = unsc_c
            self._legacy_er_jin_c = er_jin_c
            self._legacy_bao_he_c = bao_he_c
            self._legacy_pair_extra_r = 50 if mods.twin_crown else 0
            self._legacy_pair_extra_c = (
                8.0 * self.rules.get("shuang_zi_crown", 0)
                + 8.0 * self.rules.get("shuang_she_crown", 0)
            )
            self._legacy_tp_extra_r = 60 if mods.tacit_crown else 0
            self._legacy_tp_extra_c = 10.0 * self.rules.get("jing_zhong_crown", 0)
            for ht in range(9):
                nm = _HT_NAMES[ht]
                is_f = _HT_IS_FLUSH[ht]
                is_p = _HT_IS_PAIR[ht]
                is_tp = _HT_IS_TWO_PAIR[ht]
                is_s = _HT_IS_STRAIGHT[ht]
                rb = int(mods.extra_rumor_flat)
                if mods.bloodline_crown and is_f:
                    rb += 60
                if mods.twin_crown and is_p:
                    rb += 50
                if mods.tacit_crown and is_tp:
                    rb += 60
                if mods.inherit_crown and is_s:
                    rb += 60
                ca = float(mods.extra_cred_flat) + (3.0 * self.insider_count if mods.conspirator else 0.0)
                cm = 1.0
                for rid, cnt in self.rules.items():
                    if rid in CARD_PHASE_RULES:
                        continue
                    if rid == "qiong_tu_crown":
                        if self.qiong_tu_active:
                            ca += 15.0 * cnt
                    elif rid == "jie_jian":
                        if discards_left is not None and discards_left > 0:
                            rb += 25 * discards_left * cnt
                    elif rid == "ku_xiu":
                        k_st = int(self.stacks.get(rid, 0))
                        if k_st > 0:
                            cm *= round(1.0 + 0.3 * k_st, 4)
                    elif rid == "qin_yu_ai" and is_f:
                        cm *= 2.0 ** cnt
                    elif rid == "shun_yu_cong" and is_s:
                        cm *= 3.0 ** cnt
                    elif rid == "san_wei_crown" and ht in (3, 6):
                        rb += 80 * cnt
                    elif rid == "gao_deng_jiao_yu":
                        rb += 15 * self.levels[ht] * cnt
                    elif rid == "zhong_zhe_crown" and ht in (3, 6):
                        ca += 12.0 * cnt
                    elif rid == "jing_zhong_crown" and is_tp:
                        ca += 10.0 * cnt
                    elif rid == "tong_le_crown" and is_f:
                        ca += 10.0 * cnt
                    elif rid == "liu_tang_crown" and is_s:
                        ca += 12.0 * cnt
                    elif rid == "gong_xin_crown":
                        ca += float(2 * self.total_level * cnt)
                    elif rid == "shuang_zi_crown" and is_p:
                        ca += 8.0 * cnt
                    elif rid == "bao_he_ji":
                        ca += float(self.stacks.get(rid, 0))
                    elif rid == "shuang_she_crown":
                        ca += float(self.stacks.get(rid, 0) + (8 * cnt if is_p else 0))
                    elif rid == "jie_lv_crown":
                        rb += int(self.stacks.get(rid, 0) + (15 * cnt if is_s else 0))
                    elif rid == "gu_xing_crown":
                        ca += float(self.stacks.get(rid, 0))
                    elif rid == "zui_hou_yi_zhan":
                        if self.zui_hou_active:
                            cm *= 3.0 ** cnt
                if self.global_euphoria:
                    cm *= 1.5
                r_list.append(self.base_rumor[ht] + rb)
                ca_list.append(ca)
                cm_list.append(self.base_cred[ht] * cm)
            self._legacy_r_by_ht = tuple(r_list)
            self._legacy_c_add_by_ht = tuple(ca_list)
            self._legacy_c_mult_by_ht = tuple(cm_list)

        self.has_mutex_rule: bool = bool(mods.mutual_exclusion)
        self.has_euphoria_slot: bool = any(sl.get("edition_euphoria") for sl in slots) if self.use_slots else self.global_euphoria

    def eval_cids(self, ht: int, sc_cids: Tuple[int, ...], distinct_ok: bool = True, unscored: int = 0) -> int:
        c_rumor = self.c_rumor
        flush_p = False
        flush_tp = False
        if ht == 4 and self.has_pair_or_tp_rule and len(sc_cids) >= 2:
            m1 = 0
            dup_mask = 0
            for cid in sc_cids:
                b = 1 << (cid >> 2)
                if m1 & b:
                    dup_mask |= b
                else:
                    m1 |= b
            if dup_mask:
                flush_p = True
                if dup_mask & (dup_mask - 1):
                    flush_tp = True

        if not self.use_slots:
            c_cred = self.c_cred
            c_kq_exp = self.c_kq_exp
            rum_cards = 0
            cred_cards = 0.0
            kq_exp = 0
            for cid in sc_cids:
                rum_cards += c_rumor[cid]
                cred_cards += c_cred[cid]
                kq_exp += c_kq_exp[cid]
            sc_len = len(sc_cids)
            rumor_total = self._legacy_r_by_ht[ht] + rum_cards + self._legacy_unsc_r * unscored
            if self.has_mutex_rule and sc_len >= 2 and distinct_ok:
                rumor_total += 60
            cm = self._legacy_c_mult_by_ht[ht]
            if kq_exp:
                cm *= (2.0 ** kq_exp)
            cred = cm + self._legacy_c_add_by_ht[ht] + cred_cards + self._legacy_unsc_c * unscored
            if flush_p:
                rumor_total += self._legacy_pair_extra_r
                cred += self._legacy_pair_extra_c
            if flush_tp:
                rumor_total += self._legacy_tp_extra_r
                cred += self._legacy_tp_extra_c
            if sc_len == 2 and self._legacy_er_jin_c:
                cred += self._legacy_er_jin_c
            if sc_len == 5 and self._legacy_bao_he_c:
                cred += self._legacy_bao_he_c
            return int(rumor_total * cred + 1e-9)

        if self.has_ordered_card_phase:
            rum_cards = 0
            cred = self.base_cred[ht]
            c_mul = self.c_cred_mul
            c_add = self.c_cred_add
            for cid in sc_cids:
                rum_cards += c_rumor[cid]
                cred = cred * c_mul[cid] + c_add[cid]
        else:
            c_cred = self.c_cred
            c_kq_exp = self.c_kq_exp
            rum_cards = 0
            cred_cards = 0.0
            kq_exp = 0
            for cid in sc_cids:
                rum_cards += c_rumor[cid]
                cred_cards += c_cred[cid]
                kq_exp += c_kq_exp[cid]
            cred = self.base_cred[ht] + cred_cards
            if kq_exp:
                cred *= (2.0 ** kq_exp)
        rumor_total = self.base_rumor[ht] + rum_cards
        is_f = _HT_IS_FLUSH[ht]
        is_p = _HT_IS_PAIR[ht] or flush_p
        is_tp = _HT_IS_TWO_PAIR[ht] or flush_tp
        is_s = _HT_IS_STRAIGHT[ht]
        sc_len = len(sc_cids)
        lv = self.levels[ht]
        for op in self.slot_ops:
            tag = op[0]
            if tag == "c_add":
                cred += op[1]
            elif tag == "r_add":
                rumor_total += op[1]
            elif tag == "c_mul":
                cred *= op[1]
            elif tag == "flag_r_flush":
                if is_f:
                    rumor_total += op[1]
            elif tag == "flag_r_pair":
                if is_p:
                    rumor_total += op[1]
            elif tag == "flag_r_tp":
                if is_tp:
                    rumor_total += op[1]
            elif tag == "flag_r_str":
                if is_s:
                    rumor_total += op[1]
            elif tag == "flag_r_mutex":
                if sc_len >= 2 and distinct_ok:
                    rumor_total += op[1]
            elif tag == "cm_flush":
                if is_f:
                    cred *= op[1]
            elif tag == "cm_str":
                if is_s:
                    cred *= op[1]
            elif tag == "r_trips_fh":
                if ht == 3 or ht == 6:
                    rumor_total += op[1]
            elif tag == "r_gd":
                rumor_total += op[1] * lv
            elif tag == "c_trips_fh":
                if ht == 3 or ht == 6:
                    cred += op[1]
            elif tag == "c_tp":
                if is_tp:
                    cred += op[1]
            elif tag == "c_flush":
                if is_f:
                    cred += op[1]
            elif tag == "c_str":
                if is_s:
                    cred += op[1]
            elif tag == "c_len2":
                if sc_len == 2:
                    cred += op[1]
            elif tag == "c_pair":
                if is_p:
                    cred += op[1]
            elif tag == "c_bao_he":
                cred += op[1] + (4.0 if sc_len == 5 else 0.0)
            elif tag == "c_shuang_she":
                cred += op[1] + (8.0 if is_p else 0.0)
            elif tag == "r_jie_lv":
                rumor_total += op[1] + (15 if is_s else 0)
            elif tag == "r_unsc":
                rumor_total += op[1] * unscored
            elif tag == "c_gu_xing":
                cred += op[1] + 4.0 * unscored
        return int(rumor_total * cred + 1e-9)

    def _best_score_exact(self, cids: List[int], cap: Optional[int] = None) -> int:
        """Pure-integer exact 1..5 subset search for splash (辐射) or unscored-card crowns (弃子/孤行)."""
        n = len(cids)
        max_k = 5 if n >= 5 else n
        smeared = self.has_tong_meng
        splash = self.has_fu_she
        straight_masks = self.straight_masks
        eval_cids = self.eval_cids
        cids_t = tuple(cids)
        ris = tuple(c >> 2 for c in cids_t)
        sis = tuple(_SMEARED_SUIT_IDX[c & 3] if smeared else (c & 3) for c in cids_t)
        bits = tuple(1 << r for r in ris)
        pts = tuple(_R_PTS[r] for r in ris)
        rcnt = [0] * 13
        best = 0

        if max_k == 5:
            for a, b, c, d, e in combinations(range(n), 5):
                ra, rb, rc, rd, re = ris[a], ris[b], ris[c], ris[d], ris[e]
                rmask = bits[a] | bits[b] | bits[c] | bits[d] | bits[e]
                bc = rmask.bit_count()
                s0 = sis[a]
                is_flush = (sis[b] == s0 and sis[c] == s0 and sis[d] == s0 and sis[e] == s0)
                if bc == 5:
                    is_straight = rmask in straight_masks
                    if is_flush and is_straight:
                        ht = 8
                        sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                        unsc = 0
                        distinct_ok = True
                    elif is_flush:
                        ht = 4
                        sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                        unsc = 0
                        distinct_ok = True
                    elif is_straight:
                        ht = 5
                        sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                        unsc = 0
                        distinct_ok = True
                    else:
                        ht = 0
                        if splash:
                            sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                            unsc = 0
                            distinct_ok = True
                        else:
                            hi_i = a
                            hi_p, hi_r = pts[a], ra
                            if (pts[b], rb) > (hi_p, hi_r):
                                hi_i, hi_p, hi_r = b, pts[b], rb
                            if (pts[c], rc) > (hi_p, hi_r):
                                hi_i, hi_p, hi_r = c, pts[c], rc
                            if (pts[d], rd) > (hi_p, hi_r):
                                hi_i, hi_p, hi_r = d, pts[d], rd
                            if (pts[e], re) > (hi_p, hi_r):
                                hi_i = e
                            sc_cids = (cids_t[hi_i],)
                            unsc = 4
                            distinct_ok = False
                else:
                    rcnt[ra] += 1
                    rcnt[rb] += 1
                    rcnt[rc] += 1
                    rcnt[rd] += 1
                    rcnt[re] += 1
                    va, vb, vc, vd, ve = rcnt[ra], rcnt[rb], rcnt[rc], rcnt[rd], rcnt[re]
                    # Maximum multiplicity and distinct pair/trip structure from bc in {2,3,4}.
                    if bc == 2:
                        # 4+1 or 3+2
                        c1 = va if va >= vb else vb
                        if vc > c1:
                            c1 = vc
                        if vd > c1:
                            c1 = vd
                        if ve > c1:
                            c1 = ve
                        if c1 == 4:
                            ht = 7
                            if splash:
                                sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                                unsc = 0
                            else:
                                sc_list = []
                                if va == 4:
                                    sc_list.append(cids_t[a])
                                if vb == 4:
                                    sc_list.append(cids_t[b])
                                if vc == 4:
                                    sc_list.append(cids_t[c])
                                if vd == 4:
                                    sc_list.append(cids_t[d])
                                if ve == 4:
                                    sc_list.append(cids_t[e])
                                sc_cids = tuple(sc_list)
                                unsc = 1
                        else:
                            ht = 6
                            sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                            unsc = 0
                    elif bc == 3:
                        # 3+1+1 or 2+2+1
                        c1 = va if va >= vb else vb
                        if vc > c1:
                            c1 = vc
                        if vd > c1:
                            c1 = vd
                        if ve > c1:
                            c1 = ve
                        if c1 == 3:
                            ht = 3 if not is_flush else 4
                            if is_flush or splash:
                                sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                                unsc = 0
                            else:
                                sc_list = []
                                if va == 3:
                                    sc_list.append(cids_t[a])
                                if vb == 3:
                                    sc_list.append(cids_t[b])
                                if vc == 3:
                                    sc_list.append(cids_t[c])
                                if vd == 3:
                                    sc_list.append(cids_t[d])
                                if ve == 3:
                                    sc_list.append(cids_t[e])
                                sc_cids = tuple(sc_list)
                                unsc = 2
                        else:
                            ht = 2 if not is_flush else 4
                            if is_flush or splash:
                                sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                                unsc = 0
                            else:
                                sc_list = []
                                if va == 2:
                                    sc_list.append(cids_t[a])
                                if vb == 2:
                                    sc_list.append(cids_t[b])
                                if vc == 2:
                                    sc_list.append(cids_t[c])
                                if vd == 2:
                                    sc_list.append(cids_t[d])
                                if ve == 2:
                                    sc_list.append(cids_t[e])
                                sc_cids = tuple(sc_list)
                                unsc = 1
                    else:
                        # bc == 4 -> 2+1+1+1
                        ht = 4 if is_flush else 1
                        if is_flush or splash:
                            sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d], cids_t[e])
                            unsc = 0
                        else:
                            sc_list = []
                            if va == 2:
                                sc_list.append(cids_t[a])
                            if vb == 2:
                                sc_list.append(cids_t[b])
                            if vc == 2:
                                sc_list.append(cids_t[c])
                            if vd == 2:
                                sc_list.append(cids_t[d])
                            if ve == 2:
                                sc_list.append(cids_t[e])
                            sc_cids = tuple(sc_list)
                            unsc = 3
                    distinct_ok = False
                    rcnt[ra] = 0
                    rcnt[rb] = 0
                    rcnt[rc] = 0
                    rcnt[rd] = 0
                    rcnt[re] = 0
                val = eval_cids(ht, sc_cids, distinct_ok, unscored=unsc)
                if val > best:
                    best = val
                    if cap is not None and best >= cap:
                        return best

        if max_k >= 4:
            for a, b, c, d in combinations(range(n), 4):
                ra, rb, rc, rd = ris[a], ris[b], ris[c], ris[d]
                rmask = bits[a] | bits[b] | bits[c] | bits[d]
                bc = rmask.bit_count()
                if bc == 4:
                    if splash:
                        sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d])
                        unsc = 0
                        distinct_ok = True
                    else:
                        hi_i = a
                        hi_p, hi_r = pts[a], ra
                        if (pts[b], rb) > (hi_p, hi_r):
                            hi_i, hi_p, hi_r = b, pts[b], rb
                        if (pts[c], rc) > (hi_p, hi_r):
                            hi_i, hi_p, hi_r = c, pts[c], rc
                        if (pts[d], rd) > (hi_p, hi_r):
                            hi_i = d
                        sc_cids = (cids_t[hi_i],)
                        unsc = 3
                        distinct_ok = False
                    val = eval_cids(0, sc_cids, distinct_ok, unscored=unsc)
                else:
                    rcnt[ra] += 1
                    rcnt[rb] += 1
                    rcnt[rc] += 1
                    rcnt[rd] += 1
                    va, vb, vc, vd = rcnt[ra], rcnt[rb], rcnt[rc], rcnt[rd]
                    if bc == 1:
                        ht = 7
                        sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d])
                        unsc = 0
                    elif bc == 2:
                        if va == 2:
                            ht = 2
                            sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d])
                            unsc = 0
                        else:
                            ht = 3
                            if splash:
                                sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d])
                                unsc = 0
                            else:
                                sc_list = []
                                if va == 3:
                                    sc_list.append(cids_t[a])
                                if vb == 3:
                                    sc_list.append(cids_t[b])
                                if vc == 3:
                                    sc_list.append(cids_t[c])
                                if vd == 3:
                                    sc_list.append(cids_t[d])
                                sc_cids = tuple(sc_list)
                                unsc = 1
                    else:
                        ht = 1
                        if splash:
                            sc_cids = (cids_t[a], cids_t[b], cids_t[c], cids_t[d])
                            unsc = 0
                        else:
                            sc_list = []
                            if va == 2:
                                sc_list.append(cids_t[a])
                            if vb == 2:
                                sc_list.append(cids_t[b])
                            if vc == 2:
                                sc_list.append(cids_t[c])
                            if vd == 2:
                                sc_list.append(cids_t[d])
                            sc_cids = tuple(sc_list)
                            unsc = 2
                    rcnt[ra] = 0
                    rcnt[rb] = 0
                    rcnt[rc] = 0
                    rcnt[rd] = 0
                    val = eval_cids(ht, sc_cids, False, unscored=unsc)
                if val > best:
                    best = val
                    if cap is not None and best >= cap:
                        return best

        if max_k >= 3:
            for a, b, c in combinations(range(n), 3):
                ra, rb, rc = ris[a], ris[b], ris[c]
                if ra != rb and ra != rc and rb != rc:
                    if splash:
                        val = eval_cids(0, (cids_t[a], cids_t[b], cids_t[c]), True, unscored=0)
                    else:
                        hi_i = a
                        hi_p, hi_r = pts[a], ra
                        if (pts[b], rb) > (hi_p, hi_r):
                            hi_i, hi_p, hi_r = b, pts[b], rb
                        if (pts[c], rc) > (hi_p, hi_r):
                            hi_i = c
                        val = eval_cids(0, (cids_t[hi_i],), False, unscored=2)
                elif ra == rb == rc:
                    val = eval_cids(3, (cids_t[a], cids_t[b], cids_t[c]), False, unscored=0)
                else:
                    if splash:
                        val = eval_cids(1, (cids_t[a], cids_t[b], cids_t[c]), False, unscored=0)
                    else:
                        if ra == rb:
                            pair_t = (cids_t[a], cids_t[b])
                        elif ra == rc:
                            pair_t = (cids_t[a], cids_t[c])
                        else:
                            pair_t = (cids_t[b], cids_t[c])
                        val = eval_cids(1, pair_t, False, unscored=1)
                if val > best:
                    best = val
                    if cap is not None and best >= cap:
                        return best

        if max_k >= 2:
            for a, b in combinations(range(n), 2):
                ra, rb = ris[a], ris[b]
                if ra == rb:
                    val = eval_cids(1, (cids_t[a], cids_t[b]), False, unscored=0)
                elif splash:
                    val = eval_cids(0, (cids_t[a], cids_t[b]), True, unscored=0)
                else:
                    hi_i = a if (pts[a], ra) >= (pts[b], rb) else b
                    val = eval_cids(0, (cids_t[hi_i],), False, unscored=1)
                if val > best:
                    best = val
                    if cap is not None and best >= cap:
                        return best

        for i in range(n):
            val = eval_cids(0, (cids_t[i],), False, unscored=0)
            if val > best:
                best = val
                if cap is not None and best >= cap:
                    return best
        return best

    def _best_score_ordered_general(self, cids: List[int], cap: Optional[int] = None) -> int:
        """Exact fast path for ordered card-phase (加冕) hands whose ranks are not grouped contiguously."""
        smeared = self.has_tong_meng
        eval_cids = self.eval_cids
        c_add = self.c_cred_add
        by_rank_pc: List[List[Tuple[int, int]]] = [[] for _ in range(13)]
        by_suit: List[List[int]] = [[], [], [], []]
        rank_mask = 0
        best = 0
        for pos, cid in enumerate(cids):
            ri = cid >> 2
            si = _SMEARED_SUIT_IDX[cid & 3] if smeared else (cid & 3)
            by_rank_pc[ri].append((pos, cid))
            by_suit[si].append(cid)
            rank_mask |= (1 << ri)
            sc = eval_cids(0, (cid,), False)
            if sc > best:
                best = sc
        if cap is not None and best >= cap:
            return best

        pair_ranks: List[int] = []
        trip_ranks: List[int] = []
        p_combos: Dict[int, List[Tuple[Tuple[int, int], ...]]] = {}
        t_combos: Dict[int, List[Tuple[Tuple[int, int], ...]]] = {}
        for ri in range(13):
            lst = by_rank_pc[ri]
            cnt = len(lst)
            if cnt >= 2:
                pair_ranks.append(ri)
                if self.has_suit_rule and cnt > 2:
                    ps = list(combinations(lst, 2))
                    p_combos[ri] = ps
                    seen_sig: Set[Tuple[float, ...]] = set()
                    for p in ps:
                        sig = (c_add[p[0][1]], c_add[p[1][1]])
                        if sig not in seen_sig:
                            seen_sig.add(sig)
                            sc = eval_cids(1, (p[0][1], p[1][1]), False)
                            if sc > best:
                                best = sc
                else:
                    p_combos[ri] = list(combinations(lst, 2)) if cnt > 2 else [(lst[0], lst[1])]
                    sc = eval_cids(1, (lst[0][1], lst[1][1]), False)
                    if sc > best:
                        best = sc
                if cnt >= 3:
                    trip_ranks.append(ri)
                    if self.has_suit_rule and cnt > 3:
                        ts = list(combinations(lst, 3))
                        t_combos[ri] = ts
                        seen_t: Set[Tuple[float, ...]] = set()
                        for t in ts:
                            sig_t = (c_add[t[0][1]], c_add[t[1][1]], c_add[t[2][1]])
                            if sig_t not in seen_t:
                                seen_t.add(sig_t)
                                sc = eval_cids(3, (t[0][1], t[1][1], t[2][1]), False)
                                if sc > best:
                                    best = sc
                    else:
                        t_combos[ri] = list(combinations(lst, 3)) if cnt > 3 else [(lst[0], lst[1], lst[2])]
                        sc = eval_cids(3, (lst[0][1], lst[1][1], lst[2][1]), False)
                        if sc > best:
                            best = sc
                    if cnt >= 4:
                        if self.has_suit_rule and cnt > 4:
                            seen_q: Set[Tuple[float, ...]] = set()
                            for q in combinations(lst, 4):
                                sig_q = (c_add[q[0][1]], c_add[q[1][1]], c_add[q[2][1]], c_add[q[3][1]])
                                if sig_q not in seen_q:
                                    seen_q.add(sig_q)
                                    sc = eval_cids(7, (q[0][1], q[1][1], q[2][1], q[3][1]), False)
                                    if sc > best:
                                        best = sc
                        else:
                            sc = eval_cids(7, (lst[0][1], lst[1][1], lst[2][1], lst[3][1]), False)
                            if sc > best:
                                best = sc
        if cap is not None and best >= cap:
            return best

        npairs = len(pair_ranks)
        if npairs >= 2:
            for i in range(npairs):
                pi_list = p_combos[pair_ranks[i]]
                for j in range(i + 1, npairs):
                    pj_list = p_combos[pair_ranks[j]]
                    for pi in pi_list:
                        for pj in pj_list:
                            merged = sorted((pi[0], pi[1], pj[0], pj[1]))
                            sc = eval_cids(2, (merged[0][1], merged[1][1], merged[2][1], merged[3][1]), False)
                            if sc > best:
                                best = sc
            if cap is not None and best >= cap:
                return best

        if trip_ranks and npairs >= 2:
            for r3 in trip_ranks:
                ti_list = t_combos[r3]
                for r2 in pair_ranks:
                    if r2 == r3:
                        continue
                    pj_list = p_combos[r2]
                    for ti in ti_list:
                        for pj in pj_list:
                            merged = sorted((ti[0], ti[1], ti[2], pj[0], pj[1]))
                            sc = eval_cids(6, (merged[0][1], merged[1][1], merged[2][1], merged[3][1], merged[4][1]), False)
                            if sc > best:
                                best = sc
            if cap is not None and best >= cap:
                return best

        if rank_mask.bit_count() >= 5:
            str_wins = _straight_matches(rank_mask)
            jmp_wins = _jump_matches(rank_mask) if self.jump else ()
            for wins in (str_wins, jmp_wins):
                for w_ranks in wins:
                    has_kq = (10 in w_ranks or 11 in w_ranks)
                    has_dup = any(len(by_rank_pc[r]) > 1 for r in w_ranks)
                    if has_kq and has_dup:
                        # Interleaved K/Q positions can multiply different cards' bonuses.
                        choices = (by_rank_pc[w_ranks[0]], by_rank_pc[w_ranks[1]], by_rank_pc[w_ranks[2]], by_rank_pc[w_ranks[3]], by_rank_pc[w_ranks[4]])
                        for combo_pc in product(*choices):
                            merged = sorted(combo_pc)
                            c0, c1, c2, c3, c4 = merged[0][1], merged[1][1], merged[2][1], merged[3][1], merged[4][1]
                            if smeared:
                                s0 = _SMEARED_SUIT_IDX[c0 & 3]
                                same_suit = (
                                    _SMEARED_SUIT_IDX[c1 & 3] == s0
                                    and _SMEARED_SUIT_IDX[c2 & 3] == s0
                                    and _SMEARED_SUIT_IDX[c3 & 3] == s0
                                    and _SMEARED_SUIT_IDX[c4 & 3] == s0
                                )
                            else:
                                s0 = c0 & 3
                                same_suit = (c1 & 3) == s0 and (c2 & 3) == s0 and (c3 & 3) == s0 and (c4 & 3) == s0
                            sc = eval_cids(8 if same_suit else 5, (c0, c1, c2, c3, c4), True)
                            if sc > best:
                                best = sc
                                if cap is not None and best >= cap:
                                    return best
                    else:
                        if self.has_suit_rule:
                            picked = [max(by_rank_pc[r], key=lambda pc: c_add[pc[1]]) if len(by_rank_pc[r]) > 1 else by_rank_pc[r][0] for r in w_ranks]
                        else:
                            picked = [by_rank_pc[r][0] for r in w_ranks]
                        picked.sort()
                        c0, c1, c2, c3, c4 = picked[0][1], picked[1][1], picked[2][1], picked[3][1], picked[4][1]
                        if smeared:
                            s0 = _SMEARED_SUIT_IDX[c0 & 3]
                            same_suit = (
                                _SMEARED_SUIT_IDX[c1 & 3] == s0
                                and _SMEARED_SUIT_IDX[c2 & 3] == s0
                                and _SMEARED_SUIT_IDX[c3 & 3] == s0
                                and _SMEARED_SUIT_IDX[c4 & 3] == s0
                            )
                        else:
                            s0 = c0 & 3
                            same_suit = (c1 & 3) == s0 and (c2 & 3) == s0 and (c3 & 3) == s0 and (c4 & 3) == s0
                        sc = eval_cids(8 if same_suit else 5, (c0, c1, c2, c3, c4), True)
                        if sc > best:
                            best = sc
                            if cap is not None and best >= cap:
                                return best

        straight_masks = self.straight_masks
        for s_cards in by_suit:
            slen = len(s_cards)
            if slen < 5:
                continue
            if slen == 5:
                fmask = (
                    (1 << (s_cards[0] >> 2))
                    | (1 << (s_cards[1] >> 2))
                    | (1 << (s_cards[2] >> 2))
                    | (1 << (s_cards[3] >> 2))
                    | (1 << (s_cards[4] >> 2))
                )
                sc = eval_cids(8 if fmask in straight_masks else 4, tuple(s_cards), fmask.bit_count() == 5)
                if sc > best:
                    best = sc
                    if cap is not None and best >= cap:
                        return best
            else:
                for idxs in _COMBOS_5[slen]:
                    c0, c1, c2, c3, c4 = s_cards[idxs[0]], s_cards[idxs[1]], s_cards[idxs[2]], s_cards[idxs[3]], s_cards[idxs[4]]
                    fmask = (1 << (c0 >> 2)) | (1 << (c1 >> 2)) | (1 << (c2 >> 2)) | (1 << (c3 >> 2)) | (1 << (c4 >> 2))
                    sc = eval_cids(8 if fmask in straight_masks else 4, (c0, c1, c2, c3, c4), fmask.bit_count() == 5)
                    if sc > best:
                        best = sc
                        if cap is not None and best >= cap:
                            return best
        return best

    def best_score(self, cids: List[int], cap: Optional[int] = None) -> int:
        n = len(cids)
        if n == 0:
            return 0
        if self.has_fu_she or self.has_unscored_rule:
            return self._best_score_exact(cids, cap=cap)
        ordered = self.has_ordered_card_phase
        c_prio = self.c_prio
        smeared = self.has_tong_meng
        by_rank: List[List[int]] = [[] for _ in range(13)]
        by_suit: List[List[int]] = [[], [], [], []]
        rank_mask = 0
        best = 0
        eval_cids = self.eval_cids

        if ordered:
            rank_order: List[int] = []
            rank_grouped = True
            prev_ri = -1
            for cid in cids:
                ri = cid >> 2
                si = _SMEARED_SUIT_IDX[cid & 3] if smeared else (cid & 3)
                if ri != prev_ri:
                    if rank_mask & (1 << ri):
                        rank_grouped = False
                    else:
                        rank_order.append(ri)
                    prev_ri = ri
                by_rank[ri].append(cid)
                by_suit[si].append(cid)
                rank_mask |= (1 << ri)
                sc = eval_cids(0, (cid,), False)
                if sc > best:
                    best = sc
            if not rank_grouped:
                return self._best_score_ordered_general(cids, cap=cap)
        else:
            for cid in cids:
                ri = cid >> 2
                si = _SMEARED_SUIT_IDX[cid & 3] if smeared else (cid & 3)
                by_rank[ri].append(cid)
                by_suit[si].append(cid)
                rank_mask |= (1 << ri)
                sc = eval_cids(0, (cid,), False)
                if sc > best:
                    best = sc
        if cap is not None and best >= cap:
            return best

        # Sort each rank's cards by card bonus descending when suit rules apply (unordered mode only).
        if not ordered and self.has_suit_rule:
            for lst in by_rank:
                if len(lst) > 1:
                    lst.sort(key=c_prio.__getitem__, reverse=True)

        if ordered:
            rank_pos = [0] * 13
            for idx, ri in enumerate(rank_order):
                rank_pos[ri] = idx
            iter_ranks: Iterable[int] = rank_order
        else:
            rank_pos = []
            iter_ranks = range(13)

        ordered_suit = ordered and self.has_suit_rule
        if ordered_suit:
            c_add = self.c_cred_add
            p_combos: Dict[int, List[Tuple[int, ...]]] = {}
            t_combos: Dict[int, List[Tuple[int, ...]]] = {}
        pair_ranks: List[int] = []
        trip_ranks: List[int] = []
        for ri in iter_ranks:
            lst = by_rank[ri]
            cnt = len(lst)
            if cnt >= 2:
                pair_ranks.append(ri)
                if ordered_suit and cnt > 2:
                    seen_sig: Set[Tuple[float, ...]] = set()
                    uniq_p: List[Tuple[int, ...]] = []
                    for p in combinations(lst, 2):
                        sig = (c_add[p[0]], c_add[p[1]])
                        if sig not in seen_sig:
                            seen_sig.add(sig)
                            uniq_p.append(p)
                            sc = eval_cids(1, p, False)
                            if sc > best:
                                best = sc
                    p_combos[ri] = uniq_p
                else:
                    p0 = (lst[0], lst[1])
                    if ordered_suit:
                        p_combos[ri] = [p0]
                    sc = eval_cids(1, p0, False)
                    if sc > best:
                        best = sc
                if cnt >= 3:
                    trip_ranks.append(ri)
                    if ordered_suit and cnt > 3:
                        seen_t: Set[Tuple[float, ...]] = set()
                        uniq_t: List[Tuple[int, ...]] = []
                        for t in combinations(lst, 3):
                            sig_t = (c_add[t[0]], c_add[t[1]], c_add[t[2]])
                            if sig_t not in seen_t:
                                seen_t.add(sig_t)
                                uniq_t.append(t)
                                sc = eval_cids(3, t, False)
                                if sc > best:
                                    best = sc
                        t_combos[ri] = uniq_t
                    else:
                        t0 = (lst[0], lst[1], lst[2])
                        if ordered_suit:
                            t_combos[ri] = [t0]
                        sc = eval_cids(3, t0, False)
                        if sc > best:
                            best = sc
                    if cnt >= 4:
                        if ordered_suit and cnt > 4:
                            seen_q: Set[Tuple[float, ...]] = set()
                            for q in combinations(lst, 4):
                                sig_q = (c_add[q[0]], c_add[q[1]], c_add[q[2]], c_add[q[3]])
                                if sig_q not in seen_q:
                                    seen_q.add(sig_q)
                                    sc = eval_cids(7, q, False)
                                    if sc > best:
                                        best = sc
                        else:
                            sc = eval_cids(7, (lst[0], lst[1], lst[2], lst[3]), False)
                            if sc > best:
                                best = sc
        if cap is not None and best >= cap:
            return best

        # Two pair (双发)
        npairs = len(pair_ranks)
        if npairs >= 2:
            if ordered_suit:
                for i in range(npairs):
                    pi_list = p_combos[pair_ranks[i]]
                    for j in range(i + 1, npairs):
                        pj_list = p_combos[pair_ranks[j]]
                        for pi in pi_list:
                            for pj in pj_list:
                                sc = eval_cids(2, pi + pj, False)
                                if sc > best:
                                    best = sc
            else:
                for i in range(npairs):
                    ri = pair_ranks[i]
                    ci0, ci1 = by_rank[ri][0], by_rank[ri][1]
                    for j in range(i + 1, npairs):
                        rj = pair_ranks[j]
                        sc = eval_cids(2, (ci0, ci1, by_rank[rj][0], by_rank[rj][1]), False)
                        if sc > best:
                            best = sc
            if cap is not None and best >= cap:
                return best

        # Full house (三二互证)
        if trip_ranks and npairs >= 2:
            if ordered_suit:
                for r3 in trip_ranks:
                    ti_list = t_combos[r3]
                    pos3 = rank_pos[r3]
                    for r2 in pair_ranks:
                        if r2 == r3:
                            continue
                        pj_list = p_combos[r2]
                        r3_first = pos3 < rank_pos[r2]
                        for ti in ti_list:
                            for pj in pj_list:
                                sc = eval_cids(6, (ti + pj) if r3_first else (pj + ti), False)
                                if sc > best:
                                    best = sc
            else:
                for r3 in trip_ranks:
                    t0, t1, t2 = by_rank[r3][0], by_rank[r3][1], by_rank[r3][2]
                    for r2 in pair_ranks:
                        if r2 == r3:
                            continue
                        p0, p1 = by_rank[r2][0], by_rank[r2][1]
                        tup = (p0, p1, t0, t1, t2) if (ordered and rank_pos[r2] < rank_pos[r3]) else (t0, t1, t2, p0, p1)
                        sc = eval_cids(6, tup, False)
                        if sc > best:
                            best = sc
            if cap is not None and best >= cap:
                return best

        # Straights & Jump Straights (连环 / 同花顺)
        if rank_mask.bit_count() >= 5:
            str_wins = _straight_matches(rank_mask)
            jmp_wins = _jump_matches(rank_mask) if self.jump else ()
            if str_wins or jmp_wins:
                if ordered_suit:
                    best_r = [max(lst, key=c_add.__getitem__) if len(lst) > 1 else (lst[0] if lst else 0) for lst in by_rank]
                else:
                    best_r = [lst[0] if lst else 0 for lst in by_rank]
                if not ordered:
                    # Flush loop below scores every straight flush (ht=8), so we only need best ht=5 straight here.
                    if not self.has_card_cred and not self.has_kq_mult:
                        c_rumor = self.c_rumor
                        best_rum = -1
                        best_tup: Optional[Tuple[int, ...]] = None
                        for wins in (str_wins, jmp_wins):
                            for w_ranks in wins:
                                c0 = best_r[w_ranks[0]]
                                c1 = best_r[w_ranks[1]]
                                c2 = best_r[w_ranks[2]]
                                c3 = best_r[w_ranks[3]]
                                c4 = best_r[w_ranks[4]]
                                rum_s = c_rumor[c0] + c_rumor[c1] + c_rumor[c2] + c_rumor[c3] + c_rumor[c4]
                                if rum_s > best_rum:
                                    best_rum = rum_s
                                    best_tup = (c0, c1, c2, c3, c4)
                        if best_tup is not None:
                            sc = eval_cids(5, best_tup, True)
                            if sc > best:
                                best = sc
                                if cap is not None and best >= cap:
                                    return best
                    else:
                        c_rumor = self.c_rumor
                        c_cred = self.c_cred
                        if not self.has_kq_mult:
                            best_rum_s = -1
                            best_crd_s = -1.0
                            for wins in (str_wins, jmp_wins):
                                for w_ranks in wins:
                                    c0 = best_r[w_ranks[0]]
                                    c1 = best_r[w_ranks[1]]
                                    c2 = best_r[w_ranks[2]]
                                    c3 = best_r[w_ranks[3]]
                                    c4 = best_r[w_ranks[4]]
                                    rum_s = c_rumor[c0] + c_rumor[c1] + c_rumor[c2] + c_rumor[c3] + c_rumor[c4]
                                    crd_s = c_cred[c0] + c_cred[c1] + c_cred[c2] + c_cred[c3] + c_cred[c4]
                                    if rum_s <= best_rum_s and crd_s <= best_crd_s:
                                        continue
                                    sc = eval_cids(5, (c0, c1, c2, c3, c4), True)
                                    if rum_s >= best_rum_s and crd_s >= best_crd_s:
                                        best_rum_s = rum_s
                                        best_crd_s = crd_s
                                    if sc > best:
                                        best = sc
                                        if cap is not None and best >= cap:
                                            return best
                        else:
                            for wins in (str_wins, jmp_wins):
                                for w_ranks in wins:
                                    c0 = best_r[w_ranks[0]]
                                    c1 = best_r[w_ranks[1]]
                                    c2 = best_r[w_ranks[2]]
                                    c3 = best_r[w_ranks[3]]
                                    c4 = best_r[w_ranks[4]]
                                    sc = eval_cids(5, (c0, c1, c2, c3, c4), True)
                                    if sc > best:
                                        best = sc
                                        if cap is not None and best >= cap:
                                            return best
                else:
                    for wins in (str_wins, jmp_wins):
                        for w_ranks in wins:
                            w_ord = sorted(w_ranks, key=rank_pos.__getitem__)
                            c0, c1, c2, c3, c4 = (
                                best_r[w_ord[0]], best_r[w_ord[1]], best_r[w_ord[2]], best_r[w_ord[3]], best_r[w_ord[4]]
                            )
                            sc = eval_cids(5, (c0, c1, c2, c3, c4), True)
                            if sc > best:
                                best = sc
                                if cap is not None and best >= cap:
                                    return best

        # Flushes & Straight Flushes (同族 / 同花顺)
        for s_cards in by_suit:
            slen = len(s_cards)
            if slen < 5:
                continue
            if slen == 5:
                fmask = (
                    (1 << (s_cards[0] >> 2))
                    | (1 << (s_cards[1] >> 2))
                    | (1 << (s_cards[2] >> 2))
                    | (1 << (s_cards[3] >> 2))
                    | (1 << (s_cards[4] >> 2))
                )
                is_sf = fmask in self.straight_masks
                sc = self.eval_cids(8 if is_sf else 4, tuple(s_cards), fmask.bit_count() == 5)
                if sc > best:
                    best = sc
                    if cap is not None and best >= cap:
                        return best
            else:
                if self.has_odd_even_or_face_bonus or self.has_suit_rule or self.has_mutex_rule or self.has_pair_or_tp_rule:
                    # Enumerate exact 5-card flush subsets when card-specific bonuses, 互斥集, or pair/two-pair rules can flip ordering.
                    for idxs in _COMBOS_5[slen]:
                        c0, c1, c2, c3, c4 = (
                            s_cards[idxs[0]], s_cards[idxs[1]], s_cards[idxs[2]],
                            s_cards[idxs[3]], s_cards[idxs[4]],
                        )
                        fmask = (1 << (c0 >> 2)) | (1 << (c1 >> 2)) | (1 << (c2 >> 2)) | (1 << (c3 >> 2)) | (1 << (c4 >> 2))
                        is_sf = fmask in self.straight_masks
                        sc = self.eval_cids(8 if is_sf else 4, (c0, c1, c2, c3, c4), fmask.bit_count() == 5)
                        if sc > best:
                            best = sc
                            if cap is not None and best >= cap:
                                return best
                else:
                    s_sorted = sorted(s_cards, key=c_prio.__getitem__, reverse=True)
                    top5 = tuple(s_sorted[:5])
                    fmask = (1 << (top5[0] >> 2)) | (1 << (top5[1] >> 2)) | (1 << (top5[2] >> 2)) | (1 << (top5[3] >> 2)) | (1 << (top5[4] >> 2))
                    sc = self.eval_cids(8 if fmask in self.straight_masks else 4, top5, fmask.bit_count() == 5)
                    if sc > best:
                        best = sc
                        if cap is not None and best >= cap:
                            return best
                    smask = 0
                    s_by_r: Dict[int, int] = {}
                    for cid in s_sorted:
                        ri = cid >> 2
                        smask |= (1 << ri)
                        if ri not in s_by_r:
                            s_by_r[ri] = cid
                    if smask.bit_count() >= 5:
                        for w_ranks in _straight_matches(smask):
                            sf_tup = tuple(s_by_r[ri] for ri in w_ranks)
                            sc = self.eval_cids(8, sf_tup, True)
                            if sc > best:
                                best = sc
                                if cap is not None and best >= cap:
                                    return best
                        if self.jump:
                            for w_ranks in _jump_matches(smask):
                                sf_tup = tuple(s_by_r[ri] for ri in w_ranks)
                                sc = self.eval_cids(8, sf_tup, True)
                                if sc > best:
                                    best = sc
                                    if cap is not None and best >= cap:
                                        return best
        return best


class DeckTracker:
    """Tracks the remaining deck within a round.

    Modes:
      - "standard": 52 cards (13 ranks x 4 suits x 1 copy)
      - "no_face":  40 cards (03 劳伦: excludes J/Q/K, 4 suits x 1 copy)
      - "kuladi":   52 cards (06 库拉蒂: 26M + 26F, 13 ranks x 2 suits x 2 copies)
    """

    def __init__(self, no_face: bool = False, deck_mode: str = "standard") -> None:
        if no_face and deck_mode == "standard":
            deck_mode = "no_face"
        self.deck_mode = str(deck_mode)
        self.no_face = (self.deck_mode == "no_face")
        self.reset_round()

    def _deck_spec(self) -> Tuple[Tuple[str, ...], Tuple[str, ...], int]:
        if self.deck_mode == "kuladi":
            return tuple(RANKS), ("M", "F"), 2
        if self.deck_mode == "no_face":
            return tuple(r for r in RANKS if r not in ("J", "Q", "K")), tuple(SUITS), 1
        return tuple(RANKS), tuple(SUITS), 1

    def _active_ranks(self) -> Tuple[str, ...]:
        return self._deck_spec()[0]

    def reset_round(self) -> None:
        self.seen: Set[Tuple[str, str]] = set()
        self.consumed: Counter[Tuple[str, str]] = Counter()
        self._hand_seen: Counter[Tuple[str, str]] = Counter()

    def mark_consumed(self, items: Iterable) -> None:
        for item in items:
            key = item.key() if isinstance(item, Card) else (str(item[0]), str(item[1]))
            self.consumed[key] += 1
            self.seen.add(key)

    def mark_seen(self, cards: Iterable[Card]) -> None:
        _, _, copies = self._deck_spec()
        hc: Counter[Tuple[str, str]] = Counter()
        for c in cards:
            k = c.key()
            hc[k] += 1
            self.seen.add(k)
        if copies > 1:
            self._hand_seen = hc

    def _effective_seen_counts(self) -> Counter[Tuple[str, str]]:
        _, _, copies = self._deck_spec()
        if copies == 1:
            out: Counter[Tuple[str, str]] = Counter()
            for k in self.seen:
                out[k] = 1
            for k, v in self.consumed.items():
                if v > 0:
                    out[k] = 1
            return out
        out = Counter(self.consumed)
        out.update(self._hand_seen)
        return out

    def remaining(self) -> List[Card]:
        ranks, suits, copies = self._deck_spec()
        eff = self._effective_seen_counts()
        rem: List[Card] = []
        for r in ranks:
            for s in suits:
                left = copies - eff.get((r, s), 0)
                for _ in range(max(0, left)):
                    rem.append(Card(r, s))
        return rem

    def remaining_suit_count(self, suit: str) -> int:
        ranks, suits, copies = self._deck_spec()
        if suit not in suits:
            return 0
        eff = self._effective_seen_counts()
        return sum(max(0, copies - eff.get((r, suit), 0)) for r in ranks)

    def remaining_rank_count(self, rank: str) -> int:
        ranks, suits, copies = self._deck_spec()
        if rank not in ranks:
            return 0
        eff = self._effective_seen_counts()
        return sum(max(0, copies - eff.get((rank, s), 0)) for s in suits)


def _prob_at_least(pool_size: int, successes: int, draw_n: int, need: int) -> float:
    if need <= 0:
        return 1.0
    if draw_n < need or successes < need or pool_size < draw_n:
        return 0.0
    total = comb(pool_size, draw_n)
    if total == 0:
        return 0.0
    miss = 0
    for k in range(0, need):
        if draw_n - k <= pool_size - successes and k <= successes:
            miss += comb(successes, k) * comb(pool_size - successes, draw_n - k)
    return max(0.0, min(1.0, 1.0 - miss / total))


def best_play(
    hand: List[Card],
    mods: ModifierState,
    remaining_needed: int,
    discards_left: Optional[int] = None,
    plays_left: Optional[int] = None,
) -> Tuple[List[Card], HandEval]:
    """Enumerate all 1..5 card subsets (<=218 for 8 cards) and return best play.

    If one or more subsets clear `remaining_needed` immediately (lethal), picks the
    lethal combo that requires the FEWEST card clicks (saves animation & click time).
    """
    best_lethal: Optional[Tuple[List[Card], HandEval]] = None
    best_nonlethal: Optional[Tuple[List[Card], HandEval]] = None

    max_k = min(5, len(hand))
    for k in range(1, max_k + 1):
        for combo in combinations(hand, k):
            clist = list(combo)
            ev = score_hand(clist, mods, discards_left=discards_left, plays_left=plays_left)
            if ev.score > remaining_needed:
                # Prefer verified hand type, then fewest cards to click, then higher score
                cand_key = (ev.verified, -len(clist), ev.score)
                if best_lethal is None:
                    best_lethal = (clist, ev)
                else:
                    bl_c, bl_ev = best_lethal
                    if cand_key > (bl_ev.verified, -len(bl_c), bl_ev.score):
                        best_lethal = (clist, ev)
            else:
                # Prefer higher score; tie-break fewest cards
                cand_key = (ev.score, -len(clist))
                if best_nonlethal is None:
                    best_nonlethal = (clist, ev)
                else:
                    bn_c, bn_ev = best_nonlethal
                    if cand_key > (bn_ev.score, -len(bn_c)):
                        best_nonlethal = (clist, ev)

    if best_lethal is not None:
        return best_lethal
    if best_nonlethal is None:
        raise ValueError("best_play: no candidate plays (empty hand?)")
    return best_nonlethal


def _card_keep_priority(c: Card, rules: Dict[str, int], majority_suit: Optional[str]) -> Tuple[int, int, int, int]:
    """Pick the strongest duplicate card for straight draws (flush synergy, K/Q, suit crown, parity)."""
    suit_match = 1 if (majority_suit and c.suit == majority_suit) else 0
    suit_rule = 0
    if c.suit == "R" and rules.get("xue_qiang_crown"):
        suit_rule = 1
    elif c.suit == "S" and rules.get("shuang_xue_crown"):
        suit_rule = 1
    elif c.suit == "F" and rules.get("chang_feng_crown"):
        suit_rule = 1
    elif c.suit == "M" and rules.get("jin_yue_crown"):
        suit_rule = 1
    kq = 1 if (rules.get("jia_mian") and c.rank in ("K", "Q")) else 0
    face = 1 if ((rules.get("shou_xiu") or rules.get("an_ke")) and c.rank in ("J", "Q", "K")) else 0
    return (suit_match, kq, suit_rule + face, c.points)


def _evaluate_flush_discard(
    hand: List[Card],
    mods: ModifierState,
    deck: DeckTracker,
    discards_left: Optional[int] = None,
    plays_left: Optional[int] = None,
) -> Optional[MovePlan]:
    smeared = bool((mods.owned_rules or {}).get("tong_meng", 0) > 0)
    suit_groups: Dict[str, List[Card]] = {}
    for c in hand:
        key_s = _SMEARED_SUIT_STR[c.suit] if smeared else c.suit
        suit_groups.setdefault(key_s, []).append(c)
    best_plan: Optional[MovePlan] = None
    best_ev = 0.0
    rem = deck.remaining()
    pool_n = len(rem)
    for suit, scards in suit_groups.items():
        if len(scards) not in (3, 4):
            continue
        need = 5 - len(scards)
        discard_cards = [c for c in hand if (_SMEARED_SUIT_STR[c.suit] if smeared else c.suit) != suit]
        discard_cards_sorted = sorted(discard_cards, key=lambda c: (c.points, c.order))[:5]
        draw_n = len(discard_cards_sorted)
        if draw_n < need:
            continue
        if smeared:
            rem_suit_cards = [c for c in rem if _SMEARED_SUIT_STR[c.suit] == suit]
            succ = len(rem_suit_cards)
        else:
            succ = deck.remaining_suit_count(suit)
            rem_suit_cards = [c for c in rem if c.suit == suit]
        p_hit = _prob_at_least(pool_n, succ, draw_n, need)
        if p_hit <= 0.0:
            continue
        # Average score over actual remaining cards of the target suit (avoids odd/even discontinuity & missing K/Q).
        base_kept = sorted(scards, key=lambda c: c.points, reverse=True)
        if len(rem_suit_cards) >= need:
            if need == 1:
                avg_flush_score = sum(
                    score_hand(base_kept + [rc], mods, discards_left=discards_left, plays_left=plays_left).score
                    for rc in rem_suit_cards
                ) / len(rem_suit_cards)
            else:
                sorted_rc = sorted(rem_suit_cards, key=lambda c: (c.points, c.order))
                stride = max(1, len(sorted_rc) // 5)
                samples = [sorted_rc[i] for i in range(0, len(sorted_rc), stride)]
                combos_need = list(combinations(samples, need))
                if combos_need:
                    avg_flush_score = sum(
                        score_hand((base_kept + list(cb))[:5], mods, discards_left=discards_left, plays_left=plays_left).score
                        for cb in combos_need
                    ) / len(combos_need)
                else:
                    avg_flush_score = score_hand((base_kept + rem_suit_cards[:need])[:5], mods, discards_left=discards_left, plays_left=plays_left).score
        else:
            avg_flush_score = 0.0
        ev_flush = avg_flush_score * p_hit
        if ev_flush > best_ev:
            best_ev = ev_flush
            best_plan = MovePlan(
                action="discard",
                slots=[c.slot for c in discard_cards_sorted],
                cards=discard_cards_sorted,
                expected_score=ev_flush,
                hand_name=f"弃牌搏同族({suit})",
                is_lethal=False,
                reason=f"已有{len(scards)}张{suit}，弃{draw_n}张，池剩{succ}/{pool_n}，凑同族概率{p_hit:.0%}，期望{ev_flush:.0f}",
                verified=True,
            )
    return best_plan


def _evaluate_pair_discard(
    hand: List[Card],
    mods: ModifierState,
    deck: DeckTracker,
    discards_left: Optional[int] = None,
) -> Optional[MovePlan]:
    """If holding 0 pairs or 1 pair and discard is available, check odds of drawing into pair/two-pair/trips."""
    counts = Counter(c.rank for c in hand)
    pairs = [r for r, cnt in counts.items() if cnt >= 2]
    if len(pairs) >= 2 or max(counts.values()) >= 3:
        return None
    rem = deck.remaining()
    pool_n = len(rem)
    if pool_n <= 0:
        return None
    rem_by_rank: Dict[str, List[Card]] = {}
    for c in rem:
        rem_by_rank.setdefault(c.rank, []).append(c)

    keep_set = set()
    for r in pairs:
        for c in hand:
            if c.rank == r:
                keep_set.add(c.slot)
    singles = sorted([c for c in hand if c.slot not in keep_set], key=lambda c: (c.points, c.order))
    if len(pairs) == 1:
        to_discard = singles[: min(4, len(singles))]
        if not to_discard:
            return None
        kept_singles = [c for c in singles if c not in to_discard]
        pair_cards = [c for c in hand if c.rank == pairs[0]]
        # Weighted EV over actual remaining copies (never duplicates a card's suit or overestimates by max()).
        weighted_sum = 0.0
        total_outs = 0
        trips_pool = rem_by_rank.get(pairs[0], [])
        if trips_pool:
            avg_trips = sum(
                score_hand(pair_cards + [rc], mods, discards_left=discards_left).score
                for rc in trips_pool
            ) / len(trips_pool)
            weighted_sum += avg_trips * len(trips_pool)
            total_outs += len(trips_pool)
        for ks in kept_singles:
            ks_pool = rem_by_rank.get(ks.rank, [])
            if ks_pool:
                avg_tp = sum(
                    score_hand(pair_cards + [ks, rc], mods, discards_left=discards_left).score
                    for rc in ks_pool
                ) / len(ks_pool)
                weighted_sum += avg_tp * len(ks_pool)
                total_outs += len(ks_pool)
        if total_outs == 0:
            return None
        p_hit = _prob_at_least(pool_n, total_outs, len(to_discard), 1)
        avg_hit_score = weighted_sum / total_outs
        ev_score = p_hit * avg_hit_score
        return MovePlan(
            action="discard",
            slots=[c.slot for c in to_discard],
            cards=to_discard,
            expected_score=ev_score,
            hand_name="弃牌搏双发/三条",
            is_lethal=False,
            reason=f"已有对{pairs[0]}，弃{len(to_discard)}张低牌，升级双发/三条概率{p_hit:.0%}，期望{ev_score:.0f}",
            verified=True,
        )
    else:
        to_discard = singles[: min(5, max(0, len(singles) - 1))]
        if len(to_discard) < 2:
            return None
        kept = [c for c in hand if c not in to_discard]
        if not kept:
            return None
        weighted_sum = 0.0
        total_outs = 0
        for kc in kept:
            k_pool = rem_by_rank.get(kc.rank, [])
            if k_pool:
                avg_p = sum(
                    score_hand([kc, rc], mods, discards_left=discards_left).score
                    for rc in k_pool
                ) / len(k_pool)
                weighted_sum += avg_p * len(k_pool)
                total_outs += len(k_pool)
        if total_outs == 0:
            return None
        p_hit = _prob_at_least(pool_n, total_outs, len(to_discard), 1)
        ev_score = p_hit * (weighted_sum / total_outs)
        return MovePlan(
            action="discard",
            slots=[c.slot for c in to_discard],
            cards=to_discard,
            expected_score=ev_score,
            hand_name="弃牌搏成对",
            is_lethal=False,
            reason=f"无现成牌型，弃{len(to_discard)}张杂牌，成对概率{p_hit:.0%}，期望{ev_score:.0f}",
            verified=True,
        )


def _evaluate_straight_discard(
    hand: List[Card],
    mods: ModifierState,
    deck: DeckTracker,
    discards_left: Optional[int] = None,
) -> Optional[MovePlan]:
    """Evaluate discarding non-run cards to draw 1 card into a 5-card straight (连环)."""
    if len(hand) < 5:
        return None
    rem = deck.remaining()
    pool_n = len(rem)
    if pool_n <= 0:
        return None
    rules = mods.owned_rules or {}
    suit_counts = Counter(c.suit for c in hand)
    majority_suit = suit_counts.most_common(1)[0][0] if suit_counts else None
    rem_by_rank: Dict[str, List[Card]] = {}
    for c in rem:
        rem_by_rank.setdefault(c.rank, []).append(c)

    by_ord: Dict[int, List[Card]] = {}
    for c in hand:
        by_ord.setdefault(c.order, []).append(c)
        if c.rank == "A":
            by_ord.setdefault(1, []).append(c)

    ord_to_rank = {1: "A", 14: "A", 11: "J", 12: "Q", 13: "K"}
    best_plan: Optional[MovePlan] = None
    best_ev = 0.0
    for start in range(1, 11):
        window = list(range(start, start + 5))
        present = [o for o in window if o in by_ord]
        missing = [o for o in window if o not in by_ord]
        if len(missing) != 1:
            continue
        miss_ord = missing[0]
        miss_rank = ord_to_rank.get(miss_ord, str(miss_ord))
        keep_slots = set()
        kept_cards: List[Card] = []
        for o in present:
            # Prefer matching majority suit (straight-flush upside), K/Q, suit crowns, and card points.
            cands = sorted(
                by_ord[o],
                key=lambda c: _card_keep_priority(c, rules, majority_suit),
                reverse=True,
            )
            cand = cands[0]
            if cand.slot not in keep_slots:
                keep_slots.add(cand.slot)
                kept_cards.append(cand)
        if len(kept_cards) != 4:
            continue
        discard_cards = [c for c in hand if c.slot not in keep_slots][:5]
        draw_n = len(discard_cards)
        if draw_n < 1:
            continue
        kept_ords = {c.order for c in kept_cards}
        out_ranks: Set[str] = set()
        for s2 in range(1, 11):
            win2 = set(range(s2, s2 + 5))
            k2 = {1 if (o == 14 and s2 == 1) else o for o in kept_ords}
            if len(win2 & k2) == 4:
                m_o = next(iter(win2 - k2))
                out_ranks.add(ord_to_rank.get(m_o, str(m_o)))
        out_cards = [rc for rk in out_ranks for rc in rem_by_rank.get(rk, [])]
        succ = len(out_cards)
        p_hit = _prob_at_least(pool_n, succ, draw_n, 1)
        if p_hit <= 0.0 or not out_cards:
            continue
        avg_str_score = sum(
            score_hand(kept_cards + [rc], mods, discards_left=discards_left).score
            for rc in out_cards
        ) / len(out_cards)
        ev_str = avg_str_score * p_hit
        if ev_str > best_ev:
            best_ev = ev_str
            best_plan = MovePlan(
                action="discard",
                slots=[c.slot for c in discard_cards],
                cards=discard_cards,
                expected_score=ev_str,
                hand_name="弃牌搏连环",
                is_lethal=False,
                reason=f"差{miss_rank}凑连环，弃{draw_n}张，池剩{succ}/{pool_n}，命中率{p_hit:.0%}，期望{ev_str:.0f}",
                verified=True,
            )
    return best_plan


def _paired_mc_discard(
    hand: List[Card],
    mods: ModifierState,
    deck: DeckTracker,
    goal: float,
    cur_score: int,
    plays_left: int,
    discards_left: int,
    n_samples: int = 128,
    min_mult: float = 1.06,
    remaining_needed: Optional[int] = None,
) -> Tuple[bool, Optional[MovePlan]]:
    """Paired Monte-Carlo discard selector using exact bitmask evaluator.

    Returns (mc_ran, plan_or_none) so decide_move never overrides an explicit MC rejection
    with cruder optimistic heuristics.
    """
    pool = deck.remaining()
    if len(pool) < 5 or len(hand) < 2:
        return False, None

    rules = mods.owned_rules or {}
    has_jia_mian = bool(rules.get("jia_mian"))
    has_str_build = bool(
        rules.get("shun_yu_cong")
        or rules.get("liu_tang_crown")
        or mods.inherit_crown
        or rules.get("jie_lv_crown")
    )
    has_face_build = bool(rules.get("shou_xiu") or rules.get("an_ke") or rules.get("shang_liu_jie_ceng")) and not rules.get("qun_xiang")
    has_odd_build = bool(rules.get("qi_qiao_crown") or rules.get("ji_shu_zhi_shang"))
    has_even_build = bool(rules.get("ou_he_crown") or rules.get("ou_shu_zhi_shang"))
    has_qiongtu = bool(rules.get("qiong_tu_crown"))
    has_jiejian = bool(rules.get("jie_jian"))
    has_kuxiu = bool(rules.get("ku_xiu"))
    has_jump = bool(getattr(mods, "jump", False)) or bool(rules.get("tiao_yue"))
    smeared = bool(rules.get("tong_meng"))
    counts = Counter(c.rank for c in hand)
    suit_counts = Counter(c.suit for c in hand)
    majority_suit = suit_counts.most_common(1)[0][0] if suit_counts else None
    cand_indices: Set[Tuple[int, ...]] = set()

    def _add_keep(keep_fn) -> None:
        drop = sorted(
            (i for i, c in enumerate(hand) if not keep_fn(i, c)),
            key=lambda i: (hand[i].points, hand[i].order),
        )[:5]
        if drop:
            cand_indices.add(tuple(drop))

    # Core keeps: full redraw, all pairs, pairs+KQ, KQ-only, highest pair only, trips core
    _add_keep(lambda i, c: False)
    _add_keep(lambda i, c: counts[c.rank] >= 2)
    if has_jia_mian:
        _add_keep(lambda i, c: counts[c.rank] >= 2 or c.rank in ("K", "Q"))
        if any(c.rank in ("K", "Q") for c in hand):
            _add_keep(lambda i, c: c.rank in ("K", "Q"))
    pairs_sorted = sorted((r for r, cnt in counts.items() if cnt >= 2), key=lambda r: _RANK_TO_IDX[r], reverse=True)
    if len(pairs_sorted) >= 2:
        top_pair = pairs_sorted[0]
        _add_keep(lambda i, c, r=top_pair: c.rank == r)
    for rk, cnt in counts.items():
        if cnt >= 3:
            _add_keep(lambda i, c, r=rk: c.rank == r)

    # Flush draws (>=3 of same suit, or smeared suit group under 同盟, or >=2 if suit crown is active)
    if smeared:
        for grp in ("R", "S"):
            if sum(1 for c in hand if _SMEARED_SUIT_STR[c.suit] == grp) >= 3:
                _add_keep(lambda i, c, g=grp: _SMEARED_SUIT_STR[c.suit] == g)
    else:
        for suit in SUITS:
            scnt = suit_counts.get(suit, 0)
            suit_rule_owned = any(rules.get(rid) for rid, si in _RULE_TO_SUIT_IDX.items() if SUITS[si] == suit)
            if scnt >= 3 or (suit_rule_owned and scnt >= 2):
                _add_keep(lambda i, c, s=suit: c.suit == s)

    # Straight draws: 4-card windows always, 3-card windows when straight build is active.
    hand_rmask = 0
    for c in hand:
        hand_rmask |= 1 << (c.order - 2)
    min_run = 3 if has_str_build else 4
    run_sets: List[Tuple[int, ...]] = [
        w_ord for wm, w_ord in _STRAIGHT_ORDER_MASKS if (hand_rmask & wm).bit_count() >= min_run
    ]
    if has_jump:
        for wm, w_ord in _JUMP_ONLY_ORDER_MASKS:
            if (hand_rmask & wm).bit_count() >= 4:
                run_sets.append(w_ord)
    for run in run_sets:
        keep_pos: Set[int] = set()
        by_run_ord: Dict[int, List[int]] = {}
        for i, c in enumerate(hand):
            if c.order in run:
                by_run_ord.setdefault(c.order, []).append(i)
        for idxs in by_run_ord.values():
            best_i = max(idxs, key=lambda idx: _card_keep_priority(hand[idx], rules, majority_suit))
            keep_pos.add(best_i)
        drop_r = sorted(
            (i for i in range(len(hand)) if i not in keep_pos),
            key=lambda i: (hand[i].points, hand[i].order),
        )[:5]
        if drop_r:
            cand_indices.add(tuple(drop_r))

    # Build-specific synergy keeps
    if has_face_build and sum(1 for c in hand if c.rank in ("J", "Q", "K")) >= 2:
        _add_keep(lambda i, c: c.rank in ("J", "Q", "K"))
    if has_odd_build and sum(1 for c in hand if c.rank in ("A", "9", "7", "5", "3")) >= 2:
        _add_keep(lambda i, c: c.rank in ("A", "9", "7", "5", "3"))
    if has_even_build and sum(1 for c in hand if c.rank in ("10", "8", "6", "4", "2")) >= 2:
        _add_keep(lambda i, c: c.rank in ("10", "8", "6", "4", "2"))

    if not cand_indices:
        return False, None

    post_discards = max(0, discards_left - 1)
    scorer_post = _FastHandScorer(mods, discards_left=post_discards, plays_left=plays_left)
    hand_cids = [_card_to_cid(c) for c in hand]
    pool_cids = [_card_to_cid(c) for c in pool]

    # 严格大于目标分数才算达标（平分不算赢）。
    win_cap = (remaining_needed + 1) if remaining_needed is not None else goal
    cap = max(1.0, float(win_cap))
    cap_int = int(cap) if cap == int(cap) else int(cap) + 1
    is_final_play = (plays_left == 1)

    exact_mode = scorer_post.has_fu_she or scorer_post.has_unscored_rule
    if exact_mode and len(hand) >= 10:
        eff_samples = min(n_samples, 48)
    elif exact_mode and len(hand) == 9:
        eff_samples = min(n_samples, 64)
    else:
        eff_samples = n_samples

    seed_cap = int(remaining_needed if (remaining_needed is not None and plays_left > 1) else max(1.0, goal))
    seed = "".join(f"{c.rank}{c.suit}" for c in hand) + f"|{discards_left}|{plays_left}|{seed_cap}"
    rng = random.Random(seed)
    samples = [rng.sample(pool_cids, 5) for _ in range(eff_samples)]
    need_sort = scorer_post.has_ordered_card_phase

    best_metric: Tuple[float, float] = (-1.0, -1.0)
    best_drop: Optional[Tuple[int, ...]] = None
    best_hit = 0
    best_avg = 0.0
    best_left_cids: List[int] = []

    for drop in sorted(cand_indices):
        drop_set = set(drop)
        left_cids = [cid for i, cid in enumerate(hand_cids) if i not in drop_set]
        dlen = len(drop)
        hit = 0
        capped_sum = 0.0
        for smp in samples:
            trial_cids = left_cids + smp[:dlen]
            if need_sort:
                trial_cids.sort(key=lambda c: (-(c >> 2), _GAME_SUIT_ORDER[c & 3]))
            v = scorer_post.best_score(trial_cids, cap=cap_int)
            if v >= cap:
                hit += 1
                capped_sum += cap
            else:
                capped_sum += v
        avg_cap = capped_sum / eff_samples
        # Final play maximizes win probability first; earlier plays maximize capped expected score.
        metric = (float(hit), avg_cap) if is_final_play else (avg_cap, float(hit))
        if metric > best_metric:
            best_metric = metric
            best_drop = drop
            best_hit = hit
            best_avg = avg_cap
            best_left_cids = left_cids

    if best_drop is None:
        return True, None

    if plays_left > 1:
        threshold = cur_score * min_mult
        # Model 穷途之冠 (d=2->1) and 节俭 (d->d-1) future-play cliffs across remaining plays.
        cliff_note = ""
        qiongtu_cliff = discards_left == 2 and has_qiongtu
        jiejian_cliff = discards_left >= 1 and has_jiejian
        if qiongtu_cliff or jiejian_cliff:
            scorer_cur_d = _FastHandScorer(mods, discards_left=discards_left, plays_left=plays_left)
            dlen = len(best_drop)
            cliff_sum = 0.0
            for smp in samples:
                cids_s = best_left_cids + smp[:dlen]
                if need_sort:
                    cids_s.sort(key=lambda c: (-(c >> 2), _GAME_SUIT_ORDER[c & 3]))
                v_cur = min(cap, float(scorer_cur_d.best_score(cids_s, cap=cap_int)))
                v_post = min(cap, float(scorer_post.best_score(cids_s, cap=cap_int)))
                if v_cur > v_post:
                    cliff_sum += (v_cur - v_post)
            avg_cliff = cliff_sum / eff_samples
            cliff_penalty = (plays_left - 1) * avg_cliff
            threshold += cliff_penalty
            tag = "穷途/节俭折损" if (qiongtu_cliff and jiejian_cliff) else ("穷途折损" if qiongtu_cliff else "节俭折损")
            cliff_note = f"，{tag}-{cliff_penalty:.0f}"
        if discards_left == 3 and has_kuxiu:
            # Dropping discards 3 -> 2 forfeits permanent +0.3x cred scaling for all remaining rounds.
            kuxiu_penalty = cap * 0.50
            threshold += kuxiu_penalty
            cliff_note += f"，苦修折损-{kuxiu_penalty:.0f}"
        if best_avg <= threshold:
            return True, None
    else:
        cliff_note = ""
        # On final play with 穷途之冠 (d=2->1), don't discard if best sampled avg doesn't improve or hit.
        if best_hit == 0 and best_avg <= cur_score:
            return True, None

    drop_cards = [hand[i] for i in best_drop]
    p_hit = best_hit / eff_samples
    obj_tag = f"达标率{p_hit:.0%}" if is_final_play else f"斩杀率{p_hit:.0%}"
    return True, MovePlan(
        action="discard",
        slots=[c.slot for c in drop_cards],
        cards=drop_cards,
        expected_score=best_avg,
        hand_name=f"MC弃牌({len(drop_cards)})",
        is_lethal=False,
        reason=f"MC({eff_samples}采样)封顶{cap:.0f}：弃{len(drop_cards)}张，{obj_tag}，均分{best_avg:.0f}（现{cur_score}{cliff_note}）",
        verified=True,
    )


def _attach_free_kickers(
    hand: List[Card],
    play_cards: List[Card],
    play_ev: HandEval,
    mods: ModifierState,
    discards_left: int,
    plays_left: Optional[int] = None,
) -> Tuple[List[Card], List[Card]]:
    """Attach dead non-scoring trash cards to a non-lethal play to cycle the deck for free.

    Verified live (2026-12-20 16:50:20): 成对 ['3☾','3❄','5🌹','A🌹'] scores identically to ['3☾','3❄'].
    Never breaks pairs, flush draws (>=3), straight draws (4-card, or 3-card on straight builds), or build cards.
    """
    max_extra = 5 - len(play_cards)
    if max_extra <= 0 or len(hand) <= len(play_cards):
        return play_cards, []
    rules = mods.owned_rules or {}
    if any(r in rules for r in ("qi_zi_crown", "gu_xing_crown", "fu_she")):
        return play_cards, []

    smeared = bool(rules.get("tong_meng"))
    qun_xiang = bool(rules.get("qun_xiang"))
    play_slots = {c.slot for c in play_cards}
    rank_counts = Counter(c.rank for c in hand)
    suit_counts = Counter((_SMEARED_SUIT_STR[c.suit] if smeared else c.suit) for c in hand)
    protected_slots = set(play_slots)

    for c in hand:
        if rank_counts[c.rank] >= 2:
            protected_slots.add(c.slot)
        if suit_counts[_SMEARED_SUIT_STR[c.suit] if smeared else c.suit] >= 3:
            protected_slots.add(c.slot)
        if rules.get("jia_mian") and c.rank in ("K", "Q"):
            protected_slots.add(c.slot)
        if (not qun_xiang) and (rules.get("shou_xiu") or rules.get("an_ke") or rules.get("shang_liu_jie_ceng")) and c.rank in ("J", "Q", "K"):
            protected_slots.add(c.slot)
        if any(rules.get(rid) for rid, si in _RULE_TO_SUIT_IDX.items() if SUITS[si] == c.suit):
            protected_slots.add(c.slot)

    has_str_build = bool(
        rules.get("shun_yu_cong") or rules.get("liu_tang_crown") or mods.inherit_crown or rules.get("jie_lv_crown")
    )
    min_run = 3 if has_str_build else 4
    hand_rmask = 0
    for c in hand:
        hand_rmask |= 1 << (c.order - 2)
    for wm, run in _STRAIGHT_ORDER_MASKS:
        if (hand_rmask & wm).bit_count() >= min_run:
            for c in hand:
                if c.order in run:
                    protected_slots.add(c.slot)
    if bool(getattr(mods, "jump", False)) or bool(rules.get("tiao_yue")):
        for wm, run in _JUMP_ONLY_ORDER_MASKS:
            if (hand_rmask & wm).bit_count() >= 4:
                for c in hand:
                    if c.order in run:
                        protected_slots.add(c.slot)

    trash = sorted(
        (c for c in hand if c.slot not in protected_slots),
        key=lambda c: (c.points, c.order),
    )
    added: List[Card] = []
    cur_cards = list(play_cards)
    for tc in trash:
        if len(added) >= max_extra:
            break
        trial = cur_cards + [tc]
        ev_trial = score_hand(trial, mods, discards_left=discards_left, plays_left=plays_left)
        if ev_trial.hand_name == play_ev.hand_name and ev_trial.score == play_ev.score:
            cur_cards = trial
            added.append(tc)
    return cur_cards, added


def decide_move(
    hand: List[Card],
    mods: ModifierState,
    current_score: int,
    target_score: int,
    plays_left: int,
    discards_left: int,
    deck: Optional[DeckTracker] = None,
) -> MovePlan:
    """Choose the optimal play or discard action to beat target_score in fewest plays."""
    remaining_needed = max(0, target_score - current_score)
    if deck is None:
        deck = DeckTracker()
    deck.mark_seen(hand)

    play_cards, play_ev = best_play(hand, mods, remaining_needed, discards_left=discards_left, plays_left=plays_left)
    if play_ev.score > remaining_needed:
        return MovePlan(
            action="play",
            slots=[c.slot for c in play_cards],
            cards=play_cards,
            expected_score=float(play_ev.score),
            hand_name=play_ev.hand_name,
            is_lethal=True,
            reason=f"直接斩杀：{play_ev.score} > 差额 {remaining_needed}（{play_ev.hand_name}）",
            verified=play_ev.verified,
        )

    win_needed = remaining_needed + 1
    needed_per_play = win_needed / max(1, plays_left)
    goal = float(win_needed if plays_left == 1 else needed_per_play)
    rules = mods.owned_rules or {}
    if discards_left > 0 and plays_left >= 1:
        slack = discards_left - plays_left
        if plays_left == 1:
            mc_mult, floor_ratio = 1.00, 1.01
        elif slack >= 1:
            mc_mult, floor_ratio = 1.06, 0.85
        elif slack == 0:
            mc_mult, floor_ratio = 1.18, 0.72
        elif slack == -1:
            mc_mult, floor_ratio = 1.28, 0.55
        else:
            mc_mult, floor_ratio = 1.35, 0.40

        hold_monster = plays_left > 1 and play_ev.hand_name in ("三二互证", "四条", "同花顺")
        should_try_disc = (
            plays_left == 1
            or play_ev.hand_name == "散证"
            or play_ev.score < goal * floor_ratio
            or (discards_left >= 3 and slack >= 1 and play_ev.score < goal and play_ev.score < 1000)
        )
        if should_try_disc and not hold_monster:
            mc_ran, mc_plan = _paired_mc_discard(
                hand, mods, deck, goal, play_ev.score, plays_left, discards_left,
                min_mult=mc_mult, remaining_needed=remaining_needed,
            )
            if mc_plan is not None:
                return mc_plan
            # Only fall back to analytical heuristics if MC could not run (e.g. <5 cards left in deck).
            if not mc_ran:
                hold_qiongtu = (
                    discards_left == 2 and bool(rules.get("qiong_tu_crown"))
                    and plays_left > 1 and play_ev.score >= goal * 0.55
                )
                hold_kuxiu = (
                    discards_left == 3 and bool(rules.get("ku_xiu"))
                    and plays_left > 1 and play_ev.score >= goal * 0.50
                )
                if not hold_qiongtu and not hold_kuxiu:
                    post_d = max(0, discards_left - 1)
                    candidates: List[MovePlan] = []
                    for fn in (_evaluate_flush_discard, _evaluate_straight_discard, _evaluate_pair_discard):
                        cand = fn(hand, mods, deck, discards_left=post_d)
                        if cand is not None:
                            candidates.append(cand)
                    if candidates:
                        best_disc = max(candidates, key=lambda p: p.expected_score)
                        if play_ev.hand_name == "散证" or (
                            play_ev.score < goal * floor_ratio
                            and best_disc.expected_score > play_ev.score * max(1.15, mc_mult)
                        ):
                            return best_disc

    # No discards left, >=2 plays remaining, and weak non-lethal hand: dump trash cards as pseudo-discard.
    if discards_left == 0 and plays_left >= 2 and (
        play_ev.hand_name == "散证" or play_ev.score < needed_per_play * 0.45
    ):
        dump_candidates: List[MovePlan] = []
        for fn in (_evaluate_flush_discard, _evaluate_straight_discard, _evaluate_pair_discard):
            cand = fn(hand, mods, deck, discards_left=0)
            if cand is not None:
                dump_candidates.append(cand)
        if dump_candidates:
            best_dump = max(dump_candidates, key=lambda p: p.expected_score)
            strong_ev = best_dump.expected_score > play_ev.score * 2.5 and play_ev.score < needed_per_play * 0.25
            if (len(best_dump.cards) > len(play_cards) and best_dump.expected_score > play_ev.score * 1.15) or strong_ev:
                ev_dump = score_hand(best_dump.cards, mods, discards_left=0, plays_left=plays_left)
                return MovePlan(
                    action="play",
                    slots=[c.slot for c in best_dump.cards],
                    cards=best_dump.cards,
                    expected_score=float(ev_dump.score),
                    hand_name=f"{ev_dump.hand_name}(滤牌)",
                    is_lethal=ev_dump.score > remaining_needed,
                    reason=f"0弃牌且余{plays_left}手，垫{len(best_dump.cards)}张废牌：{best_dump.reason}",
                    verified=ev_dump.verified,
                )

    reason = f"最高得分手：{play_ev.hand_name} = {play_ev.score}（差额 {remaining_needed}）"
    if plays_left >= 2:
        play_cards, kickers = _attach_free_kickers(hand, play_cards, play_ev, mods, discards_left, plays_left=plays_left)
        if kickers:
            reason += f"，附带滤牌{len(kickers)}张({''.join(str(c) for c in kickers)})"

    return MovePlan(
        action="play",
        slots=[c.slot for c in play_cards],
        cards=play_cards,
        expected_score=float(play_ev.score),
        hand_name=play_ev.hand_name,
        is_lethal=False,
        reason=reason,
        verified=play_ev.verified,
    )

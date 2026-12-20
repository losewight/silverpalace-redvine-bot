from __future__ import annotations

from collections import Counter
from functools import lru_cache
from itertools import combinations
from math import comb
import random
from typing import Iterable, List, Optional, Set, Tuple

from models import Card, HandEval, ModifierState, MovePlan, RANKS, SUITS
from scoring import score_hand


class DeckTracker:
    """Tracks the remaining deck within a round (52 cards, or 40 cards when no_face=True)."""

    def __init__(self, no_face: bool = False) -> None:
        self.no_face = bool(no_face)
        self.reset_round()

    def _active_ranks(self) -> Tuple[str, ...]:
        if self.no_face:
            return tuple(r for r in RANKS if r not in ("J", "Q", "K"))
        return tuple(RANKS)

    def reset_round(self) -> None:
        self.seen: Set[Tuple[str, str]] = set()

    def mark_seen(self, cards: Iterable[Card]) -> None:
        for c in cards:
            self.seen.add(c.key())

    def remaining(self) -> List[Card]:
        return [
            Card(r, s)
            for r in self._active_ranks()
            for s in SUITS
            if (r, s) not in self.seen
        ]

    def remaining_suit_count(self, suit: str) -> int:
        return sum(1 for r in self._active_ranks() if (r, suit) not in self.seen)

    def remaining_rank_count(self, rank: str) -> int:
        if self.no_face and rank in ("J", "Q", "K"):
            return 0
        return sum(1 for s in SUITS if (rank, s) not in self.seen)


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


def best_play(hand: List[Card], mods: ModifierState, remaining_needed: int) -> Tuple[List[Card], HandEval]:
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
            ev = score_hand(clist, mods)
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


def _evaluate_flush_discard(
    hand: List[Card],
    mods: ModifierState,
    deck: DeckTracker,
) -> Optional[MovePlan]:
    suit_groups = {}
    for c in hand:
        suit_groups.setdefault(c.suit, []).append(c)
    # Consider suits with 3 or 4 cards in hand (flush needs 5)
    best_plan: Optional[MovePlan] = None
    best_ev = 0.0
    rem = deck.remaining()
    pool_n = len(rem)
    for suit, scards in suit_groups.items():
        if len(scards) not in (3, 4):
            continue
        need = 5 - len(scards)
        discard_cards = [c for c in hand if c.suit != suit]
        # Can discard up to 5 non-matching cards in one action
        discard_cards_sorted = sorted(discard_cards, key=lambda c: (c.points, c.order))[:5]
        draw_n = len(discard_cards_sorted)
        if draw_n < need:
            continue
        succ = deck.remaining_suit_count(suit)
        p_hit = _prob_at_least(pool_n, succ, draw_n, need)
        # Estimate flush score using current suit cards + average remaining suit card points
        rem_suit_pts = [c.points for c in rem if c.suit == suit]
        avg_pt = sum(rem_suit_pts) / len(rem_suit_pts) if rem_suit_pts else 8.0
        est_cards = sorted(scards, key=lambda c: c.points, reverse=True) + [
            Card(rank="8" if avg_pt <= 8.5 else "9", suit=suit)
            for _ in range(need)
        ]
        ev_flush = score_hand(est_cards[:5], mods).score * p_hit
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
) -> Optional[MovePlan]:
    """If holding 0 pairs or 1 pair and discard is available, check odds of drawing into pair/two-pair/trips."""
    counts = Counter(c.rank for c in hand)
    pairs = [r for r, cnt in counts.items() if cnt >= 2]
    # Only suggest rank discard if we don't already have >= 2 pairs / trips / flush
    if len(pairs) >= 2 or max(counts.values()) >= 3:
        return None
    rem = deck.remaining()
    pool_n = len(rem)
    if pool_n <= 0:
        return None

    # Keep existing pair cards (if any) + highest singletons (up to 3 kept total), discard up to 5 low singletons
    keep_set = set()
    for r in pairs:
        for c in hand:
            if c.rank == r:
                keep_set.add(c.slot)
    singles = sorted([c for c in hand if c.slot not in keep_set], key=lambda c: (c.points, c.order))
    if len(pairs) == 1:
        # Keep pair + top 1-2 highest cards, discard 4-5 lowest singles
        to_discard = singles[: min(4, len(singles))]
        if not to_discard:
            return None
        kept_singles = [c for c in singles if c not in to_discard]
        # Probability of hitting a second pair on kept singles or trips on the pair
        succ = sum(deck.remaining_rank_count(c.rank) for c in kept_singles) + deck.remaining_rank_count(pairs[0])
        p_hit = _prob_at_least(pool_n, succ, len(to_discard), 1)
        pair_cards = [c for c in hand if c.rank == pairs[0]]
        trips_score = score_hand(pair_cards + [Card(pairs[0], "R")], mods).score
        # Approximate two-pair score using kept single
        est_tp = score_hand(pair_cards + [kept_singles[-1], kept_singles[-1]], mods).score if kept_singles else trips_score
        ev_score = p_hit * max(est_tp, trips_score)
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
        # No pair at all: discard up to 5 lowest cards, always keeping at least 1 card
        # (prevents ValueError: max() iterable argument is empty when len(hand) <= 5).
        to_discard = singles[: min(5, max(0, len(singles) - 1))]
        if len(to_discard) < 2:
            return None
        kept = [c for c in hand if c not in to_discard]
        if not kept:
            return None
        succ = sum(deck.remaining_rank_count(c.rank) for c in kept)
        p_hit = _prob_at_least(pool_n, succ, len(to_discard), 1)
        top_kept = max(kept, key=lambda c: c.points)
        est_pair = score_hand([top_kept, top_kept], mods).score
        ev_score = p_hit * est_pair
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
) -> Optional[MovePlan]:
    """Evaluate discarding non-run cards to draw 1 card into a 5-card straight (连环)."""
    if len(hand) < 5:
        return None
    rem = deck.remaining()
    pool_n = len(rem)
    if pool_n <= 0:
        return None
    # Map rank order (including A=1 for wheel straights A-2-3-4-5) to cards in hand
    by_ord = {}
    for c in hand:
        by_ord.setdefault(c.order, []).append(c)
        if c.rank == "A":
            by_ord.setdefault(1, []).append(c)

    best_plan: Optional[MovePlan] = None
    best_ev = 0.0
    for start in range(1, 11):
        window = list(range(start, start + 5))
        present = [o for o in window if o in by_ord]
        missing = [o for o in window if o not in by_ord]
        if len(missing) != 1:
            continue
        miss_ord = missing[0]
        # Need remaining cards of the missing rank
        ord_to_rank = {1: "A", 14: "A", 11: "J", 12: "Q", 13: "K"}
        miss_rank = ord_to_rank.get(miss_ord, str(miss_ord))
        # Also detect open-ended (4 consecutive present) for exact out count
        keep_slots = set()
        kept_cards: List[Card] = []
        for o in present:
            # Prefer card with matching suit if duplicates exist (bonus straight-flush chance)
            cand = by_ord[o][0]
            if cand.slot not in keep_slots:
                keep_slots.add(cand.slot)
                kept_cards.append(cand)
        if len(kept_cards) != 4:
            continue
        discard_cards = [c for c in hand if c.slot not in keep_slots][:5]
        draw_n = len(discard_cards)
        if draw_n < 1:
            continue
        # Check all single-rank outs that complete any 5-straight with kept_cards
        kept_ords = {c.order for c in kept_cards}
        out_ranks = set()
        for s2 in range(1, 11):
            win2 = set(range(s2, s2 + 5))
            k2 = {1 if (o == 14 and s2 == 1) else o for o in kept_ords}
            if len(win2 & k2) == 4:
                m_o = next(iter(win2 - k2))
                out_ranks.add(ord_to_rank.get(m_o, str(m_o)))
        succ = sum(deck.remaining_rank_count(r) for r in out_ranks)
        p_hit = _prob_at_least(pool_n, succ, draw_n, 1)
        if p_hit <= 0.0:
            continue
        est_cards = kept_cards + [Card(miss_rank, "R")]
        ev_str = score_hand(est_cards, mods).score * p_hit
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
    n_samples: int = 16,
    min_mult: float = 1.06,
) -> Optional[MovePlan]:
    """Paired Monte-Carlo discard selector (adapted from Gloaming02/silverpalace-auto strategy.py).

    Evaluates keeping pairs/K+Q(加冕), full 5-card redraw, 3+ flush suit, 4+ straight run,
    and 3-of-a-kind core against identical sampled draws from remaining unseen deck cards.
    Maximizes (count meeting goal, average min(goal, score)).
    """
    pool = deck.remaining()
    if len(pool) < 5 or len(hand) < 2:
        return None
    rules = mods.owned_rules or {}
    has_jia_mian = bool(rules.get("jia_mian"))
    counts = Counter(c.rank for c in hand)
    cand_indices: Set[Tuple[int, ...]] = set()

    def _add_keep(keep_fn) -> None:
        drop = sorted(
            (i for i, c in enumerate(hand) if not keep_fn(i, c)),
            key=lambda i: (hand[i].points, hand[i].order),
        )[:5]
        if drop:
            cand_indices.add(tuple(drop))

    _add_keep(lambda i, c: counts[c.rank] >= 2 or (has_jia_mian and c.rank in ("K", "Q")))
    _add_keep(lambda i, c: False)
    for suit in ("R", "S", "F", "M"):
        if sum(1 for c in hand if c.suit == suit) >= 3:
            _add_keep(lambda i, c, s=suit: c.suit == s)
    order_set = {c.order for c in hand}
    for low in range(1, 11):
        run = {14, 2, 3, 4, 5} if low == 1 else set(range(low, low + 5))
        if len(order_set & run) >= 4:
            drop_r = []
            used_o: Set[int] = set()
            for i, c in enumerate(hand):
                if c.order in run and c.order not in used_o:
                    used_o.add(c.order)
                else:
                    drop_r.append(i)
            drop_r = sorted(drop_r, key=lambda i: (hand[i].points, hand[i].order))[:5]
            if drop_r:
                cand_indices.add(tuple(drop_r))
    if plays_left == 1 and discards_left == 1:
        for rk, cnt in counts.items():
            if cnt == 3:
                _add_keep(lambda i, c, r=rk: c.rank == r)
    if not cand_indices:
        return None

    seed = "".join(f"{c.rank}{c.suit}" for c in hand) + f"|{discards_left}|{plays_left}|{int(goal)}"
    rng = random.Random(seed)
    samples = [rng.sample(pool, 5) for _ in range(n_samples)]
    goal_i = max(1.0, float(goal))

    @lru_cache(maxsize=16384)
    def _eval_key(card_keys: Tuple[Tuple[str, str], ...]) -> int:
        return score_hand([Card(r, s) for r, s in card_keys], mods).score

    def _capped_best(cards_in: List[Card]) -> float:
        ckeys = tuple(sorted((c.rank, c.suit) for c in cards_in))
        mx = 0
        for sz in range(min(5, len(ckeys)), 0, -1):
            for combo in combinations(ckeys, sz):
                sc = _eval_key(combo)
                if sc > mx:
                    mx = sc
                    if mx >= goal_i:
                        return goal_i
        return float(mx)

    best_metric = (-1, -1.0)
    best_drop: Optional[Tuple[int, ...]] = None
    for drop in sorted(cand_indices):
        drop_set = set(drop)
        left = [c for i, c in enumerate(hand) if i not in drop_set]
        hit = 0
        capped_sum = 0.0
        for smp in samples:
            v = _capped_best(left + smp[: len(drop)])
            if v >= goal_i:
                hit += 1
            capped_sum += min(goal_i, v)
        avg_cap = capped_sum / len(samples)
        metric = (hit, avg_cap)
        if metric > best_metric:
            best_metric = metric
            best_drop = drop

    if best_drop is None:
        return None
    if plays_left > 1 and best_metric[1] <= cur_score * min_mult:
        return None
    drop_cards = [hand[i] for i in best_drop]
    p_hit = best_metric[0] / len(samples)
    return MovePlan(
        action="discard",
        slots=[c.slot for c in drop_cards],
        cards=drop_cards,
        expected_score=best_metric[1],
        hand_name=f"MC弃牌({len(drop_cards)})",
        is_lethal=False,
        reason=f"MC({n_samples}采样)目标{goal_i:.0f}：弃{len(drop_cards)}张，达标率{p_hit:.0%}，封顶均分{best_metric[1]:.0f}（现{cur_score}）",
        verified=True,
    )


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

    play_cards, play_ev = best_play(hand, mods, remaining_needed)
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

    # Not lethal in one hand
    needed_per_play = remaining_needed / max(1, plays_left)
    goal = float(remaining_needed if plays_left == 1 else needed_per_play)
    rules = mods.owned_rules or {}
    if discards_left > 0 and plays_left >= 1:
        # Discard-budget pacing: stop frontloading all discards before Hand 1.
        # Reserve discards for remaining plays unless current hand is bricked (散证) or final play.
        slack = discards_left - plays_left
        if plays_left == 1:
            mc_mult, floor_ratio = 1.00, 1.01
        elif slack >= 1:
            # Surplus discards (e.g. 5 discards for 3 plays with 挑剔)
            mc_mult, floor_ratio = 1.06, 0.85
        elif slack == 0:
            # Exactly 1 discard per remaining play: stop burning on marginal upgrades
            mc_mult, floor_ratio = 1.18, 0.72
        elif slack == -1:
            # Tight (e.g. 2 discards for 3 plays): keep discard if current made hand hits >=55% goal
            mc_mult, floor_ratio = 1.28, 0.55
        else:
            # Scarce (e.g. 1 discard for 3 plays): only spend on 散证 or truly dead hand (<40% goal)
            mc_mult, floor_ratio = 1.35, 0.40

        # Don't break monster hands when multiple plays remain; respect 穷途之冠 (>=2 discards -> +15 cred).
        hold_monster = plays_left > 1 and play_ev.hand_name in ("三二互证", "四条", "同花顺")
        hold_qiongtu = discards_left == 2 and bool(rules.get("qiong_tu_crown")) and plays_left > 1 and play_ev.score >= goal * 0.55
        should_try_disc = (
            plays_left == 1
            or play_ev.hand_name == "散证"
            or play_ev.score < goal * floor_ratio
            or (discards_left >= 3 and slack >= 1 and play_ev.score < goal and play_ev.score < 1000)
        )
        if should_try_disc and not hold_monster and not hold_qiongtu:
            mc_plan = _paired_mc_discard(
                hand, mods, deck, goal, play_ev.score, plays_left, discards_left, min_mult=mc_mult,
            )
            if mc_plan is not None:
                return mc_plan
            candidates: List[MovePlan] = []
            fp = _evaluate_flush_discard(hand, mods, deck)
            if fp is not None:
                candidates.append(fp)
            sp = _evaluate_straight_discard(hand, mods, deck)
            if sp is not None:
                candidates.append(sp)
            pp = _evaluate_pair_discard(hand, mods, deck)
            if pp is not None:
                candidates.append(pp)
            if candidates:
                best_disc = max(candidates, key=lambda p: p.expected_score)
                if play_ev.hand_name == "散证" or (
                    play_ev.score < goal * floor_ratio and best_disc.expected_score > play_ev.score * max(1.15, mc_mult)
                ):
                    return best_disc

    # No discards left, >=2 plays remaining, and best play is a weak non-lethal (e.g. 散证 vs big deficit):
    # dump up to 5 non-matching trash cards as a pseudo-discard to dig for a winning flush/straight.
    if discards_left == 0 and plays_left >= 2 and (
        play_ev.hand_name == "散证" or play_ev.score < needed_per_play * 0.45
    ):
        dump_candidates: List[MovePlan] = []
        fp = _evaluate_flush_discard(hand, mods, deck)
        if fp is not None:
            dump_candidates.append(fp)
        sp = _evaluate_straight_discard(hand, mods, deck)
        if sp is not None:
            dump_candidates.append(sp)
        pp = _evaluate_pair_discard(hand, mods, deck)
        if pp is not None:
            dump_candidates.append(pp)
        if dump_candidates:
            best_dump = max(dump_candidates, key=lambda p: p.expected_score)
            strong_ev = best_dump.expected_score > play_ev.score * 2.5 and play_ev.score < needed_per_play * 0.25
            if (len(best_dump.cards) > len(play_cards) and best_dump.expected_score > play_ev.score * 1.15) or strong_ev:
                ev_dump = score_hand(best_dump.cards, mods)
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

    return MovePlan(
        action="play",
        slots=[c.slot for c in play_cards],
        cards=play_cards,
        expected_score=float(play_ev.score),
        hand_name=play_ev.hand_name,
        is_lethal=False,
        reason=f"最高得分手：{play_ev.hand_name} = {play_ev.score}（差额 {remaining_needed}）",
        verified=play_ev.verified,
    )

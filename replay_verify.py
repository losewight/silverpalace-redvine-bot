from __future__ import annotations

import glob
import json
import os
import py_compile
import sys
from collections import Counter

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from models import Card, ModifierState, ShopItem
from scoring import score_hand
from shop import pick_auto_shop_item
from solver import DeckTracker, _evaluate_straight_discard, decide_move
from state import RunState
from vision import match_shop_catalog, parse_item_edition, parse_lager_upgrade


def check_compile() -> None:
    print("=== 1. Compile all Python modules ===")
    for fp in sorted(glob.glob(os.path.join(SCRIPT_DIR, "*.py"))):
        py_compile.compile(fp, doraise=True)
    print("  [PASS] all modules compiled")


def check_rules_and_state() -> None:
    print("\n=== 2. ModifierRule Registry & RunState ===")
    # 顺与从 (连环 x3) + 流淌之冠 (连环 +12)
    m = ModifierState(owned_rules={"shun_yu_cong": 1, "liu_tang_crown": 1})
    st_cards = [Card("10", "R"), Card("9", "S"), Card("8", "F"), Card("7", "M"), Card("6", "R")]
    ev = score_hand(st_cards, m)
    # base 40 + pts 40 = 80; cred = 4*3 + 12 = 24 -> 1920
    assert ev.score == 80 * 24, ev

    # 奇巧之冠 (+31 rumor per odd rank A,9,7,5,3)
    m_odd = ModifierState(owned_rules={"qi_qiao_crown": 1})
    ev_odd = score_hand([Card("A", "R"), Card("A", "S")], m_odd)
    # base 30 + pts 22 + 2*31 = 114; cred 2 -> 228
    assert ev_odd.score == 228, ev_odd

    # 偶合之冠 (+4 cred per even rank 10,8,6,4,2)
    m_even = ModifierState(owned_rules={"ou_he_crown": 1})
    ev_even = score_hand([Card("10", "R"), Card("10", "S")], m_even)
    # base 30 + pts 20 = 50; cred = 2 + 2*4 = 10 -> 500
    assert ev_even.score == 500, ev_even

    # 饱和集 (5 scoring cards +4 cred) & 二进之冠 (2 scoring cards +15 cred)
    m_bh = ModifierState(owned_rules={"bao_he_ji": 1, "er_jin_crown": 1})
    assert score_hand(st_cards, m_bh).cred_total == 8.0
    assert score_hand([Card("10", "R"), Card("10", "S")], m_bh).cred_total == 17.0

    # 公信之冠 (sum of hand levels * 2 -> cred)
    m_gx = ModifierState(owned_rules={"gong_xin_crown": 1})
    assert score_hand([Card("10", "R"), Card("10", "S")], m_gx).cred_total == 2.0 + 18.0

    # 默契之冠 (+60 rumor on 双发 & 三二互证, NOT 成对/四条)
    m_tc = ModifierState(tacit_crown=True)
    assert score_hand([Card("10", "R"), Card("10", "S"), Card("4", "F"), Card("4", "M")], m_tc).score == (40 + 60 + 28) * 2
    assert score_hand([Card("10", "R"), Card("10", "S"), Card("10", "F"), Card("5", "M"), Card("5", "R")], m_tc).score == (60 + 60 + 40) * 6
    assert score_hand([Card("10", "R"), Card("10", "S")], m_tc).score == 100
    assert score_hand([Card("K", "R"), Card("K", "S"), Card("K", "F"), Card("K", "M")], m_tc).score == (80 + 40) * 8

    # 亲与爱 (同族/同花顺 x2 cred)
    m_qya = ModifierState(owned_rules={"qin_yu_ai": 1})
    fl = [Card("A", "R"), Card("K", "R"), Card("Q", "R"), Card("J", "R"), Card("9", "R")]
    assert score_hand(fl, m_qya).cred_total == 12.0
    assert score_hand([Card("10", "R"), Card("10", "S")], m_qya).cred_total == 2.0

    # 三位之冠 (三条/三二互证 +80 rumor)
    m_sw = ModifierState(owned_rules={"san_wei_crown": 1})
    assert score_hand([Card("7", "R"), Card("7", "S"), Card("7", "F")], m_sw).rumor_total == 40 + 21 + 80

    # 储君之冠 (+3 rumor, +2 cred per scoring card)
    m_cj = ModifierState(owned_rules={"chu_jun_crown": 1})
    ev_cj = score_hand([Card("10", "R"), Card("10", "S")], m_cj)
    assert ev_cj.rumor_total == 30 + 20 + 6 and ev_cj.cred_total == 2.0 + 4.0, ev_cj

    # 首秀 (+6 cred per face card) & 安可 (retriggers face cards' full Phase 2 trigger)
    m_face = ModifierState(owned_rules={"shou_xiu": 1, "an_ke": 1})
    ev_face = score_hand([Card("K", "R"), Card("K", "S")], m_face)
    assert ev_face.rumor_total == 30 + 20 + 20 and ev_face.cred_total == 2.0 + 24.0, ev_face

    # 高等教育 (+15 rumor * hand level)
    m_gd = ModifierState(owned_rules={"gao_deng_jiao_yu": 1})
    m_gd.hand_levels["成对"].level = 3
    assert score_hand([Card("10", "R"), Card("10", "S")], m_gd).rumor_total == 30 + 20 + 45

    # 双子之冠 (+8 cred on pair-type hands, verified live 16:05 + cards.json)
    m_sz = ModifierState(owned_rules={"shuang_zi_crown": 1})
    assert score_hand([Card("10", "R"), Card("10", "S")], m_sz).cred_total == 10.0
    assert score_hand([Card("A", "R")], m_sz).cred_total == 1.0

    # 加冕 (K/Q x2 cred each), 奇数至上/偶数至上 (retrigger pts), 血蔷之冠/金月之冠 (+3 cred/suit)
    m_jm = ModifierState(owned_rules={"jia_mian": 1, "xue_qiang_crown": 1, "jin_yue_crown": 1})
    ev_jm = score_hand([Card("K", "R"), Card("K", "M")], m_jm)
    assert ev_jm.cred_total == 2.0 * 4.0 + 3.0 + 3.0, ev_jm
    m_par = ModifierState(owned_rules={"ji_shu_zhi_shang": 1, "ou_shu_zhi_shang": 1})
    assert score_hand([Card("9", "R"), Card("9", "S")], m_par).rumor_total == 30 + 18 + 18
    assert score_hand([Card("8", "R"), Card("8", "S")], m_par).rumor_total == 30 + 16 + 16

    # 溢流 temporarily paused (auto=False) after live run showed no immediate doubling; ensure skipped
    yi_liu = ShopItem(index=0, name="溢流", raw_text="秘密线索数量加倍，最高20", price=4, buy_center=(0, 0), ocr_box=(0, 0, 1, 1), is_known=True)
    assert pick_auto_shop_item([yi_liu], RunState(clues=10)) is None
    assert pick_auto_shop_item([yi_liu], RunState(clues=8)) is None
    # Verify profitability guard logic directly with a mock auto=True economy item
    from vision import SHOP_CATALOG
    SHOP_CATALOG["溢流"]["auto"] = True
    SHOP_CATALOG["溢流"]["priority"] = 75
    try:
        assert pick_auto_shop_item([yi_liu], RunState(clues=8)) is None
        assert pick_auto_shop_item([yi_liu], RunState(clues=10)) is yi_liu
        assert pick_auto_shop_item([yi_liu], RunState(clues=20)) is None
    finally:
        SHOP_CATALOG["溢流"]["auto"] = False
        SHOP_CATALOG["溢流"]["priority"] = 0

    # RunState owned_items + owned_rules persistence
    st = RunState(difficulty="L1-D7")
    st.apply_purchase("顺与从", "insider", edition_rumor=50, price=8, desc="打出的传闻连环类型 x3可信度")
    st2 = RunState.from_dict(st.to_dict())
    assert st2.modifiers.owned_rules == {"shun_yu_cong": 1}
    assert st2.modifiers.extra_rumor_flat == 50
    assert len(st2.owned_items) == 1 and st2.owned_items[0]["name"] == "顺与从"
    print("  [PASS] ModifierRule registry & RunState roundtrip")


def check_straight_solver() -> None:
    print("\n=== 3. Straight Discard Solver ===")
    hand = [
        Card("9", "R", slot=0),
        Card("8", "S", slot=1),
        Card("7", "F", slot=2),
        Card("6", "M", slot=3),
        Card("2", "R", slot=4),
        Card("K", "S", slot=5),
        Card("A", "F", slot=6),
        Card("3", "M", slot=7),
    ]
    mods = ModifierState(owned_rules={"shun_yu_cong": 1, "liu_tang_crown": 1})
    deck = DeckTracker()
    deck.mark_seen(hand)
    plan = _evaluate_straight_discard(hand, mods, deck)
    assert plan is not None and plan.action == "discard" and plan.hand_name == "弃牌搏连环", plan
    mv = decide_move(hand, mods, 0, 5000, plays_left=3, discards_left=3, deck=deck)
    assert mv.action == "discard" and ("连环" in mv.hand_name or "MC弃牌" in mv.hand_name), mv

    # Repro 16:04:53 L2-D1 R11 (3 plays left, 5 discards, weak pair < 4000*0.85): MUST discard, not spam 成对!
    import time
    r11_hand = [
        Card("10", "R", slot=0), Card("10", "S", slot=1),
        Card("A", "M", slot=2), Card("K", "M", slot=3),
        Card("Q", "M", slot=4), Card("7", "F", slot=5),
        Card("4", "S", slot=6), Card("2", "F", slot=7),
    ]
    m_r11 = ModifierState(owned_rules={"shuang_zi_crown": 1, "er_jin_crown": 1, "tong_le_crown": 1})
    m_r11.upgrade("成对", 45, 6)
    m_r11.upgrade("同族", 60, 12)
    t0 = time.perf_counter()
    mv_r11 = decide_move(r11_hand, m_r11, 0, 12000, plays_left=3, discards_left=5, deck=DeckTracker())
    dt_ms = (time.perf_counter() - t0) * 1000
    assert mv_r11.action == "discard", (mv_r11, dt_ms)
    assert dt_ms < 250, f"MC solver too slow: {dt_ms:.1f} ms"
    # Discard-budget pacing: with only 1 discard left for 3 plays (scarce), keep it if current made hand >= 40% goal!
    mv_pace = decide_move(r11_hand, m_r11, 0, 12000, plays_left=3, discards_left=1, deck=DeckTracker())
    assert mv_pace.action == "play" and mv_pace.hand_name == "成对", mv_pace
    # But if current hand is 散证 (garbage), still discard even with scarce budget!
    brick_hand = [
        Card("A", "R", slot=0), Card("Q", "S", slot=1), Card("9", "F", slot=2),
        Card("7", "M", slot=3), Card("5", "R", slot=4), Card("4", "S", slot=5),
        Card("3", "F", slot=6), Card("2", "M", slot=7),
    ]
    mv_brick = decide_move(brick_hand, m_r11, 0, 12000, plays_left=3, discards_left=1, deck=DeckTracker())
    assert mv_brick.action == "discard", mv_brick
    # On final play (plays_left=1), spend the last discard aggressively!
    mv_fin = decide_move(r11_hand, m_r11, 0, 4000, plays_left=1, discards_left=1, deck=DeckTracker())
    assert mv_fin.action == "discard", mv_fin
    print(f"  [PASS] R11 MC discard in {dt_ms:.1f} ms: {mv_r11.reason} | pacing guard ok")

    # 0 discards left, >=2 plays left, weak 散证 vs big deficit -> pseudo-discard 5 off-suit cards!
    flush_dig = [
        Card("A", "R", slot=0), Card("Q", "R", slot=1), Card("9", "R", slot=2),
        Card("2", "S", slot=3), Card("4", "F", slot=4), Card("7", "M", slot=5),
        Card("8", "S", slot=6), Card("J", "F", slot=7),
    ]
    mods_fl = ModifierState(owned_rules={"tong_le_crown": 1})
    mods_fl.upgrade("同族", 30, 6)
    mv_dig = decide_move(flush_dig, mods_fl, 11900, 16000, plays_left=2, discards_left=0, deck=DeckTracker())
    assert mv_dig.action == "play" and len(mv_dig.cards) == 5 and all(c.suit != "R" for c in mv_dig.cards), mv_dig
    # Weak wheel straight (260) vs 4100 deficit with huge flush EV (>2.5x) should also dig!
    wheel_dig = [
        Card("A", "R", slot=0), Card("Q", "R", slot=1), Card("9", "R", slot=2),
        Card("2", "S", slot=3), Card("3", "F", slot=4), Card("4", "M", slot=5),
        Card("5", "S", slot=6), Card("7", "F", slot=7),
    ]
    mv_wdig = decide_move(wheel_dig, mods_fl, 11900, 16000, plays_left=2, discards_left=0, deck=DeckTracker())
    assert mv_wdig.action == "play" and "滤牌" in mv_wdig.hand_name and all(c.suit != "R" for c in mv_wdig.cards), mv_wdig
    # Final play (plays_left=1) must NOT pseudo-discard; play highest scoring hand directly.
    mv_last = decide_move(flush_dig, mods_fl, 11900, 16000, plays_left=1, discards_left=0, deck=DeckTracker())
    assert mv_last.action == "play" and "滤牌" not in mv_last.hand_name, mv_last

    # no_face=True mode (03 劳伦): 40-card deck excludes J/Q/K and shop skips 加冕/首秀/安可
    dt_nf = DeckTracker(no_face=True)
    assert len(dt_nf.remaining()) == 40
    assert dt_nf.remaining_rank_count("J") == 0 and dt_nf.remaining_suit_count("R") == 10
    st_nf = RunState(difficulty="L3-D1", clues=20, no_face=True)
    rt_nf = RunState.from_dict(st_nf.to_dict())
    assert rt_nf.no_face is True and rt_nf.run_id == st_nf.run_id and len(rt_nf.run_id) >= 16
    for bad in ("加冕", "首秀", "安可"):
        it_bad = ShopItem(index=0, name=bad, raw_text="", price=5, buy_center=(0, 0), ocr_box=(0, 0, 1, 1), is_known=True)
        assert pick_auto_shop_item([it_bad], st_nf) is None, bad
    print(f"  [PASS] straight draw plan: {plan.reason} | 0-disc dump={mv_dig.hand_name} ({len(mv_dig.cards)} cards) | no_face 40-card deck")


def check_catalog_cleanup() -> None:
    print("\n=== 4. Shop Catalog & Description Cleanup ===")
    cases = [
        ("之冠", "", False),
        ("拉格", "", False),
        ("过花拉粕", "方等级， 20传闻+2可信", True),
        ("衮父", "摧毁最多2张选定传闻", True),
        ("偶数至上上～．《人丿亠廴宀", "计分时，打出的偶数传闻〈10、8、6、4、 2）将额外触发1次", True),
        ("众之冠", "打出的传闻包含三方类型+12可信度", True),
        ("顺与从", "打出的传闻连环类型 x3可信度", True),
        ("同乐之冠", "打出的传闻同族类型 十10可信度", True),
        ("流淌之冠", "打出的传闻连环类型 十12可信度", True),
        ("乱码标题", "打出的传闻同族类型+10可信度", True),
        ("乱码标题", "如果打出的传闻包含同族类型，则给予x2可信度", True),
        ("强盜", "每摧毁一张传闻，该知情者获得+20传闻", True),
        ("首秀：宀，乛", "计分时，人物传闻 +6可信度", True),
        ("溢流", "秘密线索数量加倍，最高20", True),
    ]
    for raw, desc, exp_known in cases:
        nm, known = match_shop_catalog(raw, desc)
        assert known == exp_known, f"{raw!r}/{desc!r} -> ({nm!r}, {known}), expected known={exp_known}"
        if raw == "衮父":
            assert nm == "衰变", nm
        if "偶数至上" in raw:
            assert nm == "偶数至上", nm
        if raw == "过花拉粕":
            assert nm == "三花拉格", nm
        if desc == "打出的传闻同族类型+10可信度":
            assert nm == "同乐之冠", nm
        if "给予x2可信度" in desc:
            assert nm == "亲与爱", nm
        if raw == "强盜":
            assert nm == "强盗", nm
        if raw == "首秀：宀，乛":
            assert nm == "首秀", nm
    assert parse_lager_upgrade("提升族中秘闻等级，+40传闻十5可信度") == ("同花顺", 40, 5)
    assert parse_item_edition("怵悦：可信度×1．5 狂热：知情者上限+1")["insider_cap_bonus"] == 1
    print("  [PASS] shop OCR noise cleanup & alias resolution")


def replay_log_summary() -> None:
    log_path = os.path.join(SCRIPT_DIR, "unattended_log.jsonl")
    if not os.path.exists(log_path):
        print("\n=== 5. Log Replay skipped (no unattended_log.jsonl) ===")
        return
    print("\n=== 5. Log Replay Summary ===")
    rows = [json.loads(l) for l in open(log_path, encoding="utf-8") if l.strip()]
    sc = [r for r in rows if r.get("event") == "score_check"]
    exact = sum(1 for r in sc if abs(r.get("diff", 999)) <= 0.5)
    over = sum(1 for r in sc if r.get("diff", 0) < -0.5)
    under = sum(1 for r in sc if r.get("diff", 0) > 0.5)
    print(f"  Total events: {len(rows)} | score_check={len(sc)} (exact={exact}, over={over}, under={under})")
    unseen = [r for r in rows if r.get("event") == "unseen_shop_item"]
    resolved = Counter()
    for u in unseen:
        nm, known = match_shop_catalog(u.get("name", ""), u.get("desc", ""))
        if nm != u.get("name", "") or known:
            resolved[(u.get("name", ""), nm, known)] += 1
    print(f"  Historical unseen_shop_item rescued by new matcher: {sum(resolved.values())}/{len(unseen)}")
    for (old, new, known), cnt in resolved.most_common(12):
        print(f"    {old} -> {new} (known={known}) x{cnt}")


def check_v5_optimizations() -> None:
    print("\n=== 6. v5 Algorithm Optimizations (P0/P1/P2) ===")
    import random
    import time
    from models import RANKS, SUITS
    from scoring import score_hand
    from solver import (
        DeckTracker,
        _FastHandScorer,
        _card_to_cid,
        _evaluate_flush_discard,
        _evaluate_straight_discard,
        best_play,
        decide_move,
    )

    # 6a. 白银生长 keeps editions & occupies an insider slot; 愉悦 x1.5 applies in exact slot order (live 19:32..19:39)
    st_eu = RunState()
    st_eu.apply_purchase("白银生长", "insider", edition_euphoria=True, price=11, desc="回合结束时获得4则秘密线索。 愉悦:可信度x1.5")
    st_eu.apply_purchase("同谋", "insider", price=6)
    st_eu.apply_purchase("镜中之冠", "insider", price=5)
    st_eu.apply_purchase("血蔷之冠", "insider", price=5)
    st_eu.apply_purchase("霜雪之冠", "insider", price=5)
    assert st_eu.modifiers.insider_count == 5 and st_eu.modifiers.silver_growth == 1
    assert st_eu.modifiers.euphoria_count == 1
    # Phase 1+2: 成对 base(2)+2*3(血蔷)=8 -> wait construct exact 19:36:05 case (base+suit=13, 同谋=15 -> 13*1.5+15=34.5)
    st_eu.modifiers.hand_levels["成对"].base_cred = 10
    ev_eu = score_hand([Card("10", "R"), Card("10", "S")], st_eu.modifiers)
    # base 10 + 3(R) + 3(S) = 16 -> 16*1.5 + 15(同谋) = 39.0
    assert ev_eu.cred_total == 39.0, ev_eu
    # 白银生长 with 恐惧 (+50 rumor) passed with legacy kind="economy" must STILL keep edition_rumor and insider slot!
    st_sg = RunState()
    st_sg.apply_purchase("白银生长", "economy", edition_rumor=50, price=8)
    assert st_sg.modifiers.silver_growth == 1 and st_sg.modifiers.extra_rumor_flat == 50
    assert st_sg.modifiers.insider_count == 1 and len(st_sg.modifiers.insider_slots) == 1
    assert st_sg.owned_items[0]["kind"] == "insider"

    # 6b. 穷途之冠 exact live replay (2026-12-20 19:57:59 d=2 -> 15096, 19:58:18 d=1 -> 10620)
    st_qt = RunState()
    st_qt.apply_purchase("穷途之冠", "insider", edition_rumor=50)
    st_qt.modifiers.hand_levels["同族"].base_rumor = 210
    st_qt.modifiers.hand_levels["同族"].base_cred = 36
    fl_d2 = [Card("Q", "S"), Card("J", "S"), Card("7", "S"), Card("5", "S"), Card("4", "S")]
    ev_d2 = score_hand(fl_d2, st_qt.modifiers, discards_left=2)
    assert ev_d2.score == 15096, ev_d2
    fl_d1 = [Card("J", "R"), Card("9", "R"), Card("7", "R"), Card("5", "R"), Card("4", "R")]
    ev_d1 = score_hand(fl_d1, st_qt.modifiers, discards_left=1)
    assert ev_d1.score == 10620, ev_d1
    # At discards_left=2 with plays_left=3 and a weak pair, cliff penalty must deter burning the last safe discard!
    qt_hand = [
        Card("2", "M", slot=0), Card("2", "S", slot=1), Card("3", "S", slot=2), Card("5", "F", slot=3),
        Card("K", "S", slot=4), Card("7", "R", slot=5), Card("9", "F", slot=6), Card("4", "R", slot=7),
    ]
    st_qt.modifiers.hand_levels["成对"].base_rumor = 100
    st_qt.modifiers.hand_levels["成对"].base_cred = 20
    mv_qt = decide_move(qt_hand, st_qt.modifiers, current_score=15096, target_score=37500, plays_left=3, discards_left=2, deck=DeckTracker())
    assert mv_qt.action == "play", mv_qt

    # 6c. 双射之冠 / 节律之冠 / 饱和集 permanent growth
    st_gr = RunState()
    st_gr.apply_purchase("双射之冠", "insider")
    st_gr.apply_purchase("节律之冠", "insider")
    st_gr.apply_purchase("饱和集", "insider")
    for i in range(1, 4):
        ev_p = score_hand([Card("7", "R"), Card("7", "S")], st_gr.modifiers)
        assert ev_p.cred_total == 2.0 + 8 * i, (i, ev_p)
        st_gr.modifiers.commit_play_growth(ev_p.hand_name, ev_p.scoring_cards)
    # After 3 pair plays, non-pair straight still gets +24 cred from 双射之冠 + 15 rumor from 节律之冠 + 4 cred from 饱和集!
    st_cards = [Card("8", "R"), Card("7", "S"), Card("6", "F"), Card("5", "M"), Card("4", "R")]
    ev_st = score_hand(st_cards, st_gr.modifiers)
    assert ev_st.rumor_total == 40 + 30 + 15 and ev_st.cred_total == 4.0 + 24.0 + 4.0, ev_st
    st_gr.modifiers.commit_play_growth(ev_st.hand_name, ev_st.scoring_cards)
    # Subsequent 散证 retains +24 cred (双射), +15 rumor (节律), +4 cred (饱和集)
    ev_hi = score_hand([Card("A", "R")], st_gr.modifiers)
    assert ev_hi.rumor_total == 10 + 11 + 15 and ev_hi.cred_total == 1.0 + 24.0 + 4.0, ev_hi

    # 6d. _FastHandScorer exact parity fuzz (200 deterministic random hands) & latency
    all_cards = [Card(r, s) for r in RANKS for s in SUITS]
    pool_items = ["血亲之冠", "孪生之冠", "默契之冠", "承继之冠", "同谋", "互斥集",
                  "亲与爱", "顺与从", "加冕", "奇数至上", "偶数至上", "首秀", "安可",
                  "奇巧之冠", "偶合之冠", "血蔷之冠", "金月之冠", "饱和集", "二进之冠",
                  "公信之冠", "双子之冠", "双射之冠", "节律之冠", "穷途之冠", "白银生长",
                  "节俭", "苦修"]
    rng = random.Random(777)
    for _ in range(200):
        st_f = RunState()
        mf = st_f.modifiers
        for hn in mf.hand_levels:
            if rng.random() < 0.35:
                mf.upgrade(hn, rng.randint(10, 40), rng.randint(2, 5))
        for _k in range(rng.randint(0, 5)):
            st_f.apply_purchase(rng.choice(pool_items), "insider",
                                edition_cred=(10 if rng.random() < 0.2 else 0),
                                edition_rumor=(50 if rng.random() < 0.2 else 0),
                                edition_euphoria=(rng.random() < 0.25))
        if rng.random() < 0.4:
            mf.insider_slots = []
        dl = rng.choice([None, 0, 1, 2, 3])
        hand = [Card(c.rank, c.suit, slot=i) for i, c in enumerate(rng.sample(all_cards, rng.randint(1, 8)))]
        fast_v = _FastHandScorer(mf, discards_left=dl).best_score([_card_to_cid(c) for c in hand])
        _, slow_ev = best_play(hand, mf, remaining_needed=10**9, discards_left=dl)
        assert fast_v == slow_ev.score, (fast_v, slow_ev.score, mf.insider_slots, hand)

    # 6e. Straight heuristic picks suit-matched duplicate (8R over 8S) for straight-flush upside
    dup_hand = [
        Card("8", "S", slot=0), Card("8", "R", slot=1), Card("7", "R", slot=2), Card("6", "R", slot=3),
        Card("5", "R", slot=4), Card("2", "F", slot=5), Card("3", "M", slot=6), Card("K", "F", slot=7),
    ]
    dt_d = DeckTracker()
    dt_d.mark_seen(dup_hand)
    sp = _evaluate_straight_discard(dup_hand, ModifierState(), dt_d)
    assert sp is not None and any(c.rank == "8" and c.suit == "S" for c in sp.cards) and not any(c.rank == "8" and c.suit == "R" for c in sp.cards), sp

    # 6f. Flush heuristic doesn't break parity rules artificially (odd bonus > 0 even when avg_pt <= 8.5)
    fl_hand = [
        Card("A", "R", slot=0), Card("K", "R", slot=1), Card("Q", "R", slot=2), Card("J", "R", slot=3),
        Card("2", "S", slot=4), Card("3", "F", slot=5), Card("4", "M", slot=6), Card("5", "S", slot=7),
    ]
    dt_fl = DeckTracker()
    dt_fl.mark_seen(fl_hand)
    fp_odd = _evaluate_flush_discard(fl_hand, ModifierState(owned_rules={"qi_qiao_crown": 1}), dt_fl)
    fp_base = _evaluate_flush_discard(fl_hand, ModifierState(), dt_fl)
    assert fp_odd is not None and fp_base is not None and fp_odd.expected_score > fp_base.expected_score, (fp_odd, fp_base)

    # 6g. Free kicker cycling attaches dead trash cards without changing score or breaking flush/pair
    kick_hand = [
        Card("10", "R", slot=0), Card("10", "S", slot=1), Card("2", "F", slot=2),
        Card("4", "M", slot=3), Card("6", "F", slot=4), Card("A", "S", slot=5),
        Card("K", "S", slot=6), Card("Q", "S", slot=7),  # 4 spades? no 10S, AS, KS, QS = 4 S -> protected!
    ]
    m_k = ModifierState()
    m_k.upgrade("成对", 45, 6)
    mv_k = decide_move(kick_hand, m_k, current_score=0, target_score=10000, plays_left=3, discards_left=0, deck=DeckTracker())
    assert mv_k.action == "play" and mv_k.hand_name == "成对"
    assert mv_k.expected_score == score_hand([kick_hand[0], kick_hand[1]], m_k).score
    assert {0, 1}.issubset(set(mv_k.slots)) and not ({5, 6, 7} & set(mv_k.slots)), mv_k
    assert "附带滤牌" in mv_k.reason, mv_k

    # 6h. Latency check (128 samples < 25ms)
    t0 = time.perf_counter()
    decide_move(dup_hand, ModifierState(owned_rules={"shun_yu_cong": 1}), 0, 5000, 3, 3, DeckTracker())
    mc_ms = (time.perf_counter() - t0) * 1000
    assert mc_ms < 25.0, f"Optimized MC too slow: {mc_ms:.1f} ms"
    # 6i. Retrigger insiders (奇数至上/偶数至上/安可) replay full Phase 2 per-card effects
    # Live replay L5-D3 (7836/7853/7870/7874): ['奇数至上'(狡猾+10), '承继之冠', '流淌之冠', '血蔷之冠']
    st_rt = RunState()
    st_rt.apply_purchase("奇数至上", "insider", edition_cred=10)
    st_rt.apply_purchase("承继之冠", "insider")
    st_rt.apply_purchase("流淌之冠", "insider")
    st_rt.apply_purchase("血蔷之冠", "insider")
    st_rt.modifiers.hand_levels["连环"].base_rumor = 130
    st_rt.modifiers.hand_levels["连环"].base_cred = 13
    rt_cases = [
        ([Card("9", "R"), Card("8", "R"), Card("7", "M"), Card("6", "M"), Card("5", "R")], 12300),  # 7836: 246*50 (+6 cred)
        ([Card("A", "R"), Card("K", "R"), Card("Q", "M"), Card("J", "R"), Card("10", "M")], 11844), # 7853: 252*47 (+3 cred)
        ([Card("7", "M"), Card("6", "M"), Card("5", "R"), Card("4", "R"), Card("3", "M")], 10120), # 7870: 230*44 (+3 cred)
        ([Card("K", "R"), Card("Q", "R"), Card("J", "S"), Card("10", "R"), Card("9", "R")], 12400), # 7874: 248*50 (+3 cred)
    ]
    for cs, want in rt_cases:
        ev_r = score_hand(cs, st_rt.modifiers)
        fast_r = _FastHandScorer(st_rt.modifiers).best_score([_card_to_cid(c) for c in cs])
        assert ev_r.score == want and fast_r == want, (cs, ev_r, fast_r, want)
    # Also verify legacy (no insider_slots) path matches exact live replay
    m_rt_leg = RunState.from_dict(st_rt.to_dict()).modifiers
    m_rt_leg.insider_slots = []
    for cs, want in rt_cases:
        assert score_hand(cs, m_rt_leg).score == want
        assert _FastHandScorer(m_rt_leg).best_score([_card_to_cid(c) for c in cs]) == want
    # Live replay L3-D2 (5734): 偶数至上 + 血蔷之冠 on 同族 10R 9R 6R 5R 3R => 114*30 = 3420 (+6 cred from 10R,6R)
    st_ev = RunState()
    st_ev.apply_purchase("偶数至上", "insider")
    st_ev.apply_purchase("血蔷之冠", "insider")
    st_ev.modifiers.hand_levels["同族"].base_rumor = 65
    st_ev.modifiers.hand_levels["同族"].base_cred = 9
    cs_5734 = [Card("10", "R"), Card("9", "R"), Card("6", "R"), Card("5", "R"), Card("3", "R")]
    ev_5734 = score_hand(cs_5734, st_ev.modifiers)
    assert ev_5734.cred_total == 30.0 and ev_5734.score == 3420, ev_5734
    assert _FastHandScorer(st_ev.modifiers).best_score([_card_to_cid(c) for c in cs_5734]) == 3420
    # 偶数至上 + 偶合之冠 & 安可 + 加冕 + 首秀 parity check
    m_ev_oh = ModifierState(owned_rules={"ou_shu_zhi_shang": 1, "ou_he_crown": 1})
    ev_oh = score_hand([Card("8", "R"), Card("8", "S")], m_ev_oh)
    assert ev_oh.rumor_total == 30 + 32 and ev_oh.cred_total == 2.0 + 16.0, ev_oh
    assert _FastHandScorer(m_ev_oh).best_score([_card_to_cid(Card("8", "R")), _card_to_cid(Card("8", "S"))]) == ev_oh.score
    m_ak_jm = ModifierState(owned_rules={"an_ke": 1, "jia_mian": 1, "shou_xiu": 1})
    ev_ak_jm = score_hand([Card("K", "R"), Card("K", "S")], m_ak_jm)
    assert ev_ak_jm.rumor_total == 30 + 40 and ev_ak_jm.cred_total == 2.0 * (2 ** 4) + 24.0, ev_ak_jm
    assert _FastHandScorer(m_ak_jm).best_score([_card_to_cid(Card("K", "R")), _card_to_cid(Card("K", "S"))]) == ev_ak_jm.score
    # 6j. 镜中之冠 / 默契之冠 trigger on 三二互证 (contains 双发), NOT on 成对 or 四条
    # Live replay L5-D2 [7413]: ['首秀', '节律之冠', '镜中之冠', '同乐之冠'], QQQ88 => 206 * 37 = 7622
    st_jz = RunState()
    st_jz.apply_purchase("首秀", "insider")
    st_jz.apply_purchase("节律之冠", "insider")
    st_jz.apply_purchase("镜中之冠", "insider")
    st_jz.apply_purchase("同乐之冠", "insider")
    st_jz.modifiers.rule_stacks["jie_lv_crown"] = 75  # 5 straights after [7325]
    st_jz.modifiers.hand_levels["三二互证"].base_rumor = 85  # 1x 烟熏拉格
    st_jz.modifiers.hand_levels["三二互证"].base_cred = 9
    cs_7413 = [Card("Q", "M"), Card("Q", "S"), Card("Q", "F"), Card("8", "R"), Card("8", "S")]
    ev_7413 = score_hand(cs_7413, st_jz.modifiers)
    assert ev_7413.rumor_total == 206 and ev_7413.cred_total == 37.0 and ev_7413.score == 7622, ev_7413
    assert _FastHandScorer(st_jz.modifiers).best_score([_card_to_cid(c) for c in cs_7413]) == 7622
    # Live replay L4-D3 [6614]: 默契之冠 + 白银生长(恐惧+50) + 穷途(恐惧+50,dl=1) + 三位之冠(恐惧+50) => 440*12=5280
    st_mq = RunState()
    st_mq.apply_purchase("默契之冠", "insider")
    st_mq.apply_purchase("穷途之冠", "insider", edition_rumor=50)
    st_mq.apply_purchase("白银生长", "insider", edition_rumor=50)
    st_mq.apply_purchase("三位之冠", "insider", edition_rumor=50)
    st_mq.modifiers.hand_levels["三二互证"].base_rumor = 110
    st_mq.modifiers.hand_levels["三二互证"].base_cred = 12
    cs_6614 = [Card("10", "M"), Card("10", "R"), Card("10", "S"), Card("5", "M"), Card("5", "R")]
    ev_6614 = score_hand(cs_6614, st_mq.modifiers, discards_left=1)
    assert ev_6614.rumor_total == 440 and ev_6614.cred_total == 12.0 and ev_6614.score == 5280, ev_6614
    assert _FastHandScorer(st_mq.modifiers, discards_left=1).best_score([_card_to_cid(c) for c in cs_6614]) == 5280
    # Negative controls: 镜中之冠 does NOT trigger on 成对 or 四条
    m_jz_only = ModifierState(owned_rules={"jing_zhong_crown": 1})
    assert score_hand([Card("Q", "M"), Card("Q", "S")], m_jz_only).cred_total == 2.0
    assert score_hand([Card("K", "M"), Card("K", "R"), Card("K", "S"), Card("K", "F")], m_jz_only).cred_total == 8.0
    assert _FastHandScorer(m_jz_only).best_score([_card_to_cid(Card("K", s)) for s in ("M", "R", "S", "F")]) == (80 + 40) * 8
    print(f"  [PASS] 白银生长/愉悦槽位/穷途之冠悬崖/成长型知情者/200组fast-eval零误差/启发式修复/免费滤牌/重触发联动/双发含三二互证 | MC={mc_ms:.1f}ms")


def check_v55_shop_and_insiders() -> None:
    print("\n=== 7. v5.5 Dynamic Shop ROI & P1 Insiders ===")
    from scoring import score_hand
    from solver import DeckTracker, _FastHandScorer, _card_to_cid, _evaluate_flush_discard, best_play

    def _mk(idx: int, name: str, price: int, desc: str = "") -> ShopItem:
        return ShopItem(index=idx, name=name, raw_text=desc, price=price, buy_center=(0, 0), ocr_box=(0, 0, 1, 1), is_known=True)

    # 7a. P0 shop ROI: skip low-frequency lagers without build/surplus, prefer high-frequency/synergy lagers
    st_s = RunState(round=8, clues=12)
    st_s.modifiers.insider_count = 5
    low_lagers = [_mk(0, "四彩拉格", 3), _mk(1, "完美拉格", 3), _mk(2, "孤独拉格", 3), _mk(3, "三花拉格", 3)]
    assert pick_auto_shop_item(low_lagers, st_s) is None
    assert pick_auto_shop_item(low_lagers + [_mk(4, "琥珀拉格", 3)], st_s).name == "琥珀拉格"
    # Rich surplus (clues >= 22) or 公信之冠 unlocks low-frequency lagers
    st_rich = RunState(round=8, clues=25)
    st_rich.modifiers.insider_count = 5
    assert pick_auto_shop_item([_mk(0, "完美拉格", 3)], st_rich).name == "完美拉格"
    st_gx = RunState(round=8, clues=12)
    st_gx.apply_purchase("公信之冠", "insider")
    assert pick_auto_shop_item([_mk(0, "四彩拉格", 3)], st_gx).name == "四彩拉格"
    # Reserve early clues when insider slots are open
    st_early = RunState(round=2, clues=7)
    assert pick_auto_shop_item([_mk(0, "琥珀拉格", 3)], st_early) is None
    # 同盟 boosts 同心拉格 over 双料拉格
    st_fl = RunState(round=8, clues=12)
    st_fl.apply_purchase("同盟", "insider")
    assert pick_auto_shop_item([_mk(0, "双料拉格", 3), _mk(1, "同心拉格", 3)], st_fl).name == "同心拉格"

    # 7b. Mutual exclusions & no_face guards
    st_nf = RunState(no_face=True, clues=20)
    assert pick_auto_shop_item([_mk(0, "上流阶层", 6)], st_nf) is None
    assert pick_auto_shop_item([_mk(0, "群像", 6)], st_nf) is None
    st_qz = RunState(clues=20)
    st_qz.apply_purchase("弃子之冠", "insider")
    assert pick_auto_shop_item([_mk(0, "辐射", 6)], st_qz) is None
    st_fs = RunState(clues=20)
    st_fs.apply_purchase("辐射", "insider")
    assert pick_auto_shop_item([_mk(0, "弃子之冠", 6), _mk(1, "孤行之冠", 6)], st_fs) is None

    # 7c. 最后一战 (x3 cred only on plays_left == 1)
    st_zh = RunState()
    st_zh.apply_purchase("最后一战", "insider")
    p10 = [Card("10", "R"), Card("10", "S")]
    assert score_hand(p10, st_zh.modifiers, plays_left=2).cred_total == 2.0
    assert score_hand(p10, st_zh.modifiers, plays_left=None).cred_total == 2.0
    assert score_hand(p10, st_zh.modifiers, plays_left=1).cred_total == 6.0
    assert _FastHandScorer(st_zh.modifiers, plays_left=1).best_score([_card_to_cid(c) for c in p10]) == 300

    # 7d. 同盟 (R==M, S==F smeared flush & straight-flush)
    st_tm = RunState()
    st_tm.apply_purchase("同盟", "insider")
    sf_rm = [Card("9", "R"), Card("8", "M"), Card("7", "R"), Card("6", "M"), Card("5", "R")]
    ev_tm = score_hand(sf_rm, st_tm.modifiers)
    assert ev_tm.hand_name == "同花顺", ev_tm
    assert _FastHandScorer(st_tm.modifiers).best_score([_card_to_cid(c) for c in sf_rm]) == ev_tm.score
    fl_sf = [Card("A", "S"), Card("K", "F"), Card("9", "S"), Card("4", "F"), Card("2", "S")]
    assert score_hand(fl_sf, st_tm.modifiers).hand_name == "同族"
    tm_draw = [Card("A", "S", slot=0), Card("K", "F", slot=1), Card("9", "S", slot=2), Card("4", "F", slot=3),
               Card("2", "R", slot=4), Card("3", "M", slot=5), Card("7", "R", slot=6), Card("8", "M", slot=7)]
    dt_tm = DeckTracker()
    dt_tm.mark_seen(tm_draw)
    fp_tm = _evaluate_flush_discard(tm_draw, st_tm.modifiers, dt_tm)
    assert fp_tm is not None and "同族" in fp_tm.hand_name

    # 7e. 弃子之冠 (+20/unscored) & 孤行之冠 (init +5, +4/unscored, persists) & best_play picks 5-card hand
    st_ug = RunState()
    st_ug.apply_purchase("弃子之冠", "insider")
    st_ug.apply_purchase("孤行之冠", "insider")
    assert st_ug.modifiers.rule_stacks["gu_xing_crown"] == 5
    h_ug = [Card("10", "R", slot=0), Card("10", "S", slot=1), Card("2", "F", slot=2),
            Card("4", "M", slot=3), Card("6", "F", slot=4), Card("8", "S", slot=5)]
    bp_c, bp_ev = best_play(h_ug, st_ug.modifiers, remaining_needed=10**9)
    # 散证 + 4 unscored (rumor=10+10+80=100, cred=1+5+16=22 -> 2200) beats 成对 + 3 unscored (2090)!
    assert len(bp_c) == 5 and bp_ev.hand_name == "散证"
    assert bp_ev.rumor_total == 100 and bp_ev.cred_total == 22.0 and bp_ev.score == 2200, bp_ev
    assert score_hand(h_ug[:5], st_ug.modifiers).score == 2090
    assert _FastHandScorer(st_ug.modifiers).best_score([_card_to_cid(c) for c in h_ug]) == 2200
    st_ug.modifiers.commit_play_growth(bp_ev.hand_name, bp_ev.scoring_cards, played_cards=bp_c)
    assert st_ug.modifiers.rule_stacks["gu_xing_crown"] == 21

    # 7f. 辐射 (every played card scores; unscored=0 disables 弃子/孤行 bonus)
    st_rad = RunState()
    st_rad.apply_purchase("辐射", "insider")
    st_rad.apply_purchase("弃子之冠", "insider")
    rad_5 = [Card("10", "R"), Card("10", "S"), Card("A", "F"), Card("5", "M"), Card("3", "R")]
    ev_rad = score_hand(rad_5, st_rad.modifiers)
    assert len(ev_rad.scoring_cards) == 5 and ev_rad.rumor_total == 30 + 39, ev_rad  # unscored=0
    assert _FastHandScorer(st_rad.modifiers).best_score([_card_to_cid(c) for c in rad_5]) == ev_rad.score

    # 7g. 群像 + 上流阶层 + 首秀 + 安可 (non-face counts as face, 加冕 stays K/Q only)
    st_qx = RunState()
    st_qx.apply_purchase("群像", "insider")
    st_qx.apply_purchase("上流阶层", "insider")
    st_qx.apply_purchase("首秀", "insider")
    st_qx.apply_purchase("安可", "insider")
    st_qx.apply_purchase("加冕", "insider")
    p5 = [Card("5", "R"), Card("5", "S")]
    ev_qx = score_hand(p5, st_qx.modifiers)
    # Each 5 triggers twice (安可): rumor = 30 + 2*2*(5+30) = 170; cred = 2 + 2*2*6 = 26; no K/Q => no 加冕
    assert ev_qx.rumor_total == 170 and ev_qx.cred_total == 26.0 and ev_qx.score == 4420, ev_qx
    assert _FastHandScorer(st_qx.modifiers).best_score([_card_to_cid(c) for c in p5]) == 4420

    # 7h. 偏爱之冠 counter increments on 双发 & 三二互证
    st_pa = RunState()
    st_pa.apply_purchase("偏爱之冠", "insider")
    st_pa.modifiers.commit_play_growth("双发", [], played_cards=[])
    st_pa.modifiers.commit_play_growth("三二互证", [], played_cards=[])
    st_pa.modifiers.commit_play_growth("成对", [], played_cards=[])
    assert st_pa.modifiers.rule_stacks["pian_ai_crown"] == 2

    # 7i. Verbatim noisy OCR matching for new P1 items
    ocr_cases = [
        ("!最后一战", "回合的最后一次出牌 x3可信度", "最后一战"),
        ("同盟", "月牙和口硭视为同一花色， 同一花色。", "同盟"),
        ("偏爱之冠", "出4次双发类型传闻， 1次双发类型 等级", "偏爱之冠"),
        ("弃子之冠", "1弓不讠 +20传闻", "弃子之冠"),
        ("孤行之冠", "每丁13被讠 得十4可信度 当前可信度+5", "孤行之冠"),
        ("辐射", "张打 专闻都被计", "辐射"),
        ("上流阶层i：宀，乛", "+30传闻", "上流阶层"),
        ("，幸运之冠", "有25％概 升打出的传闻类型等级", "幸运之冠"),
        ("未知", "所有传闻均视为人物传闻", "群像"),
        ("未知", "手牌上限+1", "特权"),
        ("未知", "本局每饮用过1瓶拉格汽水", "职业酒客"),
    ]
    for raw, desc, expect in ocr_cases:
        nm, known = match_shop_catalog(raw, desc)
        assert nm == expect and known, (raw, desc, nm, known)
    print("  [PASS] 动态商店ROI/互斥守卫/最后一战/同盟/弃子/孤行/辐射/群像+上流阶层/偏爱/OCR噪声别名")


def check_driver_api_contract() -> None:
    from driver import CuaClient, FastGrabber, Win32Client
    from ocr_backend import _resolve_writable_cache_root
    for cls, methods in (
        (FastGrabber, ("grab", "wait_until_settled")),
        (CuaClient, ("resolve_window", "optimize_driver", "ensure_visible", "is_foreground", "bring_to_front", "capture_client_png", "batch_clicks", "call")),
        (Win32Client, ("resolve_window", "optimize_driver", "ensure_visible", "is_foreground", "bring_to_front", "capture_client_png", "batch_clicks", "call")),
    ):
        for m in methods:
            assert hasattr(cls, m) and callable(getattr(cls, m)), f"{cls.__name__} missing {m}()"
    cache_root = _resolve_writable_cache_root()
    assert os.path.isdir(os.path.join(cache_root, "cache", "onnxruntime")), cache_root
    print("  [PASS] driver API contract & writable ONNX cache root")


def check_v56_kuladi_and_live_replay() -> None:
    print("\n=== 8. v5.6 06 库拉蒂 (26M+26F), 节俭, 苦修 & Live Receipt Replay ===")
    import random
    from models import RANKS
    from scoring import ITEM_TO_RULE, score_hand
    from solver import DeckTracker, _FastHandScorer, _card_to_cid, best_play, decide_move

    # 8a. Live 06 库拉蒂 receipts: 节俭 (+25/discard), 苦修 (x(1+0.3k)), truncation, and 同族 containing Pair!
    # L412: ['9M','9M','7F','6F','3F'], 成对 45/4, [偶合, 同谋, 二进, 节俭(恐惧+50)], d=3 -> 188*31 = 5828
    st_jj = RunState(difficulty="L6-D2", deck_mode="kuladi")
    st_jj.apply_purchase("偶合之冠", "insider")
    st_jj.apply_purchase("同谋", "insider")
    st_jj.apply_purchase("二进之冠", "insider")
    st_jj.apply_purchase("节俭", "insider", edition_rumor=50)
    st_jj.modifiers.hand_levels["成对"].base_rumor = 45
    st_jj.modifiers.hand_levels["成对"].base_cred = 4
    c_412 = [Card("9", "M"), Card("9", "M"), Card("7", "F"), Card("6", "F"), Card("3", "F")]
    ev_412 = score_hand(c_412, st_jj.modifiers, discards_left=3, plays_left=4)
    assert ev_412.score == 5828, ev_412
    assert _FastHandScorer(st_jj.modifiers, discards_left=3, plays_left=4).best_score([_card_to_cid(c) for c in c_412]) == 5828

    # L547: ['10F','10F','7M','2F','2F'], 双发 80/6, +双子之冠 -> 229*45 = 10305
    st_jj.apply_purchase("双子之冠", "insider")
    st_jj.modifiers.hand_levels["双发"].base_rumor = 80
    st_jj.modifiers.hand_levels["双发"].base_cred = 6
    c_547 = [Card("10", "F"), Card("10", "F"), Card("7", "M"), Card("2", "F"), Card("2", "F")]
    ev_547 = score_hand(c_547, st_jj.modifiers, discards_left=3, plays_left=4)
    assert ev_547.score == 10305, ev_547
    assert _FastHandScorer(st_jj.modifiers, discards_left=3, plays_left=4).best_score([_card_to_cid(c) for c in c_547]) == 10305

    # L998 (R10/14): ['AM','AM','8M','5M','4M'] 同族(65,9) WITH PAIR -> 双子之冠 +8 cred, 苦修 x2.2 -> 104*63.8 = 6635
    st_kl = RunState(difficulty="L6-D3", deck_mode="kuladi")
    st_kl.apply_purchase("同谋", "insider")
    st_kl.apply_purchase("双子之冠", "insider")
    st_kl.apply_purchase("苦修", "insider")
    st_kl.apply_purchase("顺与从", "insider")
    st_kl.modifiers.rule_stacks["ku_xiu"] = 4  # x2.2
    st_kl.modifiers.hand_levels["同族"].base_rumor = 65
    st_kl.modifiers.hand_levels["同族"].base_cred = 9
    c_998 = [Card("A", "M"), Card("A", "M"), Card("8", "M"), Card("5", "M"), Card("4", "M")]
    ev_998 = score_hand(c_998, st_kl.modifiers, discards_left=3, plays_left=4)
    assert ev_998.hand_name == "同族" and ev_998.score == 6635, ev_998
    assert _FastHandScorer(st_kl.modifiers, discards_left=3, plays_left=4).best_score([_card_to_cid(c) for c in c_998]) == 6635

    # L1084 (R12/14 truncation 99*82.2 = 8137.8 -> 8137) & L1183/L1196 (R14/14 同族+对子 -> 16080, 15008)
    st_kl.apply_purchase("穷途之冠", "insider")
    st_kl.modifiers.rule_stacks["ku_xiu"] = 6  # x2.8
    c_1084 = [Card("9", "M"), Card("8", "M"), Card("7", "M"), Card("6", "M"), Card("4", "M")]
    ev_1084 = score_hand(c_1084, st_kl.modifiers, discards_left=3, plays_left=4)
    assert ev_1084.score == 8137, ev_1084
    st_kl.modifiers.rule_stacks["ku_xiu"] = 8  # x3.4
    st_kl.modifiers.hand_levels["同族"].base_rumor = 80
    st_kl.modifiers.hand_levels["同族"].base_cred = 12
    c_1183 = [Card("K", "M"), Card("Q", "M"), Card("9", "M"), Card("9", "M"), Card("2", "M")]
    c_1196 = [Card("A", "M"), Card("7", "M"), Card("6", "M"), Card("4", "M"), Card("4", "M")]
    assert score_hand(c_1183, st_kl.modifiers, discards_left=3, plays_left=4).score == 16080
    assert score_hand(c_1196, st_kl.modifiers, discards_left=3, plays_left=3).score == 15008
    assert _FastHandScorer(st_kl.modifiers, discards_left=3, plays_left=4).best_score([_card_to_cid(c) for c in c_1183]) == 16080
    assert _FastHandScorer(st_kl.modifiers, discards_left=3, plays_left=3).best_score([_card_to_cid(c) for c in c_1196]) == 15008

    # 同族 containing Two-Pair (e.g. AF,AF,QF,JF,JF from L1210) triggers 镜中之冠 / 默契之冠
    m_tp_fl = ModifierState(tacit_crown=True, owned_rules={"jing_zhong_crown": 1})
    c_fl2p = [Card("A", "F"), Card("A", "F"), Card("Q", "F"), Card("J", "F"), Card("J", "F")]
    ev_fl2p = score_hand(c_fl2p, m_tp_fl)
    assert ev_fl2p.hand_name == "同族" and ev_fl2p.rumor_total == 50 + 60 + 52 and ev_fl2p.cred_total == 16.0, ev_fl2p
    assert _FastHandScorer(m_tp_fl).best_score([_card_to_cid(c) for c in c_fl2p]) == ev_fl2p.score

    # 8b. FastHandScorer vs best_play 200-hand fuzz on 06 库拉蒂 two-copy deck (26M + 26F)
    kuladi_deck = [Card(r, s) for r in RANKS for s in ("M", "F") for _ in range(2)]
    assert len(kuladi_deck) == 52
    kl_pool = ["血亲之冠", "孪生之冠", "默契之冠", "承继之冠", "同谋", "互斥集",
               "亲与爱", "顺与从", "加冕", "奇数至上", "偶数至上", "首秀", "安可",
               "奇巧之冠", "偶合之冠", "长风之冠", "金月之冠", "饱和集", "二进之冠",
               "公信之冠", "双子之冠", "双射之冠", "节律之冠", "穷途之冠", "节俭", "苦修",
               "辐射", "弃子之冠", "孤行之冠"]
    rng = random.Random(20261227)
    for _ in range(200):
        st_f = RunState(deck_mode="kuladi")
        mf = st_f.modifiers
        for hn in mf.hand_levels:
            if rng.random() < 0.35:
                mf.upgrade(hn, rng.randint(10, 40), rng.randint(2, 5))
        for _k in range(rng.randint(0, 5)):
            it_nm = rng.choice(kl_pool)
            st_f.apply_purchase(it_nm, "insider",
                                edition_cred=(10 if rng.random() < 0.2 else 0),
                                edition_rumor=(50 if rng.random() < 0.2 else 0),
                                edition_euphoria=(rng.random() < 0.2))
            if it_nm == "苦修":
                mf.rule_stacks["ku_xiu"] = rng.randint(0, 8)
        if rng.random() < 0.4:
            mf.insider_slots = []
        dl = rng.choice([None, 0, 1, 2, 3])
        pl = rng.choice([1, 2, 3, 4])
        hand = [Card(c.rank, c.suit, slot=i) for i, c in enumerate(rng.sample(kuladi_deck, rng.randint(5, 8)))]
        fast_v = _FastHandScorer(mf, discards_left=dl, plays_left=pl).best_score([_card_to_cid(c) for c in hand])
        _, slow_ev = best_play(hand, mf, remaining_needed=10**9, discards_left=dl, plays_left=pl)
        assert fast_v == slow_ev.score, (fast_v, slow_ev.score, mf.insider_slots, [str(c) for c in hand])

    # 8c. DeckTracker(deck_mode="kuladi") 2-copy accounting & idempotency
    dt_k = DeckTracker(deck_mode="kuladi")
    assert len(dt_k.remaining()) == 52
    assert dt_k.remaining_suit_count("M") == 26 and dt_k.remaining_suit_count("F") == 26
    assert dt_k.remaining_suit_count("R") == 0 and dt_k.remaining_suit_count("S") == 0
    h_dup = [Card("A", "M", 0), Card("A", "M", 1), Card("9", "F", 2)]
    dt_k.mark_seen(h_dup)
    dt_k.mark_seen(h_dup)  # Must be idempotent!
    assert len(dt_k.remaining()) == 49
    assert dt_k.remaining_rank_count("A") == 2  # 2x AF remain; 0x AM remain
    assert dt_k.remaining_rank_count("9") == 3  # 2x 9M + 1x 9F remain
    dt_k.mark_consumed([Card("9", "F")])
    dt_k.mark_seen([Card("K", "M", 0)])
    assert dt_k.remaining_rank_count("9") == 3  # 1 consumed 9F -> 3 remain (2M + 1F)
    assert len(dt_k.remaining()) == 50  # 1 consumed + 1 in hand

    # 8d. 苦修 round-end growth & d=3 discard cliff guard
    st_kx = RunState(deck_mode="kuladi")
    st_kx.apply_purchase("苦修", "insider")
    st_kx.modifiers.commit_round_end(discards_left=3)
    st_kx.modifiers.commit_round_end(discards_left=2)
    assert st_kx.modifiers.rule_stacks["ku_xiu"] == 1
    kx_hand = [
        Card("10", "M", 0), Card("10", "F", 1), Card("8", "M", 2), Card("6", "F", 3),
        Card("5", "M", 4), Card("4", "F", 5), Card("3", "M", 6), Card("2", "F", 7),
    ]
    st_kx.modifiers.hand_levels["成对"].base_rumor = 100
    st_kx.modifiers.hand_levels["成对"].base_cred = 20
    mv_kx = decide_move(kx_hand, st_kx.modifiers, 0, 12000, plays_left=3, discards_left=3, deck=DeckTracker(deck_mode="kuladi"))
    assert mv_kx.action == "play", mv_kx

    # 8e. Kuladi shop filtering & new catalog items from Dec 26-27 logs
    def _mk(idx: int, name: str, price: int, desc: str = "") -> ShopItem:
        return ShopItem(index=idx, name=name, raw_text=desc, price=price, buy_center=(0, 0), ocr_box=(0, 0, 1, 1), is_known=True)

    st_kshop = RunState(round=4, round_total=14, clues=20, deck_mode="kuladi")
    for dead_it in ("血蔷之冠", "霜雪之冠", "同盟"):
        assert pick_auto_shop_item([_mk(0, dead_it, 5)], st_kshop) is None, dead_it
    assert pick_auto_shop_item([_mk(0, "金月之冠", 5), _mk(1, "奇巧之冠", 5)], st_kshop).name == "金月之冠"
    assert pick_auto_shop_item([_mk(0, "苦修", 8), _mk(1, "节俭", 5)], st_kshop).name == "苦修"
    st_kshop_late = RunState(round=13, round_total=14, clues=20, deck_mode="kuladi")
    assert pick_auto_shop_item([_mk(0, "苦修", 8)], st_kshop_late) is None
    st_kshop_lager = RunState(round=4, round_total=14, clues=12, deck_mode="kuladi")
    st_kshop_lager.modifiers.insider_count = 5
    assert pick_auto_shop_item([_mk(0, "琥珀拉格", 3), _mk(1, "同心拉格", 3)], st_kshop_lager).name == "同心拉格"

    for raw, desc, want in (
        ("苦修", "回合结束时，若剩余弃牌次数大于等于3次，这名知情者获得x0.3可信度", "苦修"),
        ("节俭", "每有1次剩余弃牌次数，这名知情者获得+25传闻", "节俭"),
        ("刺客", "当前牌组每比完整牌组少1张 +10可信度", "刺客"),
        ("蛰伏者", "牌组中每有2张印记传闻 x0.15可信度", "蛰伏者"),
        ("献礼", "为1张选定传闻添加献身印记", "献礼"),
        ("生息", "将最多3张选定传闻转换为蔷薇花色", "生息"),
        ("混沌之冠", "牌组中每有1张混沌印记传闻 +25传闻", "混沌之冠"),
        ("奸细", "每摧毁一张人物传闻，该知情者获得x0.3可信度", "奸细"),
    ):
        nm, known = match_shop_catalog(raw, desc)
        assert nm == want and known, (raw, nm, known)
    assert parse_item_edition("宿命:无法卖出或摧毁").get("fated") is True

    # 8f. Replay full local kuladi_replay_log.jsonl if present (all 35 observed live receipts = 100% exact)
    kl_log = os.path.join(SCRIPT_DIR, "kuladi_replay_log.jsonl")
    replayed = 0
    if os.path.exists(kl_log):
        with open(kl_log, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                obs = rec.get("observed_score_delta")
                if obs is None:
                    continue
                m = ModifierState()
                for hn, lv in (rec.get("levels") or {}).items():
                    if hn in m.hand_levels:
                        m.hand_levels[hn].base_rumor = int(lv[0])
                        m.hand_levels[hn].base_cred = int(lv[1])
                klist = rec.get("knowers") or []
                m.insider_count = len(klist)
                for k in klist:
                    nm = k["name"]
                    rid = ITEM_TO_RULE.get(nm)
                    if nm == "同谋":
                        m.conspirator = True
                    if rid:
                        m.owned_rules[rid] = m.owned_rules.get(rid, 0) + 1
                    if nm == "苦修" and "ku_xiu_stacks" in k:
                        m.rule_stacks["ku_xiu"] = int(k["ku_xiu_stacks"])
                    m.insider_slots.append({
                        "name": nm,
                        "rule": rid,
                        "edition_rumor": int(k.get("edition_rumor", 0)),
                        "edition_cred": int(k.get("edition_cred", 0)),
                        "edition_euphoria": False,
                    })
                played = [Card(r, s) for r, s in rec["played_codes"]]
                ev = score_hand(played, m, discards_left=rec.get("discards_left"), plays_left=rec.get("plays_left"))
                assert ev.score == obs, (rec.get("source"), ev.score, obs)
                fast_v = _FastHandScorer(m, discards_left=rec.get("discards_left"), plays_left=rec.get("plays_left")).best_score([_card_to_cid(c) for c in played])
                assert fast_v == obs, (rec.get("source"), fast_v, obs)
                replayed += 1
    print(f"  [PASS] 06 库拉蒂 26M+26F / 节俭 / 苦修 / 同族含对子 / 200组双副牌fast-eval零误差 / 商店过滤 / 实局回放 {replayed}/35")


def check_v57_ordered_jump_and_speed() -> None:
    print("\n=== 9. v5.7 Ordered 加冕 / 跳跃 / Cap Early-Exit / 节俭悬崖 ===")
    import random
    from models import RANKS, SUITS
    from scoring import score_hand
    from solver import (
        DeckTracker,
        _FastHandScorer,
        _GAME_SUIT_ORDER,
        _JUMP_ONLY_WINDOWS,
        _card_to_cid,
        _jump_matches,
        _paired_mc_discard,
        best_play,
        decide_move,
    )
    from state import RunState

    # 9a. Exhaustive _jump_matches over all 13-rank bitmasks 0..8191
    for mask in range(1 << 13):
        exp = tuple(w for wm, w in _JUMP_ONLY_WINDOWS if (mask & wm) == wm)
        assert _jump_matches(mask) == exp, f"mask={mask}: {_jump_matches(mask)} != {exp}"

    # 9b. Exact slot-order 加冕 vectors (成对 K K: base 50*2; 加冕×2 / 首秀+6 / 安可 retrigger).
    # Ordered Phase 2 gives cred=26 (加冕→首秀) / 44 (首秀→加冕); 安可 retriggers each face card's
    # full Phase 2 trigger (trig=2, consistent with 7g 群像+上流阶层+首秀+安可), giving
    # cred=122 / 212 -> 70*122=8540 / 70*212=14840.
    kk = [Card("K", "R"), Card("K", "S")]
    for seq, want in (
        (["加冕", "首秀"], 1300),
        (["首秀", "加冕"], 2200),
        (["加冕", "首秀", "安可"], 8540),
        (["首秀", "加冕", "安可"], 14840),
    ):
        st = RunState()
        for nm in seq:
            st.apply_purchase(nm, "insider")
        ev = score_hand(kk, st.modifiers)
        fv = _FastHandScorer(st.modifiers).best_score([_card_to_cid(c) for c in kk])
        assert ev.score == want and fv == want, (seq, ev.score, fv, want)

    # 9c. 跳跃 straight & 6-suited jump straight-flush parity
    st_j = RunState()
    st_j.apply_purchase("跳跃", "insider")
    js = [Card("3", "R"), Card("5", "S"), Card("6", "F"), Card("8", "M"), Card("9", "R")]
    ev_js = score_hand(js, st_j.modifiers)
    assert ev_js.hand_name == "连环", ev_js
    assert _FastHandScorer(st_j.modifiers).best_score([_card_to_cid(c) for c in js]) == ev_js.score
    jsf = [Card("J", "S"), Card("A", "R"), Card("J", "R"), Card("9", "R"),
           Card("8", "R"), Card("6", "R"), Card("5", "R"), Card("2", "F")]
    best_jsf, slow_jsf = best_play(jsf, st_j.modifiers, remaining_needed=10**9)
    fast_jsf = _FastHandScorer(st_j.modifiers).best_score([_card_to_cid(c) for c in jsf])
    assert slow_jsf.hand_name == "同花顺" and slow_jsf.score == 1380, slow_jsf
    assert fast_jsf == 1380 == score_hand(best_jsf, st_j.modifiers).score, (fast_jsf, slow_jsf)

    # 9d. 200-hand sorted fuzz on standard & kuladi decks
    # (加冕 + card-phase knowers + 跳跃 + 同盟 + 苦修 + 双子之冠/镜中之冠)
    def _sort_hand(hand):
        hand = sorted(hand, key=lambda c: (-(_card_to_cid(c) >> 2), _GAME_SUIT_ORDER[_card_to_cid(c) & 3]))
        return [Card(c.rank, c.suit, slot=i) for i, c in enumerate(hand)]

    def _assert_parity_and_cap(hand, mf, dl, pl, tag):
        cids = [_card_to_cid(c) for c in hand]
        exact = _FastHandScorer(mf, discards_left=dl, plays_left=pl).best_score(cids)
        _, slow_ev = best_play(hand, mf, remaining_needed=10**9, discards_left=dl, plays_left=pl)
        assert exact == slow_ev.score, (tag, exact, slow_ev.score, [str(c) for c in hand])
        if exact > 0:
            for cap in (max(1, exact // 2), exact, exact + 1):
                got = _FastHandScorer(mf, discards_left=dl, plays_left=pl).best_score(cids, cap=cap)
                assert (got >= cap) == (exact >= cap), (tag, cap, got, exact)
            assert _FastHandScorer(mf, discards_left=dl, plays_left=pl).best_score(cids, cap=exact + 1) == exact, (tag, exact)

    fuzz_pool = ["加冕", "首秀", "安可", "奇数至上", "偶数至上", "储君之冠", "偶合之冠",
                 "奇巧之冠", "血蔷之冠", "金月之冠", "霜雪之冠", "长风之冠", "上流阶层",
                 "跳跃", "同盟", "苦修", "双子之冠", "镜中之冠"]
    decks = (
        ("standard", [Card(r, s) for r in RANKS for s in SUITS]),
        ("kuladi", [Card(r, s) for r in RANKS for s in ("M", "F") for _ in range(2)]),
    )
    rng = random.Random(5700)
    for mode, deck in decks:
        for it in range(200):
            st = RunState(deck_mode=mode)
            mf = st.modifiers
            for hn in mf.hand_levels:
                if rng.random() < 0.3:
                    mf.upgrade(hn, rng.randint(10, 40), rng.randint(2, 5))
            if rng.random() < 0.7:
                st.apply_purchase("加冕", "insider")
            for _k in range(rng.randint(1, 5)):
                st.apply_purchase(rng.choice(fuzz_pool), "insider",
                                  edition_cred=(10 if rng.random() < 0.15 else 0),
                                  edition_rumor=(50 if rng.random() < 0.15 else 0),
                                  edition_euphoria=(rng.random() < 0.15))
            if rng.random() < 0.25:
                mf.insider_slots = []
            dl = rng.choice([None, 0, 1, 2, 3])
            pl = rng.choice([1, 2, 3, 4])
            hand = _sort_hand([Card(c.rank, c.suit) for c in rng.sample(deck, rng.randint(5, 8))])
            _assert_parity_and_cap(hand, mf, dl, pl, f"{mode}#{it}")

    # Targeted flush-with-pair + 加冕 parity (standard smeared via 同盟 & kuladi duplicate ranks)
    for tag, mode, raw, items in (
        ("std 同盟 flush+pair+加冕", "standard",
         [Card("K", "R"), Card("K", "M"), Card("Q", "M"), Card("9", "R"), Card("5", "M")],
         ["加冕", "首秀", "同盟", "双子之冠", "镜中之冠"]),
        ("kuladi flush+pair+加冕", "kuladi",
         [Card("K", "M"), Card("K", "M"), Card("Q", "M"), Card("9", "M"), Card("5", "M")],
         ["加冕", "首秀", "安可", "双子之冠", "镜中之冠"]),
    ):
        st = RunState(deck_mode=mode)
        for nm in items:
            st.apply_purchase(nm, "insider")
        hand = _sort_hand(raw)
        ev = score_hand(hand, st.modifiers)
        assert ev.hand_name == "同族", (tag, ev)
        _assert_parity_and_cap(hand, st.modifiers, None, None, tag)

    # 9e. Strict win cap: tie score == remaining_needed must NOT count as 100% hit
    class _StubDeck:
        def __init__(self, cards):
            self._cards = cards
        def remaining(self):
            return list(self._cards)

    tie_hand = [Card("10", "R", slot=0), Card("10", "S", slot=1), Card("2", "F", slot=2)]
    stub_pool = [Card("2", "R"), Card("3", "S"), Card("4", "F"), Card("5", "M"), Card("7", "R")]
    ran_lo, plan_lo = _paired_mc_discard(
        tie_hand, ModifierState(), _StubDeck(stub_pool), goal=100.0, cur_score=50,
        plays_left=1, discards_left=1, remaining_needed=99,
    )
    assert ran_lo and plan_lo is not None and "达标率100%" in plan_lo.reason, plan_lo
    ran_eq, plan_eq = _paired_mc_discard(
        tie_hand, ModifierState(), _StubDeck(stub_pool), goal=101.0, cur_score=50,
        plays_left=1, discards_left=1, remaining_needed=100,
    )
    assert ran_eq and plan_eq is not None and "达标率0%" in plan_eq.reason, plan_eq
    ran_direct_tie, plan_direct_tie = _paired_mc_discard(
        tie_hand, ModifierState(), _StubDeck(stub_pool), goal=100.0, cur_score=50,
        plays_left=1, discards_left=1, remaining_needed=100,
    )
    assert ran_direct_tie and plan_direct_tie is not None and "达标率0%" in plan_direct_tie.reason, plan_direct_tie
    tie_hand8 = [
        Card("10", "R", slot=0), Card("10", "S", slot=1), Card("A", "M", slot=2), Card("K", "M", slot=3),
        Card("Q", "M", slot=4), Card("7", "F", slot=5), Card("4", "S", slot=6), Card("2", "F", slot=7),
    ]
    mv_tie = decide_move(tie_hand8, ModifierState(), 0, 100, plays_left=1, discards_left=0, deck=DeckTracker())
    assert mv_tie.action == "play" and not mv_tie.is_lethal, mv_tie
    mv_win = decide_move(tie_hand8, ModifierState(), 0, 99, plays_left=1, discards_left=0, deck=DeckTracker())
    assert mv_win.is_lethal, mv_win

    # 9f. 节俭 discard cliff: dropping d -> d-1 forfeits 25 rumor on every future play
    cliff_raw = [("K", "S"), ("10", "M"), ("7", "F"), ("9", "M"), ("4", "R"), ("6", "M"), ("J", "F"), ("Q", "R")]
    cliff_hand = [Card(r, s, slot=i) for i, (r, s) in enumerate(cliff_raw)]
    st_no = RunState()
    st_no.modifiers.hand_levels["成对"].base_rumor = 60
    st_no.modifiers.hand_levels["成对"].base_cred = 8
    st_jj = RunState()
    st_jj.apply_purchase("节俭", "insider")
    st_jj.modifiers.hand_levels["成对"].base_rumor = 60
    st_jj.modifiers.hand_levels["成对"].base_cred = 8
    mv_no = decide_move(cliff_hand, st_no.modifiers, 0, 4000, plays_left=2, discards_left=1, deck=DeckTracker())
    mv_jj = decide_move(cliff_hand, st_jj.modifiers, 0, 4000, plays_left=2, discards_left=1, deck=DeckTracker())
    assert mv_no.action == "discard", mv_no
    assert mv_jj.action == "play", mv_jj
    cliff2_raw = [("6", "R"), ("7", "S"), ("A", "S"), ("10", "S"), ("2", "M"), ("K", "R"), ("8", "R"), ("Q", "S")]
    cliff2_hand = [Card(r, s, slot=i) for i, (r, s) in enumerate(cliff2_raw)]
    mv_cliff = decide_move(cliff2_hand, st_jj.modifiers, 0, 6000, plays_left=3, discards_left=3, deck=DeckTracker())
    assert mv_cliff.action == "discard" and "节俭折损" in mv_cliff.reason, mv_cliff

    # 9g. Unsorted ordered general path (加冕) & zero-alloc exact mode (辐射/弃子/孤行) parity
    dup_unsorted = [Card("K", "M", slot=0), Card("Q", "M", slot=1), Card("K", "M", slot=2),
                    Card("9", "M", slot=3), Card("Q", "M", slot=4)]
    st_dup = RunState(deck_mode="kuladi")
    for nm in ("加冕", "金月之冠", "长风之冠", "双子之冠", "首秀", "镜中之冠"):
        st_dup.apply_purchase(nm, "insider")
    _assert_parity_and_cap(dup_unsorted, st_dup.modifiers, None, None, "kuladi_dup_unsorted")
    exact_pool = ["辐射", "弃子之冠", "孤行之冠", "加冕", "跳跃", "群像", "同盟", "血蔷之冠", "金月之冠", "二进之冠", "饱和集"]
    rng_ex = random.Random(5709)
    for mode, deck in decks:
        for it in range(120):
            st_e = RunState(deck_mode=mode)
            st_e.apply_purchase(rng_ex.choice(["辐射", "弃子之冠", "孤行之冠", "加冕"]), "insider")
            for _k in range(rng_ex.randint(1, 4)):
                st_e.apply_purchase(rng_ex.choice(exact_pool), "insider")
            hand = [Card(c.rank, c.suit, slot=i) for i, c in enumerate(rng_ex.sample(deck, rng_ex.randint(5, 10)))]
            _assert_parity_and_cap(hand, st_e.modifiers, rng_ex.choice([None, 0, 1, 2]), rng_ex.choice([1, 2, 3]), f"ex_{mode}#{it}")

    print("  [PASS] 8192掩码跳跃穷举 / 加冕槽位顺序(1300/2200/8540/14840) / 跳跃连环&同花顺1380 / 400组排序fuzz+240组乱序&exact fuzz+cap早停零误差 / 严格斩杀上限(含直调) / 节俭弃牌悬崖")


if __name__ == "__main__":
    check_compile()
    check_rules_and_state()
    check_straight_solver()
    check_catalog_cleanup()
    replay_log_summary()
    check_v5_optimizations()
    check_v55_shop_and_insiders()
    check_v56_kuladi_and_live_replay()
    check_v57_ordered_jump_and_speed()
    check_driver_api_contract()
    print("\n=== ALL REPLAY & UNIT CHECKS PASSED ===")

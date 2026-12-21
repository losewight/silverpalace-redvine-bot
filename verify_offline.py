from __future__ import annotations

import os
import re
import sys
import time
from typing import List, Tuple

import numpy as np
from PIL import Image

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from models import Card, ModifierState
from ocr_daemon import WinOcrDaemon
from scoring import score_hand
from solver import DeckTracker, decide_move
from vision import detect_screen, parse_hud_numbers, parse_shop_items, read_hand

SCRATCH_DIR = os.environ.get("REDVINE_SCREENSHOT_DIR", "")


def test_scoring_equations() -> None:
    print("=== 1. Scoring Formula Verification (HANDOFF.md §3.4) ===")
    cases = [
        ("成对 10 无加成", [Card("10", "M"), Card("10", "S")], ModifierState(), 100),
        ("成对 2 无加成", [Card("2", "R"), Card("2", "S")], ModifierState(), 68),
        ("双发 QQ44 血亲+孪生", [Card("Q", "M"), Card("Q", "F"), Card("4", "M"), Card("4", "F")],
         ModifierState(bloodline_crown=True, twin_crown=True), 236),
        ("同族 AKJ53 仅血亲", [Card("A", "M"), Card("K", "M"), Card("J", "M"), Card("5", "M"), Card("3", "M")],
         ModifierState(bloodline_crown=True), 894),
        ("成对 K 孪生无同谋", [Card("K", "R"), Card("K", "S")],
         ModifierState(twin_crown=True), 200),
        ("三条 7 孪生+显式愉悦 (499.5->499)", [Card("7", "R"), Card("7", "S"), Card("7", "F")],
         ModifierState(twin_crown=True, global_euphoria=True), 499),
        ("同族 AKJ97 血亲+孪生+显式愉悦", [Card("A", "M"), Card("K", "M"), Card("J", "M"), Card("9", "M"), Card("7", "M")],
         ModifierState(bloodline_crown=True, twin_crown=True, global_euphoria=True), 1413),
    ]
    m_pair2 = ModifierState(twin_crown=True)
    m_pair2.upgrade("成对", 15, 2)
    cases.append(("成对2级 10 10 孪生", [Card("10", "M"), Card("10", "R")], m_pair2, 460))

    m_tp2 = ModifierState(bloodline_crown=True, twin_crown=True, conspirator=True, insider_count=5, global_euphoria=True)
    m_tp2.upgrade("成对", 15, 2)
    m_tp2.upgrade("双发", 20, 2)
    cases.append(("双发2级 10 10 9 9 孪生+同谋5+显式愉悦", [Card("10", "S"), Card("10", "F"), Card("9", "R"), Card("9", "S")], m_tp2, 3108))

    # New verified Difficulty II mechanics: 连环 40/4, 互斥集 (+60 rumor if >=2 distinct ranks), 狡猾 (+10 cred)
    cases.append(("连环 1级 J10987 无加成", [Card("J", "M"), Card("10", "R"), Card("9", "S"), Card("8", "S"), Card("7", "F")], ModifierState(), (40 + 44) * 4))
    cases.append(("连环 1级 + 互斥集 + 狡猾+10", [Card("J", "M"), Card("10", "R"), Card("9", "S"), Card("8", "S"), Card("7", "F")],
                  ModifierState(mutual_exclusion=True, extra_cred_flat=10), (40 + 60 + 44) * 14))

    for label, cards, mods, expected in cases:
        ev = score_hand(cards, mods)
        ok = "PASS" if ev.score == expected else "FAIL"
        print(f"  [{ok}] {label}: got {ev.score} ({ev.hand_name}, {ev.rumor_total}*{ev.cred_total}), expected {expected}")
        assert ev.score == expected, f"{label}: got {ev.score}, expected {expected}"

    # Verify RunState roundtrip & apply_purchase
    from state import RunState
    st = RunState(difficulty="II", round=1, round_total=8, clues=25)
    st.apply_purchase("互斥集", "insider", edition_cred=10)
    st.apply_purchase("琥珀拉格", "lager", upgrade=("成对", 15, 2))
    st2 = RunState.from_dict(st.to_dict())
    assert st2.modifiers.mutual_exclusion and st2.modifiers.extra_cred_flat == 10
    assert st2.modifiers.insider_count == 1 and st2.modifiers.hand_levels["成对"].base_rumor == 45
    print("  [PASS] RunState roundtrip + apply_purchase (互斥集/狡猾/琥珀拉格)")


def test_solver_speed_and_rounds() -> None:
    print("\n=== 2. Solver Benchmark & Round 6 Check (s67.png) ===")
    m_tp2 = ModifierState(bloodline_crown=True, twin_crown=True, conspirator=True, insider_count=5, global_euphoria=True)
    m_tp2.upgrade("成对", 15, 2)
    m_tp2.upgrade("双发", 20, 2)
    im = np.asarray(Image.open(os.path.join(SCRATCH_DIR, "s67.png")).convert("RGB"))
    cards, warns = read_hand(im)
    print(f"  s67 hand: {[str(c) for c in cards]}, warns={warns}")
    t0 = time.perf_counter()
    for _ in range(100):
        plan = decide_move(cards, m_tp2, current_score=0, target_score=2000, plays_left=4, discards_left=4)
    dt_ms = (time.perf_counter() - t0) * 10.0  # per call
    print(f"  Plan: {plan.action} slots={plan.slots} {[str(c) for c in plan.cards]} | {plan.reason} ({dt_ms:.2f} ms/call)")
    assert plan.is_lethal and plan.action == "play" and plan.expected_score == 2415 and len(plan.slots) == 2


def test_all_screenshots() -> None:
    print("\n=== 3. Screen Classification & Card Vision Across All 93 Screenshots ===")
    names = sorted(
        [f for f in os.listdir(SCRATCH_DIR) if re.match(r"^(s|t|u|p)\d+\.png$", f)],
        key=lambda n: (n[0], int(re.findall(r"\d+", n)[0])),
    )
    screen_counts = {}
    hand_frames = 0
    total_cards = 0
    clean_cards = 0
    raised_total = 0
    warn_frames = []
    t_vis = 0.0
    for n in names:
        arr = np.asarray(Image.open(os.path.join(SCRATCH_DIR, n)).convert("RGB"))
        t0 = time.perf_counter()
        scr = detect_screen(arr)
        screen_counts[scr] = screen_counts.get(scr, 0) + 1
        if scr == "hand":
            hand_frames += 1
            cards, warns = read_hand(arr)
            t_vis += (time.perf_counter() - t0)
            total_cards += len(cards)
            raised_total += sum(1 for c in cards if c.raised)
            if warns:
                warn_frames.append((n, warns))
            else:
                clean_cards += len(cards)
    print(f"  Screens: {screen_counts}")
    print(f"  Hand frames: {hand_frames}, total cards read: {total_cards} (raised: {raised_total})")
    print(f"  Clean frames: {hand_frames - len(warn_frames)}/{hand_frames}, avg read_hand+detect: {t_vis/max(1,hand_frames)*1000:.2f} ms")
    if warn_frames:
        print(f"  Warning frames ({len(warn_frames)}):")
        for fn, ws in warn_frames:
            print(f"    {fn}: {ws}")

    # Spot-check HANDOFF.md §5 exact hands (s11, s25, s46, s55, s67)
    print("\n  Spot-check HANDOFF.md §5 hands:")
    for fn in ("p2.png", "s11.png", "s25.png", "s36.png", "s46.png", "s55.png", "s67.png", "s68.png"):
        arr = np.asarray(Image.open(os.path.join(SCRATCH_DIR, fn)).convert("RGB"))
        cards, warns = read_hand(arr)
        raised = [c.slot for c in cards if c.raised]
        print(f"    {fn}: {' '.join(str(c) for c in cards)} | raised={raised} | warns={warns}")


def test_warm_ocr_shops_and_hud() -> None:
    print("\n=== 4. Warm WinRT OCR Daemon on Shops & HUD ===")
    with WinOcrDaemon() as ocr:
        # Warm-up call
        im67 = Image.open(os.path.join(SCRATCH_DIR, "s67.png")).convert("RGB")
        t0 = time.perf_counter()
        hud67 = parse_hud_numbers(im67, "hand", ocr)
        dt67 = (time.perf_counter() - t0) * 1000
        print(f"  s67 HUD ({dt67:.0f} ms): {hud67}")

        for fn in ("s7.png", "s8.png", "s22.png", "s50.png", "s64.png"):
            im = Image.open(os.path.join(SCRATCH_DIR, fn)).convert("RGB")
            t0 = time.perf_counter()
            items, warns = parse_shop_items(im, ocr)
            hud = parse_hud_numbers(im, "shop", ocr)
            dt = (time.perf_counter() - t0) * 1000
            summary = [(it.name, it.price, "KNOWN" if it.is_known else "NEW") for it in items]
            print(f"  {fn} ({dt:.0f} ms) hud={hud} warns={warns} items={summary}")

        # Verify 1920x1117 live shop screenshot with desc extraction
        live_shop = os.path.join(SCRIPT_DIR, "latest_shop.png")
        if os.path.exists(live_shop):
            im_ls = Image.open(live_shop).convert("RGB")
            t0 = time.perf_counter()
            items, warns = parse_shop_items(im_ls, ocr, include_desc=True)
            hud = parse_hud_numbers(im_ls, "shop", ocr)
            dt = (time.perf_counter() - t0) * 1000
            print(f"  latest_shop.png ({dt:.0f} ms) hud={hud} warns={warns}")
            for it in items:
                print(f"    [{it.index}] {it.name} price={it.price} known={it.is_known} desc={it.raw_text}")


if __name__ == "__main__":
    test_scoring_equations()
    if SCRATCH_DIR and os.path.isdir(SCRATCH_DIR):
        test_solver_speed_and_rounds()
        test_all_screenshots()
        test_warm_ocr_shops_and_hud()
    else:
        print("\n[skip] Set REDVINE_SCREENSHOT_DIR to run screenshot vision/OCR checks.")

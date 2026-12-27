from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

from coords import HUD_ROIS, dy_bot, dy_mid, shift_box, slot_click_point, ui_point
from driver import CuaClient, FastGrabber
from scoring import classify_hand, hand_contains_pair, hand_contains_two_pair, score_hand
from solver import DeckTracker, decide_move
from state import RunState
from telemetry import append_event_log, dump_anomaly
from vision import (
    SHOP_CATALOG,
    classify_screen_rich,
    detect_screen,
    find_text_center,
    parse_cleared_progress,
    parse_hud_numbers,
    parse_preview_bar,
    parse_shop_items,
    parse_stamina,
    read_hand,
)


def ensure_speed_up(client: CuaClient, grabber: FastGrabber, ocr, state: RunState) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=True)
    lines = ocr.recognize_roi(im, HUD_ROIS["speed_btn"], upscale=3, invert_gray=False, autocontrast=False, lang="en")
    txt = "".join(ln.compact for ln in lines).lower()
    toggled = False
    if "1.0" in txt or "1x" in txt:
        client.bring_to_front()
        time.sleep(0.1)
        client.batch_clicks([ui_point("speed_toggle", arr.shape[0])], delay_ms=0)
        time.sleep(0.25)
        _, im2 = grabber.grab(prefer_mss=True)
        lines2 = ocr.recognize_roi(im2, HUD_ROIS["speed_btn"], upscale=3, invert_gray=False, autocontrast=False, lang="en")
        txt = "".join(ln.compact for ln in lines2).lower()
        toggled = True
    state.speed_checked = ("2.0" in txt or "2x" in txt)
    return {"status": "ok", "toggled": toggled, "speed_text": txt}


def select_and_verify(
    client: CuaClient,
    grabber: FastGrabber,
    target_slots: List[int],
    max_retries: int = 5,
    diag: Optional[Dict[str, Any]] = None,
    initial_raised: Optional[set] = None,
    screen_h: Optional[int] = None,
    slot_rects: Optional[Dict[int, Tuple[int, int, int, int]]] = None,
) -> bool:
    target_set = set(target_slots)
    cur_rects: Dict[int, Tuple[int, int, int, int]] = dict(slot_rects or {})
    non_hand_streak = 0
    prev_missing: Optional[set] = None
    trace: List[Dict[str, Any]] = []
    if diag is not None:
        diag["trace"] = trace
    for attempt in range(max_retries):
        raised_set = None
        h = screen_h
        if attempt == 0 and initial_raised is not None and h is not None:
            raised_set = set(initial_raised)
            if raised_set == target_set:
                return True
        else:
            prev_clean = None
            for _ in range(8):
                arr, _ = grabber.wait_until_settled(poll_sec=0.06, max_wait=1.5, stable_needed=2)
                scr = detect_screen(arr)
                if scr != "hand":
                    non_hand_streak += 1
                    if diag is not None:
                        diag["last_screen"] = scr
                        diag["attempt"] = attempt
                    if non_hand_streak >= 2:
                        return False
                    time.sleep(0.18)
                    continue
                non_hand_streak = 0
                h = arr.shape[0]
                cards, warns = read_hand(arr)
                soft_only = all((":rank=" in w or ":suit_dist=" in w) for w in warns) if warns else True
                if diag is not None:
                    diag["last_screen"] = scr
                    diag["last_warns"] = warns
                    diag["last_raised"] = [c.slot for c in cards if c.raised]
                    diag["attempt"] = attempt
                if soft_only:
                    cur = {c.slot for c in cards if c.raised}
                    if cur == prev_clean:
                        raised_set = cur
                        cur_rects = {c.slot: c.rect for c in cards if c.rect is not None}
                        break
                    prev_clean = cur
                    time.sleep(0.12)
                    continue
                prev_clean = None
                time.sleep(0.15)
        if raised_set is None or h is None:
            continue
        if raised_set == target_set:
            return True

        extra = raised_set - target_set
        missing = target_set - raised_set
        force_reset = bool(extra) or (attempt >= 2 and prev_missing == missing)
        prev_missing = set(missing)
        trace.append({"a": attempt, "r": sorted(raised_set), "m": sorted(missing), "e": sorted(extra), "rst": force_reset})
        client.bring_to_front()
        click_delay = 45 if attempt == 0 else 90

        def _pt_for(s: int) -> Tuple[int, int]:
            rc = cur_rects.get(s)
            if rc is not None:
                return ((rc[0] + rc[2]) // 2, 898 + dy_bot(h))
            return slot_click_point(s, raised=False, h=h)

        if force_reset:
            client.batch_clicks([ui_point("reset", h)], delay_ms=0)
            time.sleep(0.22 if attempt == 0 else 0.35)
            # Re-read layout after reset only if rects missing for any target slot
            if any(s not in cur_rects for s in target_set):
                arr_r, _ = grabber.grab(prefer_mss=True)
                if detect_screen(arr_r) == "hand":
                    cards_r, _ = read_hand(arr_r)
                    cur_rects.update({c.slot: c.rect for c in cards_r if c.rect is not None})
            pts = [_pt_for(s) for s in sorted(target_set)]
        else:
            pts = [_pt_for(s) for s in sorted(missing)]
        if pts:
            client.batch_clicks(pts, delay_ms=click_delay)
        time.sleep(0.28 if attempt == 0 else 0.45)
    return False


def build_deck_tracker(state: RunState) -> DeckTracker:
    dt = DeckTracker(no_face=state.no_face, deck_mode=state.deck_mode)
    if state.deck_used:
        dt.mark_consumed(state.deck_used)
    if state.deck_mode != "kuladi" and state.deck_seen:
        dt.seen = {(r, s) for r, s in state.deck_seen}
    return dt


def _commit_round_end_once(state: RunState, log_path: Optional[str]) -> None:
    if state.round_end_committed == state.round:
        return
    prev_kx = int(state.modifiers.rule_stacks.get("ku_xiu", 0))
    state.modifiers.commit_round_end(state.discards_left)
    state.round_end_committed = state.round
    new_kx = int(state.modifiers.rule_stacks.get("ku_xiu", 0))
    if new_kx > prev_kx:
        append_event_log(log_path, {
            "event": "ku_xiu_grown",
            "round": state.round,
            "discards_left": state.discards_left,
            "stacks": new_kx,
            "mult": round(1.0 + 0.3 * new_kx, 4),
        })


def inspect_screen(
    grabber: FastGrabber,
    ocr,
    state: RunState,
    prefer_mss: bool = False,
    include_desc: bool = True,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=prefer_mss)
    screen, lines = classify_screen_rich(arr, im, ocr)
    info: Dict[str, Any] = {
        "status": "ok",
        "transport": grabber.client.transport,
        "ocr_backend": getattr(ocr, "name", "unknown"),
        "resolution": [int(arr.shape[1]), int(arr.shape[0])],
        "chrome_y": grabber.client.chrome_y,
        "screen": screen,
        "difficulty": state.difficulty,
        "deck_mode": state.deck_mode,
        "state_round": state.round,
        "discards_left": state.discards_left,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
    }
    if screen == "hand":
        cards, warns = read_hand(arr)
        hud = parse_hud_numbers(im, "hand", ocr)
        info["hand"] = [str(c) for c in cards]
        info["raised_slots"] = [c.slot for c in cards if c.raised]
        info["warnings"] = warns
        info["hud"] = hud
        cur = hud.get("our_score")
        tgt = hud.get("opp_score")
        pl = hud.get("play_btn")
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        if cards and not warns and cur is not None and tgt is not None and pl is not None:
            deck = build_deck_tracker(state)
            plan = decide_move(cards, state.modifiers, cur, tgt, pl, state.discards_left, deck)
            info["plan"] = {
                "action": plan.action,
                "slots": plan.slots,
                "cards": [str(c) for c in plan.cards],
                "hand_name": plan.hand_name,
                "expected_score": round(plan.expected_score, 1),
                "is_lethal": plan.is_lethal,
                "reason": plan.reason,
                "verified": plan.verified,
            }
    elif screen == "shop":
        items, warns = parse_shop_items(im, ocr, include_desc=include_desc)
        hud = parse_hud_numbers(im, "shop", ocr)
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        info["hud"] = hud
        info["warnings"] = warns
        info["items"] = [
            {
                "index": it.index,
                "name": it.name,
                "desc_or_raw": it.raw_text,
                "price": it.price,
                "known": it.is_known,
                "buy_center": list(it.buy_center),
                "priority": int(SHOP_CATALOG.get(it.name, {}).get("priority", 0)),
                "auto_ok": bool(SHOP_CATALOG.get(it.name, {}).get("auto", False)),
            }
            for it in items
        ]
    elif screen in ("char_select", "stage_select", "reward"):
        info["stamina"] = parse_stamina(im, ocr, screen)
        if screen == "char_select":
            info["cleared"] = parse_cleared_progress(lines)
    return info


def play_current_round(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    max_actions: int = 12,
    allow_unverified: bool = False,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    actions_done: List[Dict[str, Any]] = []
    unknown_frames = 0
    empty_streak = 0
    anim_streak = 0
    deal_wait_streak = 0
    round_full_hand = 8
    preview_mismatch_streak = 0
    pending_play_check: Optional[Dict[str, Any]] = None
    for _ in range(max_actions * 3):
        arr, im = grabber.wait_until_settled(max_wait=4.0, stable_needed=2)
        screen = detect_screen(arr)
        if screen == "settlement":
            rich, rlines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
            if rich in ("defeat", "reward", "char_select", "stage_select"):
                if rich == "reward":
                    _commit_round_end_once(state, log_path)
                append_event_log(log_path, {"event": f"round_ended_{rich}", "round": state.round, "actions": len(actions_done)})
                return {"status": f"screen_{rich}", "round": state.round, "actions": actions_done}
            rtxt = "".join(getattr(ln, "compact", "") for ln in rlines)
            if any(k in rtxt for k in ("红藤尽头", "竞秘成功", "胜利奖励", "内幕交换", "确定")) or ("结算" in rtxt and "回合" in rtxt):
                if any(k in rtxt for k in ("红藤尽头", "竞秘成功", "胜利奖励")):
                    _commit_round_end_once(state, log_path)
                append_event_log(log_path, {"event": "round_ended_settlement", "round": state.round, "actions": len(actions_done)})
                return {"status": "screen_settlement", "round": state.round, "actions": actions_done}
            if rich == "loading":
                time.sleep(0.8)
                continue
            client.bring_to_front()
            time.sleep(0.12)
            client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
            time.sleep(0.5)
            continue
        if screen == "shop":
            # Confirm shop persists for 0.25s AND verify bottom "下一回合" button text via OCR
            # so score-banner flashes during play never masquerade as reached_shop.
            time.sleep(0.25)
            arr_s, im_s = grabber.grab(prefer_mss=True)
            if detect_screen(arr_s) != "shop":
                continue
            db_s = dy_bot(im_s.height)
            nb_lines = ocr.recognize_roi(im_s, (1040, 938 + db_s, 1380, 993 + db_s), upscale=2, pad=4, det=True)
            nb_txt = "".join(getattr(ln, "compact", "") for ln in nb_lines)
            if "下一" not in nb_txt and "回合" not in nb_txt:
                continue
            arr, im = arr_s, im_s
            _commit_round_end_once(state, log_path)
            hud = parse_hud_numbers(im, "shop", ocr)
            if hud.get("clues_num") is not None:
                state.clues = int(hud["clues_num"])
            if hud.get("insiders_max") is not None:
                state.modifiers.insider_cap = int(hud["insiders_max"])
            if hud.get("insiders") is not None:
                state.modifiers.insider_count = int(hud["insiders"])
            items, warns = parse_shop_items(im, ocr, include_desc=True)
            append_event_log(log_path, {"event": "reached_shop", "round": state.round, "clues": state.clues, "insiders": state.modifiers.insider_count})
            return {
                "status": "reached_shop",
                "round": state.round,
                "clues": state.clues,
                "insiders": state.modifiers.insider_count,
                "actions": actions_done,
                "shop_items": [
                    {
                        "index": it.index,
                        "name": it.name,
                        "desc_or_raw": it.raw_text,
                        "price": it.price,
                        "known": it.is_known,
                        "auto_ok": bool(SHOP_CATALOG.get(it.name, {}).get("auto", False)),
                    }
                    for it in items
                ],
                "warnings": warns,
            }
        if screen != "hand":
            rich, _ = classify_screen_rich(arr, im, ocr)
            if rich in ("reward", "char_select", "stage_select", "defeat"):
                append_event_log(log_path, {"event": f"round_ended_{rich}", "round": state.round, "actions": len(actions_done)})
                return {"status": f"screen_{rich}", "round": state.round, "actions": actions_done}
            if rich == "settlement":
                append_event_log(log_path, {"event": "round_ended_settlement", "round": state.round, "actions": len(actions_done)})
                return {"status": "screen_settlement", "round": state.round, "actions": actions_done}
            if rich == "loading":
                time.sleep(0.8)
                continue
            unknown_frames += 1
            if unknown_frames <= 8:
                time.sleep(0.5)
                continue
            return dump_anomaly(im, f"unexpected_screen_{rich}", state, {"actions": actions_done}, log_path=log_path)
        unknown_frames = 0

        cards, warns = read_hand(arr)
        if warns:
            if any("animating(" in w for w in warns) and anim_streak < 10:
                anim_streak += 1
                time.sleep(0.22)
                continue
            time.sleep(0.25)
            arr, im = grabber.grab(prefer_mss=True)
            cards2, warns2 = read_hand(arr)
            if warns2:
                if any("animating(" in w for w in warns2) and anim_streak < 10:
                    anim_streak += 1
                    time.sleep(0.22)
                    continue
                soft_only = all((":rank=" in w or ":suit_dist=" in w) for w in warns2)
                sig1 = [(c.slot, c.rank, c.suit) for c in cards]
                sig2 = [(c.slot, c.rank, c.suit) for c in cards2]
                if soft_only and len(sig2) >= 2 and sig1 == sig2:
                    append_event_log(log_path, {"event": "hand_read_accepted_low_conf", "warnings": warns2, "hand": [str(c) for c in cards2]})
                    cards, warns = cards2, []
                else:
                    return dump_anomaly(im, "hand_read_warning", state, {"warnings": warns2, "hand": [str(c) for c in cards2]}, log_path=log_path)
            else:
                cards, warns = cards2, warns2
        anim_streak = 0
        if not cards:
            empty_streak += 1
            if empty_streak <= 8:
                time.sleep(0.5)
                continue
            return dump_anomaly(im, "empty_hand_read", state, {"actions": actions_done}, log_path=log_path)
        empty_streak = 0

        # Wait for transient mid-deal refill frames (supports 8-card, 10-card, and 特权 expanded hands).
        if len(cards) > round_full_hand:
            round_full_hand = len(cards)
        if 0 < len(cards) < round_full_hand and deal_wait_streak < 8:
            deal_wait_streak += 1
            time.sleep(0.28)
            continue
        deal_wait_streak = 0

        hud = parse_hud_numbers(im, "hand", ocr)
        opp_raw = hud.get("opp_score")
        prev_max_tgt = max(
            (int(v) for k, v in state.round_targets.items() if str(k).isdigit() and int(k) < state.round and int(v) >= 100),
            default=0,
        )
        if opp_raw is not None and (int(opp_raw) < 100 or (prev_max_tgt > 0 and int(opp_raw) < prev_max_tgt)):
            append_event_log(log_path, {"event": "opp_score_suspicious", "round": state.round, "raw": int(opp_raw), "prev_max": prev_max_tgt})
            hud["opp_score"] = prev_max_tgt if prev_max_tgt >= 100 else None
        if hud.get("opp_score") is None or hud.get("our_score") is None or hud.get("play_btn") is None:
            return dump_anomaly(im, "hud_ocr_incomplete", state, {"hud": hud}, log_path=log_path)

        cur_round = hud.get("round")
        hud_rt = hud.get("round_total")
        if cur_round is not None and cur_round != state.round:
            state.reset_round(cur_round, hud_rt or state.round_total)
        elif hud_rt is not None and int(hud_rt) != state.round_total:
            state.round_total = int(hud_rt)
        if hud.get("clues_num") is not None:
            state.clues = int(hud["clues_num"])
        if hud.get("insiders_max") is not None:
            state.modifiers.insider_cap = int(hud["insiders_max"])
        if hud.get("insiders") is not None:
            state.modifiers.insider_count = int(hud["insiders"])
        state.plays_left = int(hud["play_btn"])
        if hud.get("discard_btn") is not None:
            state.discards_left = int(hud["discard_btn"])
        state.round_targets[str(state.round)] = int(hud["opp_score"])

        if pending_play_check is not None:
            if pending_play_check.get("round") == state.round and int(hud["our_score"]) > int(pending_play_check.get("score_before", 0)):
                actual = int(hud["our_score"]) - int(pending_play_check["score_before"])
                exp_val = float(pending_play_check.get("expected", 0.0))
                append_event_log(log_path, {"event": "score_check", "round": state.round, "hand_name": pending_play_check.get("hand_name"),
                                            "expected": round(exp_val, 1), "actual": actual, "diff": round(actual - exp_val, 1)})
                if abs(actual - exp_val) > 0.5 and pending_play_check.get("rumor_total") is not None:
                    hname_c = pending_play_check.get("hand_name")
                    st_c = state.modifiers.hand_levels.get(hname_c)
                    cred_c = float(pending_play_check.get("cred_total") or 0)
                    rumor_c = float(pending_play_check.get("rumor_total") or 0)
                    calibrated = False
                    crown_flags_c = pending_play_check.get("crown_flags") or []
                    crown_bonus_c = float(pending_play_check.get("crown_bonus") or 0)
                    if crown_flags_c and actual < exp_val and cred_c > 0 and len(crown_flags_c) == 1:
                        for k in range(0, 7):
                            cc = cred_c + k
                            if cc <= 0 or actual % cc != 0:
                                continue
                            if abs(actual / cc - (rumor_c - crown_bonus_c)) < 1e-6:
                                fl = crown_flags_c[0]
                                try:
                                    setattr(state.modifiers, fl, False)
                                except Exception:
                                    pass
                                append_event_log(log_path, {"event": "crown_bonus_not_applied", "hand_name": hname_c,
                                                            "flags_disabled": [fl], "bonus": crown_bonus_c,
                                                            "implied_cred": cc, "expected": round(exp_val, 1), "actual": actual})
                                calibrated = True
                                break
                    cred_ratio = (actual / rumor_c) if rumor_c > 0 else 0.0
                    half_int_cred = rumor_c > 0 and abs(cred_ratio * 2 - round(cred_ratio * 2)) < 1e-6
                    if (not calibrated) and st_c is not None and rumor_c > 0 and half_int_cred:
                        delta_c = cred_ratio - cred_c
                        if abs(delta_c) > 1e-6:
                            append_event_log(log_path, {"event": "cred_bonus_observed", "hand_name": hname_c, "delta_cred": round(delta_c, 1),
                                                        "implied_cred": round(cred_ratio, 2), "expected": round(exp_val, 1), "actual": actual})
                            calibrated = True
                    if (not calibrated) and (not pending_play_check.get("crown_affects")) and st_c is not None and cred_c > 0 and actual > exp_val and (not half_int_cred) and abs(actual / cred_c - round(actual / cred_c)) < 1e-6:
                        delta_r = round(actual / cred_c - rumor_c)
                        mm_i = state.modifiers
                        inferred = None
                        if delta_r == 50 and hname_c in ("成对", "双发", "三条", "三二互证", "四条") and not mm_i.twin_crown:
                            mm_i.twin_crown = True
                            inferred = "twin_crown"
                        elif delta_r == 60 and hname_c in ("双发", "三二互证") and not mm_i.tacit_crown:
                            mm_i.tacit_crown = True
                            inferred = "tacit_crown"
                        elif delta_r == 60 and hname_c in ("同族", "同花顺") and not mm_i.bloodline_crown:
                            mm_i.bloodline_crown = True
                            inferred = "bloodline_crown"
                        elif delta_r == 60 and hname_c in ("连环", "同花顺") and not mm_i.inherit_crown:
                            mm_i.inherit_crown = True
                            inferred = "inherit_crown"
                        if inferred is not None:
                            calibrated = True
                            append_event_log(log_path, {"event": "crown_bonus_inferred", "hand_name": hname_c, "flag": inferred,
                                                        "delta_rumor": delta_r, "expected": round(exp_val, 1), "actual": actual})
                    if (not calibrated) and (not pending_play_check.get("crown_affects")) and st_c is not None and cred_c > 0 and (not half_int_cred) and abs(actual / cred_c - round(actual / cred_c)) < 1e-6:
                        delta_r = round(actual / cred_c - rumor_c)
                        if delta_r != 0:
                            append_event_log(log_path, {"event": "score_drift_observed", "hand_name": hname_c,
                                                        "delta_rumor": delta_r, "expected": round(exp_val, 1), "actual": actual})
                pending_play_check = None
            elif pending_play_check.get("round") != state.round:
                pending_play_check = None

        deck = build_deck_tracker(state)
        plan = decide_move(
            cards, state.modifiers,
            int(hud["our_score"]), int(hud["opp_score"]),
            state.plays_left, state.discards_left, deck,
        )
        if plan.is_lethal and plan.action == "play":
            time.sleep(0.15)
            _, im_chk = grabber.grab(prefer_mss=True)
            hud2 = parse_hud_numbers(im_chk, "hand", ocr)
            if hud2.get("our_score") is not None and hud2.get("opp_score") is not None:
                our_v = min(int(hud["our_score"]), int(hud2["our_score"]))
                opp_v = max(int(hud["opp_score"]), int(hud2["opp_score"]))
                if our_v != int(hud["our_score"]) or opp_v != int(hud["opp_score"]):
                    append_event_log(log_path, {"event": "hud_lethal_recheck", "round": state.round,
                                                "our": [int(hud["our_score"]), int(hud2["our_score"])],
                                                "opp": [int(hud["opp_score"]), int(hud2["opp_score"])]})
                    hud["our_score"], hud["opp_score"] = our_v, opp_v
                    plan = decide_move(
                        cards, state.modifiers, our_v, opp_v,
                        state.plays_left, state.discards_left, deck,
                    )
        if not plan.verified and not allow_unverified:
            return dump_anomaly(im, "unverified_hand_type", state, {"plan": {
                "hand_name": plan.hand_name,
                "cards": [str(c) for c in plan.cards],
                "slots": plan.slots,
                "reason": plan.reason,
            }}, log_path=log_path)

        sel_diag: Dict[str, Any] = {}
        init_raised = {c.slot for c in cards if c.raised}
        init_rects = {c.slot: c.rect for c in cards if c.rect is not None}
        ok = select_and_verify(
            client, grabber, plan.slots, diag=sel_diag,
            initial_raised=init_raised, screen_h=arr.shape[0], slot_rects=init_rects,
        )
        if not ok:
            if sel_diag.get("last_screen") and sel_diag["last_screen"] != "hand":
                append_event_log(log_path, {"event": "selection_aborted_screen_changed", "screen": sel_diag["last_screen"], "target_slots": plan.slots})
                return {"status": f"screen_{sel_diag['last_screen']}", "round": state.round, "actions": actions_done}
            return dump_anomaly(grabber.grab(prefer_mss=False)[1], "selection_verify_failed", state, {"target_slots": plan.slots, "diag": sel_diag}, log_path=log_path)

        if plan.action == "play":
            time.sleep(0.12)
            _, im_prev = grabber.grab(prefer_mss=True)
            pv = parse_preview_bar(im_prev, ocr)
            if pv is not None:
                has_tm = bool((state.modifiers.owned_rules or {}).get("tong_meng", 0) > 0)
                hname, p_sc = classify_hand(plan.cards, smeared=has_tm)
                st = state.modifiers.hand_levels.get(hname)
                if st is not None:
                    # If the game preview literally says 散证 [10, 1] for a non-散证 play, re-check once
                    # and abort/re-read the hand instead of playing shifted slots (fixes L1/L2 6-card bug).
                    if pv == (10, 1) and hname != "散证" and st.base_rumor >= 25 and preview_mismatch_streak < 2:
                        time.sleep(0.25)
                        _, im_prev2 = grabber.grab(prefer_mss=True)
                        pv2 = parse_preview_bar(im_prev2, ocr)
                        if pv2 == (10, 1):
                            preview_mismatch_streak += 1
                            append_event_log(log_path, {
                                "event": "preview_hand_mismatch_retry",
                                "round": state.round,
                                "planned": hname,
                                "cards": [str(c) for c in plan.cards],
                                "slots": plan.slots,
                                "preview": list(pv2),
                                "attempt": preview_mismatch_streak,
                            })
                            try:
                                client.batch_clicks([ui_point("reset", arr.shape[0])], delay_ms=0)
                            except Exception:
                                pass
                            time.sleep(0.45)
                            continue
                        if pv2 is not None:
                            pv = pv2
                    preview_mismatch_streak = 0
                    mm = state.modifiers
                    crown_affects = (
                        (mm.bloodline_crown and hname in ("同族", "同花顺"))
                        or (mm.twin_crown and hand_contains_pair(hname, p_sc))
                        or (mm.tacit_crown and hand_contains_two_pair(hname, p_sc))
                        or (mm.inherit_crown and hname in ("连环", "同花顺"))
                        or (mm.mutual_exclusion and hname in ("连环", "同族", "同花顺", "三二互证"))
                    )
                    is_regression = st.verified and (pv[0] < st.base_rumor or pv[1] < st.base_cred)
                    changed = (pv[0] != st.base_rumor or pv[1] != st.base_cred)
                    if changed and not is_regression:
                        old = [st.base_rumor, st.base_cred]
                        st.base_rumor, st.base_cred = pv[0], pv[1]
                        st.verified = True
                        append_event_log(log_path, {"event": "preview_calibrated", "hand_name": hname, "old": old, "new": [pv[0], pv[1]], "crown_affects": crown_affects})
                        try:
                            ev = score_hand(plan.cards, state.modifiers, discards_left=state.discards_left, plays_left=state.plays_left)
                            plan.expected_score = float(ev.score)
                        except Exception:
                            pass
                    elif changed and is_regression:
                        append_event_log(log_path, {"event": "preview_regression_ignored", "hand_name": hname, "cur": [st.base_rumor, st.base_cred], "preview": [pv[0], pv[1]]})
                    elif not plan.verified:
                        st.verified = True
                        append_event_log(log_path, {"event": "auto_calibrated_hand", "hand_name": hname, "base_rumor": pv[0], "base_cred": pv[1]})

        btn = ui_point("play" if plan.action == "play" else "discard", arr.shape[0])
        pre_sig = [(c.rank, c.suit) for c in cards]
        clicked = False
        im2 = im
        for attempt in range(4):
            if attempt > 0:
                if not select_and_verify(client, grabber, plan.slots):
                    break
            client.bring_to_front()
            time.sleep(0.05)
            client.batch_clicks([btn], delay_ms=0)
            time.sleep(0.65)
            arr2, im2 = grabber.grab(prefer_mss=True)
            if detect_screen(arr2) != "hand":
                clicked = True
                break
            cards2, warns2 = read_hand(arr2)
            if warns2:
                time.sleep(0.35)
                arr2, im2 = grabber.grab(prefer_mss=True)
                if detect_screen(arr2) != "hand":
                    clicked = True
                    break
                cards2, warns2 = read_hand(arr2)
                if warns2:
                    clicked = True
                    break
            if [(c.rank, c.suit) for c in cards2] != pre_sig:
                clicked = True
                break
            # On 06 库拉蒂 two-copy deck, redrawing an identical second copy can preserve pre_sig;
            # verify HUD play/discard counters or score delta before retrying the click.
            hud_after_act = parse_hud_numbers(im2, "hand", ocr)
            if (
                (plan.action == "play" and hud_after_act.get("play_btn") is not None and int(hud_after_act["play_btn"]) < state.plays_left)
                or (plan.action == "discard" and hud_after_act.get("discard_btn") is not None and int(hud_after_act["discard_btn"]) < state.discards_left)
                or (plan.action == "play" and hud_after_act.get("our_score") is not None and int(hud_after_act["our_score"]) > int(hud["our_score"]))
            ):
                clicked = True
                break
        if not clicked:
            return dump_anomaly(im2, "action_click_swallowed", state, {"action": plan.action, "slots": plan.slots, "attempts": 4, "actions": actions_done}, log_path=log_path)

        plays_before = int(state.plays_left)
        discards_before = int(state.discards_left)
        ev_now = None
        if plan.action == "play":
            try:
                ev_now = score_hand(plan.cards, state.modifiers, discards_left=discards_before, plays_left=plays_before)
                state.modifiers.commit_play_growth(ev_now.hand_name, ev_now.scoring_cards, played_cards=plan.cards)
            except Exception:
                ev_now = None
        state.mark_seen([c.key() for c in cards])
        state.mark_used([c.key() for c in plan.cards])
        if plan.action == "discard":
            state.discards_left = max(0, state.discards_left - 1)
        else:
            state.plays_left = max(0, state.plays_left - 1)
        act_rec = {
            "action": plan.action,
            "hand_name": plan.hand_name,
            "cards": [str(c) for c in plan.cards],
            "expected": round(plan.expected_score, 1),
            "is_lethal": plan.is_lethal,
            "our_score": int(hud["our_score"]),
            "opp_score": int(hud["opp_score"]),
        }
        actions_done.append(act_rec)
        act_log_rec = {
            "run_id": state.run_id,
            "difficulty": state.difficulty,
            "round": state.round,
            "no_face": state.no_face,
            "deck_mode": state.deck_mode,
            "hand": [str(c) for c in cards],
            "plays_left": plays_before,
            "discards_left": discards_before,
            "clues": state.clues,
            "insiders_owned": [str(x.get("name", "")) for x in state.owned_items if x.get("kind") == "insider"],
            "reason": plan.reason,
            **act_rec,
        }
        if plan.action == "play":
            try:
                if ev_now is None:
                    ev_now = score_hand(plan.cards, state.modifiers, discards_left=discards_before, plays_left=plays_before)
                hn = ev_now.hand_name
                sc_now = ev_now.scoring_cards
                mm = state.modifiers
                has_p_now = hand_contains_pair(hn, sc_now)
                has_tp_now = hand_contains_two_pair(hn, sc_now)
                crown_aff = (
                    (mm.bloodline_crown and hn in ("同族", "同花顺"))
                    or (mm.twin_crown and has_p_now)
                    or (mm.tacit_crown and has_tp_now)
                    or (mm.inherit_crown and hn in ("连环", "同花顺"))
                    or (mm.mutual_exclusion and hn in ("连环", "同族", "同花顺", "三二互证"))
                )
                crown_flags = []
                crown_bonus = 0
                if mm.bloodline_crown and hn in ("同族", "同花顺"):
                    crown_flags.append("bloodline_crown"); crown_bonus += 60
                if mm.twin_crown and has_p_now:
                    crown_flags.append("twin_crown"); crown_bonus += 50
                if mm.tacit_crown and has_tp_now:
                    crown_flags.append("tacit_crown"); crown_bonus += 60
                if mm.inherit_crown and hn in ("连环", "同花顺"):
                    crown_flags.append("inherit_crown"); crown_bonus += 60
                if mm.mutual_exclusion and hn in ("连环", "同族", "同花顺", "三二互证"):
                    crown_flags.append("mutual_exclusion"); crown_bonus += 60
                pending_play_check = {
                    "round": state.round,
                    "hand_name": hn,
                    "expected": float(plan.expected_score),
                    "score_before": int(hud["our_score"]),
                    "rumor_total": ev_now.rumor_total,
                    "cred_total": ev_now.cred_total,
                    "crown_affects": crown_aff,
                    "crown_flags": crown_flags,
                    "crown_bonus": crown_bonus,
                }
            except Exception:
                pending_play_check = {"round": state.round, "hand_name": plan.hand_name, "expected": float(plan.expected_score), "score_before": int(hud["our_score"])}
        state.log(plan.action, **act_rec)
        append_event_log(log_path, act_log_rec)
        time.sleep(0.35)

    return dump_anomaly(grabber.grab(prefer_mss=False)[1], "max_actions_exceeded", state, {"actions": actions_done}, log_path=log_path)


def _read_reward_cost(im: Image.Image, ocr, h: int) -> Optional[int]:
    box = shift_box(HUD_ROIS["reward_cost"], dy_mid(h))
    for lang, inv in (("zh", False), ("zh", True), ("en", False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=2, invert_gray=inv, autocontrast=inv, lang=lang, pad=8)
        except Exception:
            continue
        m = re.search(r"(\d+)", "".join(getattr(ln, "compact", "") for ln in lines))
        if m:
            v = int(m.group(1))
            if 0 <= v <= 200:
                return v
    return None


def _read_reward_chest_count(im: Image.Image, ocr, h: int) -> Optional[int]:
    box = shift_box(HUD_ROIS["reward_chest_count"], dy_mid(h))
    for lang, inv in (("en", False), ("en", True), ("zh", False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=2, invert_gray=inv, autocontrast=inv, lang=lang, pad=6)
        except Exception:
            continue
        m = re.search(r"(\d+)\s*/\s*(\d+)", "".join(getattr(ln, "compact", "") for ln in lines))
        if m:
            return int(m.group(1))
    return None


def _read_reward_claim_button(im: Image.Image, ocr, h: int) -> Tuple[bool, Optional[Tuple[int, int]]]:
    box = shift_box(HUD_ROIS["reward_claim_btn"], dy_bot(h))
    for inv, auto in ((False, False), (True, True)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=2, invert_gray=inv, autocontrast=auto, lang="zh", pad=6)
        except Exception:
            continue
        txt = "".join(getattr(ln, "compact", "") for ln in lines)
        if "领取" in txt:
            pt = find_text_center(lines, "领取奖励") or find_text_center(lines, "领取")
            if pt is None:
                pt = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
            return True, pt
    return False, None


def _valid_reward_cost(cost: Optional[int], n_chests: Optional[int]) -> Optional[int]:
    if cost is None or cost <= 0:
        return None
    if n_chests is not None and n_chests > 0:
        return cost if cost % n_chests == 0 else None
    return cost if cost % 5 == 0 else None


def handle_reward_screen(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    kind: str,
    keep_stamina: int = 80,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    claimed_chests_total = 0
    spent_total = 0
    prev_cost: Optional[int] = None
    stall = 0
    for _ in range(10):
        _, im = grabber.grab(prefer_mss=True)
        h = im.height
        present, claim_pt = _read_reward_claim_button(im, ocr, h)
        if not present or claim_pt is None:
            break
        stamina = parse_stamina(im, ocr, "reward")
        cur = stamina[0] if stamina else None
        raw_cost = _read_reward_cost(im, ocr, h)
        n_chests = _read_reward_chest_count(im, ocr, h)
        cost = _valid_reward_cost(raw_cost, n_chests)
        if cur is None:
            append_event_log(log_path, {"event": "reward_claim_skipped", "kind": kind, "reason": "stamina_unreadable", "raw_cost": raw_cost, "chests": n_chests})
            break
        if cost is None:
            append_event_log(log_path, {"event": "reward_claim_skipped", "kind": kind, "reason": "cost_unreadable", "stamina": list(stamina), "raw_cost": raw_cost, "chests": n_chests})
            break
        budget = cur - keep_stamina
        if cost > budget:
            if budget < 5 or cost <= 5:
                append_event_log(log_path, {"event": "reward_skipped_low_stamina", "kind": kind, "stamina": list(stamina), "cost": cost, "keep": keep_stamina})
                break
            stall = stall + 1 if (prev_cost is not None and cost == prev_cost) else 0
            if stall >= 3:
                append_event_log(log_path, {"event": "reward_minus_stalled", "kind": kind, "cost": cost, "stamina": list(stamina)})
                break
            prev_cost = cost
            client.bring_to_front()
            time.sleep(0.15)
            client.batch_clicks([ui_point("reward_minus", h)], delay_ms=0)
            time.sleep(0.4)
            continue
        client.bring_to_front()
        time.sleep(0.15)
        client.batch_clicks([claim_pt], delay_ms=0)
        time.sleep(1.2)
        _, im2 = grabber.grab(prefer_mss=True)
        st_after = parse_stamina(im2, ocr, "reward")
        after_cur = st_after[0] if st_after else None
        if after_cur is not None and after_cur < cur:
            spent = cur - after_cur
            claimed_chests_total += spent // 5
            spent_total += spent
            prev_cost, stall = None, 0
            append_event_log(log_path, {"event": "reward_claimed", "kind": kind, "spent": spent, "cost": cost, "chests_selected": n_chests, "stamina_before": list(stamina), "stamina_after": list(st_after)})
            continue
        append_event_log(log_path, {"event": "reward_claim_unverified", "kind": kind, "cost": cost, "stamina_before": list(stamina), "stamina_after": list(st_after) if st_after else None})
        break

    targets = ["重新挑战"] if kind == "defeat" else ["退出", "跳过"]
    im = None
    target = targets[0]
    for _ in range(3):
        arr, im = grabber.grab(prefer_mss=True)
        _, lines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
        pt = None
        for tgt in targets:
            pt = find_text_center(lines, tgt, prefer_bottom=True)
            if pt is not None:
                target = tgt
                break
        if pt is not None:
            client.bring_to_front()
            time.sleep(0.15)
            client.batch_clicks([pt], delay_ms=0)
            time.sleep(1.1)
            append_event_log(log_path, {"event": "reward_screen_done", "kind": kind, "clicked": target, "spent_stamina": spent_total, "chests": claimed_chests_total})
            return {"status": "ok", "clicked": target, "spent_stamina": spent_total, "chests": claimed_chests_total}
        time.sleep(0.6)
    return dump_anomaly(im if im is not None else grabber.grab(prefer_mss=False)[1], f"ocr_target_not_found:{target}", state, {"kind": kind, "spent_stamina": spent_total}, log_path=log_path)

from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional

import win32gui
from PIL import Image

from coords import dy_bot, ui_point
from driver import CuaClient, FastGrabber, SafetyBlockError
from pilot import handle_reward_screen, play_current_round, ensure_speed_up
from shop import advance_from_shop, auto_shop_phase
from state import DEFAULT_STATE_PATH, RunState, save_state
from telemetry import DEFAULT_LOG_PATH, append_event_log, dump_anomaly
from vision import (
    classify_screen_rich,
    detect_screen,
    find_text_center,
    parse_cleared_progress,
    parse_stamina,
)


def ocr_click_target(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    target_text: str,
    allow_retry: bool = False,
    prefer_bottom: bool = False,
) -> Dict[str, Any]:
    if "重新挑战" in target_text and not allow_retry:
        raise SafetyBlockError("Refusing to click '重新挑战' without --allow-retry")
    if "结算" in target_text:
        raise SafetyBlockError("Refusing to click '结算' (would forfeit in-progress run)")
    if "+" in target_text:
        raise SafetyBlockError("Refusing to click stamina '+'")
    arr, im = grabber.grab(prefer_mss=True)
    _, lines = classify_screen_rich(arr, im, ocr)
    pt = find_text_center(lines, target_text, prefer_bottom=prefer_bottom)
    if pt is None:
        _, lines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
        pt = find_text_center(lines, target_text, prefer_bottom=prefer_bottom)
    if pt is None:
        return dump_anomaly(im, f"ocr_target_not_found:{target_text}", state)
    client.bring_to_front()
    time.sleep(0.1)
    client.batch_clicks([pt], delay_ms=0)
    time.sleep(0.7)
    return {"status": "ok", "clicked_text": target_text, "point": list(pt)}


def _next_difficulty_label(cur: str, prev_round_total: Optional[int] = None) -> str:
    roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}
    m_std = re.match(r"L(\d+)-D(\d+)$", cur)
    if m_std:
        return f"L{m_std.group(1)}-D{int(m_std.group(2)) + 1}"
    if cur.startswith("next_after_"):
        if prev_round_total == 12:
            return "L1-D7"
        steps = cur.count("next_after_")
        base = cur.split("next_after_")[-1]
        idx = min(8, roman.get(base, 1) + steps)
        return f"L1-D{min(8, idx + 1)}"
    if cur in roman:
        return f"L1-D{roman[cur] + 1}"
    return f"{cur}_next"


def run_campaign(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    refresh_budget: int = 1,
    min_stamina: int = 0,
    max_rounds_total: int = 500,
    max_unknown: int = 5,
    max_layers: int = 6,
    keep_stamina: int = 80,
    log_path: Optional[str] = DEFAULT_LOG_PATH,
    state_path: str = DEFAULT_STATE_PATH,
) -> Dict[str, Any]:
    client.ensure_visible()
    rounds_cleared = 0
    stages_cleared = 0
    defeats = 0
    soft_streak = 0
    unknown_streak = 0
    layers_checked_cleared = 0

    def _handle_defeat() -> Optional[Dict[str, Any]]:
        nonlocal state, defeats, soft_streak, victory_stage_counted
        soft_streak = 0
        victory_stage_counted = False
        defeats += 1
        append_event_log(log_path, {"event": "defeat", "run_id": state.run_id, "difficulty": state.difficulty, "round": state.round, "defeats": defeats, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared})
        rr = handle_reward_screen(client, grabber, ocr, state, "defeat", keep_stamina=keep_stamina, log_path=log_path)
        if rr.get("status") != "ok":
            return rr
        state = RunState(difficulty=state.difficulty, speed_checked=state.speed_checked, no_face=state.no_face, deck_mode=state.deck_mode)
        save_state(state, state_path)
        time.sleep(1.6)
        return None

    def _handle_victory(im: Image.Image) -> Optional[Dict[str, Any]]:
        nonlocal stages_cleared, soft_streak, victory_stage_counted
        soft_streak = 0
        stamina = parse_stamina(im, ocr, "reward")
        if not victory_stage_counted:
            stages_cleared += 1
            victory_stage_counted = True
            append_event_log(log_path, {"event": "stage_cleared", "run_id": state.run_id, "difficulty": state.difficulty, "stamina": list(stamina) if stamina else None})
        rr = handle_reward_screen(client, grabber, ocr, state, "reward", keep_stamina=keep_stamina, log_path=log_path)
        if rr.get("status") != "ok":
            return rr
        time.sleep(1.0)
        return None

    driver_err_streak = 0
    driver_err_since = time.monotonic()
    topmost_block_streak = 0
    victory_settle_streak = 0
    victory_stage_counted = False
    pending_new_layer = False
    layer_switch_wait_until = 0.0
    last_cleared_sig: Optional[str] = None
    same_layer_presses = 0

    for _ in range(max_rounds_total * 2):
        try:
            arr, im = grabber.grab(prefer_mss=True)
            scr, lines = classify_screen_rich(arr, im, ocr)

            if scr == "loading":
                unknown_streak = 0
                time.sleep(1.2)
                continue

            if scr == "settlement":
                unknown_streak = 0
                rich, rlines = classify_screen_rich(arr, im, ocr, skip_pixel=True)
                if rich == "defeat":
                    err = _handle_defeat()
                    if err is not None:
                        return err
                    continue
                if rich == "reward":
                    err = _handle_victory(im)
                    if err is not None:
                        return err
                    continue
                if rich == "loading":
                    time.sleep(0.7)
                    continue
                rtxt = "".join(getattr(ln, "compact", "") for ln in rlines)
                settle_center = None
                if ("结算" in rtxt and ("竞秘成功" in rtxt or "红藤尽头" in rtxt or "胜利奖励" in rtxt or "回合" in rtxt)) and not any(
                    k in rtxt for k in ("退出", "重新挑战", "领取奖励", "获得道具")
                ):
                    for ln in rlines:
                        if "结算" in getattr(ln, "compact", ""):
                            settle_center = getattr(ln, "center", None)
                            break
                if settle_center is not None:
                    client.bring_to_front()
                    time.sleep(0.1)
                    cx, cy = int(settle_center[0]), int(settle_center[1])
                    client.batch_clicks([(cx, cy)], delay_ms=0)
                    append_event_log(log_path, {"event": "victory_settle_clicked", "point": [cx, cy], "round": state.round})
                    victory_settle_streak = 0
                    time.sleep(0.9)
                    continue
                ok_center = None
                for ln in rlines:
                    ct = getattr(ln, "compact", "").replace(" ", "")
                    if "确定" in ct or "确认" in ct:
                        ok_center = getattr(ln, "center", None)
                        break
                if ok_center is None and ("内幕交换" in rtxt or "红藤秘弈" in rtxt):
                    ok_center = ui_point("popup_confirm_fallback", arr.shape[0])
                if ok_center is not None:
                    client.bring_to_front()
                    time.sleep(0.1)
                    px, py = int(ok_center[0]), int(ok_center[1])
                    client.batch_clicks([(px, py)], delay_ms=0)
                    append_event_log(log_path, {"event": "popup_confirm_clicked", "point": [px, py], "round": state.round})
                    victory_settle_streak = 0
                    time.sleep(0.9)
                    continue
                if rich == "settlement" and detect_screen(arr) != "shop":
                    victory_settle_streak += 1
                    if victory_settle_streak >= 3:
                        pt = ui_point("victory_settle_fallback", arr.shape[0])
                        client.bring_to_front()
                        time.sleep(0.1)
                        client.batch_clicks([pt], delay_ms=0)
                        append_event_log(log_path, {"event": "victory_settle_clicked", "point": list(pt), "round": state.round, "via": "coord"})
                        victory_settle_streak = 0
                        time.sleep(0.9)
                        continue
                else:
                    victory_settle_streak = 0
                client.bring_to_front()
                time.sleep(0.1)
                client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
                time.sleep(0.6)
                continue

            if scr == "hand":
                unknown_streak = 0
                if not state.speed_checked:
                    ensure_speed_up(client, grabber, ocr, state)
                res = play_current_round(client, grabber, ocr, state, allow_unverified=True, log_path=log_path)
                save_state(state, state_path)
                if res.get("status") == "reached_shop":
                    soft_streak = 0
                    rounds_cleared += 1
                    continue
                if res.get("status", "").startswith("screen_"):
                    soft_streak = 0
                    continue
                reason = str(res.get("reason", ""))
                soft_recoverable = (
                    reason in ("hand_read_warning", "hud_ocr_incomplete", "selection_verify_failed", "action_click_swallowed", "max_actions_exceeded", "play_button_missing")
                    or reason.startswith("unexpected_screen")
                )
                if soft_recoverable:
                    soft_streak += 1
                    append_event_log(log_path, {"event": "soft_retry", "reason": reason, "streak": soft_streak, "round": state.round})
                    if soft_streak <= 6:
                        time.sleep(1.0)
                        continue
                return res

            if scr == "shop":
                unknown_streak = 0
                sp = auto_shop_phase(client, grabber, ocr, state, refresh_budget=refresh_budget, log_path=log_path)
                save_state(state, state_path)
                if sp.get("status") == "paused":
                    return sp["detail"]
                advance_from_shop(client, grabber, ocr, state)
                save_state(state, state_path)
                continue

            if scr == "reward":
                unknown_streak = 0
                err = _handle_victory(im)
                if err is not None:
                    return err
                continue

            if scr == "defeat":
                unknown_streak = 0
                err = _handle_defeat()
                if err is not None:
                    return err
                continue

            if scr == "char_select":
                unknown_streak = 0
                victory_stage_counted = False
                cleared = parse_cleared_progress(lines)
                stamina = parse_stamina(im, ocr, "char_select")
                append_event_log(log_path, {"event": "char_select", "cleared": cleared, "stamina": stamina, "layers_cleared": layers_checked_cleared})
                if cleared is not None and cleared[0] >= cleared[1]:
                    now = time.monotonic()
                    if now < layer_switch_wait_until:
                        time.sleep(0.6)
                        continue
                    sig = "".join(getattr(ln, "compact", "") for ln in lines)[:120]
                    if sig and sig == last_cleared_sig:
                        same_layer_presses += 1
                        if same_layer_presses >= 4:
                            out = {"status": "next_layer_locked_or_unavailable", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                            append_event_log(log_path, out)
                            return out
                    else:
                        last_cleared_sig = sig
                        same_layer_presses = 1
                        layers_checked_cleared += 1
                    if layers_checked_cleared >= max_layers:
                        out = {"status": "all_cleared", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                        append_event_log(log_path, out)
                        return out
                    pending_new_layer = True
                    client.bring_to_front()
                    time.sleep(0.15)
                    if same_layer_presses == 1:
                        method = "arrow_click"
                        client.batch_clicks([ui_point("char_next_layer", arr.shape[0])], delay_ms=0)
                    elif same_layer_presses == 2:
                        method = "key_e"
                        client.call("press_key", {"pid": client.pid, "window_id": client.window_id, "key": "e", "delivery_mode": "foreground"})
                    else:
                        method = "card_click"
                        client.batch_clicks([ui_point("char_card_next", arr.shape[0])], delay_ms=0)
                    append_event_log(log_path, {"event": "char_layer_switch_attempt", "method": method, "attempt": same_layer_presses})
                    layer_switch_wait_until = time.monotonic() + 2.0
                    time.sleep(1.0)
                    continue
                layer_switch_wait_until = 0.0
                last_cleared_sig = None
                same_layer_presses = 0
                if min_stamina > 0 and stamina is not None and stamina[0] < min_stamina:
                    out = {"status": "low_stamina", "stamina": list(stamina), "cleared": list(cleared) if cleared else None, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}
                    append_event_log(log_path, out)
                    return out
                if find_text_center(lines, "挑战", prefer_bottom=True) is None:
                    out = {"status": "next_layer_locked_or_unavailable", "layers_cleared": layers_checked_cleared, "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared, "stamina": list(stamina) if stamina else None}
                    append_event_log(log_path, out)
                    return out
                cr = ocr_click_target(client, grabber, ocr, state, "挑战", prefer_bottom=True)
                if cr.get("status") != "ok":
                    if cr.get("status") == "paused" and str(cr.get("reason", "")).startswith("ocr_target_not_found:") and soft_streak < 4:
                        soft_streak += 1
                        append_event_log(log_path, {"event": "soft_retry", "reason": cr.get("reason"), "streak": soft_streak, "screen": "char_select"})
                        time.sleep(0.6)
                        continue
                    return cr
                time.sleep(1.0)
                continue

            if scr == "stage_select":
                unknown_streak = 0
                victory_stage_counted = False
                ss_txt = "".join(getattr(ln, "compact", "") for ln in lines)
                if not any(k in ss_txt for k in ("没有人物传闻", "劳伦", "库拉蒂", "月亮牌", "羽毛牌")):
                    db_ss = dy_bot(im.height)
                    tr_lines = ocr.recognize_roi(im, (300, 810 + db_ss, 860, 960 + db_ss), upscale=2, pad=6, det=True)
                    ss_txt += "".join(getattr(ln, "compact", "") for ln in tr_lines)
                detected_no_face = ("没有人物传闻" in ss_txt) or ("劳伦" in ss_txt)
                detected_kuladi = ("库拉蒂" in ss_txt) or ("月亮牌" in ss_txt) or ("羽毛牌" in ss_txt) or ("26张" in ss_txt)
                if find_text_center(lines, "继续游戏", prefer_bottom=True) is not None:
                    cr = ocr_click_target(client, grabber, ocr, state, "继续游戏", prefer_bottom=True)
                    if cr.get("status") != "ok":
                        if cr.get("status") == "paused" and str(cr.get("reason", "")).startswith("ocr_target_not_found:") and soft_streak < 4:
                            soft_streak += 1
                            append_event_log(log_path, {"event": "soft_retry", "reason": cr.get("reason"), "streak": soft_streak, "screen": "stage_select"})
                            time.sleep(0.6)
                            continue
                        return cr
                    if detected_no_face and not state.no_face:
                        state.no_face = True
                        state.deck_mode = "no_face"
                        save_state(state, state_path)
                    elif detected_kuladi and state.deck_mode != "kuladi":
                        state.no_face = False
                        state.deck_mode = "kuladi"
                        save_state(state, state_path)
                    append_event_log(log_path, {"event": "resumed_in_progress_stage", "no_face": state.no_face, "deck_mode": state.deck_mode})
                    time.sleep(2.2)
                    continue
                stamina = parse_stamina(im, ocr, "stage_select")
                if min_stamina > 0 and stamina is not None and stamina[0] < min_stamina:
                    out = {"status": "low_stamina", "stamina": list(stamina), "stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}
                    append_event_log(log_path, out)
                    return out
                cr = ocr_click_target(client, grabber, ocr, state, "开始竞秘", prefer_bottom=True)
                if cr.get("status") != "ok":
                    if cr.get("status") == "paused" and str(cr.get("reason", "")).startswith("ocr_target_not_found:") and soft_streak < 4:
                        soft_streak += 1
                        append_event_log(log_path, {"event": "soft_retry", "reason": cr.get("reason"), "streak": soft_streak, "screen": "stage_select"})
                        time.sleep(0.6)
                        continue
                    return cr
                next_diff_idx = state.round_total
                if pending_new_layer:
                    m_ly = re.match(r"L(\d+)-D\d+$", state.difficulty)
                    next_layer = (int(m_ly.group(1)) + 1) if m_ly else max(2, layers_checked_cleared + 1)
                    next_diff = f"L{next_layer}-D1"
                    pending_new_layer = False
                    new_no_face = detected_no_face or (next_layer == 3)
                    new_deck_mode = "kuladi" if (detected_kuladi or next_layer == 6) else ("no_face" if new_no_face else "standard")
                    append_event_log(log_path, {"event": "layer_switched", "new_difficulty": next_diff, "no_face": new_no_face, "deck_mode": new_deck_mode})
                elif detected_no_face and not state.difficulty.startswith("L3-"):
                    next_diff = "L3-D1"
                    new_no_face = True
                    new_deck_mode = "no_face"
                    append_event_log(log_path, {"event": "layer_switched", "new_difficulty": next_diff, "no_face": True, "deck_mode": "no_face"})
                elif detected_kuladi and not state.difficulty.startswith("L6-"):
                    next_diff = "L6-D1"
                    new_no_face = False
                    new_deck_mode = "kuladi"
                    append_event_log(log_path, {"event": "layer_switched", "new_difficulty": next_diff, "no_face": False, "deck_mode": "kuladi"})
                else:
                    next_diff = _next_difficulty_label(state.difficulty, prev_round_total=next_diff_idx)
                    new_no_face = detected_no_face or (state.no_face and next_diff.startswith("L3-"))
                    new_deck_mode = "kuladi" if (detected_kuladi or (state.deck_mode == "kuladi" and next_diff.startswith("L6-"))) else ("no_face" if new_no_face else "standard")
                state = RunState(difficulty=next_diff, speed_checked=state.speed_checked, no_face=new_no_face, deck_mode=new_deck_mode)
                save_state(state, state_path)
                append_event_log(log_path, {"event": "started_next_stage", "run_id": state.run_id, "difficulty": next_diff, "no_face": new_no_face, "deck_mode": new_deck_mode, "prev_round_total": next_diff_idx, "stamina": stamina})
                time.sleep(2.2)
                continue

            unknown_streak += 1
            if unknown_streak <= 2:
                client.bring_to_front()
                time.sleep(0.1)
                client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
                time.sleep(0.7)
                continue
            if unknown_streak >= max_unknown:
                return dump_anomaly(im, "unattended_unknown_screen", state, {"stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}, log_path=log_path)
            time.sleep(0.8)
        except Exception as exc:
            emsg = str(exc)
            m_hwnd = re.search(r"actual foreground HWND (0x[0-9a-fA-F]+)", emsg)
            if "foreground_unavailable" in emsg and m_hwnd:
                try:
                    fg_hwnd = int(m_hwnd.group(1), 16)
                    ex_style = win32gui.GetWindowLong(fg_hwnd, -20)
                    if ex_style & 0x00000008:
                        topmost_block_streak += 1
                        if topmost_block_streak >= 3:
                            blocker = win32gui.GetWindowText(fg_hwnd)
                            return dump_anomaly(
                                grabber.grab(prefer_mss=False)[1],
                                "occluded_by_topmost_window",
                                state,
                                {"blocking_hwnd": m_hwnd.group(1), "blocking_title": blocker},
                                log_path=log_path,
                            )
                except Exception:
                    pass
            else:
                topmost_block_streak = 0
            now = time.monotonic()
            victory_settle_streak = 0
            if now - driver_err_since > 120:
                driver_err_since = now
                driver_err_streak = 0
            driver_err_streak += 1
            append_event_log(log_path, {"event": "driver_error_retry", "error_type": type(exc).__name__, "error": str(exc)[:300], "streak": driver_err_streak})
            if driver_err_streak > 30:
                raise
            time.sleep(1.0)
            continue

    return dump_anomaly(grabber.grab(prefer_mss=False)[1], "max_rounds_total_exceeded", state, {"stages_cleared": stages_cleared, "rounds_cleared": rounds_cleared}, log_path=log_path)

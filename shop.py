from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from coords import HUD_ROIS, ui_point
from driver import CuaClient, FastGrabber, SCRIPT_DIR
from state import RunState
from telemetry import append_event_log, dump_anomaly
from vision import (
    SHOP_CATALOG,
    classify_screen_rich,
    detect_screen,
    parse_hud_numbers,
    parse_item_edition,
    parse_lager_upgrade,
    parse_shop_items,
)


_HAND_BASE_FREQ: Dict[str, float] = {
    "成对": 0.28,
    "双发": 0.28,
    "连环": 0.18,
    "同族": 0.08,
    "三二互证": 0.08,
    "三条": 0.04,
    "散证": 0.03,
    "同花顺": 0.015,
    "四条": 0.007,
}
_HAND_CARD_RUMOR_APPROX: Dict[str, int] = {
    "散证": 9,
    "成对": 14,
    "双发": 26,
    "三条": 21,
    "同族": 35,
    "连环": 30,
    "三二互证": 35,
    "四条": 28,
    "同花顺": 35,
}


def _score_lager_item(it: Any, state: RunState) -> int:
    """Estimate marginal ΔEV/price priority for a lager upgrade based on active build & play frequency."""
    m = state.modifiers
    rules = m.owned_rules or {}
    meta = SHOP_CATALOG.get(it.name, {})
    up = parse_lager_upgrade(getattr(it, "raw_text", "")) or meta.get("upgrade")
    if not up:
        return 0
    hname, dr, dc = up
    clues = state.clues or 0
    price = max(1, int(it.price or 3))

    has_gong_xin = int(rules.get("gong_xin_crown", 0)) > 0
    has_gao_deng = int(rules.get("gao_deng_jiao_yu", 0))
    has_straight_build = bool(rules.get("shun_yu_cong") or rules.get("liu_tang_crown") or m.inherit_crown or rules.get("jie_lv_crown"))
    has_tp_build = bool(m.tacit_crown or rules.get("jing_zhong_crown") or rules.get("pian_ai_crown"))
    has_flush_build = bool(m.bloodline_crown or rules.get("tong_le_crown") or rules.get("qin_yu_ai") or rules.get("tong_meng"))
    has_trips_build = bool(rules.get("san_wei_crown") or rules.get("zhong_zhe_crown"))
    has_pair_build = bool(m.twin_crown or rules.get("shuang_zi_crown") or rules.get("shuang_she_crown") or rules.get("er_jin_crown"))

    is_kuladi = (state.deck_mode == "kuladi")
    is_build_target = (
        (has_straight_build and hname in ("连环", "同花顺"))
        or ((has_flush_build or is_kuladi) and hname in ("同族", "同花顺"))
        or (has_tp_build and hname in ("双发", "三二互证"))
        or (has_trips_build and hname in ("三条", "三二互证"))
        or (has_pair_build and hname in ("成对", "双发"))
    )

    # Gate low-frequency lagers (v5+ telemetry: 四彩/完美/孤独 wasted 117/637 clues for ~6.5% real plays).
    if hname in ("四条", "同花顺", "散证") and not has_gong_xin and not is_build_target and clues < 22:
        return 0
    if hname == "三条" and not has_gong_xin and not has_trips_build and clues < 16:
        return 0
    # Reserve early clues for core insiders & refreshes when no build synergy matches.
    if m.insider_count < m.insider_cap and state.round <= 6 and clues <= 8 and not is_build_target and not has_gong_xin:
        return 0

    freq = _HAND_BASE_FREQ.get(hname, 0.05)
    if is_kuladi:
        # 06 库拉蒂 (26M+26F) live telemetry: 同族 accounted for 52.7% (39/74) of played hands.
        kuladi_freq = {
            "同族": 0.45,
            "成对": 0.16,
            "双发": 0.12,
            "连环": 0.10,
            "三二互证": 0.10,
            "同花顺": 0.06,
            "三条": 0.03,
            "四条": 0.02,
            "散证": 0.02,
        }
        freq = kuladi_freq.get(hname, freq)
    if state.no_face and hname in ("成对", "双发", "三二互证", "四条"):
        freq *= 1.15
    if has_straight_build:
        if hname == "连环":
            freq = max(0.35, freq * 1.9)
        elif hname == "同花顺":
            freq *= 2.5
    if has_flush_build:
        if hname == "同族":
            freq = max(0.38, freq * 3.0)
        elif hname == "同花顺":
            freq *= 3.5
    if has_tp_build:
        if hname == "双发":
            freq = max(0.40, freq * 1.4)
        elif hname == "三二互证":
            freq = max(0.16, freq * 1.8)
    if has_trips_build:
        if hname == "三条":
            freq = max(0.12, freq * 2.8)
        elif hname == "三二互证":
            freq = max(0.18, freq * 2.2)
    if has_pair_build:
        if hname == "成对":
            freq = max(0.36, freq * 1.3)
        elif hname == "双发":
            freq = max(freq, 0.32)

    st = m.hand_levels.get(hname)
    base_r = (st.base_rumor if st else 40) + _HAND_CARD_RUMOR_APPROX.get(hname, 20)
    base_c = max(1.0, float(st.base_cred if st else 2))
    dr_eff = dr + 15 * has_gao_deng
    rel_gain = ((base_r + dr_eff) * (base_c + dc)) / max(1.0, base_r * base_c) - 1.0
    roi = freq * rel_gain / price
    if has_gong_xin:
        roi += 0.06 * int(rules.get("gong_xin_crown", 0)) / price
    # Scale into the insider priority space without saturating (build target gets +28, non-build filler ~6-44).
    score = round(roi * 280) + (28 if is_build_target else 0)
    return int(min(84, max(1, score)))


def pick_auto_shop_item(items: List[Any], state: RunState) -> Optional[Any]:
    clues = state.clues
    if clues is None:
        return None
    m = state.modifiers
    rules = m.owned_rules or {}
    has_straight_build = bool(rules.get("shun_yu_cong") or rules.get("liu_tang_crown") or m.inherit_crown or rules.get("jie_lv_crown"))
    has_tp_build = bool(m.tacit_crown or rules.get("jing_zhong_crown") or rules.get("pian_ai_crown"))
    has_flush_build = bool(m.bloodline_crown or rules.get("tong_le_crown") or rules.get("qin_yu_ai") or rules.get("tong_meng"))
    has_unscored_build = bool(rules.get("qi_zi_crown") or rules.get("gu_xing_crown"))
    has_splash = bool(rules.get("fu_she"))
    has_face_rule = bool(rules.get("shou_xiu") or rules.get("an_ke") or rules.get("shang_liu_jie_ceng") or rules.get("jia_mian"))
    has_qun_xiang = bool(rules.get("qun_xiang"))
    has_discard_keep_build = bool(rules.get("ku_xiu") or rules.get("qiong_tu_crown") or rules.get("jie_jian"))
    is_kuladi = (state.deck_mode == "kuladi")
    best = None
    best_prio = 0
    for it in items:
        if not it.is_known or it.price is None or it.price > clues:
            continue
        meta = SHOP_CATALOG.get(it.name, {})
        if not meta.get("auto", False):
            continue
        if state.no_face and it.name in ("加冕", "首秀", "安可"):
            continue
        if state.no_face and it.name == "上流阶层" and not has_qun_xiang:
            continue
        if state.no_face and it.name == "群像" and not has_face_rule:
            continue
        if is_kuladi and it.name in ("血蔷之冠", "霜雪之冠", "同盟"):
            # 06 库拉蒂 (26M+26F) has zero R/S cards, and 同盟 (R=M, S=F) keeps M and F separate.
            continue
        if it.name == "苦修" and state.round >= max(2, state.round_total - 1):
            desc_kx = getattr(it, "raw_text", "")
            if not any(ed in desc_kx for ed in ("恐惧", "狡猾", "狂热", "愉悦", "怵悦")):
                continue
        # Mutual exclusion: 辐射 scores every played card, disabling 弃子之冠 / 孤行之冠.
        if it.name == "辐射" and has_unscored_build:
            continue
        if it.name in ("弃子之冠", "孤行之冠") and has_splash:
            continue
        if it.name == "溢流" and min(20, (clues - it.price) * 2) <= clues:
            continue
        if meta.get("kind") == "insider" and m.insider_count >= m.insider_cap:
            if "狂热" not in getattr(it, "raw_text", ""):
                continue
        if meta.get("kind") == "lager":
            prio = _score_lager_item(it, state)
            if prio <= 0:
                continue
        else:
            prio = int(meta.get("priority", 0))
            if has_straight_build and it.name in ("流淌之冠", "承继之冠", "顺与从", "节律之冠"):
                prio += 20
            if has_tp_build and it.name in ("默契之冠", "镜中之冠", "偏爱之冠"):
                prio += 18
            if has_flush_build and it.name in ("同乐之冠", "血亲之冠", "亲与爱", "同盟"):
                prio += 18
            if has_unscored_build and it.name in ("弃子之冠", "孤行之冠"):
                prio += 18
            if (rules.get("qi_qiao_crown") or rules.get("ji_shu_zhi_shang")) and it.name in ("奇巧之冠", "奇数至上"):
                prio += 12
            if (rules.get("ou_he_crown") or rules.get("ou_shu_zhi_shang")) and it.name in ("偶合之冠", "偶数至上"):
                prio += 12
            if (has_face_rule or has_qun_xiang) and it.name in ("首秀", "安可", "加冕", "上流阶层", "群像"):
                prio += 14
            if it.name == "苦修" and state.round <= 8:
                prio += 8
            if has_discard_keep_build and it.name == "挑剔":
                prio += 16
            if has_discard_keep_build and it.name in ("苦修", "节俭", "穷途之冠"):
                prio += 10
            if is_kuladi:
                if it.name in ("金月之冠", "长风之冠"):
                    prio += 16
                elif it.name in ("血亲之冠", "同乐之冠", "亲与爱"):
                    prio += 14
                elif it.name in ("双子之冠", "孪生之冠", "双射之冠"):
                    prio += 10
            if it.name == "职业酒客" and state.round <= 6:
                prio += 14
            if meta.get("kind") == "insider":
                desc = getattr(it, "raw_text", "")
                # OFFLINE_EVAL.md ablation (+6.8% win rate on 3-play 阿芙 III): boost bonus editions early.
                early_bonus = m.insider_count < 3
                if "恐惧" in desc:
                    prio += 14 if early_bonus else 8
                if "狡猾" in desc:
                    prio += 18 if early_bonus else 10
                if "狂热" in desc:
                    prio += 20 if early_bonus else 12
        if prio > best_prio:
            best_prio = prio
            best = it
    return best


def _read_upgrade_banner(im: Image.Image, ocr) -> str:
    box = HUD_ROIS["upgrade_banner"]
    for inv, auto in ((False, True), (True, True), (False, False)):
        try:
            lines = ocr.recognize_roi(im, box, upscale=2, invert_gray=inv, autocontrast=auto, lang="zh", pad=8)
        except Exception:
            continue
        txt = "".join(getattr(l, "compact", "") for l in lines)
        if txt and "升级" in txt and "提升" not in txt and "购买" not in txt:
            return txt[:200]
    return ""


def _parse_upgrade_banner(txt: str) -> Optional[Tuple[str, int, int]]:
    if not txt:
        return None
    m = re.search(r"(三二互证|同花顺|散证|成对|双发|三条|同族|连环|四条)[^\d]{0,8}?升级[^\d]{0,6}?(\d+)\s*[/／]\s*(\d+)", txt)
    if m:
        return m.group(1), int(m.group(2)), int(m.group(3))
    return None


def shop_buy_slot(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    slot_idx: int,
    skip_update: bool = False,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=True)
    if detect_screen(arr) != "shop":
        return dump_anomaly(im, "not_on_shop_screen", state, log_path=log_path)
    items, _ = parse_shop_items(im, ocr, include_desc=True)
    target = next((it for it in items if it.index == slot_idx), None)
    if target is None:
        return dump_anomaly(im, f"shop_slot_{slot_idx}_empty", state, {"items": [it.__dict__ for it in items]}, log_path=log_path)

    meta_pre = SHOP_CATALOG.get(target.name, {})
    kind_pre = str(meta_pre.get("kind", "unknown"))
    desc_up_pre = parse_lager_upgrade(target.raw_text) if kind_pre == "lager" else None
    need_banner = (kind_pre == "lager" and desc_up_pre is None)

    hud_before = parse_hud_numbers(im, "shop", ocr)
    clues_before = hud_before.get("clues_num")
    client.bring_to_front()
    time.sleep(0.08)
    client.batch_clicks([target.buy_center], delay_ms=0)
    anim_text = ""
    if need_banner:
        time.sleep(0.18)
        _, im_anim = grabber.grab(prefer_mss=True)
        try:
            im_anim.save(os.path.join(SCRIPT_DIR, "diag_upgrade.png"))
        except Exception:
            pass
        anim_text = _read_upgrade_banner(im_anim, ocr)
        time.sleep(0.22)
    else:
        time.sleep(0.42 if kind_pre == "insider" else 0.32)

    arr2, im2 = grabber.grab(prefer_mss=True)
    scr2 = detect_screen(arr2)
    if need_banner and not anim_text and scr2 != "shop":
        anim_text = _read_upgrade_banner(im2, ocr)
    for _ in range(10):
        if scr2 == "shop":
            break
        time.sleep(0.4)
        arr2, im2 = grabber.grab(prefer_mss=True)
        scr2 = detect_screen(arr2)
    if scr2 != "shop":
        return dump_anomaly(im2, "shop_purchase_opened_modal", state, {"bought": target.name, "screen_after": scr2}, log_path=log_path)

    hud_after = parse_hud_numbers(im2, "shop", ocr)
    clues_after = hud_after.get("clues_num")
    exp_price = target.price if (target.price is not None and target.price > 0) else None
    need_clues_reread = (
        clues_after is None
        or (clues_before is not None and exp_price is not None and (clues_before - clues_after) != exp_price)
    )
    if need_clues_reread:
        # Insider purchases briefly display/roll the price or stale clue HUD; re-read until it settles.
        prev_cand = clues_after
        for _ in range(3):
            time.sleep(0.28)
            _, im2_retry = grabber.grab(prefer_mss=True)
            if detect_screen(np.asarray(im2_retry)) != "shop":
                break
            hud_r = parse_hud_numbers(im2_retry, "shop", ocr)
            c_r = hud_r.get("clues_num")
            if c_r is not None:
                im2 = im2_retry
                hud_after = hud_r
                clues_after = c_r
                if clues_before is None or exp_price is None:
                    break
                if (clues_before - c_r) == exp_price:
                    break
                if prev_cand is not None and c_r == prev_cand and c_r < clues_before and c_r != exp_price:
                    break
                prev_cand = c_r
    items_after, _ = parse_shop_items(im2, ocr, include_desc=True)
    item_gone = target.index not in {it.index for it in items_after}
    if clues_before is not None and clues_after is not None:
        bought_ok = clues_after < clues_before
    else:
        bought_ok = item_gone

    edition_cred = 0
    edition_rumor = 0
    edition_euphoria = False
    insider_cap_bonus = 0
    if bought_ok and not skip_update:
        meta = SHOP_CATALOG.get(target.name, {})
        kind = str(meta.get("kind", "unknown"))
        ed = parse_item_edition(target.raw_text)
        edition_cred = int(ed.get("cred_flat", 0))
        edition_rumor = int(ed.get("rumor_flat", 0))
        edition_euphoria = bool(ed.get("euphoria", False))
        insider_cap_bonus = int(ed.get("insider_cap_bonus", 0))
        desc_upgrade = parse_lager_upgrade(target.raw_text) if kind == "lager" else None
        catalog_upgrade = meta.get("upgrade") if kind == "lager" else None
        upgrade = desc_upgrade or catalog_upgrade
        calibrated = False
        parsed = _parse_upgrade_banner(anim_text) if anim_text else None
        if parsed is not None and kind == "lager":
            hname, nr, nc = parsed
            st = state.modifiers.hand_levels.get(hname)
            if st is not None:
                old = [st.base_rumor, st.base_cred]
                st.base_rumor, st.base_cred = nr, nc
                st.level += 1
                st.verified = True
                calibrated = True
                append_event_log(log_path, {"event": "upgrade_calibrated", "name": target.name, "hand": hname, "old": old, "new": [nr, nc],
                                            "catalog_hand": upgrade[0] if upgrade else None, "banner": anim_text})
                if upgrade and upgrade[0] != hname:
                    append_event_log(log_path, {"event": "catalog_mismatch", "name": target.name, "catalog_hand": upgrade[0], "actual_hand": hname})
        if not calibrated:
            if kind == "lager" and anim_text:
                append_event_log(log_path, {"event": "upgrade_banner_unparsed", "name": target.name, "banner": anim_text})
            state.apply_purchase(
                target.name,
                kind,
                upgrade=upgrade,
                edition_cred=edition_cred,
                edition_rumor=edition_rumor,
                edition_euphoria=edition_euphoria,
                insider_cap_bonus=insider_cap_bonus,
                price=target.price,
                desc=target.raw_text,
            )
        else:
            if edition_cred:
                state.modifiers.extra_cred_flat += edition_cred
            if edition_rumor:
                state.modifiers.extra_rumor_flat += edition_rumor
            if edition_euphoria:
                state.modifiers.euphoria_count += 1
            if insider_cap_bonus:
                state.modifiers.insider_cap = min(10, state.modifiers.insider_cap + insider_cap_bonus)
        if clues_after is not None:
            state.clues = clues_after
        buy_rec = {
            "name": target.name,
            "price": target.price,
            "clues_before": clues_before,
            "clues_after": clues_after,
            "edition_cred": edition_cred,
            "edition_rumor": edition_rumor,
            "edition_euphoria": edition_euphoria,
            "insider_cap_bonus": insider_cap_bonus,
            "upgrade": list(upgrade) if upgrade else None,
        }
        state.log("buy", **buy_rec)
        append_event_log(log_path, {
            "event": "buy",
            "run_id": state.run_id,
            "difficulty": state.difficulty,
            "round": state.round,
            **buy_rec,
            "desc": target.raw_text[:120] if target.raw_text else None,
            "banner": anim_text[:120] if anim_text else None,
        })
    if hud_after.get("insiders_max") is not None:
        state.modifiers.insider_cap = int(hud_after["insiders_max"])
    if hud_after.get("insiders") is not None:
        state.modifiers.insider_count = int(hud_after["insiders"])
    if clues_after is not None:
        state.clues = clues_after
    return {
        "status": "ok" if bought_ok else "no_change",
        "bought": target.name,
        "price": target.price,
        "edition_cred_added": edition_cred,
        "edition_rumor_added": edition_rumor,
        "clues_before": clues_before,
        "clues_after": clues_after,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
        "remaining_items": [
            {"index": it.index, "name": it.name, "price": it.price, "known": it.is_known}
            for it in items_after
        ],
    }


def shop_refresh(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    arr, im = grabber.grab(prefer_mss=True)
    if detect_screen(arr) != "shop":
        return dump_anomaly(im, "not_on_shop_screen", state, log_path=log_path)
    hud_before = parse_hud_numbers(im, "shop", ocr)
    clues_before = hud_before.get("clues_num")
    if clues_before is not None and clues_before < 4:
        return {"status": "no_clues", "clues": clues_before}
    items_before, _ = parse_shop_items(im, ocr, include_desc=False)
    sig_before = [(it.index, it.name) for it in items_before]
    client.bring_to_front()
    time.sleep(0.08)
    client.batch_clicks([ui_point("shop_refresh", arr.shape[0])], delay_ms=0)
    time.sleep(0.45)
    arr2, im2 = grabber.grab(prefer_mss=True)
    hud_after = parse_hud_numbers(im2, "shop", ocr)
    clues_after = hud_after.get("clues_num")
    if clues_before is not None and (clues_after is None or clues_before - clues_after != 4):
        # Shop clue HUD animates/rolls on refresh (fixed cost = 4); re-read before trusting.
        prev_cand = clues_after
        for _ in range(2):
            time.sleep(0.30)
            _, im_r = grabber.grab(prefer_mss=True)
            if detect_screen(np.asarray(im_r)) != "shop":
                break
            hud_r = parse_hud_numbers(im_r, "shop", ocr)
            c_r = hud_r.get("clues_num")
            if c_r is not None:
                im2 = im_r
                clues_after = c_r
                if clues_before - c_r == 4 or (prev_cand is not None and c_r == prev_cand):
                    break
                prev_cand = c_r
    if clues_after is not None and (clues_before is None or clues_after <= clues_before):
        state.clues = clues_after
    items_after, warns = parse_shop_items(im2, ocr, include_desc=True)
    sig_after = [(it.index, it.name) for it in items_after]
    if clues_before is not None and clues_after is not None:
        ok = clues_after < clues_before
    else:
        ok = bool(sig_after) and (sig_after != sig_before)
    append_event_log(log_path, {
        "event": "shop_refresh",
        "run_id": state.run_id,
        "difficulty": state.difficulty,
        "round": state.round,
        "ok": ok,
        "clues_before": clues_before,
        "clues_after": clues_after,
    })
    return {
        "status": "ok" if ok else "no_change",
        "clues_before": clues_before,
        "clues_after": clues_after,
        "warnings": warns,
        "items": [
            {"index": it.index, "name": it.name, "price": it.price, "known": it.is_known, "desc_or_raw": it.raw_text}
            for it in items_after
        ],
    }


def auto_shop_phase(
    client: CuaClient,
    grabber: FastGrabber,
    ocr,
    state: RunState,
    refresh_budget: int,
    log_path: Optional[str],
) -> Dict[str, Any]:
    bought_any: List[Dict[str, Any]] = []
    unseen: List[str] = []
    refreshes_used = 0
    seen_offer_sigs: set = set()
    for _ in range(10):
        arr_s, im_s = grabber.grab(prefer_mss=True)
        if detect_screen(arr_s) != "shop":
            break
        hud_s = parse_hud_numbers(im_s, "shop", ocr)
        if hud_s.get("clues_num") is not None:
            state.clues = int(hud_s["clues_num"])
        if hud_s.get("insiders_max") is not None:
            state.modifiers.insider_cap = int(hud_s["insiders_max"])
        if hud_s.get("insiders") is not None:
            state.modifiers.insider_count = int(hud_s["insiders"])
        items, _ = parse_shop_items(im_s, ocr, include_desc=True)
        offer_sig = (refreshes_used, tuple((it.index, it.name, it.price) for it in items))
        if items and offer_sig not in seen_offer_sigs:
            seen_offer_sigs.add(offer_sig)
            append_event_log(log_path, {
                "event": "shop_offers",
                "run_id": state.run_id,
                "difficulty": state.difficulty,
                "round": state.round,
                "refresh_idx": refreshes_used,
                "clues": state.clues,
                "insiders": state.modifiers.insider_count,
                "insider_cap": state.modifiers.insider_cap,
                "items": [
                    {
                        "index": it.index,
                        "name": it.name,
                        "price": it.price,
                        "known": it.is_known,
                        "auto": bool(SHOP_CATALOG.get(it.name, {}).get("auto", False)),
                        "desc": it.raw_text[:120] if it.raw_text else "",
                    }
                    for it in items
                ],
            })
        for it in items:
            if not it.is_known and it.name not in unseen:
                unseen.append(it.name)
                append_event_log(log_path, {"event": "unseen_shop_item", "name": it.name, "desc": it.raw_text, "price": it.price})
        pick = pick_auto_shop_item(items, state)
        if pick is not None:
            br = shop_buy_slot(client, grabber, ocr, state, pick.index, log_path=log_path)
            bought_any.append(br)
            if br.get("status") != "ok":
                if br.get("status") == "paused":
                    return {"status": "paused", "detail": br, "bought": bought_any}
                break
            continue
        can_refresh_for_insiders = (
            state.modifiers.insider_count < state.modifiers.insider_cap
            and (state.clues or 0) >= 10
        )
        can_refresh_for_upgrades = (
            state.modifiers.insider_count >= state.modifiers.insider_cap
            and (state.clues or 0) >= 18
            and state.round <= max(10, state.round_total - 2)
        )
        if refreshes_used < refresh_budget and (can_refresh_for_insiders or can_refresh_for_upgrades):
            rr = shop_refresh(client, grabber, ocr, state, log_path=log_path)
            refreshes_used += 1
            if rr.get("status") != "ok":
                break
            continue
        break
    return {"status": "ok", "bought": bought_any, "refreshes": refreshes_used, "unseen": unseen}


def advance_from_shop(client: CuaClient, grabber: FastGrabber, ocr, state: RunState) -> str:
    arr, _ = grabber.grab(prefer_mss=True)
    if detect_screen(arr) == "shop":
        client.bring_to_front()
        time.sleep(0.08)
        client.batch_clicks([ui_point("shop_next_round", arr.shape[0])], delay_ms=0)
        time.sleep(0.5)
    for _ in range(8):
        arr2, im2 = grabber.grab(prefer_mss=True)
        scr2, _ = classify_screen_rich(arr2, im2, ocr)
        if scr2 == "hand":
            state.reset_round(state.round + 1, state.round_total)
            return "hand"
        if scr2 == "settlement":
            client.batch_clicks([ui_point("blank_continue", arr2.shape[0])], delay_ms=0)
            time.sleep(0.4)
        else:
            time.sleep(0.25)
    state.reset_round(state.round + 1, state.round_total)
    return "unknown"

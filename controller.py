from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time
from typing import List

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

from campaign import ocr_click_target, run_campaign
from coords import ui_point
from driver import CuaClient, FastGrabber, SafetyBlockError
from ocr_backend import create_ocr_backend
from pilot import ensure_speed_up, inspect_screen, play_current_round
from shop import advance_from_shop, auto_shop_phase, shop_buy_slot, shop_refresh
from state import DEFAULT_STATE_PATH, RunState, load_state, save_state
from telemetry import DEFAULT_LOG_PATH, dump_anomaly, emit_json
from vision import detect_screen


def _apply_state_kv(state: RunState, kvs: List[str]) -> None:
    for item in kvs:
        if "=" not in item:
            raise ValueError(f"Expected key=val, got {item!r}")
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "difficulty":
            setattr(state, k, v)
        elif k in ("round", "round_total", "plays_left", "discards_left"):
            setattr(state, k, int(v))
        elif k == "speed_checked":
            setattr(state, k, v.lower() in ("1", "true", "yes", "on"))
        elif k == "clues":
            state.clues = int(v)
        elif hasattr(state.modifiers, k):
            cur = getattr(state.modifiers, k)
            if isinstance(cur, bool):
                setattr(state.modifiers, k, v.lower() in ("1", "true", "yes", "on"))
            elif isinstance(cur, int):
                setattr(state.modifiers, k, int(v))
            else:
                setattr(state.modifiers, k, v)
        else:
            raise ValueError(f"Unknown state key: {k!r}")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Modular v4 controller for 《红藤秘弈》 (PP-OCRv6 + 1920x1080 client coords)")
    parser.add_argument("--state", type=str, default=DEFAULT_STATE_PATH)
    parser.add_argument("--log", type=str, default=DEFAULT_LOG_PATH)
    parser.add_argument("--session", type=str, default=f"rv_{os.getpid()}")
    parser.add_argument("--ocr", type=str, choices=["auto", "ppocr", "winrt"], default="auto")
    parser.add_argument("--no-mcp", action="store_true")
    parser.add_argument("--dry-run", action="store_true")

    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Read current screen, HUD/shop, and recommended plan (zero clicks)")
    sub.add_parser("speed-up", help="Toggle [1.0x] -> [2.0x] if needed")
    sub.add_parser("click-blank", help="Click safe blank spot to dismiss banner/settlement")

    p_oc = sub.add_parser("ocr-click", help="Locate text via OCR and click it safely")
    p_oc.add_argument("text")
    p_oc.add_argument("--allow-retry", action="store_true")
    p_oc.add_argument("--prefer-bottom", action="store_true")

    p_play = sub.add_parser("play-round", help="Play through current round until shop or anomaly")
    p_play.add_argument("--max-actions", type=int, default=12)
    p_play.add_argument("--allow-unverified", action="store_true")

    p_buy = sub.add_parser("shop-buy", help="Buy shop item at slot index 0..3 and update run_state.json")
    p_buy.add_argument("slot", type=int, choices=[0, 1, 2, 3])
    p_buy.add_argument("--skip-update", action="store_true")

    sub.add_parser("shop-refresh", help="Click 「更换(4)」 in shop and re-read items")
    sub.add_parser("shop-next", help="Click 「下一回合」 and dismiss next round-start banner")

    p_auto = sub.add_parser("auto", help="Run multiple rounds with optional whitelisted shop auto-buy")
    p_auto.add_argument("--shop-auto", action="store_true")
    p_auto.add_argument("--allow-unverified", action="store_true")
    p_auto.add_argument("--refresh-budget", type=int, default=0)
    p_auto.add_argument("--max-rounds", type=int, default=8)

    p_camp = sub.add_parser("run-campaign", help="Unattended continuous loop across up to 6 layers x 8 difficulties")
    p_camp.add_argument("--refresh-budget", type=int, default=1)
    p_camp.add_argument("--min-stamina", type=int, default=0, help="0 = ignore stamina (stamina is only for optional extra rewards)")
    p_camp.add_argument("--max-rounds-total", type=int, default=500)
    p_camp.add_argument("--max-layers", type=int, default=6)
    p_camp.add_argument("--keep-stamina", type=int, default=80, help="When auto-claiming 竞秘奖励 on reward/defeat screens, keep at least this much stamina")

    p_st = sub.add_parser("state", help="Inspect or modify run_state.json")
    p_st.add_argument("--reset", action="store_true")
    p_st.add_argument("--set", dest="sets", action="append", default=[])
    p_st.add_argument("--upgrade", dest="upgrades", action="append", default=[])

    args = parser.parse_args()
    cmd = args.cmd or "status"
    state = RunState() if (cmd == "state" and args.reset) else load_state(args.state)

    if cmd == "state":
        _apply_state_kv(state, args.sets)
        for u in args.upgrades:
            hname, vals = u.split("=", 1)
            dr, dc = [int(x) for x in vals.split(",")]
            state.modifiers.upgrade(hname.strip(), dr, dc)
        save_state(state, args.state)
        emit_json(state.to_dict())
        return

    with CuaClient(session=args.session, use_mcp=not args.no_mcp) as client, create_ocr_backend(args.ocr) as ocr:
        client.resolve_window("SilverPalace")
        client.optimize_driver()
        grabber = FastGrabber(client)

        if cmd == "status" or args.dry_run:
            info = inspect_screen(grabber, ocr, state, prefer_mss=False, include_desc=True)
            save_state(state, args.state)
            emit_json(info)
            return

        if cmd == "speed-up":
            res = ensure_speed_up(client, grabber, ocr, state)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "click-blank":
            arr, _ = grabber.grab(prefer_mss=True)
            client.bring_to_front()
            time.sleep(0.1)
            client.batch_clicks([ui_point("blank_continue", arr.shape[0])], delay_ms=0)
            time.sleep(0.45)
            emit_json(inspect_screen(grabber, ocr, state, prefer_mss=True))
            return

        if cmd == "ocr-click":
            emit_json(ocr_click_target(client, grabber, ocr, state, args.text, allow_retry=args.allow_retry, prefer_bottom=args.prefer_bottom))
            return

        if cmd == "shop-buy":
            res = shop_buy_slot(client, grabber, ocr, state, args.slot, skip_update=args.skip_update, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "shop-refresh":
            res = shop_refresh(client, grabber, ocr, state, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "shop-next":
            arr, im = grabber.grab(prefer_mss=True)
            if detect_screen(arr) != "shop":
                emit_json(dump_anomaly(im, "not_on_shop_screen", state, log_path=args.log))
                return
            advance_from_shop(client, grabber, ocr, state)
            info = inspect_screen(grabber, ocr, state, prefer_mss=True)
            save_state(state, args.state)
            emit_json(info)
            return

        if cmd == "play-round":
            res = play_current_round(client, grabber, ocr, state, max_actions=args.max_actions, allow_unverified=args.allow_unverified, log_path=args.log)
            save_state(state, args.state)
            emit_json(res)
            return

        if cmd == "auto":
            reports: List[dict] = []
            for _ in range(args.max_rounds):
                r = play_current_round(client, grabber, ocr, state, allow_unverified=args.allow_unverified, log_path=args.log)
                save_state(state, args.state)
                reports.append(r)
                if r.get("status") != "reached_shop":
                    emit_json({"status": "paused", "rounds_run": len(reports), "last": r})
                    return
                if not args.shop_auto:
                    emit_json({"status": "paused_at_shop", "rounds_run": len(reports), "last": r})
                    return
                sp = auto_shop_phase(client, grabber, ocr, state, refresh_budget=args.refresh_budget, log_path=args.log)
                save_state(state, args.state)
                r["shop_phase"] = sp
                if sp.get("status") == "paused":
                    emit_json({"status": "paused_shop", "rounds_run": len(reports), "detail": sp["detail"]})
                    return
                advance_from_shop(client, grabber, ocr, state)
                save_state(state, args.state)
            emit_json({"status": "max_rounds_reached", "rounds_run": len(reports), "state": state.to_dict()})
            return

        if cmd == "run-campaign":
            res = run_campaign(
                client, grabber, ocr, state,
                refresh_budget=args.refresh_budget,
                min_stamina=args.min_stamina,
                max_rounds_total=args.max_rounds_total,
                max_layers=args.max_layers,
                keep_stamina=args.keep_stamina,
                log_path=args.log,
                state_path=args.state,
            )
            emit_json(res)


if __name__ == "__main__":
    main()

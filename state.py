from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def _new_run_id() -> str:
    return f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

from models import HandTypeStats, ModifierState
from scoring import ITEM_TO_RULE

SCRIPT_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
DEFAULT_STATE_PATH = os.path.join(SCRIPT_DIR, "run_state.json")


@dataclass
class RunState:
    difficulty: str = "II"
    round: int = 1
    round_total: int = 8
    plays_left: int = 4
    discards_left: int = 4
    clues: Optional[int] = None
    deck_seen: List[List[str]] = field(default_factory=list)  # [[rank, suit], ...]
    deck_used: List[List[str]] = field(default_factory=list)  # Multi-copy safe played/discarded cards in current round
    round_targets: Dict[str, int] = field(default_factory=dict)
    modifiers: ModifierState = field(default_factory=ModifierState)
    speed_checked: bool = False
    no_face: bool = False
    deck_mode: str = "standard"  # "standard" (52), "no_face" (03 劳伦 40), "kuladi" (06 库拉蒂 26M+26F)
    round_end_committed: int = 0
    run_id: str = field(default_factory=_new_run_id)
    owned_items: List[Dict[str, Any]] = field(default_factory=list)
    history: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.no_face and self.deck_mode == "standard":
            self.deck_mode = "no_face"
        elif self.deck_mode == "no_face":
            self.no_face = True

    def reset_round(self, new_round: Optional[int] = None, round_total: Optional[int] = None) -> None:
        if new_round is not None:
            self.round = new_round
        if round_total is not None:
            self.round_total = round_total
        self.plays_left = 4
        self.discards_left = 4
        self.deck_seen = []
        self.deck_used = []

    def mark_seen(self, keys: List[Tuple[str, str]]) -> None:
        existing = {(r, s) for r, s in self.deck_seen}
        for r, s in keys:
            if (r, s) not in existing:
                self.deck_seen.append([r, s])
                existing.add((r, s))

    def mark_used(self, keys: List[Tuple[str, str]]) -> None:
        for r, s in keys:
            self.deck_used.append([r, s])

    def log(self, event: str, **data: Any) -> None:
        entry: Dict[str, Any] = {"round": self.round, "event": event}
        entry.update(data)
        self.history.append(entry)
        if len(self.history) > 80:
            self.history = self.history[-80:]

    def apply_purchase(
        self,
        name: str,
        kind: str,
        upgrade: Optional[Tuple[str, int, int]] = None,
        edition_cred: int = 0,
        edition_rumor: int = 0,
        edition_euphoria: bool = False,
        insider_cap_bonus: int = 0,
        price: Optional[int] = None,
        desc: str = "",
    ) -> None:
        m = self.modifiers
        if kind == "insider" or name == "白银生长":
            # 白银生长 occupies an insider slot and carries editions (恐惧/愉悦/狂热); verified live 19:32 & 19:51.
            if insider_cap_bonus:
                m.insider_cap = min(10, m.insider_cap + insider_cap_bonus)
            m.insider_count = min(m.insider_cap, m.insider_count + 1)
            if name == "白银生长":
                m.silver_growth += 1
            elif name == "血亲之冠":
                m.bloodline_crown = True
            elif name == "孪生之冠":
                # Verified live 2026-12-20: +50 rumor on pair-type hands applies, but the 愉悦
                # "可信度×1.5" is NOT a global cred multiplier (成对 460 vs 690 expected, 同族 1341 vs 2011).
                m.twin_crown = True
            elif name == "默契之冠":
                m.tacit_crown = True
            elif name == "承继之冠":
                m.inherit_crown = True
            elif name == "同谋":
                m.conspirator = True
            elif name == "互斥集":
                m.mutual_exclusion = True
            rid = ITEM_TO_RULE.get(name)
            if rid:
                m.owned_rules[rid] = m.owned_rules.get(rid, 0) + 1
                if rid == "gu_xing_crown":
                    # Verbatim card text: "当前可信度+5" initial value per copy.
                    m.rule_stacks["gu_xing_crown"] = int(m.rule_stacks.get("gu_xing_crown", 0)) + 5
            if edition_cred:
                m.extra_cred_flat += edition_cred
            if edition_rumor:
                m.extra_rumor_flat += edition_rumor
            if edition_euphoria:
                m.euphoria_count += 1
            m.insider_slots.append({
                "name": name,
                "rule": rid,
                "edition_rumor": int(edition_rumor or 0),
                "edition_cred": int(edition_cred or 0),
                "edition_euphoria": bool(edition_euphoria),
            })
            self.owned_items.append({
                "name": name,
                "kind": "insider",
                "price": price,
                "rule": rid,
                "edition_cred": edition_cred,
                "edition_rumor": edition_rumor,
                "edition_euphoria": edition_euphoria,
                "insider_cap_bonus": insider_cap_bonus,
                "desc": desc[:120] if desc else "",
            })
        elif kind == "lager" and upgrade is not None:
            hname, dr, dc = upgrade
            if hname in m.hand_levels:
                m.upgrade(hname, dr, dc)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RunState":
        md = d.get("modifiers") or {}
        hl_raw = md.get("hand_levels") or {}
        default_hl = ModifierState().hand_levels
        hand_levels: Dict[str, HandTypeStats] = {}
        for k, def_st in default_hl.items():
            if k in hl_raw and isinstance(hl_raw[k], dict):
                v = hl_raw[k]
                hand_levels[k] = HandTypeStats(
                    name=v.get("name", k),
                    base_rumor=int(v.get("base_rumor", def_st.base_rumor)),
                    base_cred=int(v.get("base_cred", def_st.base_cred)),
                    level=int(v.get("level", def_st.level)),
                    verified=bool(v.get("verified", def_st.verified)),
                )
            else:
                hand_levels[k] = def_st
        mods = ModifierState(
            bloodline_crown=bool(md.get("bloodline_crown", False)),
            twin_crown=bool(md.get("twin_crown", False)),
            tacit_crown=bool(md.get("tacit_crown", False)),
            inherit_crown=bool(md.get("inherit_crown", False)),
            conspirator=bool(md.get("conspirator", False)),
            mutual_exclusion=bool(md.get("mutual_exclusion", False)),
            silver_growth=int(md.get("silver_growth", 0)),
            insider_count=int(md.get("insider_count", 0)),
            insider_cap=int(md.get("insider_cap", 5)),
            global_euphoria=bool(md.get("global_euphoria", False)),
            euphoria_count=int(md.get("euphoria_count", 0)),
            extra_rumor_flat=int(md.get("extra_rumor_flat", 0)),
            extra_cred_flat=int(md.get("extra_cred_flat", 0)),
            owned_rules={str(k): int(v) for k, v in (md.get("owned_rules") or {}).items()},
            rule_stacks={str(k): int(v) for k, v in (md.get("rule_stacks") or {}).items()},
            insider_slots=[dict(x) for x in (md.get("insider_slots") or []) if isinstance(x, dict)],
            hand_levels=hand_levels,
        )
        no_face_flag = bool(d.get("no_face", False))
        raw_dm = str(d.get("deck_mode") or ("no_face" if no_face_flag else "standard"))
        return cls(
            difficulty=str(d.get("difficulty", "II")),
            round=int(d.get("round", 1)),
            round_total=int(d.get("round_total", 8)),
            plays_left=int(d.get("plays_left", 4)),
            discards_left=int(d.get("discards_left", 4)),
            clues=d.get("clues"),
            deck_seen=[list(x) for x in d.get("deck_seen", [])],
            deck_used=[list(x) for x in d.get("deck_used", [])],
            round_targets={str(k): int(v) for k, v in (d.get("round_targets") or {}).items()},
            modifiers=mods,
            speed_checked=bool(d.get("speed_checked", False)),
            no_face=(no_face_flag or raw_dm == "no_face"),
            deck_mode=raw_dm,
            round_end_committed=int(d.get("round_end_committed", 0)),
            run_id=str(d.get("run_id") or _new_run_id()),
            owned_items=list(d.get("owned_items") or []),
            history=list(d.get("history") or []),
        )


def load_state(path: str = DEFAULT_STATE_PATH) -> RunState:
    if not os.path.exists(path):
        return RunState()
    with open(path, "r", encoding="utf-8") as f:
        return RunState.from_dict(json.load(f))


def save_state(state: RunState, path: str = DEFAULT_STATE_PATH) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state.to_dict(), f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

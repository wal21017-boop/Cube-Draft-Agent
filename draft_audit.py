"""Integrity and quality report for a stateful four-player cube draft."""
from __future__ import annotations
import argparse, json
from pathlib import Path
from pack_draft import BASIC_LANDS, card_obj, validate_state

def build_report(state_path):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    errors = validate_state(state); picked = {i: [] for i in range(1, state["players"] + 1)}; late = {}
    for entry in state.get("history", []):
        for item in entry.get("picks", []):
            seat, name = item["seat"], item["pick"]; picked[seat].append(name)
            if entry.get("pick", 0) >= max(1, state["pack_size"] - 2): late[name] = late.get(name, 0) + 1
    seats = []
    for seat, names in picked.items():
        pool = [card_obj(x) for x in state.get("pools", [])[seat - 1]]
        seats.append({"seat": seat, "picked_count": len(names), "unique_picks": len(set(names)), "duplicate_picks": sorted(n for n in set(names) if names.count(n) > 1), "colors": {c: sum(c in card.colors for card in pool) for c in "WUBRG"}, "lands": sum(c.is_land for c in pool), "cards": names})
    decks = []
    for deck in state.get("decks", []):
        main = deck.get("mainboard", []); names = [c.get("name", c) if isinstance(c, dict) else c for c in main]
        nonbasic = [n for n in names if n not in BASIC_LANDS]
        identity = sorted({color for c in main if isinstance(c, dict) and "land" not in str(c.get("type_line", "")).lower() for color in str(c.get("colors", ""))})
        decks.append({"seat": deck.get("seat"), "mainboard_count": len(names), "unique_mainboard_count_including_basics": len(set(names)), "color_identity": identity, "color_count": len(identity), "land_count": sum("land" in str(c.get("type_line", "")).lower() for c in main if isinstance(c, dict)), "duplicate_nonbasic_cards": sorted(n for n in set(nonbasic) if nonbasic.count(n) > 1), "repeated_basic_lands": {n: names.count(n) for n in BASIC_LANDS if names.count(n) > 1}, "source": deck.get("source")})
    return {"state": state_path, "valid": not errors, "errors": errors, "settings": {k: state.get(k) for k in ("players", "packs", "pack_size", "finished")}, "history_entries": len(state.get("history", [])), "pass_directions": {d: sum(1 for x in state.get("history", []) if x.get("direction") == d) for d in ("left", "right")}, "fallback_picks": sum(x.get("fallback_count", 0) for x in state.get("history", [])), "seats": seats, "seat_plans": state.get("seat_plans", []), "most_late_picked": sorted(late.items(), key=lambda x: (-x[1], x[0]))[:25], "decks": decks}

def main():
    p = argparse.ArgumentParser(); p.add_argument("--state", default="draft_state.json"); p.add_argument("--out", default="draft_audit.json"); a = p.parse_args()
    report = build_report(a.state); Path(a.out).write_text(json.dumps(report, indent=2), encoding="utf-8"); print(json.dumps(report, indent=2)); print(f"Wrote {a.out}")

if __name__ == "__main__": main()

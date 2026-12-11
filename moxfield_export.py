"""Create Moxfield paste/import text from draft_state.json."""
from __future__ import annotations
import argparse, json
from collections import Counter
from pathlib import Path

def write_export(state_path, output_path, seat=1):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    deck = next((d for d in state.get("decks", []) if d.get("seat") == seat), None)
    if not deck: raise ValueError("No deck found. Run pack-build first.")
    def name_of(card): return card.get("name", "") if isinstance(card, dict) else str(card)
    basics = {"Plains", "Island", "Swamp", "Mountain", "Forest"}
    def deck_lines(cards):
        names = [name_of(card) for card in cards]
        counts = Counter(names)
        lines = []
        for name in dict.fromkeys(names):
            quantity = counts[name] if name in basics else 1
            lines.append(f"{quantity} {name}")
        return lines
    lines = [f"// Cube Draft Lab - Seat {seat}", "// Mainboard"]
    lines += deck_lines(deck["mainboard"])
    lines += ["", "// Sideboard"]
    lines += deck_lines(deck["sideboard"])
    Path(output_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote Moxfield import text to {output_path}")

def main():
    p = argparse.ArgumentParser(); p.add_argument("--state", default="draft_state.json"); p.add_argument("--seat", type=int, default=1); p.add_argument("--out", default="moxfield_deck.txt")
    a = p.parse_args(); write_export(a.state, a.out, a.seat)
if __name__ == "__main__": main()

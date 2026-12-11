#!/usr/bin/env python3
"""Cube Draft Lab: dependency-free local draft simulator and web UI.

Input formats: Cube Cobra JSON (best effort), Cube Cobra CSV, or a simple CSV
with a `name` column. Card text can be enriched from Scryfall when enabled.
"""
from __future__ import annotations
import argparse, csv, io, json, random, re, threading
from itertools import combinations
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

ARCHETYPES = {
    "Esper Control": "WUB", "Grixis Artifacts": "UBR", "Jund Midrange": "BRG",
    "Jeskai Spellslinger": "WUR", "Bant Blink": "WUG", "Mardu Aggro": "WBR",
    "Abzan Sacrifice": "WBG", "Naya Big Creatures": "WRG", "Sultai Theft": "UBG",
    "Temur Effective Chaos": "URG",
}
BASIC_LANDS = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}
POST_DRAFT_LANDS = {
    "shock": {"Hallowed Fountain": "WU", "Watery Grave": "UB", "Blood Crypt": "BR", "Stomping Ground": "RG", "Temple Garden": "WG", "Godless Shrine": "WB", "Steam Vents": "UR", "Breeding Pool": "UG", "Sacred Foundry": "WR", "Overgrown Tomb": "BG"},
    "fetch": {"Flooded Strand": "WU", "Polluted Delta": "UB", "Bloodstained Mire": "BR", "Wooded Foothills": "RG", "Windswept Heath": "WG", "Marsh Flats": "WB", "Scalding Tarn": "UR", "Misty Rainforest": "UG", "Arid Mesa": "WR", "Verdant Catacombs": "BG"},
    "surveil": {"Meticulous Archive": "WU", "Undercity Sewers": "UB", "Raucous Theater": "BR", "Commercial District": "RG", "Lush Portico": "WG", "Shadowy Backstreet": "WB", "Thundering Falls": "UR", "Hedge Maze": "UG", "Elegant Parlor": "WR", "Underground Mortuary": "BG"},
    "triome": {"Raffine's Tower": "WUB", "Xander's Lounge": "UBR", "Ziatora's Proving Ground": "BRG", "Jetmir's Garden": "WRG", "Indatha Triome": "WBG", "Ketria Triome": "URG", "Savai Triome": "WBR", "Zagoth Triome": "UBG", "Raugrin Triome": "WUR", "Spara's Headquarters": "WUG"},
}
KEYWORDS = {
    "Control": ["draw", "counter", "destroy", "exile", "removal", "flash"],
    "Artifacts": ["artifact", "equipment", "construct"],
    "Midrange": ["creature", "fight", "value", "enters the battlefield"],
    "Spellslinger": ["instant", "sorcery", "cast", "noncreature"],
    "Blink": ["exile", "return", "enters the battlefield", "flicker"],
    "Aggro": ["haste", "attack", "power", "cheap"],
    "Sacrifice": ["sacrifice", "dies", "graveyard"],
    "Big Creatures": ["trample", "power", "mana value", "creature"],
    "Theft": ["gain control", "opponent's", "steal", "exile"],
    "Effective Chaos": ["cascade", "random", "polymorph", "reveal"],
}

@dataclass
class Card:
    name: str
    mana_cost: str = ""
    cmc: float = 0
    colors: str = ""
    type_line: str = ""
    oracle_text: str = ""
    set_code: str = ""

    @property
    def is_land(self):
        return "land" in self.type_line.lower() or self.cmc == 0 and "land" in self.name.lower()

    @property
    def text(self):
        return f"{self.type_line} {self.oracle_text}".lower()

def card_from_dict(x):
    # Accept Scryfall/JSON keys and CubeCobra CSV headers (Name, CMC, Type, Color, Set).
    v = {str(k).strip().lower().replace(" ", "_"): value for k, value in x.items()}
    colors = v.get("colors", v.get("color", ""))
    if isinstance(colors, list): colors = "".join(colors)
    return Card(str(v.get("name", "")).strip(), v.get("mana_cost", ""),
                float(v.get("cmc", v.get("mana_value", 0)) or 0), str(colors or ""),
                v.get("type_line", v.get("type", "")), v.get("oracle_text", v.get("text", "")), v.get("set", ""))

def load_cards(source, enrich=False):
    # PowerShell users sometimes paste an escaped-looking URL as https\://.
    source = str(source).replace("\\://", "://")
    if str(source).startswith("http") and "cubecobra.com" in str(source):
        m = re.search(r"cube/list/([0-9a-f-]+)", str(source), re.I)
        if m: source = f"https://cubecobra.com/cube/api/cube/{m.group(1)}"
    source_path = Path(source)
    raw = source_path.read_text(encoding="utf-8-sig") if source_path.exists() else None
    if raw is not None:
        if Path(source).suffix.lower() == ".csv":
            # CubeCobra exports may be comma-separated or tab-separated.
            delimiter = "\t" if "\t" in raw.splitlines()[0] else ","
            rows = list(csv.DictReader(io.StringIO(raw), delimiter=delimiter))
            cards = [card_from_dict(r) for r in rows]
        else:
            obj = json.loads(raw)
            rows = obj.get("cards", obj.get("mainboard", obj)) if isinstance(obj, dict) else obj
            if isinstance(rows, dict): rows = list(rows.values())
            cards = [card_from_dict(r if isinstance(r, dict) else {"name": r}) for r in rows]
    else:
        req = Request(source, headers={"User-Agent": "CubeDraftLab/1.0"})
        response = urlopen(req, timeout=20)
        payload = response.read().decode("utf-8-sig", errors="replace")
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValueError("CubeCobra did not return JSON. Export the cube as CSV and pass the CSV file path instead.") from exc
        rows = data.get("cards", data.get("mainboard", data))
        if isinstance(rows, dict): rows = list(rows.values())
        cards = [card_from_dict(r if isinstance(r, dict) else {"name": r}) for r in rows]
    cards = [c for c in cards if c.name]
    # Cube Cobra exports often contain duplicate rows; drafting is singleton here.
    unique = {}
    for c in cards: unique.setdefault(c.name.lower(), c)
    cards = list(unique.values())
    if enrich:
        cards = enrich_scryfall(cards)
    return cards

def enrich_scryfall(cards):
    out = []
    for c in cards:
        try:
            q = json.dumps({"exact": c.name}).encode()
            data = json.loads(urlopen(Request("https://api.scryfall.com/cards/named", data=q,
                headers={"Content-Type": "application/json", "User-Agent": "CubeDraftLab/1.0"}), timeout=10).read())
            out.append(card_from_dict(data))
        except Exception: out.append(c)
    return out

def color_fit(card, colors):
    return sum(1 for c in card.colors if c in colors) - max(0, len(set(card.colors)) - len(set(colors))) * 2

def archetype_score(card, name, pool):
    colors = ARCHETYPES[name]
    overlap = {k: v for k, v in KEYWORDS.items() if k in name}
    score = 1.0 + color_fit(card, colors) * 1.4
    if card.is_land: score += 1.5
    for words in overlap.values(): score += sum(card.text.count(w) for w in words) * 0.7
    score += max(0, 3.5 - abs(card.cmc - (2.5 if "Aggro" in name else 3.5))) * .15
    score += random.random() * 1.7
    return score

def simulate_draft(cards, players=8, packs=3, pack_size=15, seed=None, ai=False, model=None):
    if seed is not None: random.seed(seed)
    needed = players * packs * pack_size
    if len(cards) < needed: raise ValueError(f"Need {needed} unique cards, but only have {len(cards)}")
    pool = cards[:]; random.shuffle(pool)
    names = list(ARCHETYPES)
    coordinator = None
    if ai:
        from ai_agents import AgentCoordinator, DraftAgent
        coordinator = AgentCoordinator(model)
    decks = [[] for _ in range(players)]
    pick_log = Counter(); last_pick = Counter()
    ai_fallbacks = 0
    pos = 0
    for pack_no in range(packs):
        active = [[pool[pos + i * pack_size + j] for j in range(pack_size)] for i in range(players)]
        pos += players * pack_size
        for pick_no in range(pack_size):
            for p in range(players):
                if not active[p]: continue
                archetype = names[p % len(names)]
                if coordinator:
                    coordinator.draft = DraftAgent(coordinator.provider, archetype)
                    try:
                        choice, _agent_trace = coordinator.draft.choose(active[p], decks[p])
                    except Exception:
                        # A rate limit or transient provider failure should not lose the draft.
                        choice = max(active[p], key=lambda c: archetype_score(c, archetype, decks[p]))
                        ai_fallbacks += 1
                else:
                    choice = max(active[p], key=lambda c: archetype_score(c, archetype, decks[p]))
                active[p].remove(choice); decks[p].append(choice); pick_log[choice.name] += 1
            # Odd draft rounds pass left, even rounds pass right.
            left = (pack_no % 2 == 0)
            outgoing = [list(x) for x in active]
            for p in range(players):
                target = (p + (1 if left else -1)) % players
                active[target] = outgoing[p]
        # Any impossible leftovers are still recorded as late picks.
        for row in active:
            for c in row: last_pick[c.name] += 1
    return decks, {"pick_counts": dict(pick_log), "late_cards": dict(last_pick), "ai_fallback_picks": ai_fallbacks}

def choose_deck_colors(spells, minimum=18):
    """Prefer the smallest supported color identity for a functional deck."""
    color_options = "WUBRG"
    for width in (3, 2, 4, 5):
        candidates = []
        for combo in combinations(color_options, width):
            colors = set(combo)
            playable = [c for c in spells if not c.colors or set(c.colors).issubset(colors)]
            score = (len(playable), sum(1 for c in playable if c.colors and set(c.colors).issubset(colors)), -sum(abs(c.cmc - 2.8) for c in playable[:23]))
            candidates.append((score, combo))
        best_score, best_combo = max(candidates)
        if best_score[0] >= min(minimum, len(spells)) or width == 5:
            return set(best_combo)
    return set(color_options)

def deck_identity_colors(cards):
    return set(color for card in cards if not card.is_land for color in card.colors)

def build_deck(pool):
    lands = [c for c in pool if c.is_land]
    spells = [c for c in pool if not c.is_land]
    colors = choose_deck_colors(spells)
    on_color = [c for c in spells if not c.colors or set(c.colors).issubset(colors)]
    off_color = [c for c in spells if c not in on_color]
    on_color.sort(key=lambda c: (abs(c.cmc - 2.8), random.random()))
    off_color.sort(key=lambda c: (abs(c.cmc - 2.8), random.random()))
    curve_spells = on_color[:21]
    finishers = sorted((c for c in on_color if c.cmc >= 6 and c not in curve_spells), key=lambda c: (-c.cmc, random.random()))[:2]
    spells = (curve_spells + finishers + off_color)[:23]
    lands = sorted(lands, key=lambda c: (abs(c.cmc - 0), random.random()))[:18]
    chosen = spells + lands[:max(15, min(18, 40 - len(spells)))]
    # Basic lands are added after drafting when the cube pool does not contain enough lands.
    land_count = sum(c.is_land for c in chosen)
    preferred = Counter(c for card in spells for c in card.colors if c in colors)
    basic_names = sorted(BASIC_LANDS, key=lambda name: (BASIC_LANDS[name] not in colors, -preferred[BASIC_LANDS[name]], random.random()))
    basic_names = [name for name in basic_names if BASIC_LANDS[name] in colors] or ["Plains", "Island", "Swamp", "Mountain", "Forest"]
    while len(chosen) < 40:
        name = basic_names[(len(chosen) - len(spells)) % len(basic_names)]
        chosen.append(Card(name, "", 0, BASIC_LANDS[name], f"Basic Land — {name}", ""))
    chosen = chosen[:40]
    return chosen, [c for c in pool if c.name not in {x.name for x in chosen}]

def analyze(decks, log):
    archetype = {"Esper Control": [], "Grixis Artifacts": [], "Jund Midrange": [], "Jeskai Spellslinger": [], "Bant Blink": [], "Mardu Aggro": [], "Abzan Sacrifice": [], "Naya Big Creatures": [], "Sultai Theft": [], "Temur Effective Chaos": []}
    for d in decks:
        best = max(archetype, key=lambda a: sum(archetype_score(c, a, d) for c in d))
        archetype[best].append(d)
    viability = {a: len(v) for a, v in archetype.items()}
    late = sorted(log["late_cards"].items(), key=lambda x: -x[1])
    strengths = {}
    for a, rows in archetype.items():
        strengths[a] = sum(sum(archetype_score(c, a, d) for c in d) / max(1, len(d)) for d in rows) / max(1, len(rows))
    # A lightweight matchup proxy: compare deck/archetype fit, then add bounded noise.
    wins = Counter(); games = Counter()
    for i, d in enumerate(decks):
        ai = max(ARCHETYPES, key=lambda a: sum(archetype_score(c, a, d) for c in d))
        for j, e in enumerate(decks):
            if i >= j: continue
            aj = max(ARCHETYPES, key=lambda a: sum(archetype_score(c, a, e) for c in e))
            for _ in range(20):
                pi = max(.15, min(.85, .5 + (strengths[ai] - strengths[aj]) / 30 + random.uniform(-.08, .08)))
                games[ai] += 1; games[aj] += 1
                if random.random() < pi: wins[ai] += 1
                else: wins[aj] += 1
    win_rates = {a: round(wins[a] / games[a], 3) if games[a] else None for a in ARCHETYPES}
    return {"archetype_representation": viability, "archetype_win_rates": win_rates,
            "most_late_picked": late[:20],
            "mana": [{"deck": i + 1, "lands": sum(c.is_land for c in d), "spells": sum(not c.is_land for c in d)} for i, d in enumerate(decks)]}

def run(source, **opts):
    cards = load_cards(source, enrich=opts.get("enrich", False))
    decks, log = simulate_draft(cards, opts["players"], opts["packs"], opts["pack_size"], opts.get("seed"), opts.get("ai", False), opts.get("model"))
    deck_agent = None
    if opts.get("ai"):
        from ai_agents import AgentCoordinator
        deck_agent = AgentCoordinator(opts.get("model")).deck
    result = []
    for i, pool in enumerate(decks):
        if deck_agent:
            archetype = list(ARCHETYPES)[i % len(ARCHETYPES)]
            try: main, side, _deck_trace = deck_agent.build(pool, archetype)
            except (ValueError, RuntimeError): main, side = build_deck(pool)
        else:
            main, side = build_deck(pool)
        result.append({"player": i + 1, "mainboard": [asdict(c) for c in main], "sideboard": [asdict(c) for c in side]})
    output = {"settings": {k: opts[k] for k in ("players", "packs", "pack_size")}, "decks": result, "analysis": analyze(decks, log)}
    output["draft_log"] = log
    return output

HTML = '''<!doctype html><meta name="viewport" content="width=device-width"><title>Cube Draft Lab</title>
<style>body{font:16px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem}input,button{padding:.5rem;margin:.25rem}pre{white-space:pre-wrap;background:#f4f4f4;padding:1rem}</style>
<h1>Cube Draft Lab</h1><p>Upload a Cube Cobra CSV/JSON export or provide a URL.</p>
<form method="post" enctype="multipart/form-data"><input type="file" name="cube"><input name="url" placeholder="CubeCobra or JSON URL" size="45"><br>
Players <input name="players" type="number" value="8" min="2"> Packs <input name="packs" type="number" value="3" min="1"> Cards/pack <input name="pack_size" type="number" value="15" min="1"><button>Simulate</button></form><div id="out">{{OUT}}</div>'''

class Handler(BaseHTTPRequestHandler):
    def do_GET(self): self.send(200, HTML.replace("{{OUT}}", "<p>Ready.</p>"))
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(length)
        # Multipart parsing is intentionally avoided: the fallback is a temporary file supplied by CLI.
        qs = parse_qs(body.decode(errors="ignore"))
        self.send(200, HTML.replace("{{OUT}}", "<p>For uploads, use the CLI: python cube_draft_lab.py run export.csv</p>"))
    def send(self, code, text):
        data = text.encode(); self.send_response(code); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

def main():
    ap = argparse.ArgumentParser(); sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run"); r.add_argument("source"); r.add_argument("--players", type=int, default=8); r.add_argument("--packs", type=int, default=3); r.add_argument("--pack-size", type=int, default=15); r.add_argument("--seed", type=int); r.add_argument("--enrich", action="store_true"); r.add_argument("--ai", action="store_true"); r.add_argument("--model"); r.add_argument("--out", default="draft_result.json")
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=8765)
    h = sub.add_parser("human"); h.add_argument("source"); h.add_argument("--players", type=int, default=8); h.add_argument("--packs", type=int, default=3); h.add_argument("--pack-size", type=int, default=15); h.add_argument("--port", type=int, default=8765); h.add_argument("--model")
    ps = sub.add_parser("pack-start"); ps.add_argument("source"); ps.add_argument("--state", default="draft_state.json"); ps.add_argument("--players", type=int, default=6); ps.add_argument("--packs", type=int, default=3); ps.add_argument("--pack-size", type=int, default=15); ps.add_argument("--seed", type=int)
    pst = sub.add_parser("pack-step"); pst.add_argument("--state", default="draft_state.json"); pst.add_argument("--model"); pst.add_argument("--allow-fallback", action="store_true")
    pr = sub.add_parser("pack-run"); pr.add_argument("--state", default="draft_state.json"); pr.add_argument("--model"); pr.add_argument("--allow-fallback", action="store_true"); pr.add_argument("--audit-out", default="draft_audit.json")
    pf = sub.add_parser("pack-full"); pf.add_argument("source"); pf.add_argument("--state", default="draft_state.json"); pf.add_argument("--players", type=int, default=6); pf.add_argument("--packs", type=int, default=3); pf.add_argument("--pack-size", type=int, default=15); pf.add_argument("--seed", type=int); pf.add_argument("--model"); pf.add_argument("--allow-fallback", action="store_true"); pf.add_argument("--audit-out", default="draft_audit.json"); pf.add_argument("--feedback-out", default="draft_feedback.md"); pf.add_argument("--summary-out", default="draft_feedback_summary.txt"); pf.add_argument("--context-out", default="draft_context_skill.md"); pf.add_argument("--deck-review-out", default="deck_review.md")
    pa = sub.add_parser("pack-audit"); pa.add_argument("--state", default="draft_state.json"); pa.add_argument("--out", default="draft_audit.json")
    pb = sub.add_parser("pack-build"); pb.add_argument("--state", default="draft_state.json"); pb.add_argument("--model")
    me = sub.add_parser("moxfield-export"); me.add_argument("--state", default="draft_state.json"); me.add_argument("--seat", type=int, default=1); me.add_argument("--out", default="moxfield_deck.txt")
    pp = sub.add_parser("pack-pool"); pp.add_argument("--state", default="draft_state.json"); pp.add_argument("--seat", type=int, default=1)
    a = ap.parse_args()
    if a.cmd == "serve": ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
    elif a.cmd == "human":
        from human_draft import run_human
        run_human(a.source, players=a.players, packs=a.packs, pack_size=a.pack_size, port=a.port, model=a.model)
    elif a.cmd == "pack-start":
        from pack_draft import start
        state = start(a.source, a.state, a.players, a.packs, a.pack_size, a.seed)
        print(f"Started {a.players}-player draft in {a.state}; call pack-step repeatedly.")
    elif a.cmd == "pack-step":
        from pack_draft import step
        try:
            state = step(a.state, a.model, a.allow_fallback)
        except RuntimeError as exc:
            from pack_draft import get_current_choices
            print(str(exc)); print(json.dumps(get_current_choices(a.state), indent=2)); return
        last = state["history"][-1] if state["history"] else None
        print(json.dumps({"pack": last["pack"] if last else 1, "pick": last["pick"] if last else 0, "finished": state["finished"], "active_pack_sizes": [len(x) for x in state["active_packs"]], "last": last}, indent=2))
    elif a.cmd == "pack-run":
        from pack_draft import run
        from draft_audit import build_report
        try:
            state = run(a.state, a.model, a.allow_fallback)
        except RuntimeError as exc:
            from pack_draft import get_current_choices
            print(str(exc)); print(json.dumps(get_current_choices(a.state), indent=2)); return
        Path(a.state).write_text(json.dumps(state, indent=2), encoding="utf-8")
        Path(a.audit_out).write_text(json.dumps(build_report(a.state), indent=2), encoding="utf-8")
        print(f"Completed draft in {a.state}")
        print(f"Wrote draft audit to {a.audit_out}")
    elif a.cmd == "pack-full":
        from pack_draft import start, run as run_draft, build_all
        from draft_audit import build_report
        from draft_feedback import review_state, render_feedback, write_context_skill
        from deck_review import run as run_deck_review
        start(a.source, a.state, a.players, a.packs, a.pack_size, a.seed)
        state = run_draft(a.state, a.model, a.allow_fallback, generate_context_skill=False)
        Path(a.state).write_text(json.dumps(state, indent=2), encoding="utf-8")
        Path(a.audit_out).write_text(json.dumps(build_report(a.state), indent=2), encoding="utf-8")
        state = build_all(a.state, a.model)
        deck_paths = [str(Path(a.state).with_name(f"deck{seat}.txt")) for seat in range(1, state["players"] + 1)]
        run_deck_review(deck_paths, a.source, a.model, a.deck_review_out)
        feedback = review_state(state, a.model)
        Path(a.feedback_out).write_text(render_feedback(feedback), encoding="utf-8")
        write_context_skill(state, a.model, a.context_out, feedback, a.summary_out)
        print(f"Completed draft, deck build, and final feedback in {a.state}")
        print(f"Wrote {a.audit_out}, deck1.txt through deck{state['players']}.txt, {a.deck_review_out}, {a.feedback_out}, {a.summary_out}, and {a.context_out}")
    elif a.cmd == "pack-audit":
        from draft_audit import build_report
        report = build_report(a.state); Path(a.out).write_text(json.dumps(report, indent=2), encoding="utf-8"); print(json.dumps(report, indent=2)); print(f"Wrote {a.out}")
    elif a.cmd == "pack-build":
        from pack_draft import build_all
        state = build_all(a.state, a.model)
        print(f"Built decks for all players in {a.state}")
        print("Wrote deck1.txt through deck4.txt beside the state file")
    elif a.cmd == "moxfield-export":
        from moxfield_export import write_export
        write_export(a.state, a.out, a.seat)
    elif a.cmd == "pack-pool":
        from pack_draft import get_drafted_pool
        print(json.dumps(get_drafted_pool(a.state, a.seat), indent=2))
    elif a.cmd == "run": Path(a.out).write_text(json.dumps(run(a.source, players=a.players, packs=a.packs, pack_size=a.pack_size, seed=a.seed, enrich=a.enrich, ai=a.ai, model=a.model), indent=2), encoding="utf-8"); print(f"Wrote {a.out}")
    else: ap.print_help()
if __name__ == "__main__": main()

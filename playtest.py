"""Two-agent hidden-hand playtest harness with a referee call after every action.

This is an incremental engine scaffold: it owns state transitions and exposes
only a player's private hand to that player's agent. The referee sees the full
state plus retrieved Comprehensive Rules excerpts.
"""
from __future__ import annotations
import argparse, json, random, uuid
from pathlib import Path
from cube_draft_lab import Card
from ai_agents import OpenAIProvider, RefereeAgent, card_json
from rules_index import RulesIndex

def card_obj(x):
    return Card(x.get("name", ""), x.get("mana_cost", ""), float(x.get("cmc", x.get("mana_value", 0)) or 0), x.get("colors", ""), x.get("type_line", ""), x.get("oracle_text", ""), x.get("set_code", ""))

def load_decks(state_path):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    decks = state.get("decks", [])
    if len(decks) < 2: raise ValueError("The state file must contain at least two generated decks")
    return [[card_obj(c) for c in decks[i]["mainboard"]] for i in range(2)]

def public_state(game, viewer):
    return {"turn": game["turn"], "active_player": game["active_player"], "phase": game["phase"],
            "players": [{"life": p["life"], "hand_count": len(p["hand"]), "library_count": len(p["library"]),
                         "battlefield": [card_json(c) for c in p["battlefield"]], "graveyard": [card_json(c) for c in p["graveyard"]]}
                        for p in game["players"]], "viewer": viewer + 1}

def private_state(game, viewer):
    view = public_state(game, viewer)
    view["your_hand"] = [card_json(c) for c in game["players"][viewer]["hand"]]
    return view

def summarize_action(action):
    return {"type": action.get("type"), "card_name": action.get("card_name"), "target": action.get("target"), "amount": action.get("amount")}

def legal_action(game, player, action):
    p = game["players"][player]
    kind = action.get("type")
    if game["active_player"] != player: return False, "It is not this player's turn"
    if kind == "pass": return True, ""
    if kind == "play_land":
        if game["land_played"]: return False, "A land has already been played this turn"
        if not any(c.name == action.get("card_name") and c.is_land for c in p["hand"]): return False, "That land is not in the player's hand"
        return True, ""
    if kind == "cast":
        card = next((c for c in p["hand"] if c.name == action.get("card_name")), None)
        if not card: return False, "That card is not in the player's hand"
        if card.is_land: return False, "Lands use play_land, not cast"
        if card.cmc > game["mana"]: return False, "Insufficient available mana"
        return True, ""
    if kind == "attack":
        if not p["battlefield"]: return False, "No creatures available to attack"
        return True, ""
    return False, "Unknown action type"

def apply_action(game, player, action):
    p = game["players"][player]; kind = action["type"]
    if kind == "play_land":
        card = next(c for c in p["hand"] if c.name == action["card_name"]); p["hand"].remove(card); p["battlefield"].append(card); game["land_played"] = True; game["mana"] += 1
    elif kind == "cast":
        card = next(c for c in p["hand"] if c.name == action["card_name"]); p["hand"].remove(card); game["mana"] -= int(card.cmc); p["battlefield"].append(card)
    elif kind == "attack":
        opponent = game["players"][1 - player]; damage = sum(max(0, int(c.cmc) or 1) for c in p["battlefield"]); opponent["life"] -= damage
    elif kind == "pass":
        game["active_player"] = 1 - player; game["turn"] += 1; game["land_played"] = False; game["mana"] = sum(1 for c in p["battlefield"] if c.is_land)
        for q in game["players"]:
            if q["library"]: q["hand"].append(q["library"].pop())

def run(state_path, rules_pdf, model=None, max_turns=20, seed=None, output="playtest_result.json", max_actions=200):
    if seed is not None: random.seed(seed)
    decks = load_decks(state_path); players = []
    for deck in decks:
        library = deck.copy(); random.shuffle(library); players.append({"life": 20, "library": library, "hand": [library.pop() for _ in range(min(7, len(library)))], "battlefield": [], "graveyard": []})
    game = {"game_id": str(uuid.uuid4()), "turn": 1, "active_player": 0, "phase": "main", "mana": 0, "land_played": False, "players": players}
    provider = OpenAIProvider(model); referee = RefereeAgent(provider); rules = RulesIndex(rules_pdf); log = []
    primer = Path("agent_play_primer.md").read_text(encoding="utf-8") if Path("agent_play_primer.md").exists() else ""
    for _ in range(max_actions):
        if game["turn"] > max_turns: break
        player = game["active_player"]
        prompt = {"private_state": private_state(game, player), "instruction": "Choose one action. Return JSON only with type and optional card_name. Allowed types: play_land, cast, attack, pass."}
        action = provider.ask("You are a Magic playtest player. Your opponent's hand is hidden. Choose only from your own hand and public information. After a non-pass action, you retain priority and may take another action during the same turn. Follow this primer:\n" + primer, json.dumps(prompt))
        before = public_state(game, player)
        valid, reason = legal_action(game, player, action)
        card_for_action = next((c for c in game["players"][player]["hand"] if c.name == action.get("card_name")), None)
        face_hint = " modal double-faced card land face" if card_for_action and card_for_action.is_land else ""
        rule_context = rules.search(action.get("type", "") + " " + str(action.get("card_name", "")) + face_hint, limit=5)
        referee_state = {"turn": game["turn"], "active_player": game["active_player"], "phase": game["phase"], "mana": game["mana"], "land_played": game["land_played"],
                         "players": [{"life": p["life"], "hand": [card_json(c) for c in p["hand"]], "library_count": len(p["library"]), "battlefield": [card_json(c) for c in p["battlefield"]], "graveyard": [card_json(c) for c in p["graveyard"]]} for p in game["players"]]}
        ruling = referee.rule_check(summarize_action(action), {"public": public_state(game, player), "full_state_for_referee": referee_state}, rule_context)
        accepted = valid and bool(ruling.get("legal", False))
        entry = {"turn": game["turn"], "player": player + 1, "action": summarize_action(action), "deterministic_legal": valid, "engine_reason": reason, "referee": ruling, "accepted": accepted}
        log.append(entry)
        if accepted: apply_action(game, player, action)
        else:
            # Referee rejects the action; the player gets another chance without state mutation.
            if not valid and action.get("type") != "pass": action = {"type": "pass"}; apply_action(game, player, action); entry["recovery"] = "pass"
        entry["before_public_state"] = before
        entry["after_public_state"] = public_state(game, player)
        if any(p["life"] <= 0 for p in game["players"]): break
    result = {"game": {"game_id": game["game_id"], "turn": game["turn"], "players": [{"life": p["life"], "battlefield": [c.name for c in p["battlefield"]]} for p in game["players"]]}, "actions": log}
    Path(output).write_text(json.dumps(result, indent=2), encoding="utf-8"); print(f"Wrote {output}")

def main():
    p = argparse.ArgumentParser(); p.add_argument("--state", default="draft_state.json"); p.add_argument("--rules-pdf", default="MagicCompRules 20260807.pdf"); p.add_argument("--model"); p.add_argument("--max-turns", type=int, default=20); p.add_argument("--max-actions", type=int, default=200); p.add_argument("--seed", type=int); p.add_argument("--out", default="playtest_result.json")
    a = p.parse_args(); run(a.state, a.rules_pdf, a.model, a.max_turns, a.seed, a.out, a.max_actions)
if __name__ == "__main__": main()

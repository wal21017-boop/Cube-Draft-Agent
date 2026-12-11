"""Interactive human-seat playtest.

The human controls one player directly.  The engine still enforces priority,
land plays, mana, attacks, blockers, and zones.  Card-specific effects may be
accepted from the referee or entered manually with the ``effect`` command.
"""
from __future__ import annotations
import argparse, json, random, shlex, uuid
from pathlib import Path

from ai_agents import OpenAIProvider, RefereeAgent, card_json
from rules_index import RulesIndex
from playtest_engine import (
    apply_action, apply_effect_operations, available_actions, card_obj, debug_state,
    effect_operations, find_card, legal_action, load_decks, normalize_action,
    private_state, start_turn, summarize_action, is_creature,
)


def new_game(state_path, seed=None):
    if seed is not None:
        random.seed(seed)
    players = []
    for deck in load_decks(state_path):
        library = deck.copy(); random.shuffle(library)
        players.append({"life": 20, "library": library,
                        "hand": [library.pop() for _ in range(min(7, len(library)))],
                        "battlefield": [], "graveyard": [], "exile": [],
                        "tapped": [], "mana_sources": [], "marked_damage": [],
                        "counters": {}, "land_played_this_turn": False,
                        "attacked_this_turn": False})
    game = {"game_id": str(uuid.uuid4()), "turn": 1, "active_player": 0,
            "action_player": 0, "pending_attackers": [], "players": players}
    # The engine expects a dict for damage tracking.
    for p in players: p["marked_damage"] = {}
    start_turn(game)
    return game


def show(game, viewer):
    p = game["players"][viewer]
    print(f"\nTurn {game['turn']} | Player {game['active_player'] + 1}'s main/combat phase")
    for i, other in enumerate(game["players"]):
        print(f"P{i + 1}: life={other['life']} hand={len(other['hand'])} library={len(other['library'])}")
        print("  battlefield:", ", ".join(c.name + (" [tapped]" if c.name in other["tapped"] else "") for c in other["battlefield"]) or "(empty)")
        print("  graveyard:", ", ".join(c.name for c in other["graveyard"]) or "(empty)")
    print("Your hand:")
    for i, c in enumerate(p["hand"], 1):
        print(f"  {i}. {c.name} | {c.mana_cost or '-'} | {c.type_line} | {c.oracle_text or '-'}")


def print_actions(game, player):
    for i, action in enumerate(available_actions(game, player), 1):
        print(f"  {i}. {json.dumps(action, separators=(',', ':'))}")


def human_command(game, player):
    while True:
        show(game, player)
        print("\nCommands: actions, play CARD, cast CARD [TARGET], fetch FETCH LAND, activate CARD [TARGET/SEARCH], attack, block BLOCKER=ATTACKER[,..], pass, effect JSON, move PLAYER CARD FROM TO, life PLAYER DELTA, damage TARGET AMOUNT, quit")
        line = input("human> ").strip()
        if not line: continue
        if line.lower() in {"quit", "exit"}: raise SystemExit
        if line.lower() == "actions": print_actions(game, player); continue
        if line.lower() == "show": continue
        if line.isdigit():
            options = available_actions(game, player); index = int(line) - 1
            if 0 <= index < len(options): return options[index]
            print("Invalid action number."); continue
        try: parts = shlex.split(line)
        except ValueError as exc: print(exc); continue
        command = parts[0].lower()
        if command == "pass": return {"type": "pass"}
        if command == "play" and len(parts) >= 2: return {"type": "play_land", "card_name": " ".join(parts[1:])}
        if command == "cast" and len(parts) >= 2:
            card = parts[1] if len(parts) == 2 else " ".join(parts[1:-1])
            return {"type": "cast", "card_name": card, "target": parts[-1] if len(parts) > 2 else None}
        if command == "fetch" and len(parts) >= 3: return {"type": "activate_fetch", "card_name": parts[1], "search_for": " ".join(parts[2:])}
        if command == "activate" and len(parts) >= 2:
            card = parts[1] if len(parts) == 2 else " ".join(parts[1:-1])
            return {"type": "activate_ability", "card_name": card, "ability_index": 0, "search_for": parts[-1] if len(parts) > 2 else None, "target": parts[-1] if len(parts) > 2 else None}
        if command == "attack": return {"type": "attack"}
        if command == "block" and len(parts) >= 2:
            blocks = []
            for pair in " ".join(parts[1:]).split(","):
                if "=" not in pair: continue
                blocker, attacker = pair.split("=", 1); blocks.append({"blocker": blocker.strip(), "attacker": attacker.strip()})
            return {"type": "block", "blocks": blocks}
        if command == "effect" and len(line.split(None, 1)) == 2:
            try:
                data = json.loads(line.split(None, 1)[1]); return {"type": "__manual_effect__", "operations": effect_operations(data) or [data]}
            except json.JSONDecodeError as exc: print(f"Invalid effect JSON: {exc}"); continue
        if command == "move" and len(parts) >= 5:
            return {"type": "__manual_effect__", "operations": [{"operation": "move", "player": parts[1], "card": " ".join(parts[2:-2]), "from_zone": parts[-2], "to_zone": parts[-1]}]}
        if command == "life" and len(parts) == 3: return {"type": "__manual_effect__", "operations": [{"operation": "life_change", "player": parts[1], "amount": int(parts[2])}]}
        if command == "damage" and len(parts) >= 3: return {"type": "__manual_effect__", "operations": [{"operation": "damage", "target": " ".join(parts[1:-1]), "amount": int(parts[-1])}]}
        print("Unrecognized command. Type actions or use a numbered action.")


def referee_effect(game, player, action, card, referee, rules):
    context = rules.search(action.get("type", "") + " " + card.name, limit=5)
    plan = referee.resolve_effect(card_json(card), summarize_action(action), debug_state(game), context)
    print("\nReferee effect plan:"); print(json.dumps(plan, indent=2))
    answer = input("Apply this plan? [Y/n] ").strip().lower()
    return apply_effect_operations(game, effect_operations(plan)) if answer in {"", "y", "yes"} else []


def ai_step(game, player, provider, referee, rules, primer):
    prompt = {"private_state": private_state(game, player), "legal_action_options": available_actions(game, player), "instruction": "Choose one action from legal_action_options. Return exactly one JSON object."}
    raw = provider.ask("You are a Magic playtest player. Use the supplied oracle text. The engine controls timing, mana, zones, attacks, and blockers.\n" + primer, json.dumps(prompt))
    action = normalize_action(raw, game, player); return action, raw


def run(state_path, rules_pdf, model, human_player, max_turns, max_actions, seed, output):
    game = new_game(state_path, seed); provider = OpenAIProvider(model); referee = RefereeAgent(provider); rules = RulesIndex(rules_pdf)
    primer = Path("agent_play_primer.md").read_text(encoding="utf-8") if Path("agent_play_primer.md").exists() else ""
    log = []
    for _ in range(max_actions):
        if game["turn"] > max_turns or any(p["life"] <= 0 for p in game["players"]): break
        player = game["action_player"]
        if player == human_player: raw, action = None, human_command(game, player)
        else: action, raw = ai_step(game, player, provider, referee, rules, primer)
        before = debug_state(game)
        if action.get("type") == "__manual_effect__":
            accepted, reason = True, "Manual effect applied by human"
            applied = apply_effect_operations(game, action["operations"])
        else:
            action = normalize_action(action, game, player); accepted, reason = legal_action(game, player, action); applied = []
            if accepted:
                card = find_card(game["players"][player]["hand"], action.get("card_name")) or find_card(game["players"][player]["battlefield"], action.get("card_name"))
                apply_action(game, player, action)
                if card and card.oracle_text and action.get("type") in {"cast", "activate_ability"}:
                    applied = referee_effect(game, player, action, card, referee, rules) if player == human_player else apply_effect_operations(game, effect_operations(referee.resolve_effect(card_json(card), summarize_action(action), debug_state(game), rules.search(action.get("type", "") + " " + card.name, limit=5))))
            else: print(f"Rejected by engine: {reason}")
        log.append({"turn": game["turn"], "player": player + 1, "raw_action": raw, "action": summarize_action(action), "accepted": accepted, "engine_reason": reason, "applied_effect_operations": applied, "before_debug_state": before, "after_debug_state": debug_state(game)})
    Path(output).write_text(json.dumps({"game": {"game_id": game["game_id"], "turn": game["turn"]}, "actions": log}, indent=2), encoding="utf-8")
    print(f"Wrote {output}")


def main():
    p = argparse.ArgumentParser(description="Play one seat against an AI with manual board controls")
    p.add_argument("--state", default="draft_state.json"); p.add_argument("--rules-pdf", default="MagicCompRules 20260807.pdf"); p.add_argument("--model"); p.add_argument("--human-player", type=int, choices=(1, 2), default=1); p.add_argument("--max-turns", type=int, default=20); p.add_argument("--max-actions", type=int, default=200); p.add_argument("--seed", type=int); p.add_argument("--out", default="human_playtest_result.json")
    a = p.parse_args(); run(a.state, a.rules_pdf, a.model, a.human_player - 1, a.max_turns, a.max_actions, a.seed, a.out)


if __name__ == "__main__": main()

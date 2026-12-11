"""Engine-owned two-agent hidden-hand playtest.

The engine controls zones, turn starts, draws, land limits, mana, fetches,
attacks, blockers, and replay snapshots. Agents only propose actions.
"""
from __future__ import annotations
import argparse, json, random, uuid
import re
from pathlib import Path
from cube_draft_lab import Card, POST_DRAFT_LANDS
from ai_agents import OpenAIProvider, RefereeAgent, card_json
from rules_index import RulesIndex

FETCH_NAMES = set(POST_DRAFT_LANDS["fetch"])

def card_obj(x):
    return Card(x.get("name", ""), x.get("mana_cost", ""), float(x.get("cmc", x.get("mana_value", 0)) or 0), x.get("colors", ""), x.get("type_line", ""), x.get("oracle_text", ""), x.get("set_code", ""))
def is_creature(c): return "creature" in c.type_line.lower()
def is_spell_card(c): return any(t in c.type_line.lower() for t in ("instant", "sorcery"))
def is_double_faced(c): return "//" in c.type_line or "//" in c.name or "//" in c.oracle_text
def is_basic_land_card(c): return "basic" in c.type_line.lower() and "land" in c.type_line.lower()
def moonsilver_targets(p):
    return [c for c in p["library"] if is_basic_land_card(c) or
            ("artifact" in c.type_line.lower() and "mana" in c.oracle_text.lower())]
def combat_value(c): return max(1, int(c.cmc or 1))
def find_card(cards, name): return next((c for c in cards if c.name == name), None)
def mana_requirements(card):
    symbols = re.findall(r"\{([^}]+)\}|([WUBRG])", card.mana_cost or "")
    colored = []; generic = 0
    for left, bare in symbols:
        value = left or bare
        if value in "WUBRG": colored.append(value)
        elif value.isdigit(): generic += int(value)
    return colored, generic
def can_pay(card, sources):
    colored, generic = mana_requirements(card); remaining = list(sources)
    for color in colored:
        match = next((i for i, source in enumerate(remaining) if color in source), None)
        if match is None: return False
        remaining.pop(match)
    return len(remaining) >= generic
def pay_mana(card, sources):
    colored, generic = mana_requirements(card); remaining = list(sources)
    for color in colored:
        match = next(i for i, source in enumerate(remaining) if color in source); remaining.pop(match)
    del remaining[:generic]
    return remaining

def mana_options(card):
    text = (card.oracle_text or "").lower()
    if "add one mana of any color" in text or "add one mana of any colour" in text: return "WUBRG"
    match = re.search(r"add(?:\s+\w+)?\s+((?:\{[WUBRG]\}\s*(?:or\s*)?)+)", card.oracle_text or "", re.I)
    if match:
        colors = "".join(re.findall(r"[WUBRG]", match.group(1).upper()))
        if colors: return colors
    return card.colors or ""

def is_mana_ability(card):
    return "add " in (card.oracle_text or "").lower() and "mana" in (card.oracle_text or "").lower()

def mana_tokens(player):
    pool = [color for color, amount in player.get("mana_pool", {}).items() for _ in range(int(amount))]
    return pool + list(player.get("mana_sources", []))

def spend_mana_from_player(card, player):
    colored, generic = mana_requirements(card)
    entries = [("pool", color) for color in player.get("mana_pool", {}) for _ in range(int(player["mana_pool"][color]))]
    entries += [("source", source) for source in player.get("mana_sources", [])]
    for color in colored:
        match = next((i for i, (_, source) in enumerate(entries) if color in source), None)
        if match is None: raise ValueError("Mana payment was no longer available")
        entries.pop(match)
    for _ in range(generic):
        if not entries: raise ValueError("Mana payment was no longer available")
        entries.pop(0)
    player["mana_pool"] = {}
    player["mana_sources"] = []
    for origin, source in entries:
        if origin == "pool": player["mana_pool"][source] = player["mana_pool"].get(source, 0) + 1
        else: player["mana_sources"].append(source)

def load_decks(path):
    state = json.loads(Path(path).read_text(encoding="utf-8")); decks = state.get("decks", [])
    if len(decks) < 2: raise ValueError("The state file must contain at least two generated decks")
    return [[card_obj(c) for c in decks[i]["mainboard"]] for i in range(2)]

def public_state(game, viewer):
    return {"turn": game["turn"], "active_player": game["active_player"], "action_player": game["action_player"], "phase": "main_combat", "pending_attackers": game["pending_attackers"],
            "players": [{"life": p["life"], "hand_count": len(p["hand"]), "library_count": len(p["library"]), "available_mana": len(mana_tokens(p)), "mana_pool": p.get("mana_pool", {}), "mana_sources": p["mana_sources"], "land_played": p["land_played_this_turn"], "attacked": p["attacked_this_turn"], "battlefield": [card_json(c) for c in p["battlefield"]], "tapped": p["tapped"], "marked_damage": p.get("marked_damage", {}), "counters": p.get("counters", {}), "graveyard": [card_json(c) for c in p["graveyard"]], "exile": [card_json(c) for c in p.get("exile", [])]} for p in game["players"]], "viewer": viewer + 1}

def private_state(game, viewer):
    result = public_state(game, viewer); result["your_hand"] = [card_json(c) for c in game["players"][viewer]["hand"]]; return result
def debug_state(game):
    result = public_state(game, 0); result["private_hands"] = [[card_json(c) for c in p["hand"]] for p in game["players"]]; return result
def summarize_action(a): return {"type": a.get("type"), "card_name": a.get("card_name"), "ability_index": a.get("ability_index"), "search_for": a.get("search_for"), "target": a.get("target"), "attackers": a.get("attackers", []), "blocks": a.get("blocks", [])}

def normalize_action(raw, game, player):
    """Convert common model envelopes/null action types into engine actions."""
    if not isinstance(raw, dict): return {"type": "pass"}
    action = raw.get("action") if isinstance(raw.get("action"), dict) else dict(raw)
    p = game["players"][player]
    if action.get("type") == "activate_ability" and action.get("card_name", "").lower() == "moonsilver key":
        if not action.get("search_for"):
            candidates = moonsilver_targets(p)
            if candidates: action["search_for"] = candidates[0].name
        return action
    if action.get("type") == "activate_fetch":
        fetch = find_card(p["battlefield"], action.get("card_name")); candidates = [c for c in p["library"] if c.is_land and (not fetch or set(c.colors).intersection(set(fetch.colors)))]
        if candidates and not find_card(p["library"], action.get("search_for")): action["search_for"] = candidates[0].name
        return action
    if isinstance(action.get("type"), str) and action["type"]: return action
    if action.get("blocks"): action["type"] = "block"; return action
    card = find_card(p["hand"], action.get("card_name"))
    if card:
        action["type"] = "play_land" if card.is_land else "cast"
        return action
    if action.get("search_for"): action["type"] = "activate_fetch"; return action
    return {"type": "pass"}

def start_turn(game):
    p = game["players"][game["active_player"]]; p["tapped"] = []; p["land_played_this_turn"] = False; p["attacked_this_turn"] = False; p["mana_pool"] = {}; p["mana_sources"] = [mana_options(c) or "C" for c in p["battlefield"] if c.is_land or is_mana_ability(c)]
    if not (game["turn"] == 1 and game["active_player"] == 0) and p["library"]: p["hand"].append(p["library"].pop())
    game["action_player"] = game["active_player"]; game["pending_attackers"] = []

def legal_action(game, player, action):
    p = game["players"][player]; kind = action.get("type")
    if game["action_player"] != player: return False, "It is not this player's priority"
    if kind == "pass": return True, ""
    if game["pending_attackers"] and player != game["active_player"]:
        if kind == "pass": return True, "No blockers assigned"
        if kind != "block": return False, "The defending player must assign blockers or pass"
        used = set()
        for item in action.get("blocks", []):
            if not isinstance(item, dict): return False, "Each block must be an object with blocker and attacker names"
            blocker = find_card(p["battlefield"], item.get("blocker")); attacker = item.get("attacker")
            if not blocker or not is_creature(blocker) or blocker.name in p["tapped"] or attacker not in game["pending_attackers"] or attacker in used: return False, "Illegal blocker assignment"
            used.add(attacker)
        return True, ""
    if player != game["active_player"]: return False, "Only the active player may act outside blocker assignment"
    if kind == "play_land":
        if p["land_played_this_turn"]: return False, "Only one land may be played per turn"
        c = find_card(p["hand"], action.get("card_name"))
        return (True, "") if c and c.is_land else (False, "That card is not playable as a land")
    if kind == "cast":
        c = find_card(p["hand"], action.get("card_name"))
        if not c or (c.is_land and not is_double_faced(c)) or (c.is_land and action.get("face", "front") == "land"): return False, "That card cannot be cast as proposed"
        return (True, "") if can_pay(c, mana_tokens(p)) else (False, "The available colored/generic mana cannot pay this cost")
    if kind == "activate_fetch":
        fetch = find_card(p["battlefield"], action.get("card_name")); target = find_card(p["library"], action.get("search_for"))
        if not fetch or fetch.name not in FETCH_NAMES or fetch.name in p["tapped"]: return False, "That fetch land is not available to activate"
        return (True, "") if target and target.is_land and set(target.colors).intersection(set(fetch.colors)) else (False, "The searched card is not a compatible land in the library")
    if kind == "attack":
        attackers = [c for c in p["battlefield"] if is_creature(c) and c.name not in p["tapped"]]
        requested = action.get("attackers") or [c.name for c in attackers]
        legal_names = {c.name for c in attackers}
        return (True, "") if requested and set(requested).issubset(legal_names) and not p["attacked_this_turn"] else (False, "No legal attack is available")
    if kind == "activate_ability":
        source = find_card(p["battlefield"], action.get("card_name"))
        if not source or (not source.oracle_text and source.name.lower() != "ornithopter of paradise"): return False, "That permanent has no available oracle ability"
        if is_mana_ability(source) or source.name.lower() == "ornithopter of paradise":
            return (True, "") if source.name not in p["tapped"] and mana_options(source) else (False, "That mana permanent is tapped or has no mana choice")
        if source.name.lower() == "moonsilver key":
            if source.name in p["tapped"]: return False, "Moonsilver Key is tapped"
            if len(p["mana_sources"]) < 2: return False, "Moonsilver Key requires two mana to activate"
            target = find_card(p["library"], action.get("search_for"))
            return (True, "") if target and target in moonsilver_targets(p) else (False, "Moonsilver Key can search only for an artifact with a mana ability or a basic land")
        return True, ""
    return False, "Unknown action type"

def available_actions(game, player):
    p = game["players"][player]; options = [{"type": "pass"}]
    if game["pending_attackers"] and player != game["active_player"]:
        blockers = [c.name for c in p["battlefield"] if is_creature(c) and c.name not in p["tapped"]]
        options.append({"type": "block", "legal_blockers": blockers, "attacking_creatures": game["pending_attackers"], "blocks": "list of {blocker,attacker} objects; use [] to take no blocks"}); return options
    if player != game["active_player"]: return options
    if not p["land_played_this_turn"]:
        options += [{"type": "play_land", "card_name": c.name} for c in p["hand"] if c.is_land]
    options += [{"type": "cast", "card_name": c.name, "face": "front"} for c in p["hand"] if (not c.is_land or is_double_faced(c)) and can_pay(c, mana_tokens(p))]
    for c in p["battlefield"]:
        if c.name.lower() == "moonsilver key":
            options += [{"type": "activate_ability", "card_name": c.name, "ability_index": 0, "search_for": target.name} for target in moonsilver_targets(p)]
        elif c.oracle_text or is_mana_ability(c) or c.name.lower() == "ornithopter of paradise":
            options.append({"type": "activate_ability", "card_name": c.name, "ability_index": 0})
        if c.name in FETCH_NAMES and c.name not in p["tapped"]:
            options += [{"type": "activate_fetch", "card_name": c.name, "search_for": land.name} for land in p["library"] if land.is_land and set(land.colors).intersection(set(c.colors))]
    if any(is_creature(c) and c.name not in p["tapped"] for c in p["battlefield"]) and not p["attacked_this_turn"]: options.append({"type": "attack"})
    return options

def apply_action(game, player, action):
    p = game["players"][player]; kind = action["type"]
    if kind == "play_land":
        c = find_card(p["hand"], action["card_name"]); p["hand"].remove(c); p["battlefield"].append(c); p["land_played_this_turn"] = True; p["mana_sources"].append(c.colors or "C")
    elif kind == "cast":
        c = find_card(p["hand"], action["card_name"]); p["hand"].remove(c); spend_mana_from_player(c, p); (p["graveyard"] if is_spell_card(c) else p["battlefield"]).append(c)
    elif kind == "activate_fetch":
        fetch = find_card(p["battlefield"], action["card_name"]); target = find_card(p["library"], action["search_for"]); p["battlefield"].remove(fetch); p["graveyard"].append(fetch); p["library"].remove(target); p["battlefield"].append(target); p["tapped"].append(target.name)
        for index, source in enumerate(p["mana_sources"]):
            if source == fetch.colors: p["mana_sources"].pop(index); break
        p["life"] -= 1
    elif kind == "activate_ability" and (find_card(p["battlefield"], action.get("card_name")) is not None) and (is_mana_ability(find_card(p["battlefield"], action.get("card_name"))) or action.get("card_name", "").lower() == "ornithopter of paradise"):
        source = find_card(p["battlefield"], action["card_name"]); choices = mana_options(source); choice = str(action.get("mana_color", "W")).upper(); choice = choice if choice in choices else choices[0]; source_option = next((x for x in p["mana_sources"] if choice in x), None)
        if source.name not in p["tapped"]: p["tapped"].append(source.name)
        if source_option in p["mana_sources"]: p["mana_sources"].remove(source_option)
        p.setdefault("mana_pool", {})[choice] = p.setdefault("mana_pool", {}).get(choice, 0) + 1
    elif kind == "activate_ability" and action.get("card_name", "").lower() == "moonsilver key":
        source = find_card(p["battlefield"], action["card_name"])
        target = find_card(p["library"], action.get("search_for"))
        p["mana_sources"] = p["mana_sources"][2:]
        if source and source.name not in p["tapped"]: p["tapped"].append(source.name)
        if target and target in moonsilver_targets(p):
            p["library"].remove(target); p["hand"].append(target); random.shuffle(p["library"])
    elif kind == "attack":
        available = [c.name for c in p["battlefield"] if is_creature(c) and c.name not in p["tapped"]]; attackers = action.get("attackers") or available; p["attacked_this_turn"] = True; p["tapped"].extend(attackers); game["pending_attackers"] = attackers; game["action_player"] = 1 - player
    elif kind == "block":
        opponent = game["players"][game["active_player"]]; assignments = {x["attacker"]: x["blocker"] for x in action.get("blocks", [])}; blocked = set(assignments)
        for attacker in opponent["battlefield"]:
            if attacker.name not in game["pending_attackers"]: continue
            blocker = find_card(p["battlefield"], assignments.get(attacker.name)) if attacker.name in assignments else None
            if blocker:
                p["marked_damage"][blocker.name] = p["marked_damage"].get(blocker.name, 0) + combat_value(attacker)
                opponent["marked_damage"][attacker.name] = opponent["marked_damage"].get(attacker.name, 0) + combat_value(blocker)
            else: p["life"] -= combat_value(attacker)
        game["pending_attackers"] = []; game["action_player"] = game["active_player"]; state_based_actions(game)
    elif kind == "pass":
        if game["pending_attackers"] and player != game["active_player"]:
            apply_action(game, player, {"type": "block", "blocks": []})
        else:
            game["active_player"] = 1 - game["active_player"]; game["turn"] += 1; start_turn(game)

def normalize_effect_operation(raw):
    """Accept both explicit operations and the referee's natural nested form."""
    if not isinstance(raw, dict): return None
    if raw.get("operation") or raw.get("type"): return dict(raw)
    for kind in ("move", "search", "destroy", "damage", "life_change", "add_mana", "draw", "discard", "tap", "untap", "add_counter", "exile", "sacrifice", "shuffle", "create_token", "note"):
        value = raw.get(kind)
        if value is not None:
            result = dict(value) if isinstance(value, dict) else {"text": value}
            result["operation"] = kind
            return result
    return None

def effect_player_index(game, value, default=0):
    if value in (None, "self", "active_player"): return default
    if value == "opponent": return 1 - default
    if isinstance(value, str):
        match = re.search(r"(\d+)", value)
        if match: value = match.group(1)
    try:
        index = int(value) - 1
        return index if 0 <= index < len(game["players"]) else default
    except (TypeError, ValueError): return default

def remove_card_from_zone(player, card, zone=None):
    zones = [zone] if zone else ["battlefield", "hand", "graveyard", "exile", "library"]
    for name in zones:
        if card in player.get(name, []):
            player[name].remove(card)
            if name == "battlefield" and card.name in player.get("tapped", []): player["tapped"].remove(card.name)
            return name
    return None

def apply_effect_operations(game, operations):
    """Execute referee-approved card effects while preserving engine invariants."""
    applied = []
    for raw in operations or []:
        op = normalize_effect_operation(raw)
        if not op: continue
        kind = op.get("operation") or op.get("type")
        target = op.get("target") or op.get("card")
        if kind in {"destroy", "sacrifice", "exile"}:
            for p in game["players"]:
                card = find_card(p["battlefield"], target)
                if card:
                    p["battlefield"].remove(card)
                    p.setdefault("exile", [] if kind == "exile" else p.get("exile", []))
                    destination = p["exile"] if kind == "exile" else p["graveyard"]
                    destination.append(card)
                    if card.name in p.get("tapped", []): p["tapped"].remove(card.name)
                    applied.append({"operation": kind, "target": target}); break
        elif kind == "life_change":
            index = effect_player_index(game, op.get("player")); amount = int(op.get("amount", 0)); game["players"][index]["life"] += amount
            applied.append({"operation": kind, "player": index + 1, "amount": amount})
        elif kind == "add_mana":
            index = effect_player_index(game, op.get("player")); color = str(op.get("color", op.get("mana_color", "C"))).upper(); amount = int(op.get("amount", 1)); pool = game["players"][index].setdefault("mana_pool", {}); pool[color] = pool.get(color, 0) + amount
            applied.append({"operation": kind, "player": index + 1, "color": color, "amount": amount})
        elif kind == "damage":
            amount = int(op.get("amount", 0)); done = False
            for index, p in enumerate(game["players"]):
                if target in (f"player_{index + 1}", f"Player {index + 1}", str(index + 1)):
                    p["life"] -= amount; done = True; break
                card = find_card(p["battlefield"], target)
                if card:
                    p["marked_damage"][card.name] = p["marked_damage"].get(card.name, 0) + amount; done = True; break
            if done: applied.append({"operation": kind, "target": target, "amount": amount})
        elif kind in {"draw", "discard"}:
            index = effect_player_index(game, op.get("player")); p = game["players"][index]; amount = int(op.get("amount", 1))
            for _ in range(amount):
                if kind == "draw" and p["library"]: p["hand"].append(p["library"].pop())
                elif kind == "discard" and p["hand"]: p["graveyard"].append(p["hand"].pop())
            applied.append({"operation": kind, "player": index + 1, "amount": amount})
        elif kind in {"tap", "untap"}:
            for p in game["players"]:
                if target in [c.name for c in p["battlefield"]]:
                    if kind == "tap" and target not in p["tapped"]: p["tapped"].append(target)
                    if kind == "untap" and target in p["tapped"]: p["tapped"].remove(target)
                    applied.append({"operation": kind, "target": target}); break
        elif kind == "add_counter":
            for p in game["players"]:
                if target in [c.name for c in p["battlefield"]]:
                    counters = p.setdefault("counters", {}).setdefault(target, {}); name = op.get("counter", "generic"); counters[name] = counters.get(name, 0) + int(op.get("amount", 1)); applied.append({"operation": kind, "target": target, "counter": name, "amount": int(op.get("amount", 1))}); break
        elif kind == "move":
            owner = effect_player_index(game, op.get("player")); source_zone = op.get("from_zone"); destination = op.get("to_zone", "graveyard"); card = find_card(game["players"][owner].get(source_zone, []), target) if source_zone else None
            source_owner = owner
            if not card:
                for index, p in enumerate(game["players"]):
                    for zone in ([source_zone] if source_zone else ["battlefield", "hand", "graveyard", "exile", "library"]):
                        card = find_card(p.get(zone, []), target)
                        if card: source_owner, source_zone = index, zone; break
                    if card: break
            if card and remove_card_from_zone(game["players"][source_owner], card, source_zone):
                game["players"][source_owner].setdefault(destination, []).append(card); applied.append({"operation": kind, "target": target, "from_zone": source_zone, "to_zone": destination})
        elif kind == "search":
            owner = effect_player_index(game, op.get("player")); p = game["players"][owner]; target_card = find_card(p["library"], op.get("card") or op.get("search_for"))
            if not target_card:
                criteria = str(op.get("criteria", "")).lower()
                candidates = [c for c in p["library"] if ("basic" in criteria and is_basic_land_card(c)) or ("artifact" in criteria and "artifact" in c.type_line.lower() and ("mana" in c.oracle_text.lower() or "mana" in criteria))]
                target_card = candidates[0] if candidates else None
            if target_card:
                p["library"].remove(target_card); p.setdefault(op.get("to_zone", "hand"), []).append(target_card); random.shuffle(p["library"]); applied.append({"operation": kind, "target": target_card.name, "to_zone": op.get("to_zone", "hand")})
        elif kind == "shuffle":
            owner = effect_player_index(game, op.get("player")); random.shuffle(game["players"][owner]["library"]); applied.append({"operation": kind, "player": owner + 1})
        elif kind == "create_token":
            owner = effect_player_index(game, op.get("player")); token = card_obj({"name": op.get("name", "Token"), "mana_cost": "", "cmc": 0, "colors": op.get("colors", ""), "type_line": op.get("type_line", "Token Creature"), "oracle_text": op.get("oracle_text", "")}); game["players"][owner]["battlefield"].append(token); applied.append({"operation": kind, "player": owner + 1, "name": token.name})
        elif kind == "note":
            applied.append({"operation": kind, "text": op.get("text", "")})
    state_based_actions(game)
    return applied

def effect_operations(effect_plan):
    if isinstance(effect_plan, list): return effect_plan
    if not isinstance(effect_plan, dict): return []
    for key in ("effect_operations", "operations", "tools", "effects"):
        value = effect_plan.get(key)
        if isinstance(value, list): return value
    return []

def state_based_actions(game):
    for p in game["players"]:
        for card in list(p["battlefield"]):
            if p["marked_damage"].get(card.name, 0) >= combat_value(card):
                p["battlefield"].remove(card); p["graveyard"].append(card); p["marked_damage"].pop(card.name, None)

def run(state_path, rules_pdf, model=None, max_turns=20, seed=None, output="playtest_result.json", max_actions=200):
    if seed is not None: random.seed(seed)
    decks = load_decks(state_path); players = []
    for deck in decks:
        library = deck.copy(); random.shuffle(library); players.append({"life": 20, "library": library, "hand": [library.pop() for _ in range(min(7, len(library)))], "battlefield": [], "graveyard": [], "exile": [], "tapped": [], "mana_sources": [], "mana_pool": {}, "marked_damage": {}, "counters": {}, "land_played_this_turn": False, "attacked_this_turn": False})
    game = {"game_id": str(uuid.uuid4()), "turn": 1, "active_player": 0, "action_player": 0, "pending_attackers": [], "players": players}; start_turn(game)
    provider = OpenAIProvider(model); referee = RefereeAgent(provider); rules = RulesIndex(rules_pdf); primer = Path("agent_play_primer.md").read_text(encoding="utf-8") if Path("agent_play_primer.md").exists() else ""; log = []; feedback = {}; rejected_counts = {}
    for _ in range(max_actions):
        if game["turn"] > max_turns: break
        player = game["action_player"]; prompt = {"private_state": private_state(game, player), "legal_action_options": available_actions(game, player), "recent_referee_feedback": feedback.get(player, [])[-3:], "instruction": "Choose one action from legal_action_options. The engine, not the referee, checks phase, priority, mana colors, land limits, attacks, and blockers. Return JSON only. For a targeted spell or ability, include target with the target card name. For blocking, use blocks:[{blocker:\"your creature\",attacker:\"attacking creature\"}]."}
        raw_action = provider.ask("You are a Magic playtest player. Your opponent's hand is hidden. Use oracle text. The engine controls turn structure, mana, zones, fetches, attacks, and blockers. The referee is consulted only for card-specific oracle effects. Return exactly one JSON object with a non-null type.\n" + primer, json.dumps(prompt)); action = normalize_action(raw_action, game, player); before = debug_state(game); valid, reason = legal_action(game, player, action); card = find_card(game["players"][player]["hand"], action.get("card_name")) or find_card(game["players"][player]["battlefield"], action.get("card_name")); needs_referee = valid and action.get("type") in {"cast", "activate_ability"} and bool(card and card.oracle_text.strip()) and card.name.lower() != "moonsilver key" and not is_mana_ability(card); ruling = {"mode": "engine", "ruling": "Engine-handled action; referee not needed"}; effect_plan = {}
        if needs_referee:
            hint = " modal double-faced card land face" if card and card.is_land else ""; context = rules.search(action.get("type", "") + " " + str(action.get("card_name", "")) + hint, limit=5); effect_plan = referee.resolve_effect(card_json(card), summarize_action(action), debug_state(game), context); ruling = {"mode": "oracle_effect", "effect_plan": effect_plan}
        accepted = valid; entry = {"turn": game["turn"], "player": player + 1, "raw_action": raw_action, "action": summarize_action(action), "deterministic_legal": valid, "engine_reason": reason, "referee_called": needs_referee, "referee": ruling, "accepted": accepted, "before_debug_state": before}
        if accepted:
            apply_action(game, player, action)
            if needs_referee:
                operations = effect_operations(effect_plan)
                if card and card.name.lower() == "get lost" and action.get("target") and not operations: operations = [{"operation": "destroy", "target": action["target"], "zone": "battlefield"}]
                entry["applied_effect_operations"] = apply_effect_operations(game, operations)
        if accepted:
            feedback[player] = []; rejected_counts[player] = 0
        else:
            signature = json.dumps(summarize_action(action), sort_keys=True)
            previous_feedback = feedback.get(player) or []
            rejected_counts[player] = rejected_counts.get(player, 0) + 1 if previous_feedback and previous_feedback[-1].get("signature") == signature else 1
            feedback.setdefault(player, []).append({"signature": signature, "action": summarize_action(action), "engine_reason": reason, "referee_ruling": ruling.get("ruling", "")})
            if rejected_counts[player] >= 2:
                entry["auto_recovery"] = "pass_after_repeated_rejection"
                apply_action(game, player, {"type": "pass"})
                feedback[player] = []
                rejected_counts[player] = 0
        entry["after_debug_state"] = debug_state(game); log.append(entry)
        if any(p["life"] <= 0 for p in game["players"]): break
    result = {"game": {"game_id": game["game_id"], "turn": game["turn"], "players": [{"life": p["life"], "battlefield": [c.name for c in p["battlefield"]]} for p in game["players"]]}, "actions": log}; Path(output).write_text(json.dumps(result, indent=2), encoding="utf-8"); print(f"Wrote {output}")

def main():
    p = argparse.ArgumentParser(); p.add_argument("--state", default="draft_state.json"); p.add_argument("--rules-pdf", default="MagicCompRules 20260807.pdf"); p.add_argument("--model"); p.add_argument("--max-turns", type=int, default=20); p.add_argument("--max-actions", type=int, default=200); p.add_argument("--seed", type=int); p.add_argument("--out", default="playtest_result.json"); a = p.parse_args(); run(a.state, a.rules_pdf, a.model, a.max_turns, a.seed, a.out, a.max_actions)
if __name__ == "__main__": main()

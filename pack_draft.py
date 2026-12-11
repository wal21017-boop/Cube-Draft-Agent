"""Stepwise four-player draft controlled by one coordinator agent."""
from __future__ import annotations
import json, random
from collections import Counter
from pathlib import Path
from cube_draft_lab import ARCHETYPES, BASIC_LANDS, POST_DRAFT_LANDS, Card, archetype_score, build_deck, choose_deck_colors, deck_identity_colors, load_cards

def card_dict(c):
    return {"name": c.name, "mana_cost": c.mana_cost, "cmc": c.cmc, "colors": c.colors,
            "type_line": c.type_line, "oracle_text": c.oracle_text, "set_code": c.set_code}

def write_deck_text(deck, path):
    basics = set(BASIC_LANDS)
    def name_of(card): return card.get("name", "") if isinstance(card, dict) else str(card)
    def lines(cards):
        names = [name_of(card) for card in cards]; counts = Counter(names); result = []
        for name in dict.fromkeys(names): result.append(f"{counts[name]} {name}")
        return result
    output = [f"// Cube Draft Lab - Seat {deck['seat']}", "// Mainboard", *lines(deck["mainboard"]), "", "// Sideboard", *lines(deck["sideboard"])]
    Path(path).write_text("\n".join(output) + "\n", encoding="utf-8")

def agent_card_dict(c):
    """Only fields useful for draft/deck decisions; omit printing metadata."""
    return {"name": c.name, "mana_cost": c.mana_cost, "mana_value": c.cmc,
            "colors": c.colors, "type_line": c.type_line, "oracle_text": c.oracle_text}

def add_recommended_fixing(main):
    """Use permitted fixing when a multicolor deck has basic-land slots available."""
    spell_colors = set(c for card in main if not card.is_land for c in card.colors)
    if len(spell_colors) < 2: return main
    chosen = []
    limits = {"triome": 1, "shock": 2, "fetch": 2, "surveil": 1}
    groups = ["triome", "shock", "fetch", "surveil"]
    for group in groups:
        candidates = sorted(POST_DRAFT_LANDS[group].items(), key=lambda item: len(spell_colors.intersection(set(item[1]))), reverse=True)
        for name, colors in candidates[:limits[group]]:
            if len(spell_colors.intersection(set(colors))) >= 2 and name not in {card.name for card in main} and name not in {card.name for card in chosen}:
                chosen.append(Card(name, "", 0, colors, "Land", ""))
    basic_slots = [i for i, card in enumerate(main) if card.name in BASIC_LANDS]
    for index, land in zip(basic_slots, chosen): main[index] = land
    return main

def card_obj(x): return Card(x["name"], x.get("mana_cost", ""), x.get("cmc", 0), x.get("colors", ""), x.get("type_line", ""), x.get("oracle_text", ""), x.get("set_code", ""))

def validate_state(state):
    """Return integrity errors without mutating the resumable draft state."""
    errors = []
    players = state["players"]
    source_names = [c["name"] for c in state.get("cards", [])]
    if len(source_names) != len(set(source_names)): errors.append("The source cube contains duplicate card names")
    live = [c for row in state.get("active_packs", []) for c in row]
    live += [c for row in state.get("pools", []) for c in row]
    live_names = [c["name"] for c in live]
    if len(live_names) != len(set(live_names)): errors.append("A card appears in more than one active pack or drafted pool")
    expected = players * state["pack_size"] * (state["packs"] if state.get("finished") else state["pack_no"] + 1)
    if len(live_names) != expected: errors.append(f"Card conservation mismatch: found {len(live_names)}, expected {expected}")
    if len(state.get("active_packs", [])) != players: errors.append("Active pack count does not match player count")
    if len(state.get("pools", [])) != players: errors.append("Pool count does not match player count")
    for entry in state.get("history", []):
        before = entry.get("packs_before", []); after = entry.get("packs_after_by_receiver", []); picks = {x.get("seat"): x.get("pick") for x in entry.get("picks", [])}; direction = entry.get("direction")
        if len(before) == players and len(after) == players and direction in {"left", "right"}:
            outgoing = []
            for seat in range(1, players + 1): outgoing.append([name for name in before[seat - 1] if name != picks.get(seat)])
            for sender, row in enumerate(outgoing):
                receiver = (sender + 1) % players if direction == "left" else (sender - 1) % players
                if row != after[receiver]: errors.append(f"Pack {entry.get('pack')} pick {entry.get('pick')} was passed incorrectly from seat {sender + 1} to seat {receiver + 1}")
    return errors

def start(source, state_path="draft_state.json", players=6, packs=3, pack_size=15, seed=None):
    if players < 2: raise ValueError("The draft requires at least 2 players")
    cards = load_cards(source); need = players * packs * pack_size
    if len(cards) < need: raise ValueError(f"Need {need} unique cards, but only have {len(cards)}")
    if len({c.name for c in cards}) != len(cards): raise ValueError("The cube contains duplicate card names; singleton drafting requires unique names")
    if seed is not None: random.seed(seed)
    random.shuffle(cards)
    context_path = Path("draft_context_skill.md")
    context_skill = context_path.read_text(encoding="utf-8") if context_path.exists() else ""
    state = {"players": players, "packs": packs, "pack_size": pack_size, "pack_no": 0, "pick_no": 0,
             "cursor": need if packs == 1 else players * pack_size, "finished": False,
             "cards": [card_dict(c) for c in cards], "active_packs": [], "pools": [[] for _ in range(players)],
             "seat_plans": [{"colors": [], "archetype_candidates": [], "core_synergies": [], "curve_needs": ["lands", "early plays", "interaction", "finishers"], "priorities": [], "avoid": [], "confidence": 0.0, "last_rationale": ""} for _ in range(players)],
             "draft_context_skill": context_skill, "history": []}
    state["active_packs"] = [[card_dict(c) for c in cards[i * pack_size:(i + 1) * pack_size]] for i in range(players)]
    Path(state_path).write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state

def _fallback(state, packs, seat):
    pool = [card_obj(x) for x in state["pools"][seat]]
    colors = set("".join(c.colors for c in pool))
    return max(packs[seat], key=lambda c: (len(colors.intersection(set(c.colors))) * 2 + (1 if c.is_land else 0), -abs(c.cmc - 2.8), random.random()))


def validate_coordinator_picks(result, packs, required_seats=None):
    """Parse picks and return seat selections plus explicit repair explanations."""
    seat_count = len(packs)
    required_seats = set(range(seat_count) if required_seats is None else required_seats)
    if not isinstance(result, dict):
        return {}, [{"seat": seat + 1, "reason": "The response was not a JSON object containing picks."} for seat in range(seat_count)]
    selections = {}
    errors = []
    raw_picks = result.get("picks", [])
    if not isinstance(raw_picks, list):
        return {}, [{"seat": seat + 1, "reason": "The picks field was missing or was not a list."} for seat in range(seat_count)]
    for item in raw_picks:
        if not isinstance(item, dict):
            errors.append({"seat": "unknown", "reason": "A pick entry was not an object."})
            continue
        try:
            seat = int(item.get("seat")) - 1
        except (TypeError, ValueError):
            errors.append({"seat": "unknown", "reason": "A pick had no valid seat number."})
            continue
        if seat not in range(seat_count):
            errors.append({"seat": item.get("seat", "unknown"), "reason": f"Seat must be one of 1 through {seat_count}."})
            continue
        if seat in selections:
            errors.append({"seat": seat + 1, "reason": "The response supplied more than one pick for this seat."})
            continue
        rationale = item.get("rationale", "")
        if "pick_slot" in item:
            try:
                slot = int(item["pick_slot"])
            except (TypeError, ValueError):
                errors.append({"seat": seat + 1, "invalid_value": item.get("pick_slot"), "reason": "pick_slot must be an integer index from this seat's current pack."})
                continue
            if not 0 <= slot < len(packs[seat]):
                errors.append({"seat": seat + 1, "invalid_value": slot, "reason": f"That slot is outside the current pack. Valid slots are 0 through {len(packs[seat]) - 1}."})
                continue
            selections[seat] = ("slot", slot, rationale)
        elif "pick_name" in item:
            name = str(item["pick_name"])
            available = [card.name for card in packs[seat]]
            if name not in available:
                errors.append({"seat": seat + 1, "invalid_value": name, "reason": "That card is not in this seat's current pack. Choose a card from the listed pack or return its valid slot."})
                continue
            selections[seat] = ("name", name, rationale)
        else:
            errors.append({"seat": seat + 1, "reason": "No pick_slot or pick_name was supplied."})
    for seat in sorted(required_seats):
        if seat not in selections:
            errors.append({"seat": seat + 1, "reason": "No valid pick was returned for this seat."})
    return selections, errors

def step(state_path="draft_state.json", model=None, allow_fallback=False):
    path = Path(state_path); state = json.loads(path.read_text(encoding="utf-8")); seat_count = state["players"]
    if state["finished"]: return state
    packs = [[card_obj(x) for x in row] for row in state["active_packs"]]
    before_names = [[c.name for c in row] for row in packs]
    pools = [[card_obj(x) for x in row] for row in state["pools"]]
    picks = []; fallback_count = 0; returned_plans = {}; recovery_notes = []; last_pick_errors = []
    try:
        from ai_agents import OpenAIProvider
        provider = OpenAIProvider(model)
        prompt = {"task": f"Choose one card for each of {seat_count} seats from {seat_count} current packs. The overall goal is to produce synergistic, playable 40-card decks that can consistently cast spells and win games. Each seat should develop a coherent lane rather than simply take isolated powerful cards.",
                  "direction": "left" if state["pick_no"] % 2 == 0 else "right",
                  "drafting_principles": ["Prefer cards that reinforce multiple cards already drafted.", "Track a realistic 23-spell deck plus 15-18 lands.", "Value fixing, curve, interaction, and win conditions.", "Use the supplied archetype overlaps as a guide, but abandon a lane when the pool and packs no longer support it.", "Do not take off-color cards only because they are individually strong unless they are splashable or strategically flexible."],
                  "context_skill": state.get("draft_context_skill", ""),
                  "seats": [{"seat": i + 1, "valid_slots": list(range(len(packs[i]))), "pack_count": len(packs[i]), "pack": [{"slot": slot, **agent_card_dict(c)} for slot, c in enumerate(packs[i])], "drafted_pool": [agent_card_dict(c) for c in pools[i]], "current_plan": state.get("seat_plans", [{} for _ in range(seat_count)])[i]} for i in range(seat_count)]}
        by_seat = {}
        accepted_by_seat = {}
        for attempt in range(3):
            try:
                result = provider.ask(f"You are the single coordinator for a Magic cube draft. Make one legal pick for each of {seat_count} seats with the explicit goal of building a coherent, synergistic, mana-consistent deck that can play a real game. Evaluate each candidate against the seat's existing pool, curve, colors, archetype overlaps, interaction, and win conditions. Return JSON only with this shape: {{picks:[{{seat:1,pick_slot:0,rationale:\"one sentence, 20 words or fewer\"}}, ...]}}. `pick_slot` is zero-based and must be one of that seat's listed valid_slots. Return exactly {seat_count} picks, one per seat, and exactly one short sentence explaining each pick. Do not return plans, markdown, or any other fields. If a previous response was invalid, correct it using the seat-local valid_slots.", json.dumps(prompt), max_output_tokens=max(4000, seat_count * 1000))
            except Exception as exc:
                pick_errors = [{"seat": seat + 1, "reason": f"The coordinator call failed before producing usable JSON: {type(exc).__name__}: {exc}"} for seat in range(seat_count) if seat not in accepted_by_seat]
                last_pick_errors = pick_errors
                if attempt == 2:
                    by_seat = dict(accepted_by_seat)
                    recovery_notes.append(f"Coordinator retries exhausted: {type(exc).__name__}: {exc}")
                    break
                prompt["repair_request"] = {"rejected_picks": pick_errors, "unresolved_seats": [seat + 1 for seat in range(seat_count) if seat not in accepted_by_seat], "instruction": "Retry with only the unresolved seats. Return compact JSON with pick_slot and one short rationale sentence per pick; no plans or extra fields."}
                continue
            required = [seat for seat in range(seat_count) if seat not in accepted_by_seat]
            selections, pick_errors = validate_coordinator_picks(result, packs, required)
            for seat, selection in selections.items():
                accepted_by_seat.setdefault(seat, selection)
            by_seat = dict(accepted_by_seat)
            last_pick_errors = pick_errors
            plans = result.get("plans", []) if isinstance(result, dict) else []
            for item in plans if isinstance(plans, list) else []:
                seat = int(item["seat"]) - 1
                if 0 <= seat < seat_count: returned_plans[seat] = {k: item.get(k) for k in ("colors", "archetype_candidates", "core_synergies", "curve_needs", "priorities", "avoid", "confidence")}
            if len(accepted_by_seat) == seat_count: break
            prompt["repair_request"] = {"rejected_picks": pick_errors, "unresolved_seats": [seat + 1 for seat in range(seat_count) if seat not in accepted_by_seat], "instruction": "The coordinator rejected these picks for the reasons shown. Correct only the unresolved seats. Previously accepted seats are already locked and do not need to be returned. Choose exactly one card from each unresolved seat's current listed pack, preferably by valid zero-based pick_slot. Do not repeat a rejected value."}
    except Exception as exc:
        print(f"Coordinator call failed; using automatic recovery picks: {type(exc).__name__}: {exc}", flush=True)
        by_seat = {}
        recovery_notes.append(f"Coordinator call failed: {type(exc).__name__}: {exc}")
    for seat in range(seat_count):
        selection = by_seat.get(seat); choice = None
        rationale = selection[2] if selection and len(selection) > 2 else ""
        if selection and selection[0] == "slot" and 0 <= selection[1] < len(packs[seat]): choice = packs[seat][selection[1]]
        elif selection and selection[0] == "name":
            choice = next((c for c in packs[seat] if c.name == selection[1]), None)
        recovery_reason = ""
        if choice is None:
            choice = _fallback(state, packs, seat)
            fallback_count += 1
            errors_for_seat = [item.get("reason", "invalid or missing pick") for item in last_pick_errors if str(item.get("seat")) == str(seat + 1)]
            recovery_reason = "; ".join(errors_for_seat) or "No valid coordinator pick was returned"
            recovery_notes.append(f"Seat {seat + 1}: {recovery_reason}; selected {choice.name} automatically")
        packs[seat].remove(choice); pools[seat].append(choice)
        picks.append({"seat": seat + 1, "pick": choice.name, "pick_slot": next((i for i, name in enumerate(before_names[seat]) if name == choice.name), None), "source": "ai" if selection else "automatic_recovery", "rationale": rationale or (f"Automatic recovery: {recovery_reason}" if recovery_reason else "")})
        if selection and seat in returned_plans: state.setdefault("seat_plans", [{} for _ in range(seat_count)])[seat] = returned_plans[seat]
        state.setdefault("seat_plans", [{} for _ in range(seat_count)])[seat]["last_rationale"] = picks[-1]["rationale"]
    outgoing = [list(row) for row in packs]; direction = "left" if state["pick_no"] % 2 == 0 else "right"
    active = [[] for _ in range(seat_count)]
    for seat, row in enumerate(outgoing): active[(seat + (1 if direction == "left" else -1)) % seat_count] = [card_dict(c) for c in row]
    state["active_packs"] = active; state["pools"] = [[card_dict(c) for c in row] for row in pools]
    state["history"].append({"pack": state["pack_no"] + 1, "pick": state["pick_no"] + 1, "direction": direction, "packs_before": before_names, "picks": picks, "packs_after_by_receiver": [[c["name"] for c in row] for row in active], "fallback_count": fallback_count, "recovery_notes": recovery_notes})
    state["pick_no"] += 1
    if state["pick_no"] >= state["pack_size"]:
        state["pack_no"] += 1; state["pick_no"] = 0
        if state["pack_no"] >= state["packs"]: state["finished"] = True
        else:
            cards = [card_obj(x) for x in state["cards"]]; cur = state["cursor"]
            state["active_packs"] = [[card_dict(c) for c in cards[cur + i * state["pack_size"]:cur + (i + 1) * state["pack_size"]]] for i in range(seat_count)]
            state["cursor"] += seat_count * state["pack_size"]
    errors = validate_state(state)
    if errors: raise RuntimeError("Draft integrity check failed; state was not written: " + "; ".join(errors))
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state

def run(state_path="draft_state.json", model=None, allow_fallback=False, generate_context_skill=True):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    while not state["finished"]:
        state = step(state_path, model, allow_fallback)
        last = state["history"][-1]
        print(f"Completed pack {last['pack']}/{state['packs']}, pick {last['pick']}/{state['pack_size']}", flush=True)
    if generate_context_skill:
        from draft_feedback import write_context_skill
        write_context_skill(state, model)
    return state

def build_all(state_path="draft_state.json", model=None):
    path = Path(state_path); state = json.loads(path.read_text(encoding="utf-8"))
    if not state["finished"]: raise ValueError("Complete the draft with pack-run before building decks")
    pools = [[card_obj(x) for x in row] for row in state["pools"]]
    try:
        from ai_agents import OpenAIProvider
        provider = OpenAIProvider(model)
        fixing_options = [{"name": name, "colors": colors, "category": group} for group, cards in POST_DRAFT_LANDS.items() for name, colors in cards.items()]
        seat_count = state["players"]
        prompt = {"task": f"Build one legal 40-card singleton deck for each of {seat_count} drafted pools using the cards in that pool and the permitted post-draft lands. Preserve each seat's strongest synergies and produce decks that can consistently cast spells and win games.", "post_draft_lands": {"options": fixing_options, "limits": {"triome": 1, "shock": 2, "fetch": 2, "surveil": 1}}, "players": [{"seat": i + 1, "drafted_pool": [agent_card_dict(c) for c in pool], "draft_plan": state.get("seat_plans", [{} for _ in range(seat_count)])[i]} for i, pool in enumerate(pools)]}
        result = provider.ask(f"You are the single deckbuilding coordinator for a Magic cube draft. This cube is built around three-color archetypes, so prefer a focused three-color deck that matches each seat's draft plan. Do not discard a small number of expensive 6- or 7-mana finishers solely because they are expensive when the deck can support them. Return JSON only in this compact shape: {{decks:[{{seat:1,mainboard_names:[\"Card Name\", ...]}}, ...]}}. Return exactly {seat_count} decks and only the card names for each mainboard; do not include rationales, commentary, card objects, or any other fields. Use unlimited basic lands, and at most one triome, two shock lands, two fetch lands, and one surveil land. Each mainboard must contain exactly 40 cards, 15-18 lands, no duplicate drafted cards, and no duplicate post-draft lands.", json.dumps(prompt), max_output_tokens=max(8000, seat_count * 1600))
        returned = {int(x["seat"]) - 1: x for x in result.get("decks", [])}
    except Exception:
        returned = {}
    decks = []
    for i, pool in enumerate(pools):
        by_name = {c.name: c for c in pool}
        basics = {name: Card(name, "", 0, color, f"Basic Land — {name}", "") for name, color in BASIC_LANDS.items()}
        fixing = {name: Card(name, "", 0, colors, "Land", "") for group in POST_DRAFT_LANDS.values() for name, colors in group.items()}
        allowed = {**by_name, **basics, **fixing}; names = returned.get(i, {}).get("mainboard_names", [])
        fixing_counts = {group: sum(n in POST_DRAFT_LANDS[group] for n in names) for group in POST_DRAFT_LANDS}
        fixing_valid = fixing_counts["triome"] <= 1 and fixing_counts["shock"] <= 2 and fixing_counts["fetch"] <= 2 and fixing_counts["surveil"] <= 1
        nonbasic_names = [n for n in names if n not in basics]
        candidate_main = [allowed[n] for n in names if n in allowed]
        preferred_colors = choose_deck_colors([c for c in pool if not c.is_land])
        color_identity_valid = len(deck_identity_colors(candidate_main)) <= len(preferred_colors)
        if len(names) == 40 and len(nonbasic_names) == len(set(nonbasic_names)) and fixing_valid and color_identity_valid and all(n in allowed for n in names):
            main = [allowed[n] for n in names]
            if not 15 <= sum(c.is_land for c in main) <= 18: main, side = build_deck(pool)
            else: side = [c for c in pool if c.name not in set(names)]
        else:
            main, side = build_deck(pool)
        main = add_recommended_fixing(main)
        decks.append({"seat": i + 1, "mainboard": [card_dict(c) for c in main], "sideboard": [card_dict(c) for c in side], "source": "ai" if i in returned else "fallback", "draft_plan": state.get("seat_plans", [{} for _ in range(seat_count)])[i]})
    state["decks"] = decks
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    for deck in decks:
        write_deck_text(deck, path.with_name(f"deck{deck['seat']}.txt"))
    return state

def get_drafted_pool(state_path="draft_state.json", seat=1):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    if seat < 1 or seat > state["players"]: raise ValueError(f"Seat must be between 1 and {state['players']}")
    return {"seat": seat, "cards": state["pools"][seat - 1], "count": len(state["pools"][seat - 1]), "pack": state["pack_no"] + 1, "pick": state["pick_no"]}

def get_current_choices(state_path="draft_state.json"):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    return {"pack": state["pack_no"] + 1, "pick": state["pick_no"] + 1,
            "direction": "left" if state["pick_no"] % 2 == 0 else "right",
            "choices": {f"seat_{i + 1}": [c["name"] for c in row] for i, row in enumerate(state["active_packs"])}}

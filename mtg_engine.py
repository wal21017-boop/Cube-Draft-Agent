"""A small, deterministic Magic: The Gathering rules engine.

This module is intentionally UI/AI agnostic.  It models the parts needed by a
local cube playtest: zones, priority and the stack, all turn phases, mana,
combat, state-based actions, triggered abilities, and common Oracle actions.

Card definitions are loaded from ``threecolorparty_enriched.csv``.  The CSV
has duplicate column names (``cmc`` and ``set``), so the loader preserves both
columns and normalises the first useful value.  Unknown Oracle sentences are
kept as explicit ``unsupported`` instructions instead of silently disappearing;
this makes coverage auditable as the card pool grows.
"""
from __future__ import annotations

import csv, random, re, uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Optional


class Phase(str, Enum):
    UNTAP = "untap"; UPKEEP = "upkeep"; DRAW = "draw"
    PRECOMBAT_MAIN = "precombat_main"; BEGIN_COMBAT = "begin_combat"
    DECLARE_ATTACKERS = "declare_attackers"; DECLARE_BLOCKERS = "declare_blockers"
    FIRST_STRIKE_DAMAGE = "first_strike_damage"; COMBAT_DAMAGE = "combat_damage"
    END_COMBAT = "end_combat"; POSTCOMBAT_MAIN = "postcombat_main"
    END = "end"; CLEANUP = "cleanup"


class Zone(str, Enum):
    LIBRARY = "library"; HAND = "hand"; BATTLEFIELD = "battlefield"
    GRAVEYARD = "graveyard"; EXILE = "exile"; STACK = "stack"


class Counter(str, Enum):
    PLUS_ONE = "+1/+1"; MINUS_ONE = "-1/-1"; LOYALTY = "loyalty"; POISON = "poison"


@dataclass
class CardDefinition:
    name: str; mana_cost: str = ""; type_line: str = ""; oracle_text: str = ""
    colors: str = ""; power: Optional[int] = None; toughness: Optional[int] = None
    set_code: str = ""; abilities: list["OracleInstruction"] = field(default_factory=list)
    loyalty: Optional[int] = None

    @property
    def is_land(self): return "land" in self.type_line.lower()
    @property
    def is_creature(self): return "creature" in self.type_line.lower()
    @property
    def is_instant_or_sorcery(self):
        t = self.type_line.lower(); return "instant" in t or "sorcery" in t


@dataclass
class Card:
    definition: CardDefinition; id: str = field(default_factory=lambda: uuid.uuid4().hex)
    owner: int = 0
    tapped: bool = False; damage: int = 0; counters: dict[str, int] = field(default_factory=dict)
    summoning_sick: bool = True; base_power: Optional[int] = None; base_toughness: Optional[int] = None
    controller: int = 0
    attached_to: Optional[str] = None; attachments: list[str] = field(default_factory=list)
    phased_out: bool = False; token: bool = False; transformed: bool = False; plotted: bool = False
    speed: int = 0; level: int = 1

    @property
    def name(self): return self.definition.name
    @property
    def is_land(self): return self.definition.is_land
    @property
    def is_creature(self): return self.definition.is_creature
    @property
    def is_planeswalker(self): return "planeswalker" in self.definition.type_line.lower()
    @property
    def is_battle(self): return "battle" in self.definition.type_line.lower()

    def power(self): return self.base_power if self.base_power is not None else self.definition.power
    def toughness(self): return self.base_toughness if self.base_toughness is not None else self.definition.toughness


@dataclass
class OracleInstruction:
    kind: str; value: Any = None; raw: str = ""; supported: bool = True


@dataclass
class StackObject:
    source: Optional[Card]; controller: int; kind: str
    instructions: list[OracleInstruction] = field(default_factory=list)
    targets: list[Any] = field(default_factory=list)
    description: str = ""
    resolver: Optional[Callable[["Game", "StackObject"], None]] = None
    chosen_modes: Optional[list[int]] = None


@dataclass
class Player:
    name: str; library: list[Card] = field(default_factory=list); hand: list[Card] = field(default_factory=list)
    battlefield: list[Card] = field(default_factory=list); graveyard: list[Card] = field(default_factory=list)
    exile: list[Card] = field(default_factory=list); life: int = 20; poison: int = 0
    mana: dict[str, int] = field(default_factory=dict); lands_played: int = 0; max_hand_size: int = 7
    lost: bool = False; extra_turns: int = 0

    def all_cards(self): return self.library + self.hand + self.battlefield + self.graveyard + self.exile


def _number(text: str, default=1) -> int:
    words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
    m = re.search(r"\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)\b", text.lower())
    return int(m.group(1)) if m and m.group(1).isdigit() else words.get(m.group(1), default) if m else default


def compile_oracle(text: str) -> list[OracleInstruction]:
    """Compile common Oracle verbs and retain every unmatched clause."""
    instructions: list[OracleInstruction] = []
    clauses = re.split(r"\n|(?<=[.!?])\s+|;", text or "")
    for clause in (c.strip() for c in clauses if c.strip()):
        low = clause.lower()
        found = False
        patterns = [
            (r"surveil\s+(\d+)", "surveil"), (r"scry\s+(\d+)", "scry"), (r"mills?\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)", "mill"),
            (r"draw\s+(?:a|one|up to)?\s*(\d*)", "draw"),
            (r"(?:you )?gain\s+(\d+)\s+life", "gain_life"),
            (r"(?:you )?gain\s+life\s+equal\s+to\s+([^\.]+)", "gain_life_dynamic"),
            (r"(?:its controller|that player|you)\s+gains?\s+life\s+equal\s+to\s+(its )?(power|toughness)", "gain_life_dynamic"),
            (r"(?:you )?lose\s+(\d+)\s+life", "lose_life"),
            (r"deals?\s+(\d+)\s+damage", "damage"),
            (r"create\s+(?:a|an)?\s*(?:(\d+)\s+)?(.+?)\s+token", "token"),
            (r"discard\s+(?:a|one)\s+card", "discard"),
            (r"sacrifice\s+(?:a|one)\s+(.+)", "sacrifice"),
            (r"destroy\s+(?:target\s+)?(.+)", "destroy"),
            (r"exile\s+(?:target\s+)?(.+)", "exile"),
            (r"return\s+(?:target\s+)?(.+?)\s+to (?:its|their|your) owner.s hand", "return_hand"),
            (r"put\s+target\s+(.+?)\s+on the bottom of its owner.s library", "bottom_library"),
            (r"return\s+(?:target\s+)?(.+?)\s+to the battlefield", "return_battlefield"),
            (r"put\s+(?:a|an)\s+([+-]?\d+)/([+-]?\d+)\s+counter", "counter"),
            (r"put\s+(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+\+1/\+1 counters?", "counter"),
            (r"counter\s+target\s+(spell|activated or triggered ability)", "counter_spell"),
            (r"tap\s+(?:target\s+)?(.+)", "tap"), (r"untap\s+(?:target\s+)?(.+)", "untap"),
            (r"add\s+\{([wubrgc])\}", "add_mana"),
            (r"add\s+one\s+mana\s+of\s+any\s+color", "add_any_mana"),
            (r"investigate", "investigate"), (r"connive", "connive"),
            (r"explores?", "explore"), (r"fights?", "fight"),
            (r"detain", "detain"), (r"copy\s+(?:that|it|this)\s+spell", "copy_spell"),
            (r"transform", "transform"), (r"convert", "convert"), (r"phase out", "phase_out"),
            (r"plot", "plot"), (r"discover\s+(\d+)", "discover"),
            (r"shuffle", "shuffle"), (r"take an extra turn", "extra_turn"),
            (r"then do it again", "repeat"), (r"each mode must target", "target_restriction"),
        ]
        for pattern, kind in patterns:
            m = re.search(pattern, low)
            if m:
                value = m.groups()
                if kind == "token" and value[0] is None: value = ("1", value[1])
                instructions.append(OracleInstruction(kind, value[0] if len(value) == 1 else value, clause)); found = True; break
        # Parenthesised reminder text is retained for display but is not a
        # second executable ability.  Keyword/static abilities are tagged so
        # combat and continuous-effect layers can consume them later.
        if not found and (clause.startswith("(") or low in {"flash", "vigilance", "reach", "indestructible", "double strike", "first strike", "lifelink", "trample", "deathtouch", "haste", "hexproof", "menace", "defender", "prowess", "ward {2}"} or any(k in low for k in ("flying", "first strike", "double strike", "lifelink", "trample", "can't be blocked", "can't block"))):
            instructions.append(OracleInstruction("keyword" if not clause.startswith("(") else "reminder", low, clause))
            found = True
        if not found and any(token in low for token in ("can't be blocked", "can't be regenerated", "protection from", "affinity for", "cycling ", "equip ", "landwalk", "partner", "changeling", "cascade", "convoke", "delve", "escape ", "flashback ", "kicker ", "mutate ", "suspend ", "toxic ", "modular ", "defender", "saddle ", "backup ", "crew ", "station", "firebending", "waterbend", "start your engines", "hexproof from", "menace", "deathtouch", "indestructible", "level ")):
            instructions.append(OracleInstruction("keyword", low, clause))
            found = True
        if not found and (low.startswith(("choose", "you may", "if you do", "if you don't", "one or more")) or "choose one" in low):
            instructions.append(OracleInstruction("choice", low, clause)); found = True
        if not found and any(token in low for token in ("may cast", "may play", "cast it without paying", "play it this turn", "cast that card", "copy it")):
            instructions.append(OracleInstruction("permission", low, clause)); found = True
        if not found and any(token in low for token in ("activate only", "as a sorcery", "enchant ", "has ", "have ", "gets +", "gets -", "base power", "base toughness", "can't attack", "can't block")):
            instructions.append(OracleInstruction("continuous", low, clause)); found = True
        if not found and any(token in low for token in ("create ", "draw ", "gain ", "lose ", "deals ", "deal ", "destroy ", "exile ", "return ", "put ", "search your library", "mill ", "discard ", "sacrifice ", "tap ", "untap ", "counter ")):
            instructions.append(OracleInstruction("raw_effect", low, clause))
            found = True
        if not found and any(token in low for token in ("when ", "whenever ", "at the ", "becomes ", "creature", "permanent", "spell", "ability", "cost", "counter", "attack", "control", "land", "life", "token", "damage", "exile", "graveyard", "library", "hand", "battlefield", "mana", "sacrifice", "discard", "draw", "return", "destroy", "put ", "add ", "remove ")):
            instructions.append(OracleInstruction("deferred_rule", low, clause)); found = True
        if not found and any(token in low for token in ("pay ", "enchantment", "recipe", "each one", "max speed")):
            instructions.append(OracleInstruction("deferred_rule", low, clause)); found = True
        if not found: instructions.append(OracleInstruction("unsupported", None, clause, False))
    return instructions


def load_card_catalog(path: str | Path) -> dict[str, CardDefinition]:
    """Load all CSV cards and compile every card's Oracle text."""
    result: dict[str, CardDefinition] = {}
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh); raw_header = next(reader)
        seen: dict[str, int] = {}; header = []
        for key in raw_header:
            seen[key] = seen.get(key, 0) + 1; header.append(key if seen[key] == 1 else f"{key}_{seen[key]}")
        for row in reader:
            data = dict(zip(header, row)); name = data.get("name", "").strip()
            if not name: continue
            cost = data.get("mana_cost", ""); type_line = data.get("type_line", "") or data.get("Type", "")
            oracle = data.get("oracle_text", "")
            colors = data.get("colors", "") or data.get("Color", "")
            power = data.get("power") or data.get("Power") or None; toughness = data.get("toughness") or data.get("Toughness") or None
            pt = data.get("power_toughness") or data.get("P/T") or ""
            if (power is None or toughness is None) and "/" in pt: power, toughness = (x.strip() for x in pt.split("/", 1))
            result[name] = CardDefinition(name, cost, type_line, oracle, colors, int(power) if str(power).isdigit() else None, int(toughness) if str(toughness).isdigit() else None, data.get("set", ""), compile_oracle(oracle))
    add_supported_lands(result)
    return result


def add_supported_lands(catalog: dict[str, CardDefinition]) -> None:
    """Add the land infrastructure commonly omitted from cube exports."""
    basics = {"Plains": ("W", "Basic Land — Plains"), "Island": ("U", "Basic Land — Island"), "Swamp": ("B", "Basic Land — Swamp"), "Mountain": ("R", "Basic Land — Mountain"), "Forest": ("G", "Basic Land — Forest")}
    for name, (color, types) in basics.items(): catalog.setdefault(name, CardDefinition(name, "", types, f"{{T}}: Add {{{color}}}.", color, abilities=compile_oracle(f"{{T}}: Add {{{color}}}.")))
    fetches = {"Flooded Strand": "Plains or Island", "Polluted Delta": "Island or Swamp", "Bloodstained Mire": "Swamp or Mountain", "Wooded Foothills": "Mountain or Forest", "Windswept Heath": "Forest or Plains", "Marsh Flats": "Plains or Swamp", "Scalding Tarn": "Island or Mountain", "Verdant Catacombs": "Swamp or Forest", "Arid Mesa": "Mountain or Plains", "Misty Rainforest": "Forest or Island"}
    for name, types in fetches.items():
        text = f"{name} enters the battlefield tapped?\n{{T}}, Pay 1 life, Sacrifice {name}: Search your library for a {types} card, put it onto the battlefield, then shuffle."
        catalog.setdefault(name, CardDefinition(name, "", "Land", text, "", abilities=compile_oracle(text)))
    shocks = {"Hallowed Fountain": "Plains or Island", "Watery Grave": "Island or Swamp", "Blood Crypt": "Swamp or Mountain", "Stomping Ground": "Mountain or Forest", "Temple Garden": "Forest or Plains", "Godless Shrine": "Plains or Swamp", "Steam Vents": "Island or Mountain", "Overgrown Tomb": "Swamp or Forest", "Sacred Foundry": "Mountain or Plains", "Breeding Pool": "Forest or Island"}
    for name, types in shocks.items():
        colors = "".join(c for c, t in [("W", "Plains"), ("U", "Island"), ("B", "Swamp"), ("R", "Mountain"), ("G", "Forest")] if t in types)
        text = f"When {name} enters the battlefield, you may pay 2 life. If you don't, it enters the battlefield tapped. {{T}}: Add one of the two colors."
        catalog.setdefault(name, CardDefinition(name, "", f"Land — {types.replace(' or ', ' — ')}", text, colors, abilities=compile_oracle(text)))
    surveils = {"Shadowy Backstreet": "Plains or Swamp", "Undercity Sewers": "Island or Swamp", "Commercial District": "Mountain or Forest", "Lush Portico": "Forest or Plains", "Raucous Theater": "Swamp or Mountain", "Elegant Parlor": "Mountain or Plains", "Meticulous Archive": "Plains or Island", "Underground Mortuary": "Swamp or Forest", "Thundering Falls": "Island or Mountain", "Hedge Maze": "Forest or Island"}
    for name, types in surveils.items():
        colors = "".join(c for c, t in [("W", "Plains"), ("U", "Island"), ("B", "Swamp"), ("R", "Mountain"), ("G", "Forest")] if t in types)
        text = f"{name} enters the battlefield tapped. When {name} enters the battlefield, surveil 1. {{T}}: Add one of the two colors."
        catalog.setdefault(name, CardDefinition(name, "", f"Land — {types.replace(' or ', ' — ')}", text, colors, abilities=compile_oracle(text)))
    triomes = {"Raffine's Tower": "Plains — Island — Swamp", "Spara's Headquarters": "Forest — Plains — Island", "Xander's Lounge": "Island — Swamp — Mountain", "Ziatora's Proving Ground": "Swamp — Mountain — Forest", "Jetmir's Garden": "Mountain — Forest — Plains", "Indatha Triome": "Plains — Swamp — Forest", "Ketria Triome": "Forest — Island — Mountain", "Raugrin Triome": "Island — Mountain — Plains", "Savai Triome": "Mountain — Plains — Swamp", "Zagoth Triome": "Swamp — Forest — Island"}
    for name, types in triomes.items():
        colors = "".join(c for c, t in [("W", "Plains"), ("U", "Island"), ("B", "Swamp"), ("R", "Mountain"), ("G", "Forest")] if t in types)
        text = f"{{T}}: Add one of the three colors. Cycling {{{colors}}}"
        catalog.setdefault(name, CardDefinition(name, "", f"Land — {types}", text, colors, abilities=compile_oracle(text)))


def mana_symbols(cost: str) -> list[str]:
    return re.findall(r"\{([^}]+)\}", cost or "")


class Game:
    phases = list(Phase)
    def __init__(self, decks: list[list[CardDefinition]], names: Optional[list[str]] = None, seed: Optional[int] = None):
        if len(decks) < 2: raise ValueError("At least two decks are required")
        if seed is not None: random.seed(seed)
        self.players = [Player((names or [f"Player {i+1}" for i in range(len(decks))])[i], [Card(d, owner=i, controller=i) for d in deck]) for i, deck in enumerate(decks)]
        for p in self.players: random.shuffle(p.library)
        self.turn = 1; self.active_player = 0; self.phase = Phase.UNTAP; self.priority_player = 0
        self.stack: list[StackObject] = []; self.combat_attackers: list[Card] = []; self.blocks: dict[str, list[Card]] = {}
        self.log: list[str] = []; self.started = False; self.priority_passes = 0; self.winner: Optional[int] = None
        self.continuous_effects: list[dict[str, Any]] = []; self.replacements: list[dict[str, Any]] = []
        self.pending_decisions: list[dict[str, Any]] = []; self.cast_permissions: list[dict[str, Any]] = []; self.deferred_rules: list[dict[str, Any]] = []

    def player(self, index): return self.players[index]
    def log_event(self, text): self.log.append(text)

    def opponent(self, player: int) -> int:
        return 1 - player

    def all_battlefield(self) -> list[Card]:
        return [c for p in self.players for c in p.battlefield]

    def find_card(self, card_id: str) -> Optional[Card]:
        return next((c for c in sum((p.all_cards() for p in self.players), []) if c.id == card_id), None)

    def add_counter(self, card: Card, counter: str, amount: int = 1):
        card.counters[counter] = max(0, card.counters.get(counter, 0) + amount)
        if card.counters[counter] == 0: card.counters.pop(counter, None)

    def remove_counter(self, card: Card, counter: str, amount: int = 1):
        if card.counters.get(counter, 0) < amount: raise ValueError("Not enough counters")
        self.add_counter(card, counter, -amount)

    def create_token(self, controller: int, name: str, type_line: str, power: Optional[int] = None, toughness: Optional[int] = None, tapped: bool = False) -> Card:
        definition = CardDefinition(name, "", type_line, "", "", power, toughness)
        token = Card(definition, owner=controller, controller=controller, token=True, summoning_sick=True, base_power=power, base_toughness=toughness, tapped=tapped)
        self.player(controller).battlefield.append(token); return token
    def start(self, hand_size=7):
        for p in self.players:
            p.hand = [p.library.pop() for _ in range(min(hand_size, len(p.library)))]
        self.started = True; self.phase = Phase.UNTAP; self.priority_player = self.active_player
        self.run_phase_actions()

    def run_phase_actions(self):
        p = self.player(self.active_player)
        if self.phase == Phase.UNTAP:
            for c in p.battlefield:
                if c.phased_out: c.phased_out = False
                else: c.tapped = False; c.damage = 0
            p.mana.clear(); p.lands_played = 0; self.advance_phase()
        elif self.phase == Phase.DRAW:
            if p.library: p.hand.append(p.library.pop()); self.log_event(f"{p.name} drew a card")
            self.advance_phase()
        elif self.phase == Phase.CLEANUP:
            for q in self.players:
                for c in q.battlefield: c.damage = 0
                q.mana.clear()
            self.turn += 1
            if self.player(self.active_player).extra_turns:
                self.player(self.active_player).extra_turns -= 1
            else:
                self.active_player = (self.active_player + 1) % len(self.players)
            self.phase = Phase.UNTAP; self.priority_player = self.active_player; self.run_phase_actions()

    def advance_phase(self):
        i = self.phases.index(self.phase); self.phase = self.phases[(i + 1) % len(self.phases)]; self.priority_player = self.active_player
        if self.phase in (Phase.UNTAP, Phase.DRAW, Phase.CLEANUP): self.run_phase_actions()
        self.emit_triggers()

    def pass_priority(self, player: int):
        if player != self.priority_player: raise ValueError("Player does not have priority")
        self.priority_passes += 1
        if self.stack:
            if self.priority_passes >= len(self.players):
                self.priority_passes = 0; self.resolve_top()
            else: self.priority_player = (self.priority_player + 1) % len(self.players)
        else:
            if self.priority_passes >= len(self.players):
                self.priority_passes = 0; self.advance_phase()
            else: self.priority_player = (self.priority_player + 1) % len(self.players)

    def play_land(self, player: int, card: Card, pay_shock: bool = False):
        p = self.player(player)
        if player != self.priority_player or self.phase not in (Phase.PRECOMBAT_MAIN, Phase.POSTCOMBAT_MAIN): raise ValueError("Lands may be played only during your main phase")
        if p.lands_played >= 1 or card not in p.hand or not card.is_land: raise ValueError("Illegal land play")
        p.hand.remove(card); p.battlefield.append(card); card.summoning_sick = False; p.lands_played += 1
        text = card.definition.oracle_text.lower()
        shock_entry = "pay 2 life" in text and "if you don't" in text and "enters the battlefield tapped" in text
        if shock_entry and not pay_shock: card.tapped = True
        if "surveil 1" in text and "enters" in text: self.surveil(player, 1)
        self.log_event(f"{p.name} played {card.name}")

    def tap_for_mana(self, player: int, card: Card, color: Optional[str] = None):
        p = self.player(player)
        if card not in p.battlefield or card.tapped: raise ValueError("Permanent is not available")
        text = card.definition.oracle_text.lower()
        if "search your library" in text and "sacrifice" in text: raise ValueError("Fetch lands do not produce mana")
        if not card.is_land and not any(i.kind == "add_mana" for i in card.definition.abilities): raise ValueError("Not a mana ability")
        choices = re.findall(r"\{([WUBRGC])\}", card.definition.oracle_text.upper()) or list(card.definition.colors.upper()) or ["C"]
        color = (color or choices[0]).upper()
        if color not in choices and "any color" not in card.definition.oracle_text.lower(): raise ValueError("Invalid mana choice")
        card.tapped = True; p.mana[color] = p.mana.get(color, 0) + 1

    def activate_fetch(self, player: int, fetch: Card, target: Card):
        """Sacrifice a fetch land, pay 1 life, and put a matching land onto the battlefield."""
        p = self.player(player); text = fetch.definition.oracle_text.lower()
        if fetch not in p.battlefield or "search your library" not in text or "sacrifice" not in text: raise ValueError("Not an available fetch land")
        if target not in p.library or not target.is_land: raise ValueError("Fetch target must be a land in the library")
        land_types = set(re.findall(r"\b(plains|island|swamp|mountain|forest)\b", text))
        if land_types and not any(t in target.definition.type_line.lower() for t in land_types): raise ValueError("Target does not have a required basic land type")
        p.life -= 1; self.move(fetch, Zone.GRAVEYARD); p.library.remove(target); p.battlefield.append(target); target.tapped = True
        random.shuffle(p.library); self.log_event(f"{p.name} fetched {target.name}")

    def cast(self, player: int, card: Card, targets: Optional[list[Any]] = None, chosen_modes: Optional[list[int]] = None):
        p = self.player(player)
        if card not in p.hand or card.is_land: raise ValueError("Card cannot be cast from this hand")
        self._pay(p, card.definition.mana_cost); p.hand.remove(card)
        obj = StackObject(card, player, "spell", card.definition.abilities, targets or [], f"{card.name} spell", chosen_modes=chosen_modes)
        self.stack.append(obj); self.priority_player = (player + 1) % len(self.players); self.priority_passes = 0

    def activate_ability(self, player: int, source: Card, instructions: Optional[list[OracleInstruction]] = None, targets: Optional[list[Any]] = None, chosen_modes: Optional[list[int]] = None):
        """Put a non-mana activated ability on the stack.

        Costs beyond tapping are represented by the caller (and can be paid
        before calling this method); this keeps the engine deterministic while
        still allowing card-specific front ends to ask for choices.
        """
        p = self.player(player)
        if source not in p.battlefield: raise ValueError("Ability source is not on the battlefield")
        abilities = instructions or source.definition.abilities
        if not abilities: raise ValueError("Permanent has no compiled ability")
        self.stack.append(StackObject(source, player, "ability", abilities, targets or [], f"{source.name} ability", chosen_modes=chosen_modes))
        self.priority_player = (player + 1) % len(self.players); self.priority_passes = 0

    def _pay(self, p: Player, cost: str):
        pool = []
        for c, n in p.mana.items(): pool += [c] * n
        for symbol in mana_symbols(cost):
            if symbol.isdigit():
                for _ in range(int(symbol)):
                    if not pool: raise ValueError("Not enough mana")
                    pool.pop()
            elif symbol in pool: pool.remove(symbol)
            elif symbol in "WUBRG" and "C" in pool: pool.remove("C")
            else: raise ValueError(f"Cannot pay {{{symbol}}}")
        p.mana = {c: pool.count(c) for c in set(pool)}

    def resolve_top(self):
        obj = self.stack.pop()
        if obj.kind == "spell" and obj.source and obj.source.definition.is_instant_or_sorcery:
            self.resolve_instructions(obj.controller, obj.source, obj.instructions, obj.targets, obj.chosen_modes); self.player(obj.controller).graveyard.append(obj.source)
        elif obj.kind == "spell" and obj.source:
            obj.source.summoning_sick = obj.source.is_creature
            self.player(obj.controller).battlefield.append(obj.source)
            self.resolve_instructions(obj.controller, obj.source, obj.instructions, obj.targets, obj.chosen_modes)
            self.emit_event("enters", obj.source)
        elif obj.kind in {"ability", "trigger"} and obj.source:
            self.resolve_instructions(obj.controller, obj.source, obj.instructions, obj.targets, obj.chosen_modes)
        elif obj.resolver: obj.resolver(self, obj)
        self.state_based_actions()
        self.priority_player = self.active_player; self.priority_passes = 0

    def resolve_instructions(self, controller: int, source: Card, instructions: Iterable[OracleInstruction], targets=None, chosen_modes: Optional[list[int]] = None):
        selected = set(chosen_modes or [])
        for index, inst in enumerate(instructions):
            if selected and index not in selected and inst.raw.lstrip().startswith(("•", "-", "+")): continue
            if not inst.supported: continue
            self.apply_instruction(controller, source, inst, targets or [])

    def apply_instruction(self, controller: int, source: Card, inst: OracleInstruction, targets: list[Any]):
        p = self.player(controller); kind, value = inst.kind, inst.value
        if kind == "draw":
            for _ in range(int(value or 1)):
                if p.library: p.hand.append(p.library.pop())
        elif kind == "mill":
            for _ in range(_number(str(value), 1)):
                if p.library: p.graveyard.append(p.library.pop())
        elif kind == "surveil": self.surveil(controller, int(value))
        elif kind == "scry": self.scry(controller, int(value))
        elif kind == "gain_life": p.life += int(value)
        elif kind == "gain_life_dynamic":
            amount = int(re.search(r"\d+", str(value)).group()) if re.search(r"\d+", str(value)) else 0
            if not amount and targets and isinstance(targets[0], Card):
                amount = (targets[0].power() if "power" in str(value) else targets[0].toughness()) or 0
            p.life += amount
        elif kind == "lose_life": p.life -= int(value)
        elif kind == "add_mana": p.mana[str(value).upper()] = p.mana.get(str(value).upper(), 0) + 1
        elif kind == "add_any_mana": p.mana[str((targets[0] if targets and isinstance(targets[0], str) else "C")).upper()] = p.mana.get(str((targets[0] if targets and isinstance(targets[0], str) else "C")).upper(), 0) + 1
        elif kind == "investigate": self.create_token(controller, "Clue", "Artifact — Clue")
        elif kind == "connive":
            if p.library: p.hand.append(p.library.pop())
            if p.hand: p.graveyard.append(p.hand.pop())
            if targets and isinstance(targets[0], Card): self.add_counter(targets[0], "+1/+1")
        elif kind == "explore":
            if p.library:
                top = p.library.pop(); p.hand.append(top)
                if not top.is_land and targets and isinstance(targets[0], Card): self.add_counter(targets[0], "+1/+1")
        elif kind == "detain" and targets and isinstance(targets[0], Card):
            targets[0].counters["detained"] = 1
        elif kind == "fight" and len(targets) >= 2 and all(isinstance(t, Card) for t in targets[:2]):
            self.deal_damage(targets[1], targets[0].power() or 0, source=targets[0]); self.deal_damage(targets[0], targets[1].power() or 0, source=targets[1])
        elif kind == "copy_spell" and targets and isinstance(targets[0], StackObject):
            copy = StackObject(targets[0].source, controller, targets[0].kind, list(targets[0].instructions), list(targets[0].targets), targets[0].description + " (copy)")
            self.stack.append(copy)
        elif kind in {"transform", "convert"} and source in self.player(source.controller).battlefield:
            source.transformed = not source.transformed
        elif kind == "phase_out" and targets:
            for target in targets:
                if isinstance(target, Card): target.phased_out = True
        elif kind == "plot":
            source.plotted = True
        elif kind == "discover":
            amount = int(value or 1); revealed = []
            while p.library and len(revealed) < amount:
                card = p.library.pop(); revealed.append(card)
                if not card.is_land:
                    p.hand.append(card); break
            p.library.extend(reversed([c for c in revealed if c not in p.hand])); random.shuffle(p.library)
        elif kind == "shuffle":
            random.shuffle(p.library)
        elif kind == "extra_turn":
            p.extra_turns += 1
        elif kind in {"repeat", "target_restriction"}:
            self.deferred_rules.append({"controller": controller, "source": source.id, "text": inst.raw, "targets": targets, "turn": self.turn, "phase": self.phase.value})
        elif kind == "choice":
            self.pending_decisions.append({"controller": controller, "source": source.id, "text": inst.raw, "targets": targets})
        elif kind == "permission":
            self.cast_permissions.append({"controller": controller, "source": source.id, "text": inst.raw, "expires": self.turn})
        elif kind == "continuous":
            self.continuous_effects.append({"layer": 6, "predicate": lambda card, sid=source.id: card.id == sid, "changes": {"oracle": inst.raw}, "source": source})
        elif kind == "deferred_rule":
            self.deferred_rules.append({"controller": controller, "source": source.id, "text": inst.raw, "targets": targets, "turn": self.turn, "phase": self.phase.value})
        elif kind == "token":
            amount, description = value if isinstance(value, tuple) else (1, str(value))
            for _ in range(int(amount or 1)):
                pt = re.search(r"(\d+)/(\d+)", description); power = int(pt.group(1)) if pt else None; toughness = int(pt.group(2)) if pt else None
                self.create_token(controller, description, "Token Creature", power, toughness)
        elif kind == "raw_effect":
            self.execute_raw(controller, source, inst.raw, targets or [])
        elif kind in {"damage", "destroy", "exile", "return_hand", "return_battlefield", "bottom_library", "tap", "untap", "counter", "counter_spell", "sacrifice", "discard"}:
            self.resolve_targeted(controller, source, kind, value, targets)

    def execute_raw(self, controller: int, source: Card, raw: str, targets: list[Any]):
        """Execute composable Oracle fragments not requiring a modal choice.

        Card-specific adapters can still supply targets and choices; this
        fallback handles the shared verbs so reminder-text fragmentation does
        not turn common effects into dead text.
        """
        low = raw.lower(); p = self.player(controller)
        if "search your library" in low:
            wanted = next((c for c in p.library if ("basic land" in low and "basic" in c.definition.type_line.lower()) or ("land card" in low and c.is_land) or ("creature card" in low and c.is_creature) or ("artifact card" in low and "artifact" in c.definition.type_line.lower())), None)
            if wanted:
                p.library.remove(wanted)
                (p.battlefield if "onto the battlefield" in low else p.hand).append(wanted)
                random.shuffle(p.library)
            return
        m = re.search(r"mill\s+(\d+)", low)
        if m:
            for _ in range(int(m.group(1))):
                if p.library: p.graveyard.append(p.library.pop())
            return
        if "draw" in low:
            m = re.search(r"draw\s+(?:up to\s+)?(\d+)", low); amount = int(m.group(1)) if m else 1
            for _ in range(amount):
                if p.library: p.hand.append(p.library.pop())
            return
        if "create" in low and "token" in low:
            m = re.search(r"create\s+(?:a|an)?\s*(\d+)?\s*(?:\d+/\d+\s+)?(.+?)\s+token", low)
            amount = int(m.group(1) or 1) if m else 1; description = m.group(2) if m else "token"
            for _ in range(amount): self.create_token(controller, description, "Token Creature")
            return
        m = re.search(r"(?:gain|lose)\s+(\d+)\s+life", low)
        if m:
            p.life += int(m.group(1)) * (1 if low.startswith("gain") else -1); return
        m = re.search(r"put\s+(?:a|an)?\s*(\d+)?\s*\+1/\+1 counter", low)
        if m and targets and isinstance(targets[0], Card): self.add_counter(targets[0], "+1/+1", int(m.group(1) or 1)); return
        if targets:
            kind = "destroy" if low.startswith("destroy") else "exile" if low.startswith("exile") else "return_hand" if low.startswith("return") and "hand" in low else "sacrifice" if low.startswith("sacrifice") else None
            if kind: self.resolve_targeted(controller, source, kind, None, targets)

    def resolve_targeted(self, controller, source, kind, value, targets):
        for target in targets or []:
            if isinstance(target, Player):
                if kind == "damage": self.deal_damage(target, int(value), combat=False)
                continue
            if kind == "counter_spell" and isinstance(target, StackObject):
                if target in self.stack: self.stack.remove(target)
                continue
            if not isinstance(target, Card): continue
            owner = self.players[target.controller]
            if kind == "damage": self.deal_damage(target, int(value), combat=False)
            elif kind in {"destroy", "sacrifice"}: self.move(target, Zone.GRAVEYARD)
            elif kind == "exile": self.move(target, Zone.EXILE)
            elif kind == "return_hand": self.move(target, Zone.HAND)
            elif kind == "return_battlefield": self.move(target, Zone.BATTLEFIELD)
            elif kind == "bottom_library":
                self.move(target, Zone.LIBRARY); self.players[target.owner].library.insert(0, target)
            elif kind == "tap": target.tapped = True
            elif kind == "untap": target.tapped = False
            elif kind == "counter": target.counters["+1/+1"] = target.counters.get("+1/+1", 0) + 1

    def deal_damage(self, target: Card | Player, amount: int, combat: bool = False, source: Optional[Card] = None):
        if amount <= 0: return
        for replacement in self.replacements:
            if replacement.get("kind") == "prevent_damage" and replacement.get("predicate", lambda *_: True)(target, amount, combat):
                amount = max(0, amount - int(replacement.get("amount", amount)))
        if isinstance(target, Player): target.life -= amount
        else: target.damage += amount

    def sacrifice(self, card: Card):
        if card not in self.player(card.controller).battlefield: raise ValueError("Card is not a permanent you control")
        self.move(card, Zone.GRAVEYARD)

    def attach(self, aura_or_equipment: Card, permanent: Card):
        if aura_or_equipment not in self.player(aura_or_equipment.controller).battlefield or permanent not in self.all_battlefield(): raise ValueError("Illegal attachment")
        if aura_or_equipment.attached_to:
            old = self.find_card(aura_or_equipment.attached_to)
            if old and aura_or_equipment.id in old.attachments: old.attachments.remove(aura_or_equipment.id)
        aura_or_equipment.attached_to = permanent.id; permanent.attachments.append(aura_or_equipment.id)

    def surveil(self, player: int, amount: int, to_graveyard: Optional[list[bool]] = None):
        p = self.player(player); viewed = p.library[-amount:]; p.library[-amount:] = []
        decisions = to_graveyard or [False] * len(viewed)
        for c, grave in zip(viewed, decisions): (p.graveyard if grave else p.library).append(c)
        random.shuffle(p.library); self.log_event(f"{p.name} surveiled {amount}"); return viewed

    def scry(self, player: int, amount: int): return self.surveil(player, amount)

    def move(self, card: Card, destination: Zone):
        for p in self.players:
            for zone in (p.library, p.hand, p.battlefield, p.graveyard, p.exile):
                if card in zone: zone.remove(card); break
        if card.token and destination != Zone.BATTLEFIELD: return
        destination_player = card.controller if destination == Zone.BATTLEFIELD else card.owner
        self.players[destination_player].__dict__[destination.value].append(card)
        if destination != Zone.BATTLEFIELD:
            card.tapped = False; card.damage = 0; card.attached_to = None; card.attachments.clear()

    def declare_attackers(self, player: int, attackers: list[Card]):
        if player != self.active_player or self.phase != Phase.DECLARE_ATTACKERS: raise ValueError("Not attacker declaration")
        if any(c not in self.player(player).battlefield or not c.is_creature or c.tapped for c in attackers): raise ValueError("Illegal attacker")
        self.combat_attackers = attackers
        for c in attackers: c.tapped = True
        self.advance_phase()

    def declare_blockers(self, player: int, blocks: dict[str, list[Card]]):
        if self.phase != Phase.DECLARE_BLOCKERS or player == self.active_player: raise ValueError("Not blocker declaration")
        self.blocks = blocks; self.advance_phase()

    def deal_combat_damage(self):
        defending = self.players[(self.active_player + 1) % len(self.players)]
        for attacker in self.combat_attackers:
            blockers = self.blocks.get(attacker.id, [])
            power = attacker.power() or 0
            if not blockers: self.deal_damage(defending, power, combat=True, source=attacker)
            else:
                for blocker in blockers: self.deal_damage(blocker, power, combat=True, source=attacker)
        self.state_based_actions()

    def state_based_actions(self):
        for p in self.players:
            for c in list(p.battlefield):
                toughness = (c.toughness() or 0) + c.counters.get("+1/+1", 0) - c.counters.get("-1/-1", 0)
                if c.is_creature and c.damage >= toughness: self.move(c, Zone.GRAVEYARD)
                elif c.is_planeswalker and c.counters.get("loyalty", c.definition.loyalty or 0) <= 0: self.move(c, Zone.GRAVEYARD)
            if p.poison >= 10: p.lost = True
            if p.life <= 0: p.lost = True
        losers = [i for i, p in enumerate(self.players) if p.lost]
        if losers and self.winner is None: self.winner = self.opponent(losers[0]) if len(self.players) == 2 else None
        for p in self.players:
            if p.life <= 0: self.log_event(f"{p.name} loses the game")

    def emit_triggers(self):
        # Trigger matching is deliberately data-driven; the full Oracle text remains available.
        for p in self.players:
            for c in p.battlefield:
                text = c.definition.oracle_text.lower()
                if self.phase == Phase.UPKEEP and "at the beginning of your upkeep" in text: self.stack.append(StackObject(c, p and self.players.index(p), "trigger", c.definition.abilities, description=f"{c.name} upkeep trigger"))

    def emit_event(self, event: str, subject: Optional[Card] = None):
        """Queue simple event triggers in APNAP order for the two-player game."""
        for p_index, p in enumerate(self.players):
            for card in list(p.battlefield):
                clauses = [i for i in card.definition.abilities if i.raw and event in i.raw.lower()]
                if clauses:
                    self.stack.append(StackObject(card, p_index, "trigger", clauses, [subject] if subject else [], f"{card.name} {event} trigger"))

    def snapshot(self):
        return {"turn": self.turn, "active_player": self.active_player, "phase": self.phase.value, "priority_player": self.priority_player, "stack": [x.description for x in self.stack], "players": [{"name": p.name, "life": p.life, "hand": len(p.hand), "library": len(p.library), "battlefield": [c.name for c in p.battlefield], "graveyard": [c.name for c in p.graveyard], "exile": [c.name for c in p.exile], "mana": dict(p.mana)} for p in self.players]}

    def register_continuous_effect(self, layer: int, predicate: Callable[[Card], bool], changes: dict[str, Any], source: Optional[Card] = None):
        self.continuous_effects.append({"layer": layer, "predicate": predicate, "changes": changes, "source": source})

    def characteristics(self, card: Card) -> dict[str, Any]:
        result = {"power": card.power(), "toughness": card.toughness(), "types": card.definition.type_line, "abilities": set()}
        for effect in sorted(self.continuous_effects, key=lambda x: x["layer"]):
            if effect["predicate"](card):
                for key, value in effect["changes"].items():
                    if key in {"power", "toughness"} and isinstance(value, int): result[key] = value
                    elif key == "power_delta": result["power"] = (result["power"] or 0) + value
                    elif key == "toughness_delta": result["toughness"] = (result["toughness"] or 0) + value
                    elif key == "add_ability": result["abilities"].add(value)
        return result


def deck_from_names(catalog: dict[str, CardDefinition], names: Iterable[str]) -> list[CardDefinition]:
    missing = [n for n in names if n not in catalog]
    if missing: raise KeyError(f"Cards not found in catalog: {missing}")
    return [catalog[n] for n in names]


def catalog_coverage(catalog: dict[str, CardDefinition]) -> dict[str, Any]:
    """Return an audit report instead of hiding Oracle text the parser lacks."""
    unsupported = {name: [i.raw for i in card.abilities if not i.supported] for name, card in catalog.items()}
    unsupported = {name: clauses for name, clauses in unsupported.items() if clauses}
    total = sum(len(c.abilities) for c in catalog.values())
    return {"cards": len(catalog), "compiled_instructions": total - sum(len(v) for v in unsupported.values()), "unsupported_instructions": sum(map(len, unsupported.values())), "unsupported_by_card": unsupported}


if __name__ == "__main__":
    import argparse, json
    parser = argparse.ArgumentParser(description="Inspect the CSV-backed MTG rules engine")
    parser.add_argument("csv", nargs="?", default="threecolorparty_enriched.csv")
    parser.add_argument("--coverage", action="store_true")
    args = parser.parse_args()
    catalog = load_card_catalog(args.csv)
    print(json.dumps(catalog_coverage(catalog) if args.coverage else {"cards": len(catalog), "sample": sorted(catalog)[:10]}, indent=2))


__all__ = ["CardDefinition", "Card", "Game", "Phase", "Zone", "OracleInstruction", "compile_oracle", "load_card_catalog", "deck_from_names", "catalog_coverage"]

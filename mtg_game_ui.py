"""Simple local browser UI for the two-player MTG engine.

Examples:
    python mtg_game_ui.py --deck1 deck_a.txt --deck2 deck_b.txt
    python mtg_game_ui.py --state draft_state.json --mode ai-ai

Deck files may be plain text (``4 Lightning Bolt``), CSV files with a
``name`` column, or JSON files containing a list of card names.  A draft state
JSON produced by ``cube_draft_lab.py pack-build`` may be supplied with
``--state``; its first two ``decks[*].mainboard`` lists are used.
"""
from __future__ import annotations

import argparse, csv, json, random, re, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mtg_engine import Card, CardDefinition, Game, Phase, Zone, deck_from_names, load_card_catalog


class GameAgent:
    """OpenAI-backed action agent; the deterministic engine remains authoritative."""
    def __init__(self, model: str | None = None):
        from ai_agents import OpenAIProvider
        self.provider = OpenAIProvider(model)

    def choose(self, game: Game, player: int, legal_actions: list[dict[str, Any]]) -> dict[str, Any]:
        own = game.player(player)
        public = {"turn": game.turn, "phase": game.phase.value, "active_player": game.active_player,
                  "priority_player": game.priority_player, "stack": [x.description for x in game.stack],
                  "you": {"life": own.life, "hand": [card_json(c) for c in own.hand], "battlefield": [card_json(c) for c in own.battlefield], "mana": own.mana},
                  "opponent": {"life": game.player(1 - player).life, "battlefield": [card_json(c) for c in game.player(1 - player).battlefield]}}
        result = self.provider.ask(
            "You are a Magic: The Gathering game-playing agent. Choose exactly one action from legal_actions. "
            "Return JSON with action equal to one legal action object and a brief rationale. Never invent card ids or actions.",
            json.dumps({"player": player + 1, "state": public, "legal_actions": legal_actions}))
        action = result.get("action", result)
        if not isinstance(action, dict) or action not in legal_actions:
            raise ValueError("Agent returned an action that was not legal")
        return action

    def choose_turn(self, game: Game, player: int, legal_actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        own = game.player(player)
        state = {"turn": game.turn, "phase": game.phase.value, "active_player": game.active_player,
                 "you": {"life": own.life, "hand": [card_json(c) for c in own.hand], "battlefield": [card_json(c) for c in own.battlefield], "mana": own.mana},
                 "opponent": {"life": game.player(1 - player).life, "battlefield": [card_json(c) for c in game.player(1 - player).battlefield]}}
        result = self.provider.ask(
            "You are a Magic: The Gathering turn-planning agent. Return JSON with an actions array. "
            "Plan the entire active player's turn in order, including playing lands, tapping mana, casting, "
            "attacking, blocking when relevant, and passing priority. Use only the supplied action templates and card ids. "
            "Do not include actions for the opponent. A short plan ending in pass is valid.",
            json.dumps({"player": player + 1, "state": state, "legal_action_templates": legal_actions}))
        actions = result.get("actions", [])
        if not isinstance(actions, list) or not all(isinstance(a, dict) for a in actions): raise ValueError("Agent returned an invalid turn plan")
        return actions[:40]


def _expand_names(items: list[str], catalog: dict[str, CardDefinition]) -> list[CardDefinition]:
    names: list[str] = []
    for item in items:
        line = str(item).strip()
        if not line: continue
        match = re.match(r"^(\d+)\s*[xX]?\s+(.+?)\s*$", line)
        if match: names.extend([match.group(2).strip()] * int(match.group(1)))
        else: names.append(line)
    return deck_from_names(catalog, names)


def load_deck_file(path: str | Path, catalog: dict[str, CardDefinition]) -> list[CardDefinition]:
    path = Path(path)
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        names: list[str] = []
        for row in rows:
            if row.get("board", "mainboard").lower() not in ("mainboard", "main", ""): continue
            qty = int(row.get("count") or row.get("quantity") or row.get("qty") or 1)
            names.extend([row.get("name", "")] * qty)
        return _expand_names(names, catalog)
    data = json.loads(path.read_text(encoding="utf-8")) if path.suffix.lower() == ".json" else None
    if data is not None:
        if isinstance(data, list): return _expand_names([str(x) for x in data], catalog)
        if isinstance(data, dict):
            cards = data.get("mainboard", data.get("cards", data.get("deck", [])))
            if isinstance(cards, dict):
                return _expand_names([f"{v} {k}" for k, v in cards.items()], catalog)
            return _expand_names([x.get("name", "") if isinstance(x, dict) else str(x) for x in cards], catalog)
    lines: list[str] = []
    sideboard = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped.startswith("//"):
            line = stripped[2:].strip()
            if line.lower().rstrip(":") in {"sideboard", "side board", "sb"}:
                sideboard = True
            continue
        # Preserve split-card names such as "Flesh // Blood". Only # is an
        # inline comment marker; // comments must occupy the whole line.
        line = raw.split("#", 1)[0].strip()
        header = line.lower().rstrip(":")
        if header in {"sideboard", "side board", "sb"}:
            sideboard = True
            continue
        if sideboard or not line:
            continue
        lines.append(line)
    return _expand_names(lines, catalog)


def load_state_decks(path: str | Path, catalog: dict[str, CardDefinition]) -> list[list[CardDefinition]]:
    state = json.loads(Path(path).read_text(encoding="utf-8"))
    decks = state.get("decks", [])
    if len(decks) < 2: raise ValueError("State JSON must contain at least two decks")
    result = []
    for deck in decks[:2]:
        result.append(_expand_names([f"{x.get('name', '')}" for x in deck.get("mainboard", [])], catalog))
    return result


def card_json(card: Card) -> dict[str, Any]:
    return {"id": card.id, "name": card.name, "type_line": card.definition.type_line, "mana_cost": card.definition.mana_cost,
            "oracle_text": card.definition.oracle_text, "tapped": card.tapped, "damage": card.damage,
            "counters": dict(card.counters), "power": card.power(), "toughness": card.toughness(),
            "token": card.token, "summoning_sick": card.summoning_sick}


def json_safe(value: Any) -> Any:
    """Convert engine objects inside triggers/decisions into replay data."""
    if isinstance(value, Card): return {"id": value.id, "name": value.name, "type_line": value.definition.type_line}
    if isinstance(value, dict): return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None: return value
    return str(value)


class Session:
    def __init__(self, catalog, decks, replay_path, model: str | None = None):
        self.catalog = catalog; self.decks = decks; self.replay_path = Path(replay_path); self.mode = "human-human"; self.model = model
        self.game: Game | None = None; self.replay: list[dict[str, Any]] = []; self.lock = threading.RLock(); self.in_pump = False; self.seed = None
        self.turn_plans: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.agent = None
        if model:
            try: self.agent = GameAgent(model)
            except Exception as exc: print(f"Agent unavailable; using fallback AI: {exc}")

    def start(self, mode: str):
        with self.lock:
            self.mode = mode; self.seed = secrets.randbits(64); self.game = Game(self.decks, names=["Player 1", "Player 2"], seed=self.seed); self.game.start(); self.replay = []; self.turn_plans = {}
            self.record("start", -1, {"mode": mode, "seed": self.seed, "agent": bool(self.agent)})
            self.pump_ai()

    def snap(self) -> dict[str, Any]:
        with self.lock:
            if not self.game: return {"started": False, "mode": self.mode}
            g = self.game
            return {"started": True, "mode": self.mode, "seed": self.seed, "agent": bool(self.agent), "turn": g.turn, "phase": g.phase.value,
                    "active_player": g.active_player, "priority_player": g.priority_player, "winner": g.winner,
                    "stack": [x.description for x in g.stack], "pending_decisions": json_safe(g.pending_decisions[-5:]),
                    "players": [{"name": p.name, "life": p.life, "library": len(p.library), "graveyard": len(p.graveyard),
                                 "mana": dict(p.mana), "lands_played": p.lands_played,
                                 "hand": [card_json(c) for c in p.hand], "battlefield": [card_json(c) for c in p.battlefield],
                                 "exile": [card_json(c) for c in p.exile]} for p in g.players],
                    "replay_count": len(self.replay), "replay_file": str(self.replay_path.name)}

    def record(self, kind: str, player: int, action: dict[str, Any], error: str | None = None):
        self.replay.append({"index": len(self.replay) + 1, "turn": self.game.turn if self.game else 0,
                            "phase": self.game.phase.value if self.game else None, "player": player + 1,
                            "action": action, "error": error})
        self.replay_path.write_text(json.dumps({"mode": self.mode, "actions": self.replay, "final": self.snap()}, indent=2), encoding="utf-8")

    def find(self, player: int, card_id: str, zone: str = "hand") -> Card:
        cards = getattr(self.game.player(player), zone)
        card = next((c for c in cards if c.id == card_id), None)
        if not card: raise ValueError("Card not found in that zone")
        return card

    def apply(self, player: int, action: dict[str, Any]):
        with self.lock:
            if not self.game: raise ValueError("Start a game first")
            g = self.game; kind = action.get("type", "pass")
            try:
                if player != g.priority_player: raise ValueError("That player does not have priority")
                if kind == "pass": g.pass_priority(player)
                elif kind == "play_land": g.play_land(player, self.find(player, action["card_id"]))
                elif kind == "tap_mana": g.tap_for_mana(player, self.find(player, action["card_id"], "battlefield"), action.get("color"))
                elif kind == "cast": g.cast(player, self.find(player, action["card_id"]), [g.find_card(x) for x in action.get("targets", []) if g.find_card(x)])
                elif kind == "fetch": g.activate_fetch(player, self.find(player, action["card_id"], "battlefield"), g.find_card(action["target_id"]))
                elif kind == "attack": g.declare_attackers(player, [g.find_card(x) for x in action.get("card_ids", [])])
                elif kind == "block":
                    blocks = {attacker: [g.find_card(blocker)] for attacker, blocker in action.get("blocks", {}).items()}
                    g.declare_blockers(player, blocks); g.deal_combat_damage(); g.advance_phase()
                elif kind == "combat_damage": g.deal_combat_damage(); g.advance_phase()
                else: raise ValueError(f"Unknown action: {kind}")
                self.record(kind, player, action)
                if not self.in_pump: self.pump_ai()
            except Exception as exc:
                self.record(kind, player, action, str(exc)); raise

    def ai_action(self, player: int) -> dict[str, Any]:
        g = self.game; p = g.player(player)
        if self.agent and g.active_player == player:
            key = (player, g.turn)
            if key not in self.turn_plans:
                plan = self.agent.choose_turn(g, player, self.legal_ai_actions(player)); self.turn_plans[key] = plan
                self.record("agent_turn_plan", player, {"type": "agent_turn_plan", "actions": plan})
            if self.turn_plans[key]: return self.turn_plans[key].pop(0)
        if g.phase in (Phase.FIRST_STRIKE_DAMAGE, Phase.COMBAT_DAMAGE): return {"type": "combat_damage"}
        if g.phase == Phase.DECLARE_BLOCKERS and player != g.active_player: return {"type": "block", "blocks": {}}
        if player == g.active_player and g.phase in (Phase.PRECOMBAT_MAIN, Phase.POSTCOMBAT_MAIN):
            lands = [c for c in p.hand if c.is_land]
            if lands and p.lands_played == 0: return {"type": "play_land", "card_id": lands[0].id}
            available = [c for c in p.battlefield if c.is_land and not c.tapped]
            if available: return {"type": "tap_mana", "card_id": available[0].id}
        if player == g.active_player and g.phase == Phase.DECLARE_ATTACKERS:
            attackers = [c.id for c in p.battlefield if c.is_creature and not c.tapped and not c.summoning_sick]
            return {"type": "attack", "card_ids": attackers} if attackers else {"type": "pass"}
        return {"type": "pass"}

    def legal_ai_actions(self, player: int) -> list[dict[str, Any]]:
        g = self.game; p = g.player(player); actions: list[dict[str, Any]] = [{"type": "pass"}]
        if g.phase in (Phase.FIRST_STRIKE_DAMAGE, Phase.COMBAT_DAMAGE): return [{"type": "combat_damage"}]
        if g.phase == Phase.DECLARE_BLOCKERS and player != g.active_player: return [{"type": "block", "blocks": {}}]
        if player != g.active_player: return actions
        if g.phase in (Phase.PRECOMBAT_MAIN, Phase.POSTCOMBAT_MAIN):
            if p.lands_played == 0: actions += [{"type": "play_land", "card_id": c.id} for c in p.hand if c.is_land]
            actions += [{"type": "tap_mana", "card_id": c.id, "color": (c.definition.colors or "C")[0]} for c in p.battlefield if c.is_land and not c.tapped]
            actions += [{"type": "cast", "card_id": c.id} for c in p.hand if not c.is_land]
        if g.phase == Phase.DECLARE_ATTACKERS:
            attackers = [c.id for c in p.battlefield if c.is_creature and not c.tapped and not c.summoning_sick]
            if attackers: actions.append({"type": "attack", "card_ids": attackers})
        return actions

    def pump_ai(self, limit: int = 250):
        if not self.game: return
        ai_players = {1} if self.mode == "human-ai" else {0, 1} if self.mode == "ai-ai" else set()
        steps = 0; self.in_pump = True
        try:
            while self.game.winner is None and self.game.priority_player in ai_players and steps < limit:
                player = self.game.priority_player; action = self.ai_action(player)
                try: self.apply(player, action)
                except Exception as exc: self.game.pass_priority(player); self.record("pass", player, {"type": "pass", "fallback": True}, str(exc))
                steps += 1
        finally: self.in_pump = False


HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>MTG Game UI</title>
<style>body{font:15px system-ui;margin:0;background:#17202a;color:#f4f6f7}header{padding:14px 22px;background:#243447;display:flex;gap:16px;align-items:center}button,select{padding:8px;border-radius:6px;border:1px solid #8aa;background:#fff;color:#123;margin:3px;cursor:pointer}.wrap{padding:18px;max-width:1300px;margin:auto}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.panel{background:#243447;border-radius:10px;padding:12px}.card{display:inline-block;background:#f8f9f9;color:#17202a;border-radius:7px;padding:8px;margin:4px;vertical-align:top;width:150px;min-height:84px}.card small{display:block;color:#566}.active{outline:3px solid #f5b041}.muted{color:#b8c7d1}.log{max-height:260px;overflow:auto;background:#101820;padding:8px;white-space:pre-wrap}.danger{color:#ff8a80}</style></head><body>
<header><b>MTG Game UI</b><label>Mode <select id="mode"><option value="human-human">Human vs Human</option><option value="human-ai">Human vs AI</option><option value="ai-ai">AI vs AI</option></select></label><button onclick="start()">Start / Restart</button><a href="/replay.json" style="color:#fff">Download replay</a></header><div class="wrap"><div id="status" class="panel">Choose a mode and start a game.</div><div id="actions" class="panel"></div><div class="grid"><div id="p0" class="panel"></div><div id="p1" class="panel"></div></div><div class="panel"><h3>Replay / activity</h3><div id="log" class="log"></div></div></div>
<script>
async function api(url,opt){let r=await fetch(url,opt);let j=await r.json();if(!r.ok)throw Error(j.error||'Request failed');return j}
function post(url,data){return api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})}
async function start(){try{await post('/api/start',{mode:document.getElementById('mode').value});refresh()}catch(e){alert(e.message)}}
async function act(player,a){try{await post('/api/action',{player,type:a.type,...a});refresh()}catch(e){alert(e.message)}}
function button(t,fn){return `<button onclick='${fn}'>${t}</button>`}
function renderCard(c,player,zone){let s=`<div class="card"><b>${c.name}</b><small>${c.mana_cost||''}</small><small>${c.type_line}</small><small>${c.power!=null?c.power+'/'+c.toughness:''} ${c.tapped?'(tapped)':''}</small>`;if(zone==='hand'&&player===S.priority_player){if(c.type_line.toLowerCase().includes('land'))s+=button('Play land',`act(${player},{type:"play_land",card_id:"${c.id}"})`);else s+=button('Cast',`act(${player},{type:"cast",card_id:"${c.id}"})`)}if(zone==='battlefield'&&player===S.priority_player&&!c.tapped&&c.type_line.toLowerCase().includes('land'))s+=button('Tap',`act(${player},{type:"tap_mana",card_id:"${c.id}"})`);return s+'</div>'}
function renderPlayer(p,i){let h=`<h2>${p.name} ${i===S.active_player?'(active)':''} ${i===S.priority_player?'⚡':''}</h2><div>Life: <b>${p.life}</b> · Library: ${p.library} · Graveyard: ${p.graveyard} · Mana: ${JSON.stringify(p.mana)}</div><h3>Battlefield</h3>`;h+=p.battlefield.map(c=>renderCard(c,i,'battlefield')).join('')||'<span class="muted">empty</span>';h+='<h3>Hand</h3>'+p.hand.map(c=>renderCard(c,i,'hand')).join('')||'';return h}
function renderActions(){let a=`<b>Priority: Player ${S.priority_player+1}</b> `+button('Pass priority',`act(${S.priority_player},{type:"pass"})`);if(S.phase==='declare_attackers'&&S.priority_player===S.active_player)a+=button('Attack with all',`act(${S.priority_player},{type:"attack",card_ids:S.players[S.priority_player].battlefield.filter(c=>c.power!=null&&!c.tapped&&!c.summoning_sick).map(c=>c.id)})`);if(S.phase==='declare_blockers'&&S.priority_player!==S.active_player)a+=button('Declare no blocks',`act(${S.priority_player},{type:"block",blocks:{}})`);if(S.phase==='first_strike_damage'||S.phase==='combat_damage')a+=button('Deal combat damage',`act(${S.priority_player},{type:"combat_damage"})`);return a}
async function refresh(){try{if(location.protocol==='file:')throw Error('Open the http://127.0.0.1:PORT URL printed by Python; do not open this page as a file.');S=await api('/api/state');if(!S.started){document.getElementById('status').innerHTML='Choose a mode and start a game.';return}document.getElementById('status').innerHTML=`Turn ${S.turn} · ${S.phase} · Priority Player ${S.priority_player+1} · Stack: ${S.stack.join(', ')||'empty'} ${S.winner!=null?'<span class="danger">Winner: Player '+(S.winner+1)+'</span>':''}`;document.getElementById('actions').innerHTML=renderActions();document.getElementById('p0').innerHTML=renderPlayer(S.players[0],0);document.getElementById('p1').innerHTML=renderPlayer(S.players[1],1);document.getElementById('log').textContent=`${S.replay_count} recorded actions\nReplay: ${S.replay_file}`}catch(e){document.getElementById('status').innerHTML='<span class="danger">'+e.message+'<br>Confirm the Python server is running and use the exact printed http://127.0.0.1 URL.</span>'}}
let S={};setInterval(refresh,1000);refresh();</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    session: Session = None  # type: ignore
    def send_json(self, value, status=200):
        data = json.dumps(value).encode(); self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"): data = HTML.encode(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            elif path == "/api/state": self.send_json(self.session.snap())
            elif path == "/replay.json":
                data = self.session.replay_path.read_bytes() if self.session.replay_path.exists() else b'{}'; self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            else: self.send_json({"error": "Not found"}, 404)
        except Exception as exc:
            Path("ui_server_error.log").write_text(f"{type(exc).__name__}: {exc!r}\n", encoding="utf-8")
            try: self.send_json({"error": f"UI server error: {type(exc).__name__}: {exc}"}, 500)
            except Exception: self.close_connection = True
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/start": self.session.start(body.get("mode", "human-human")); self.send_json(self.session.snap())
            elif self.path == "/api/action": self.session.apply(int(body.pop("player")), body); self.send_json(self.session.snap())
            else: self.send_json({"error": "Not found"}, 404)
        except Exception as exc: self.send_json({"error": str(exc)}, 400)
    def log_message(self, *_): pass


def main():
    p = argparse.ArgumentParser(description="Simple two-player Magic game UI")
    p.add_argument("--catalog", default="threecolorparty_enriched.csv"); p.add_argument("--deck1"); p.add_argument("--deck2"); p.add_argument("--state")
    p.add_argument("--mode", choices=("human-human", "human-ai", "ai-ai"), default="human-human"); p.add_argument("--model", help="OpenAI model for agent actions; requires OPENAI_API_KEY")
    p.add_argument("--port", type=int, default=8787); p.add_argument("--replay", default="mtg_replay.json")
    args = p.parse_args(); catalog = load_card_catalog(args.catalog)
    try:
        decks = load_state_decks(args.state, catalog) if args.state else [load_deck_file(args.deck1, catalog), load_deck_file(args.deck2, catalog)] if args.deck1 and args.deck2 else None
    except FileNotFoundError as exc:
        raise SystemExit(f"Deck file not found: {exc.filename}") from exc
    except KeyError as exc:
        raise SystemExit(f"Deck contains cards missing from the catalog: {exc}") from exc
    if not decks or not all(decks): raise SystemExit("Provide --state or both --deck1 and --deck2")
    Handler.session = Session(catalog, decks, args.replay, args.model); server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler); print(f"Open http://127.0.0.1:{args.port}"); Handler.session.start(args.mode); server.serve_forever()


if __name__ == "__main__": main()

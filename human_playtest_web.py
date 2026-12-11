"""Clickable local web table for a human-vs-AI playtest."""
from __future__ import annotations
import argparse, json, random, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ai_agents import OpenAIProvider, RefereeAgent, card_json
from rules_index import RulesIndex
from playtest_engine import (apply_action, apply_effect_operations, available_actions,
    debug_state, effect_operations, find_card, legal_action, load_decks,
    normalize_action, private_state, start_turn, summarize_action, is_creature,
    is_mana_ability)


class Session:
    def __init__(self, state_path, rules_pdf, model=None, human=0, seed=None):
        if seed is not None: random.seed(seed)
        self.human = human; self.provider = OpenAIProvider(model); self.referee = RefereeAgent(self.provider); self.rules = RulesIndex(rules_pdf)
        self.primer = Path("agent_play_primer.md").read_text(encoding="utf-8") if Path("agent_play_primer.md").exists() else ""
        players = []
        for deck in load_decks(state_path):
            library = deck.copy(); random.shuffle(library)
            players.append({"life": 20, "library": library, "hand": [library.pop() for _ in range(min(7, len(library)))], "battlefield": [], "graveyard": [], "exile": [], "tapped": [], "mana_sources": [], "mana_pool": {}, "marked_damage": {}, "counters": {}, "land_played_this_turn": False, "attacked_this_turn": False})
        self.game = {"game_id": str(uuid.uuid4()), "turn": 1, "active_player": 0, "action_player": 0, "pending_attackers": [], "players": players}; start_turn(self.game)
        self.pending = None; self.log = []

    def state(self):
        value = private_state(self.game, self.human)
        value["pending_effect"] = self.pending
        value["legal_actions"] = available_actions(self.game, self.human) if self.game["action_player"] == self.human else []
        value["human_player"] = self.human + 1
        value["game_over"] = self.game["turn"] > 50 or any(p["life"] <= 0 for p in self.game["players"])
        return value

    def record(self, player, raw, action, accepted, reason, before, applied=None, referee=None):
        self.log.append({"turn": self.game["turn"], "player": player + 1, "raw_action": raw, "action": summarize_action(action), "accepted": accepted, "engine_reason": reason, "referee": referee or {}, "applied_effect_operations": applied or [], "before_debug_state": before, "after_debug_state": debug_state(self.game)})

    def human_action(self, action):
        if self.pending: return {"ok": False, "error": "Resolve the pending referee effect first"}
        action = normalize_action(action, self.game, self.human); before = debug_state(self.game); valid, reason = legal_action(self.game, self.human, action)
        if not valid: return {"ok": False, "error": reason, "state": self.state()}
        card = find_card(self.game["players"][self.human]["hand"], action.get("card_name")) or find_card(self.game["players"][self.human]["battlefield"], action.get("card_name"))
        apply_action(self.game, self.human, action); referee = {}; pending_plan = None
        if card and card.oracle_text and action.get("type") in {"cast", "activate_ability"} and not is_mana_ability(card):
            plan = self.referee.resolve_effect(card_json(card), summarize_action(action), debug_state(self.game), self.rules.search(action.get("type", "") + " " + card.name, limit=5)); ops = effect_operations(plan); pending_plan = {"plan": plan, "operations": ops, "card": card.name}; self.pending = pending_plan; referee = {"mode": "oracle_effect", "effect_plan": plan}
        self.record(self.human, None, action, True, "", before, [], referee)
        if not self.pending: self.advance_ai()
        return {"ok": True, "state": self.state(), "pending_effect": pending_plan}

    def resolve_effect(self, apply):
        if not self.pending: return {"ok": False, "error": "No pending effect", "state": self.state()}
        pending = self.pending; applied = apply_effect_operations(self.game, pending["operations"]) if apply else []
        self.pending = None; self.advance_ai()
        return {"ok": True, "applied": applied, "state": self.state()}

    def manual_effect(self, operations):
        applied = apply_effect_operations(self.game, operations); self.advance_ai(); return {"ok": True, "applied": applied, "state": self.state()}

    def advance_ai(self):
        for _ in range(20):
            if self.pending or self.game["action_player"] == self.human: return
            player = self.game["action_player"]; before = debug_state(self.game)
            prompt = {"private_state": private_state(self.game, player), "legal_action_options": available_actions(self.game, player), "instruction": "Choose exactly one listed legal action. Return one JSON object."}
            raw = self.provider.ask("You are a Magic playtest player. Use oracle text. The engine controls timing, mana, zones, attacks, and blockers.\n" + self.primer, json.dumps(prompt)); action = normalize_action(raw, self.game, player); valid, reason = legal_action(self.game, player, action)
            if not valid: action = {"type": "pass"}; valid, reason = True, "AI proposed an illegal action; engine forced pass"
            card = find_card(self.game["players"][player]["hand"], action.get("card_name")) or find_card(self.game["players"][player]["battlefield"], action.get("card_name")); apply_action(self.game, player, action); applied = []; referee = {}
            if card and card.oracle_text and action.get("type") in {"cast", "activate_ability"} and not is_mana_ability(card):
                plan = self.referee.resolve_effect(card_json(card), summarize_action(action), debug_state(self.game), self.rules.search(action.get("type", "") + " " + card.name, limit=5)); applied = apply_effect_operations(self.game, effect_operations(plan)); referee = {"mode": "oracle_effect", "effect_plan": plan}
            self.record(player, raw, action, valid, reason, before, applied, referee)

    def save(self, path):
        Path(path).write_text(json.dumps({"game": {"game_id": self.game["game_id"], "turn": self.game["turn"]}, "actions": self.log}, indent=2), encoding="utf-8")


PAGE = r'''<!doctype html><meta name="viewport" content="width=device-width"><title>Cube Draft Lab Table</title>
<style>body{font:15px system-ui;margin:0;background:#16202a;color:#eef2f5}main{max-width:1200px;margin:auto;padding:16px}.row{display:flex;gap:10px;flex-wrap:wrap}.zone{background:#23313e;border-radius:10px;padding:12px;margin:10px 0}.card{background:#f5ead7;color:#17202a;border:2px solid #b98b55;border-radius:8px;padding:8px;width:145px;min-height:88px;cursor:pointer}.card:hover,.selected{border-color:#4dd0e1;box-shadow:0 0 0 2px #4dd0e1}.small{font-size:12px;color:#53606a}.button{padding:7px 10px;margin:3px;border:0;border-radius:6px;cursor:pointer}.primary{background:#4dd0e1}.danger{background:#ef8a8a}.muted{background:#8997a5}.log{max-height:180px;overflow:auto;background:#101820;padding:8px;white-space:pre-wrap}.pending{background:#50442a;padding:10px;border-radius:8px}select,input{padding:7px;margin:3px}h1,h2,h3{margin:.4em 0}</style>
<main><h1>Cube Draft Lab — Human Table</h1><div id="status"></div><div id="pending"></div><section class="zone"><h2>Opponent</h2><div id="opponent"></div></section><section class="zone"><h2>Your Battlefield</h2><div id="battlefield"></div></section><section class="zone"><h2>Your Hand</h2><div id="hand"></div></section><section class="zone"><button class="primary" onclick="send({type:'pass'})">Pass priority / end turn</button><button class="muted" onclick="manualMove()">Move card</button><button class="muted" onclick="manualEffect()">Manual effect</button></section><section class="zone"><h3>Activity</h3><div id="log" class="log"></div></section></main>
<script>
let S=null, selected=null, blockAttacker=null;
async function api(path,body){let r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});let x=await r.json();if(x.state)S=x.state;if(x.error)alert(x.error);render();}
async function load(){let r=await fetch('/api/state');S=await r.json();render()}
function esc(x){return String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function card(c,owner,zone){let name=typeof c==='string'?c:c.name;let encoded=encodeURIComponent(name);return `<div class="card ${selected===name?'selected':''}" onclick="selectCard(decodeURIComponent('${encoded}'),'${owner}','${zone}')"><b>${esc(name)}</b><div class="small">${esc(c.mana_cost||'')} ${esc(c.type_line||'')}</div><div class="small">${esc(c.oracle_text||'')}</div></div>`}
function selectCard(name,owner,zone){selected=name;render();}
function actCard(type,name,face){send({type:type,card_name:name,face:face,target:selected});}
function handButton(c){let type=c.is_land?'play_land':'cast',face=c.is_land?'land':'front',name=encodeURIComponent(c.name);return `<button class="button primary" onclick="actCard('${type}',decodeURIComponent('${name}'),'${face}')">${c.is_land?'Play land':'Cast'}</button>`;}
function battlefieldCard(c){let encoded=encodeURIComponent(c.name),b=`<button class="button primary" onclick="actionFor('activate_ability',decodeURIComponent('${encoded}'))">Activate</button>`;if(c.type_line&&c.type_line.toLowerCase().includes('creature'))b+=`<button class="button primary" onclick="actionFor('attack',decodeURIComponent('${encoded}'))">Attack</button>`;if(['Flooded Strand','Polluted Delta','Scalding Tarn','Windswept Heath','Misty Rainforest'].includes(c.name))b+=`<button class="button primary" onclick="actionFor('activate_fetch',decodeURIComponent('${encoded}'))">Fetch</button>`;return card(c,'you','battlefield')+b;}
function send(a){api('/api/action',a)}
function render(){if(!S)return;let p=S.players[S.human_player-1],o=S.players[S.human_player===1?1:0];document.getElementById('status').innerHTML=`<h2>Turn ${S.turn} | Active player ${S.active_player+1} | ${S.action_player===S.human_player?'Your priority':'AI is acting'}</h2><p>You: ${p.life} life, ${p.hand_count} cards in hand, ${p.available_mana} mana. Floating mana: ${esc(JSON.stringify(p.mana_pool||{}))}. Opponent: ${o.life} life, ${o.hand_count} cards in hand.</p>`;document.getElementById('opponent').innerHTML=(o.battlefield||[]).map(c=>card(c,'opponent','battlefield')).join('')||'(empty)';document.getElementById('battlefield').innerHTML=(p.battlefield||[]).map(c=>battlefieldCard(c)).join('')||'(empty)';document.getElementById('hand').innerHTML=(S.your_hand||[]).map(c=>card(c,'you','hand')+handButton(c)).join('')||'(empty)';if(S.pending_effect){document.getElementById('pending').innerHTML=`<div class="pending"><b>Referee effect for ${esc(S.pending_effect.card)}</b><pre>${esc(JSON.stringify(S.pending_effect.plan,null,2))}</pre><button class="button primary" onclick="api('/api/effect',{apply:true})">Apply effect</button><button class="button danger" onclick="api('/api/effect',{apply:false})">Skip effect</button></div>`}else document.getElementById('pending').innerHTML='';document.getElementById('log').textContent=`Selected: ${selected||'(none)'}\nPending attackers: ${(S.pending_attackers||[]).join(', ')}`}
function actionFor(type,name){name=name||selected;if(!name)return alert('Select a card first');let a={type,card_name:name};if(type==='attack')a={type:'attack',attackers:[name]};if(type==='activate_ability'){a.ability_index=0;let c=(S.players[S.human_player-1].battlefield||[]).find(x=>x.name===name);if(c&&((c.oracle_text||'').toLowerCase().includes('add ')&& (c.oracle_text||'').toLowerCase().includes('mana')))a.mana_color=(prompt('Choose mana color: W, U, B, R, or G','W')||'W').toUpperCase();}if(type==='activate_fetch')a.search_for=null;send(a)}
function manualMove(){let p=prompt('Player number, card, from zone, to zone\nExample: 1|Moonsilver Key|battlefield|graveyard');if(!p)return;let x=p.split('|');if(x.length!==4)return alert('Use four | separated fields');api('/api/manual',{operations:[{operation:'move',player:x[0],card:x[1],from_zone:x[2],to_zone:x[3]}]})}
function manualEffect(){let p=prompt('Effect JSON, e.g. [{"operation":"damage","target":"Player 2","amount":2}]');if(!p)return;try{api('/api/manual',{operations:JSON.parse(p)})}catch(e){alert('Invalid JSON')}}
load();
</script>'''


class Handler(BaseHTTPRequestHandler):
    session = None
    def send_json(self, value):
        raw = json.dumps(value).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        if self.path == '/api/state': return self.send_json(self.session.state())
        raw = PAGE.encode(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_POST(self):
        try: body=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0')) or 0) or b'{}')
        except json.JSONDecodeError: return self.send_json({'ok':False,'error':'Invalid JSON'})
        try:
            if self.path == '/api/action': result=self.session.human_action(body)
            elif self.path == '/api/effect': result=self.session.resolve_effect(bool(body.get('apply')))
            elif self.path == '/api/manual': result=self.session.manual_effect(body.get('operations', []))
            elif self.path == '/api/save': self.session.save(body.get('path','human_web_playtest_result.json')); result={'ok':True,'state':self.session.state()}
            else: result={'ok':False,'error':'Unknown endpoint'}
        except Exception as exc: result={'ok':False,'error':f'{type(exc).__name__}: {exc}'}
        self.send_json(result)


def main():
    p=argparse.ArgumentParser(); p.add_argument('--state',default='draft_state.json'); p.add_argument('--rules-pdf',default='MagicCompRules 20260807.pdf'); p.add_argument('--model'); p.add_argument('--human-player',type=int,choices=(1,2),default=1); p.add_argument('--seed',type=int); p.add_argument('--port',type=int,default=8771)
    a=p.parse_args(); Handler.session=Session(a.state,a.rules_pdf,a.model,a.human_player-1,a.seed); print(f'Open http://127.0.0.1:{a.port}'); ThreadingHTTPServer(('127.0.0.1',a.port),Handler).serve_forever()

if __name__=='__main__': main()

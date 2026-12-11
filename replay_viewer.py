"""Local browser viewer for playtest_result.json replays."""
from __future__ import annotations
import argparse, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    data = {}
    def do_GET(self):
        payload = json.dumps(self.data).replace("</", "<\\/")
        page = '''<!doctype html><meta name="viewport" content="width=device-width"><title>Cube Draft Lab Replay</title>
<style>body{font:16px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem}.card{display:inline-block;background:#f4f4f4;padding:.4rem;margin:.2rem;border-radius:4px}pre{white-space:pre-wrap;background:#f4f4f4;padding:1rem}.controls{display:flex;gap:.5rem;align-items:center}</style>
<h1>Playtest Replay</h1><div class="controls"><button onclick="move(-1)">Previous</button><input id="n" type="range" min="0" max="0" value="0" oninput="render()"><button onclick="move(1)">Next</button><span id="counter"></span></div><div id="view"></div>
<script>const data=PAYLOAD, actions=data.actions||[]; const n=document.getElementById('n'); n.max=Math.max(0,actions.length-1); function move(d){n.value=Math.max(0,Math.min(actions.length-1,+n.value+d));render()} function cards(xs){return (xs||[]).map(x=>'<span class="card">'+x+'</span>').join('')} function render(){let i=+n.value,a=actions[i]||{},s=a.after_debug_state||a.after_public_state||a.before_public_state||{}; document.getElementById('counter').textContent=(i+1)+' / '+actions.length; let hands=(s.private_hands||[]).map((h,j)=>'<h4>Player '+(j+1)+' hand</h4>'+cards(h.map(c=>c.name))).join(''); document.getElementById('view').innerHTML='<h2>Turn '+(a.turn||'')+' - Player '+(a.player||'')+'</h2><p><b>Action:</b> '+JSON.stringify(a.action||{})+'<br><b>Accepted:</b> '+a.accepted+'<br><b>Engine:</b> '+(a.engine_reason||'')+'</p><h3>Referee ruling</h3><pre>'+JSON.stringify(a.referee||{},null,2)+'</pre><h3>Public state after action</h3>'+((s.players||[]).map((p,j)=>'<h4>Player '+(j+1)+' - life '+p.life+' - hand count '+p.hand_count+'</h4><b>Battlefield:</b>'+cards((p.battlefield||[]).map(c=>c.name))+'<br><b>Graveyard:</b>'+cards((p.graveyard||[]).map(c=>c.name))).join(''))+'<h3>Replay-only hands</h3>'+hands} render();</script>'''.replace('PAYLOAD',payload)
        raw = page.encode(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--file',default='playtest_result.json'); p.add_argument('--port',type=int,default=8770); a=p.parse_args()
    Handler.data=json.loads(Path(a.file).read_text(encoding='utf-8')); print(f'Open http://127.0.0.1:{a.port}'); ThreadingHTTPServer(('127.0.0.1',a.port),Handler).serve_forever()
if __name__=='__main__': main()

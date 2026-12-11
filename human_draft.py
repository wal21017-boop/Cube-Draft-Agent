"""Interactive local human-seat draft UI using the standard library."""
from __future__ import annotations
import html, json, random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from cube_draft_lab import ARCHETYPES, Card, archetype_score, build_deck, load_cards

class HumanDraft:
    def __init__(self, cards, players=8, packs=3, pack_size=15, model=None):
        self.cards, self.players, self.packs, self.pack_size = cards, players, packs, pack_size
        self.model = model; self.pools = [[] for _ in range(players)]
        self.pack_no = 0; self.pick_no = 0; self.finished = False; self.fallbacks = 0
        self.active = []
        self._make_pack()
        try:
            from ai_agents import OpenAIProvider
            self.provider = OpenAIProvider(model)
        except Exception:
            self.provider = None

    def _make_pack(self):
        if self.pack_no >= self.packs:
            self.finished = True; self.active = []; return
        start = (self.pack_no * self.players * self.pack_size)
        self.active = [self.cards[start + p * self.pack_size:start + (p + 1) * self.pack_size].copy() for p in range(self.players)]

    def _ai_pick(self, seat):
        pack = self.active[seat]
        if not pack: return
        archetype = list(ARCHETYPES)[seat % len(ARCHETYPES)]
        if self.provider:
            try:
                from ai_agents import DraftAgent
                pick, _ = DraftAgent(self.provider, archetype).choose(pack, self.pools[seat])
            except Exception:
                pick = max(pack, key=lambda c: archetype_score(c, archetype, self.pools[seat])); self.fallbacks += 1
        else:
            pick = max(pack, key=lambda c: archetype_score(c, archetype, self.pools[seat])); self.fallbacks += 1
        pack.remove(pick); self.pools[seat].append(pick)

    def human_pick(self, name):
        if self.finished: return
        matches = [c for c in self.active[0] if c.name == name]
        if not matches: raise ValueError("That card is not in the current pack")
        card = matches[0]; self.active[0].remove(card); self.pools[0].append(card)
        for seat in range(1, self.players): self._ai_pick(seat)
        outgoing = [list(pack) for pack in self.active]
        left = self.pick_no % 2 == 0
        self.active = [[] for _ in range(self.players)]
        for seat, pack in enumerate(outgoing):
            target = (seat + (1 if left else -1)) % self.players
            self.active[target] = pack
        self.pick_no += 1
        if self.pick_no >= self.pack_size:
            self.pack_no += 1; self.pick_no = 0; self._make_pack()

    def result(self):
        main, side = build_deck(self.pools[0])
        return {"mainboard": [c.name for c in main], "sideboard": [c.name for c in side],
                "drafted_pool": [c.name for c in self.pools[0]], "ai_fallback_picks": self.fallbacks}

class Handler(BaseHTTPRequestHandler):
    session = None
    def do_GET(self): self.respond(self.page())
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0)); data = parse_qs(self.rfile.read(length).decode())
        try:
            if "pick" in data: self.session.human_pick(data["pick"][0])
        except Exception as exc:
            self.respond(self.page(str(exc)), 400); return
        self.respond(self.page())
    def page(self, error=""):
        s = self.session
        if s.finished:
            result = s.result()
            body = "<h2>Draft complete</h2><p>AI fallback picks: %s</p><h3>Your pool</h3><pre>%s</pre><h3>Suggested mainboard</h3><pre>%s</pre><h3>Sideboard</h3><pre>%s</pre>" % (result["ai_fallback_picks"], html.escape("\n".join(result["drafted_pool"])), html.escape("\n".join(result["mainboard"])), html.escape("\n".join(result["sideboard"])) )
        else:
            cards = "".join('<button name="pick" value="%s">%s<br><small>%s %s</small></button> ' % (html.escape(c.name, quote=True), html.escape(c.name), html.escape(c.colors), c.cmc) for c in s.active[0])
            body = "<h2>Pack %d/%d, pick %d/%d</h2><p>Choose one card. Packs pass %s.</p><form method=post>%s</form>" % (s.pack_no + 1, s.packs, s.pick_no + 1, s.pack_size, "left" if s.pick_no % 2 == 0 else "right", cards)
        page = '<!doctype html><meta name="viewport" content="width=device-width"><title>Cube Draft Lab</title><style>body{font:16px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem}button{padding:1rem;margin:.3rem;min-width:150px;background:white;border:1px solid #999;border-radius:8px}pre{background:#f4f4f4;padding:1rem;white-space:pre-wrap}.err{color:#b00}</style><h1>Cube Draft Lab - Human Seat</h1>%s%s' % (("<p class=err>%s</p>" % html.escape(error)) if error else "", body)
        return page
    def respond(self, text, code=200):
        data = text.encode(); self.send_response(code); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

def run_human(source, players=8, packs=3, pack_size=15, port=8765, model=None):
    cards = load_cards(source)
    if len(cards) < players * packs * pack_size: raise ValueError("Cube is too small for the selected draft settings")
    random.shuffle(cards)
    Handler.session = HumanDraft(cards, players, packs, pack_size, model)
    print(f"Open http://127.0.0.1:{port} in your browser")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

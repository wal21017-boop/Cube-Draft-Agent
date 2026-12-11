"""OpenAI-backed subagents for Cube Draft Lab.

Agents propose picks, deck construction, and rulings as JSON. The local
simulator remains authoritative: an agent may not directly mutate game state.
"""
from __future__ import annotations
import json, os, re, time, uuid
import mimetypes
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

def parse_json_response(text):
    """Parse model JSON while repairing common presentation-only mistakes."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as original:
        start = raw.find("{"); end = raw.rfind("}")
        if start >= 0 and end > start:
            candidate = raw[start:end + 1]
            candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        raise ValueError(f"Model returned invalid JSON near line {original.lineno}, column {original.colno}: {original.msg}") from original


def response_output_text(data):
    """Extract assistant text across Responses output message shapes."""
    text = data.get("output_text")
    if text:
        return text
    parts = []
    for item in data.get("output", []):
        for content in item.get("content", []) or []:
            value = content.get("text") or content.get("value")
            if value:
                parts.append(value)
    return "".join(parts)

class OpenAIProvider:
    def __init__(self, model=None):
        self.key = os.environ.get("OPENAI_API_KEY")
        if not self.key:
            raise RuntimeError("Set OPENAI_API_KEY before using --ai")
        self.model = model or os.environ.get("OPENAI_MODEL", "gpt-4.1-mini")
        self.trace = None
        self._trace_warning_shown = False
        tracing_requested = os.environ.get("LANGSMITH_TRACING", "").lower() in ("1", "true", "yes")
        if tracing_requested and not os.environ.get("LANGSMITH_API_KEY"):
            print("LangSmith tracing is enabled but LANGSMITH_API_KEY is missing; no traces will be sent.")
        if tracing_requested and os.environ.get("LANGSMITH_API_KEY"):
            try:
                from langsmith import Client
                self.trace = Client(api_url=os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com"), api_key=os.environ["LANGSMITH_API_KEY"])
                print("LangSmith tracing enabled for project " + os.environ.get("LANGSMITH_PROJECT", "cube-draft-lab"))
            except ImportError:
                print("LangSmith tracing requested but langsmith is not installed; continuing without tracing.")

    def _trace_call(self, operation, *args, **kwargs):
        """Run telemetry without allowing it to break the draft or playtest."""
        if not self.trace:
            return
        try:
            getattr(self.trace, operation)(*args, **kwargs)
        except Exception as exc:
            if not self._trace_warning_shown:
                print(f"LangSmith unavailable; continuing without tracing: {type(exc).__name__}: {exc}")
                self._trace_warning_shown = True
            self.trace = None

    def upload_file(self, path, purpose="assistants"):
        """Upload a local reference file for use as an input_file in Responses."""
        file_path = os.fspath(path)
        boundary = "----CubeDraftLab" + uuid.uuid4().hex
        content_type = mimetypes.guess_type(file_path)[0] or "text/plain"
        file_bytes = open(file_path, "rb").read()
        chunks = []
        def field(name, value):
            chunks.extend([f"--{boundary}\r\n".encode(), f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(), str(value).encode(), b"\r\n"])
        field("purpose", purpose)
        chunks.extend([f"--{boundary}\r\n".encode(), f'Content-Disposition: form-data; name="file"; filename="{os.path.basename(file_path)}"\r\n'.encode(), f"Content-Type: {content_type}\r\n\r\n".encode(), file_bytes, b"\r\n", f"--{boundary}--\r\n".encode()])
        req = Request("https://api.openai.com/v1/files", data=b"".join(chunks), headers={"Authorization": "Bearer " + self.key, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        data = json.loads(urlopen(req, timeout=90).read().decode())
        file_id = data.get("id")
        if not file_id:
            raise RuntimeError("OpenAI file upload did not return a file id")
        return file_id

    def create_vector_store(self, name="cube-draft-review"):
        body = json.dumps({"name": name}).encode()
        req = Request("https://api.openai.com/v1/vector_stores", data=body, headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        data = json.loads(urlopen(req, timeout=90).read().decode())
        if not data.get("id"):
            raise RuntimeError("OpenAI vector store creation did not return an id")
        return data["id"]

    def add_file_to_vector_store(self, vector_store_id, file_id):
        body = json.dumps({"file_id": file_id}).encode()
        req = Request(f"https://api.openai.com/v1/vector_stores/{vector_store_id}/files", data=body, headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        data = json.loads(urlopen(req, timeout=90).read().decode())
        return data.get("id", file_id)

    def wait_for_vector_store_file(self, vector_store_id, vector_file_id, timeout=120):
        started = time.time()
        while True:
            req = Request(f"https://api.openai.com/v1/vector_stores/{vector_store_id}/files/{vector_file_id}", headers={"Authorization": "Bearer " + self.key})
            data = json.loads(urlopen(req, timeout=90).read().decode())
            status = data.get("status")
            if status == "completed":
                return data
            if status in {"failed", "cancelled"}:
                raise RuntimeError(f"Vector store file indexing {status}: {data}")
            if time.time() - started > timeout:
                raise TimeoutError(f"Timed out waiting for vector store indexing: {data}")
            time.sleep(2)

    def delete_vector_store(self, vector_store_id):
        req = Request(f"https://api.openai.com/v1/vector_stores/{vector_store_id}", method="DELETE", headers={"Authorization": "Bearer " + self.key})
        try:
            urlopen(req, timeout=90).read()
        except Exception:
            pass

    def ask_with_file_id(self, system, user, file_id):
        """Ask using an uploaded file instead of inlining its contents in the prompt."""
        body = json.dumps({"model": self.model, "input": [
            {"role": "system", "content": [{"type": "input_text", "text": system}]},
            {"role": "user", "content": [{"type": "input_text", "text": user}, {"type": "input_file", "file_id": file_id}]},
        ], "text": {"format": {"type": "json_object"}}, "max_output_tokens": 1800}).encode()
        req = Request("https://api.openai.com/v1/responses", data=body, headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        for attempt in range(5):
            try:
                data = json.loads(urlopen(req, timeout=90).read().decode())
                break
            except HTTPError as exc:
                if exc.code != 429 or attempt == 4:
                    raise
                retry_after = exc.headers.get("Retry-After")
                try: delay = max(2.0, float(retry_after)) if retry_after else 2.0 ** attempt
                except ValueError: delay = 2.0 ** attempt
                time.sleep(min(delay, 30.0))
        text = response_output_text(data)
        if not text:
            raise RuntimeError("Responses returned no assistant text: " + json.dumps({"status": data.get("status"), "output_types": [item.get("type") for item in data.get("output", [])], "incomplete_details": data.get("incomplete_details")}, ensure_ascii=False))
        return parse_json_response(text)

    def ask_with_vector_store(self, system, user, vector_store_id, max_output_tokens=6000):
        """Ask with retrieval over a vector store instead of sending the file inline."""
        body = json.dumps({"model": self.model, "input": [
            {"role": "system", "content": [{"type": "input_text", "text": system}]},
            {"role": "user", "content": [{"type": "input_text", "text": user}]},
        ], "tools": [{"type": "file_search", "vector_store_ids": [vector_store_id], "max_num_results": 8}], "text": {"format": {"type": "json_object"}}, "max_output_tokens": max_output_tokens}).encode()
        req = Request("https://api.openai.com/v1/responses", data=body, headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        for attempt in range(5):
            try:
                data = json.loads(urlopen(req, timeout=90).read().decode())
                break
            except HTTPError as exc:
                if exc.code != 429 or attempt == 4:
                    details = ""
                    try: details = exc.read().decode(errors="replace")
                    except Exception: pass
                    raise RuntimeError(f"OpenAI Responses HTTP {exc.code}: {details or exc.reason}") from exc
                retry_after = exc.headers.get("Retry-After")
                try: delay = max(2.0, float(retry_after)) if retry_after else 2.0 ** attempt
                except ValueError: delay = 2.0 ** attempt
                time.sleep(min(delay, 30.0))
        text = response_output_text(data)
        if not text:
            raise RuntimeError("Responses returned no assistant text: " + json.dumps({"status": data.get("status"), "output_types": [item.get("type") for item in data.get("output", [])], "incomplete_details": data.get("incomplete_details")}, ensure_ascii=False))
        return parse_json_response(text)

    def ask(self, system, user, max_output_tokens=1800):
        run_id = uuid.uuid4()
        self._trace_call("create_run", name="cube-draft-openai-call", run_type="llm",
                         inputs={"system": system, "user": user},
                         serialized={"model": self.model}, id=run_id,
                         project_name=os.environ.get("LANGSMITH_PROJECT", "cube-draft-lab"))
        body = json.dumps({"model": self.model, "input": [
            {"role": "system", "content": [{"type": "input_text", "text": system}]},
            {"role": "user", "content": [{"type": "input_text", "text": user}]},
        ], "text": {"format": {"type": "json_object"}}, "max_output_tokens": max_output_tokens}).encode()
        req = Request("https://api.openai.com/v1/responses", data=body, headers={
            "Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        for attempt in range(5):
            try:
                data = json.loads(urlopen(req, timeout=90).read().decode())
                self._trace_call("update_run", run_id, outputs={"response": data}, end_time=datetime.now(timezone.utc))
                self._trace_call("flush")
                break
            except HTTPError as exc:
                if exc.code != 429 or attempt == 4:
                    self._trace_call("update_run", run_id, error=str(exc), end_time=datetime.now(timezone.utc))
                    self._trace_call("flush")
                    raise
                retry_after = exc.headers.get("Retry-After")
                try: delay = max(2.0, float(retry_after)) if retry_after else 2.0 ** attempt
                except ValueError: delay = 2.0 ** attempt
                time.sleep(min(delay, 30.0))
            except Exception as exc:
                self._trace_call("update_run", run_id, error=repr(exc), end_time=datetime.now(timezone.utc))
                self._trace_call("flush")
                raise
        text = response_output_text(data)
        if not text:
            raise RuntimeError("Responses returned no assistant text: " + json.dumps({"status": data.get("status"), "output_types": [item.get("type") for item in data.get("output", [])], "incomplete_details": data.get("incomplete_details")}, ensure_ascii=False))
        return parse_json_response(text)

def card_json(card):
    return {"name": card.name, "mana_cost": card.mana_cost, "cmc": card.cmc,
            "colors": card.colors, "type_line": card.type_line, "oracle_text": card.oracle_text,
            "is_land": card.is_land}

class DraftAgent:
    def __init__(self, provider, archetype): self.provider, self.archetype = provider, archetype
    def choose(self, pack, pool, passed_signal=None):
        result = self.provider.ask(
            "You are a Magic cube draft AI. Choose exactly one card. Respect singleton drafting. Return JSON only with pick_name, confidence, rationale, and perceived_signals.",
            json.dumps({"archetype": self.archetype, "pack": [card_json(c) for c in pack],
                        "drafted_pool": [card_json(c) for c in pool], "passed_signal": passed_signal or {}}))
        valid = {c.name: c for c in pack}
        if result.get("pick_name") not in valid:
            raise ValueError("Draft agent selected a card not present in the pack")
        return valid[result["pick_name"]], result

class DeckAgent:
    def __init__(self, provider): self.provider = provider
    def build(self, pool, archetype):
        result = self.provider.ask(
            "You are a Magic cube deckbuilding AI. Return JSON with mainboard_names and rationale. Mainboard must be exactly 40 cards, contain 15 to 18 lands, and contain no duplicate drafted cards. You may add unlimited basic lands (Plains, Island, Swamp, Mountain, Forest) when needed.",
            json.dumps({"archetype": archetype, "pool": [card_json(c) for c in pool]}))
        names = result.get("mainboard_names", [])
        by_name = {c.name: c for c in pool}
        if len(names) != 40 or len(set(names)) != 40 or any(n not in by_name for n in names):
            raise ValueError("Deck agent returned an invalid mainboard")
        main = [by_name[n] for n in names]
        lands = sum(c.is_land for c in main)
        if not 15 <= lands <= 18: raise ValueError("Deck agent returned an invalid land count")
        return main, [c for c in pool if c.name not in set(names)], result

class RefereeAgent:
    def __init__(self, provider): self.provider = provider
    def rule_check(self, action, state, relevant_rules):
        return self.provider.ask(
            "You are the Magic rules referee. Do not invent rules. Assess the proposed action against the supplied Comprehensive Rules excerpts. A double-faced card with a land face may be played as a land when the land-play timing and one-land-per-turn rules permit it; the player chooses which face to play or cast as applicable. Return JSON with legal, ruling, rule_numbers, required_choices, and state_assumptions. The deterministic engine remains authoritative.",
            json.dumps({"action": action, "state": state, "relevant_rules": relevant_rules}))
    def resolve_effect(self, card, action, state, relevant_rules):
        return self.provider.ask(
            "You are the Magic card-effect referee. The deterministic engine has already approved timing, phase, priority, mana, and targets. Do not veto the cast or ability activation. Interpret the supplied oracle text and return JSON with effect_operations. Every operation must be executable and must use this exact flat form: {operation:..., ...}. Supported operations: destroy {operation,target}, sacrifice {operation,target}, exile {operation,target}, damage {operation,target,amount}, life_change {operation,player,amount}, add_mana {operation,player,color,amount}, draw {operation,player,amount}, discard {operation,player,amount}, move {operation,card,from_zone,to_zone}, search {operation,player,card or criteria,to_zone}, tap {operation,target}, untap {operation,target}, add_counter {operation,target,counter,amount}, shuffle {operation,player}, create_token {operation,player,name,type_line,oracle_text,colors}, and note {operation,text}. The engine will also accept nested forms such as {move:{card:...,from_zone:...,to_zone:...}}, but flat form is preferred. Use card names exactly as shown in state. Do not return notes instead of executable operations when the oracle text changes the game state. Do not invent text or unsupported costs.",
            json.dumps({"card": card, "action": action, "state": state, "relevant_rules": relevant_rules}))

class AgentCoordinator:
    def __init__(self, model=None):
        p = OpenAIProvider(model)
        self.provider = p
        self.draft = DraftAgent(p, "")
        self.deck = DeckAgent(p)
        self.referee = RefereeAgent(p)

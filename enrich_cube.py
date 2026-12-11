#!/usr/bin/env python3
"""Add Scryfall oracle text and card metadata only for cards in a cube export."""
from __future__ import annotations
import argparse, csv, io, json, time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

UA = "CubeDraftLab/1.0 (local cube enrichment)"

def read_rows(path):
    raw = Path(path).read_text(encoding="utf-8-sig")
    delimiter = "\t" if "\t" in raw.splitlines()[0] else ","
    rows = list(csv.DictReader(io.StringIO(raw), delimiter=delimiter))
    if not rows or not any(str(r.get("Name", r.get("name", ""))).strip() for r in rows):
        raise ValueError("The input must be a CubeCobra CSV with a Name column")
    return rows, delimiter

def lookup(rows, name_key):
    found = {}
    # Scryfall collection accepts up to 75 identifiers per request.
    requests = []
    for row in rows:
        name = str(row.get(name_key, "")).strip()
        set_code = str(row.get("Set", row.get("set", ""))).strip().lower()
        collector = str(row.get("Collector Number", row.get("collector_number", ""))).strip()
        if name:
            identifier = {"set": set_code, "collector_number": collector} if set_code and collector else {"name": name}
            requests.append((name.lower(), set_code, collector, identifier))
    unique = {}
    for item in requests: unique.setdefault((item[0], item[1], item[2]), item)
    requests = list(unique.values())
    for start in range(0, len(requests), 75):
        batch = [item[3] for item in requests[start:start + 75]]
        body = json.dumps({"identifiers": batch}).encode()
        req = Request("https://api.scryfall.com/cards/collection", data=body, headers={
            "User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json"})
        for attempt in range(4):
            try:
                data = json.loads(urlopen(req, timeout=60).read().decode("utf-8")); break
            except HTTPError as exc:
                if exc.code != 429 or attempt == 3: raise
                time.sleep(min(30, 2 ** attempt))
        for card in data.get("data", []):
            name = card.get("name", "")
            faces = card.get("card_faces", [])
            oracle = card.get("oracle_text", "")
            if faces and not oracle:
                oracle = " // ".join(face.get("oracle_text", "") for face in faces)
            metadata = {
                "scryfall_id": card.get("id", ""), "oracle_text": oracle,
                "mana_cost": card.get("mana_cost", "") or (" // ".join(face.get("mana_cost", "") for face in faces) if faces else ""),
                "cmc": card.get("cmc", 0), "type_line": card.get("type_line", ""),
                "colors": "".join(card.get("colors", [])), "set": card.get("set", "")}
            found[name.lower()] = metadata
            if faces:
                for face in faces:
                    if face.get("name"): found.setdefault(face["name"].lower(), metadata)
            if card.get("set") and card.get("collector_number"):
                found[f"{card['set'].lower()}|{card['collector_number']}"] = metadata
        time.sleep(0.12)
    return found

def enrich(input_path, output_path):
    rows, delimiter = read_rows(input_path)
    name_key = "Name" if "Name" in rows[0] else "name"
    names = list(dict.fromkeys(str(r[name_key]).strip() for r in rows if str(r[name_key]).strip()))
    found = lookup(rows, name_key)
    missing = []
    for row in rows:
        name = str(row[name_key]).strip()
        set_code = str(row.get("Set", row.get("set", ""))).strip().lower()
        collector = str(row.get("Collector Number", row.get("collector_number", ""))).strip()
        data = found.get(f"{set_code}|{collector}") if set_code and collector else None
        data = data or found.get(name.lower())
        if data is None:
            missing.append(name); continue
        row.update(data)
    fields = list(rows[0].keys())
    for field in ("scryfall_id", "oracle_text", "mana_cost", "type_line", "colors"):
        if field not in fields: fields.append(field)
    with Path(output_path).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, delimiter=delimiter, extrasaction="ignore")
        writer.writeheader(); writer.writerows(rows)
    print(f"Wrote {output_path} ({len(names) - len(missing)}/{len(names)} names matched)")
    if missing: print("Not found: " + ", ".join(missing))

def main():
    p = argparse.ArgumentParser(); p.add_argument("input_csv"); p.add_argument("--out", default="cube_enriched.csv")
    a = p.parse_args(); enrich(a.input_csv, a.out)
if __name__ == "__main__": main()

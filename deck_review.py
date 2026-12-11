"""Seven-judge evaluation of four deck text files.

The judges score deck quality without simulating a game. Judges 1-5 are
independent. Judge 6 sees judges 1-5 for sideboard recommendations, and judge
7 sees all earlier reports for archetype fit as a tiebreaker only.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

from ai_agents import OpenAIProvider


ARCHETYPES = [
    "Esper Control", "Grixis Artifacts", "Jund Midrange", "Jeskai Spellslinger",
    "Bant Blink", "Mardu Aggro", "Abzan Sacrifice", "Naya Big Creatures",
    "Sultai Theft", "Temur Effective Chaos",
]


def load_catalog(path: str | Path) -> dict[str, dict]:
    catalog = {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("name") or "").strip()
            if name:
                catalog[name] = {
                    "name": name,
                    "mana_cost": row.get("mana_cost", ""),
                    "cmc": row.get("cmc", row.get("CMC", "")),
                    "colors": row.get("colors", row.get("Color", "")),
                    "type_line": row.get("type_line", row.get("Type", "")),
                    "oracle_text": row.get("oracle_text", ""),
                }
    from cube_draft_lab import BASIC_LANDS, POST_DRAFT_LANDS
    basic_text = {"W": "{T}: Add {W}.", "U": "{T}: Add {U}.", "B": "{T}: Add {B}.", "R": "{T}: Add {R}.", "G": "{T}: Add {G}."}
    for name, color in BASIC_LANDS.items():
        catalog.setdefault(name, {"name": name, "mana_cost": "", "cmc": 0, "colors": color, "type_line": "Basic Land", "oracle_text": basic_text[color]})
    for group, lands in POST_DRAFT_LANDS.items():
        for name, colors in lands.items():
            symbols = " or ".join("{" + color + "}" for color in colors)
            if group == "shock": text = f"{{T}}: Add {symbols}. As this land enters, you may pay 2 life. If you don't, it enters tapped."
            elif group == "fetch": text = f"{{T}}, Pay 1 life, Sacrifice this land: Search your library for a land card with one of {{{colors[0]}}}, {{{colors[1]}}} in its name, put it onto the battlefield, then shuffle."
            elif group == "triome": text = f"This land enters tapped. {{T}}: Add {symbols}. Cycling {{3}}."
            else: text = f"This land enters tapped. When it enters, surveil 1. {{T}}: Add {symbols}."
            catalog.setdefault(name, {"name": name, "mana_cost": "", "cmc": 0, "colors": colors, "type_line": "Land", "oracle_text": text})
    return catalog


def load_deck_sections(path: str | Path) -> dict[str, list[str]]:
    sections = {"mainboard": [], "sideboard": []}
    section = "mainboard"
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("#"):
            if "sideboard" in line.lower():
                section = "sideboard"
            continue
        match = re.match(r"^(\d+)\s+(.+?)\s*$", line)
        if match:
            sections[section].extend([match.group(2)] * int(match.group(1)))
    if not sections["mainboard"]:
        raise ValueError(f"No mainboard cards found in {path}")
    return sections


def card_records(names: list[str], catalog: dict[str, dict]) -> list[dict]:
    return [catalog.get(name, {"name": name, "oracle_text": "[oracle text unavailable]"}) for name in names]


def deck_evidence(decks: list[dict], catalog: dict[str, dict]) -> list[dict]:
    return [{
        "deck": deck["label"],
        "label": deck["label"],
        "mainboard_count": len(deck["mainboard"]),
        "sideboard_count": len(deck["sideboard"]),
        "mainboard": card_records(deck["mainboard"], catalog),
        "sideboard": card_records(deck["sideboard"], catalog),
    } for deck in decks]


def primer_for_judge(full_text: str, number: int) -> str:
    """Give a judge the shared guidance plus only its relevant rubric."""
    marker = f"## Judge {number} -"
    start = full_text.find(marker)
    if start < 0:
        return full_text
    end = full_text.find("\n## Judge ", start + len(marker))
    section = full_text[start:] if end < 0 else full_text[start:end]
    shared = full_text.split("\n## Judge ", 1)[0].strip()
    return shared + "\n\n" + section.strip()


JUDGE_NAMES = {
    1: "Mana curve judge",
    2: "Mana cost and landbase judge",
    3: "Aggression and anti-aggro judge",
    4: "Finishing power judge",
    5: "Synergy judge",
    6: "Sideboard and rebuild judge",
    7: "Three-color archetype judge",
}


def normalize_report(raw: object, labels: list[str]) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("judge response was not an object")
    scores = raw.get("scores") if isinstance(raw.get("scores"), dict) else {}
    commentary = raw.get("commentary") if isinstance(raw.get("commentary"), dict) else {}
    normalized_scores = {}
    normalized_commentary = {}
    for label in labels:
        try:
            score = int(round(float(scores.get(label, 5))))
        except (TypeError, ValueError):
            score = 5
        normalized_scores[label] = max(1, min(10, score))
        text = commentary.get(label, "No commentary provided.")
        normalized_commentary[label] = str(text)
    result = dict(raw)
    result["scores"] = normalized_scores
    result["commentary"] = normalized_commentary
    return result


def ask_judge(provider: OpenAIProvider, number: int, primer: str, evidence: list[dict], previous: list[dict]) -> dict:
    labels = [item["deck"] for item in evidence]
    visibility = "No other judge reports are available; make an independent assessment." if not previous else json.dumps(previous, ensure_ascii=False)
    system = (
        f"You are Judge {number}: {JUDGE_NAMES[number]}. Evaluate all {len(labels)} decks independently where required. "
        f"You have the complete evidence for all {len(labels)} decks, so compare them directly rather than judging each in isolation. "
        "Score every deck from 1 to 10 and provide personal commentary of 2-5 complete sentences for every deck. "
        "Explicitly name at least one relative strength or weakness against another deck in each commentary. "
        "Return JSON only in this shape: {scores:{deck_label:1-10}, rank_order:[deck_label,...], "
        "comparative_summary:'...', commentary:{deck_label:'...'}, key_findings:{deck_label:['...']}, "
        "recommendations:{deck_label:['...']}}. "
        f"rank_order must contain all {len(labels)} decks from strongest to weakest for your criterion. Do not invent cards, mana costs, or oracle text."
    )
    payload = {
        "judge_primer": primer,
        "deck_evidence": evidence,
        "previous_judge_reports": visibility,
        "archetypes": ARCHETYPES,
        "scoring_scale": "1 = nonfunctional for this criterion, 5 = mixed/average, 10 = exceptional for this criterion",
    }
    # Judge reports contain four comparative commentaries plus rankings and
    # recommendations. Give reasoning models enough completion budget to finish
    # the JSON instead of returning an incomplete response.
    raw = provider.ask(system, json.dumps(payload, ensure_ascii=False), max_output_tokens=max(6000, len(labels) * 1600))
    return normalize_report(raw, labels)


def average_primary_scores(reports: list[dict], labels: list[str]) -> dict[str, float]:
    return {label: round(sum(report["scores"][label] for report in reports) / len(reports), 2) for label in labels}


def format_report_headers(text: str) -> str:
    """Ensure every Markdown header has a blank line before and after it."""
    formatted = []
    for line in text.splitlines():
        if line.startswith("#"):
            while formatted and formatted[-1] == "":
                formatted.pop()
            if formatted:
                formatted.append("")
            formatted.extend([line, ""])
        else:
            formatted.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(formatted)).strip() + "\n"


def render_report(result: dict) -> str:
    lines = ["# Deck Judge Review", "", "This report evaluates deck construction without simulating a game.", ""]
    lines.extend(["## Primary ranking", "", "Judge 7 is excluded from these averages and is used only as a tiebreaker.", ""])
    for row in result["ranking"]:
        lines.append(f"{row['position']}. **{row['deck']}** - primary average `{row['primary_average']}/10`" + (f", archetype tiebreak `{row['archetype_score']}/10`" if row.get("archetype_score") is not None else ""))
    for report in result["judge_reports"]:
        lines.extend(["", f"## Judge {report['judge']} - {report['name']}", ""])
        if report.get("rank_order"):
            lines.extend(["**Relative ranking:** " + " > ".join(report["rank_order"]), ""])
        if report.get("comparative_summary"):
            lines.extend([report["comparative_summary"], ""])
        for label in result["deck_labels"]:
            lines.extend([f"### {label} - {report['scores'][label]}/10", "", report["commentary"][label], ""])
            if report.get("recommendations", {}).get(label):
                lines.append("Recommendation: " + " ".join(map(str, report["recommendations"][label])))
    lines.extend(["", "## Method", "", "Judges 1-5 reviewed independently. Judge 6 received judges 1-5. Judge 7 received judges 1-6 and was used only to break primary-score ties.", ""])
    return format_report_headers("\n".join(lines))


def run(deck_paths: list[str | Path], oracle_csv: str | Path, model: str | None = None,
        output: str | Path = "deck_review.md") -> dict:
    if len(deck_paths) not in {4, 6}:
        raise ValueError("Exactly four or six deck text files are supported")
    catalog = load_catalog(oracle_csv)
    decks = [{"label": Path(path).stem, **load_deck_sections(path)} for path in deck_paths]
    evidence = deck_evidence(decks, catalog)
    primer_text = Path("deck_review_primers.md").read_text(encoding="utf-8")
    provider = OpenAIProvider(model)
    reports = []
    for number in range(1, 8):
        relevant_previous = reports if number in {6, 7} else []
        try:
            report = ask_judge(provider, number, primer_for_judge(primer_text, number), evidence, relevant_previous)
        except Exception as exc:
            labels = [deck["label"] for deck in evidence]
            report = {"scores": {label: 5 for label in labels}, "commentary": {label: f"Judge call failed: {exc}" for label in labels}, "recommendations": {}}
        report.update({"judge": number, "name": JUDGE_NAMES[number]})
        reports.append(report)
    labels = [deck["label"] for deck in evidence]
    primary = average_primary_scores(reports[:6], labels)
    archetype_scores = reports[6]["scores"]
    ordered = sorted(labels, key=lambda label: (-primary[label], -archetype_scores[label], label))
    ranking = [{"position": index + 1, "deck": label, "primary_average": primary[label], "archetype_score": archetype_scores[label]} for index, label in enumerate(ordered)]
    result = {"deck_labels": labels, "judge_reports": reports, "primary_averages": primary, "ranking": ranking}
    Path(output).write_text(render_report(result), encoding="utf-8")
    print(f"Wrote {output}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Have seven independent judges score deck text files.")
    parser.add_argument("deck", nargs="+", help="Four or six deck text files")
    parser.add_argument("--oracle-csv", default="threecolorparty_enriched.csv")
    parser.add_argument("--model")
    parser.add_argument("--out", default="deck_review.md")
    args = parser.parse_args()
    run(args.deck, args.oracle_csv, args.model, args.out)


if __name__ == "__main__":
    main()

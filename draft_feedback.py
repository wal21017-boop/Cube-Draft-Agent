"""Three-advisor feedback loop for the stateful draft simulator."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ai_agents import OpenAIProvider
from cube_draft_lab import ARCHETYPES


ADVISORS = {
    1: ("Curve and mana advisor", "Check each seat's curve, fixing, color requirements, and likely castability."),
    2: ("Synergy and archetype advisor", "Check whether each seat is building a coherent three-color lane with redundant support, interaction, and a win condition."),
    3: ("Draft strategy advisor", "Compare the seats, identify what each seat should prioritize or abandon, and extract concrete good-pick and bad-pick examples from the completed draft for a future run."),
}


def draft_evidence(state: dict) -> dict:
    return {
        "pack_number": state.get("pack_no", 0) + 1,
        "pick_number": state.get("pick_no", 0) + 1,
        "finished": state.get("finished", False),
        "seat_plans": state.get("seat_plans", []),
        "drafted_pools": [{"seat": i + 1, "cards": pool} for i, pool in enumerate(state.get("pools", []))],
        "current_packs": [{"seat": i + 1, "cards": pack} for i, pack in enumerate(state.get("active_packs", []))],
        "recent_history": state.get("history", [])[-12:],
        "built_decks": state.get("decks", []),
        "archetypes": list(ARCHETYPES),
    }


def write_review_skill(state: dict, path: str | Path = "draft_review_skill.md") -> str:
    """Persist the complete draft evidence as the advisors' reference skill."""
    evidence = draft_evidence(state)
    card_lines = ["## COMPLETE DRAFTED CARD LISTS", "", "These lists are complete. Use them as the authoritative card-name inventory for every seat.", ""]
    for pool in evidence["drafted_pools"]:
        card_lines.append(f"Seat {pool['seat']}: " + ", ".join(card.get("name", "") for card in pool["cards"]))
    text = "# Draft Review Skill\n\nUse this complete draft record as reference evidence. Do not assume any card or pick that is not present here.\n\n" + "\n".join(card_lines) + "\n\n```json\n" + json.dumps(evidence, ensure_ascii=False, indent=2) + "\n```\n"
    Path(path).write_text(text, encoding="utf-8")
    return text


def normalize_feedback(raw: object, seat_count: int = 6) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("draft advisor response was not an object")
    seats = raw.get("seats") if isinstance(raw.get("seats"), list) else []
    normalized = {}
    for item in seats:
        try:
            seat = int(item.get("seat"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 1 <= seat <= seat_count:
            normalized[str(seat)] = {
                "priorities": [str(x) for x in item.get("priorities", [])][:5],
                "avoid": [str(x) for x in item.get("avoid", [])][:5],
                "lane": str(item.get("lane", "")),
                "colors": [str(x) for x in item.get("colors", [])][:4],
                "confidence": item.get("confidence", 0),
                "summary": str(item.get("summary", "")),
                "strengths": [str(x) for x in item.get("strengths", [])][:5],
                "weaknesses": [str(x) for x in item.get("weaknesses", [])][:5],
                "good_picks": [str(x) for x in item.get("good_picks", [])][:4],
                "bad_picks": [str(x) for x in item.get("bad_picks", [])][:4],
            }
    return {"seats": normalized, "global_summary": str(raw.get("global_summary", ""))}


def review_state(state: dict, model: str | None = None, advisor_numbers=None, skill_path: str | Path = "draft_review_skill.md") -> dict:
    provider = OpenAIProvider(model)
    write_review_skill(state, skill_path)
    skill_file_id = provider.upload_file(skill_path)
    vector_store_id = provider.create_vector_store("cube-draft-review")
    vector_file_id = provider.add_file_to_vector_store(vector_store_id, skill_file_id)
    provider.wait_for_vector_store_file(vector_store_id, vector_file_id)
    reports = []
    selected = set(ADVISORS if advisor_numbers is None else advisor_numbers)
    try:
        for number, (name, focus) in ADVISORS.items():
            if number not in selected:
                continue
            system = (
                f"You are advisor {number}, the {name}. {focus} "
                f"Review all {state.get('players', 6)} seats comparatively using the attached Draft Review Skill. Your feedback will be shown to the next draft coordinator, "
                "so make it actionable and concise. Return JSON only with global_summary and seats, where seats is "
                f"an array of {state.get('players', 6)} objects containing seat, priorities, avoid, lane, colors, confidence, summary, strengths, weaknesses, good_picks, and bad_picks. "
                "Do not invent cards or oracle text. Use file_search to retrieve the COMPLETE DRAFTED CARD LISTS section for every seat before judging."
            )
            raw = provider.ask_with_vector_store(system, json.dumps({"instruction": "Use file_search to retrieve the COMPLETE DRAFTED CARD LISTS section for all seats and the relevant evidence. After retrieval, return the requested JSON advisor report in the same response. Do not return only a tool call or a search result.", "focus": focus}, ensure_ascii=False), vector_store_id, max_output_tokens=max(6000, state.get("players", 6) * 1200))
            report = normalize_feedback(raw, state.get("players", 6))
            report.update({"advisor": number, "name": name})
            reports.append(report)
    finally:
        provider.delete_vector_store(vector_store_id)
    merged = {str(seat): {"priorities": [], "avoid": [], "lanes": [], "colors": [], "summaries": [], "strengths": [], "weaknesses": []} for seat in range(1, state.get("players", 6) + 1)}
    for report in reports:
        for seat, feedback in report["seats"].items():
            merged[seat]["priorities"].extend(feedback["priorities"])
            merged[seat]["avoid"].extend(feedback["avoid"])
            if feedback["lane"]: merged[seat]["lanes"].append(feedback["lane"])
            merged[seat]["colors"].extend(feedback["colors"])
            if feedback["summary"]: merged[seat]["summaries"].append(feedback["summary"])
            merged[seat]["strengths"].extend(feedback["strengths"])
            merged[seat]["weaknesses"].extend(feedback["weaknesses"])
    for feedback in merged.values():
        for key in ("priorities", "avoid", "lanes", "colors", "summaries", "strengths", "weaknesses"):
            feedback[key] = list(dict.fromkeys(feedback[key]))[:8]
    return {"advisors": reports, "seat_feedback": merged}


def render_feedback(feedback: dict) -> str:
    lines = ["# Draft Advisor Feedback", "", "This feedback is intended for the next draft coordinator pass.", ""]
    for report in feedback.get("advisors", []):
        lines.extend([f"## Advisor {report['advisor']} - {report['name']}", "", report.get("global_summary", ""), ""])
        for seat, item in sorted(report.get("seats", {}).items()):
            lines.extend([f"### Seat {seat}", "", item.get("summary", ""), "", "Good picks: " + "; ".join(item.get("good_picks", [])), "Bad picks: " + "; ".join(item.get("bad_picks", [])), ""])
    lines.append("## Consolidated seat guidance")
    for seat, item in sorted(feedback.get("seat_feedback", {}).items()):
        lines.extend(["", f"### Seat {seat}", "", f"Priorities: {', '.join(item['priorities'])}", f"Avoid: {', '.join(item['avoid'])}", f"Likely lanes: {', '.join(item['lanes'])}", ""])
    return "\n".join(lines)


def write_feedback_summary(feedback: dict, path: str | Path = "draft_feedback_summary.txt") -> None:
    strengths = []
    weaknesses = []
    for report in feedback.get("advisors", []):
        for item in report.get("seats", {}).values():
            strengths.extend(item.get("strengths", []))
            weaknesses.extend(item.get("weaknesses", []))
            weaknesses.extend(item.get("avoid", []))
    strengths = list(dict.fromkeys(strengths))[:10]
    weaknesses = list(dict.fromkeys(weaknesses))[:10]
    text = "STRENGTHS\n" + "\n".join(f"- {item}" for item in strengths or ["No strengths were returned."]) + "\n\nWEAKNESSES\n" + "\n".join(f"- {item}" for item in weaknesses or ["No weaknesses were returned."]) + "\n"
    Path(path).write_text(text, encoding="utf-8")


def write_context_skill(state: dict, model: str | None = None, path: str | Path = "draft_context_skill.md", feedback: dict | None = None, summary_path: str | Path = "draft_feedback_summary.txt") -> dict:
    """Create a static historical skill for the next run only."""
    feedback = feedback or review_state(state, model, advisor_numbers=[3])
    write_feedback_summary(feedback, summary_path)
    strategy = next((item for item in feedback.get("advisors", []) if item.get("advisor") == 3), None)
    lines = [
        "# Drafting Context Skill",
        "",
        "This is historical guidance from a completed draft. Use it as examples and heuristics, not as live advice about the current pick. Re-evaluate every current pack independently.",
        "",
    ]
    if strategy:
        good = []
        bad = []
        lessons = []
        for item in strategy.get("seats", {}).values():
            good.extend(item.get("good_picks", []))
            bad.extend(item.get("bad_picks", []))
            if item.get("summary"): lessons.append(item["summary"])
        lines.extend(["## General drafting judge guidance", "", strategy.get("global_summary", ""), "", "## Good pick examples", ""])
        lines.extend([f"- {example}" for example in list(dict.fromkeys(good))] or ["- No good-pick examples supplied."])
        lines.extend(["", "## Bad pick examples", ""])
        lines.extend([f"- {example}" for example in list(dict.fromkeys(bad))] or ["- No bad-pick examples supplied."])
        lines.extend(["", "## General lessons", ""])
        lines.extend([f"- {lesson}" for lesson in list(dict.fromkeys(lessons))] or ["- No general lessons supplied."])
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return feedback


def main() -> None:
    parser = argparse.ArgumentParser(description="Review a draft state with three comparative advisors.")
    parser.add_argument("--state", default="draft_state.json")
    parser.add_argument("--model")
    parser.add_argument("--out", default="draft_feedback.md")
    parser.add_argument("--context-out", default="draft_context_skill.md")
    parser.add_argument("--context-only", action="store_true", help="Generate only the historical context skill using the drafting-strategy advisor")
    args = parser.parse_args()
    state = json.loads(Path(args.state).read_text(encoding="utf-8"))
    if args.context_only:
        write_context_skill(state, args.model, args.context_out)
    else:
        feedback = review_state(state, args.model)
        Path(args.out).write_text(render_feedback(feedback), encoding="utf-8")
        write_context_skill(state, args.model, args.context_out, feedback)
    print(f"Wrote {args.context_out if args.context_only else args.out}")


if __name__ == "__main__":
    main()

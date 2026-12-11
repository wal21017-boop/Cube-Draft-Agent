import tempfile
import unittest
from pathlib import Path

from deck_review import load_deck_sections, normalize_report, primer_for_judge
from draft_feedback import normalize_feedback, write_review_skill, write_context_skill
from pack_draft import validate_coordinator_picks
from types import SimpleNamespace


class DeckReviewTests(unittest.TestCase):
    def test_loads_mainboard_and_sideboard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "deck.txt"
            path.write_text("// Mainboard\n2 Island\n// Sideboard\n1 Negate\n", encoding="utf-8")
            result = load_deck_sections(path)
            self.assertEqual(result["mainboard"], ["Island", "Island"])
            self.assertEqual(result["sideboard"], ["Negate"])

    def test_normalizes_scores_to_one_through_ten(self):
        result = normalize_report({"scores": {"deck1": 12}, "commentary": {"deck1": "x"}}, ["deck1", "deck2"])
        self.assertEqual(result["scores"], {"deck1": 10, "deck2": 5})

    def test_judge_gets_only_relevant_rubric(self):
        primer = "shared\n\n## Judge 1 - Curve\ncurve\n\n## Judge 2 - Mana\nmana"
        result = primer_for_judge(primer, 2)
        self.assertIn("shared", result)
        self.assertIn("mana", result)
        self.assertNotIn("curve", result)

    def test_normalizes_draft_feedback_by_seat(self):
        result = normalize_feedback({"global_summary": "ok", "seats": [{"seat": 1, "priorities": ["fixing"], "avoid": ["off-color"], "lane": "Control"}]})
        self.assertEqual(result["seats"]["1"]["priorities"], ["fixing"])
        self.assertEqual(result["seats"]["1"]["lane"], "Control")

    def test_invalid_pick_returns_specific_rejection_reasons(self):
        packs = [[SimpleNamespace(name="Card A")], [SimpleNamespace(name="Card B")], [SimpleNamespace(name="Card C")], [SimpleNamespace(name="Card D")]]
        selections, errors = validate_coordinator_picks({"picks": [{"seat": 1, "pick_slot": 9}, {"seat": 2, "pick_name": "Not Here"}]}, packs)
        self.assertEqual(selections, {})
        reasons = " ".join(item["reason"] for item in errors)
        self.assertIn("outside the current pack", reasons)
        self.assertIn("not in this seat's current pack", reasons)

    def test_retry_can_validate_only_unresolved_seat(self):
        packs = [[SimpleNamespace(name="Card A")], [SimpleNamespace(name="Card B")], [SimpleNamespace(name="Card C")], [SimpleNamespace(name="Card D")]]
        selections, errors = validate_coordinator_picks({"picks": [{"seat": 4, "pick_slot": 0}]}, packs, required_seats=[3])
        self.assertEqual(selections[3][1], 0)
        self.assertEqual(errors, [])

    def test_writes_complete_draft_review_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "draft_review_skill.md"
            write_review_skill({"pools": [[{"name": "Card A"}], [], [], []], "active_packs": [], "seat_plans": [], "history": []}, path)
            text = path.read_text(encoding="utf-8")
            self.assertIn("Draft Review Skill", text)
            self.assertIn("Card A", text)

    def test_context_skill_has_no_seat_specific_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "context.md"
            feedback = {"advisors": [{"advisor": 3, "global_summary": "Prefer coherent signals.", "seats": {"1": {"good_picks": ["Good fixing"], "bad_picks": ["Bad splash"], "summary": "Stay disciplined."}}}]}
            write_context_skill({}, path=path, feedback=feedback)
            text = path.read_text(encoding="utf-8")
            self.assertIn("Good pick examples", text)
            self.assertNotIn("Seat 1", text)


if __name__ == "__main__":
    unittest.main()

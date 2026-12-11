import csv
import unittest
from pathlib import Path

from mtg_engine import Card, Game, Phase, Zone, catalog_coverage, load_card_catalog


ROOT = Path(__file__).parent


class RulesKernelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = load_card_catalog(ROOT / "threecolorparty_enriched.csv")

    def test_csv_has_450_unique_cards(self):
        with open(ROOT / "threecolorparty_enriched.csv", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        names = [row["name"].strip() for row in rows]
        self.assertEqual(len(rows), 450)
        self.assertEqual(len(set(names)), 450)
        self.assertTrue(set(names).issubset(self.catalog))

    def test_two_player_priority_and_stack(self):
        game = Game([[self.catalog["Island"], self.catalog["Consider"]], [self.catalog["Forest"]]], seed=1)
        game.start(hand_size=0)
        game.phase = Phase.PRECOMBAT_MAIN
        game.priority_player = 0
        land = Card(self.catalog["Island"], owner=0, controller=0)
        spell = Card(self.catalog["Consider"], owner=0, controller=0)
        game.player(0).hand.extend([land, spell])
        game.play_land(0, land)
        game.tap_for_mana(0, land, "U")
        game.cast(0, spell)
        game.pass_priority(1)
        game.pass_priority(0)
        self.assertEqual(len(game.stack), 0)
        self.assertIn(spell, game.player(0).graveyard)

    def test_fetch_and_surveil_land(self):
        game = Game([[self.catalog["Flooded Strand"], self.catalog["Island"], self.catalog["Plains"]], [self.catalog["Forest"]]], seed=2)
        game.start(hand_size=0)
        game.phase = Phase.PRECOMBAT_MAIN
        game.priority_player = 0
        fetch = Card(self.catalog["Flooded Strand"], owner=0, controller=0)
        island = Card(self.catalog["Island"], owner=0, controller=0)
        game.player(0).hand.append(fetch)
        game.player(0).library.append(island)
        game.play_land(0, fetch)
        game.activate_fetch(0, fetch, island)
        self.assertIn(island, game.player(0).battlefield)
        self.assertEqual(game.player(0).life, 19)

    def test_tokens_counters_damage_and_state_based_actions(self):
        game = Game([[self.catalog["Forest"]], [self.catalog["Forest"]]], seed=3)
        token = game.create_token(0, "Test Bear", "Token Creature — Bear", 2, 2)
        game.add_counter(token, "+1/+1", 1)
        self.assertEqual(token.counters["+1/+1"], 1)
        game.deal_damage(token, 3)
        game.state_based_actions()
        self.assertNotIn(token, game.player(0).battlefield)
        self.assertEqual(game.winner, None)

    def test_coverage_is_explicit(self):
        report = catalog_coverage(self.catalog)
        self.assertEqual(report["cards"], 495)
        self.assertIn("unsupported_by_card", report)
        self.assertEqual(report["unsupported_instructions"], 0)

    def test_extra_turn_and_word_number_mill(self):
        game = Game([[self.catalog["Forest"]], [self.catalog["Forest"]]], seed=4)
        game.player(0).library = [Card(self.catalog["Forest"], owner=0, controller=0) for _ in range(5)]
        game.player(0).extra_turns = 1
        game.phase = Phase.CLEANUP
        game.run_phase_actions()
        self.assertEqual(game.active_player, 0)
        game.player(0).library = [Card(self.catalog["Forest"], owner=0, controller=0) for _ in range(3)]
        game.apply_instruction(0, Card(self.catalog["Forest"], owner=0, controller=0), self._instruction("mill", "three"), [])
        self.assertEqual(len(game.player(0).graveyard), 3)

    @staticmethod
    def _instruction(kind, value):
        from mtg_engine import OracleInstruction
        return OracleInstruction(kind, value, f"mills {value}")


if __name__ == "__main__":
    unittest.main()

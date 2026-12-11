# Cube Draft Lab Rules Skill

## Draft

- Draft is a singleton pool: a card name may appear at most once in the imported cube.
- Default configuration is 8 players, 3 packs per player, and 15 cards per pack.
- Each player opens one pack per round and makes one pick at a time.
- Packs pass left in rounds 1 and 3, right in round 2, and continue alternating for additional rounds.
- A player may not pick a card that has already been picked from that pack.
- The simulator may use the ten listed three-color archetypes as draft preferences, but it must permit cross-archetype decks.

## Deck construction

- Mainboard must contain exactly 40 distinct cards.
- Mainboard must contain 15–18 lands.
- No card name may appear more than once in a mainboard or sideboard.
- The sideboard contains every card in that player's drafted pool that was not used in the mainboard.
- The post-draft mana-fixing rule permits, in addition to drafted cards, up to two shock lands, up to two fetch lands, one surveil land, and one triome. These additions are optional and must be reported separately from drafted cards.

## Evaluation

- Mana consistency: report land count, colored-source coverage, estimated opening-hand keepability, and a rough mana-curve summary.
- Archetype viability: run repeated simulated games or matchup estimates and report representation and win-rate intervals for each archetype.
- Draft health: report cards with unusually low pick rates, cards frequently left until the final pick, and color/archetype concentration.
- A cube is “generally balanced” only when no supported archetype is consistently absent, archetype win rates are near the configured target, and late-picked cards are not concentrated in one color or archetype.
- These metrics are heuristics, not a rules engine. Card text and a game model should be improved over time with playtest data.

## AI roles

- Draft decisions are made by independent AI drafter agents, not a fixed bot heuristic.
- Deck construction is proposed by an AI deckbuilder and validated by the coordinator.
- During games, player agents may propose actions, but a referee agent must check them against retrieved Comprehensive Rules passages and a deterministic game-state engine.
- The referee is authoritative for legality and must return the relevant rule numbers, assumptions, and any choices that need player input.

## Output contract

Each generated deck must include `player`, `mainboard`, and `sideboard`. Every card entry should include at least `name`, `mana_cost`, `cmc`, `colors`, `type_line`, and `oracle_text` when available. Results should also include draft settings and analysis.

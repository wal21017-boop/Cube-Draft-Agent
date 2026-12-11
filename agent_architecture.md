# AI subagent architecture

The application uses role-separated OpenAI agents rather than fixed heuristic bots.

## Agents

- **Drafter agents** receive only their current pack, their own draft pool, and observed pack signals. They return a proposed pick and rationale. The draft coordinator validates that the card is in the pack and removes it.
- **Deckbuilder agents** receive one drafted pool and an archetype brief. Their output is validated for 40 distinct cards and 15–18 lands; invalid output is rejected.
- **Player agents** will propose game actions from a private hand/knowledge state.
- **Referee agent** receives a proposed action, visible game state, and retrieved excerpts from the Comprehensive Rules. It returns a ruling with rule numbers and assumptions.
- **Deterministic rules engine** remains authoritative. Agents cannot directly edit game state; this prevents hallucinated state changes.

## Rules source

`rules_index.py` retrieves relevant passages from `MagicCompRules 20260807.pdf`. The referee should receive focused excerpts, not the entire 312-page document on every turn.

## Configuration

Set `OPENAI_API_KEY`. Optionally set `OPENAI_MODEL`. Run draft/deck agents with `--ai`.

The current implementation has AI drafting and AI deckbuilding. A full game engine is the next layer: priority, stack resolution, continuous effects, replacement effects, combat, and state-based actions must be implemented before referee-supervised games can be considered rules-complete.

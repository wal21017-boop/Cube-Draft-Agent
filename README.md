# Cube Draft Lab

Cube Draft Lab is a Python command-line project for importing a Magic: The Gathering cube, enriching cards with oracle text, running AI-assisted drafts, building decks, reviewing decks with seven judges, and running deterministic playtests.

## Requirements

- Windows PowerShell
- Python 3.11 or newer
- An enriched cube CSV for AI drafting and deck review
- `OPENAI_API_KEY` for OpenAI-backed commands

The project uses the Python standard library. Optional LangSmith tracing requires the `langsmith` package.

Check Python:

```powershell
py --version
```

If `py` is unavailable, replace `py` in every command with the full path to `python.exe`:

```powershell
$py = "C:\Users\brian\AppData\Local\Programs\Python\Python313\python.exe"
& $py cube_draft_lab.py --help
```

## API setup

Set the API key in the current PowerShell session:

```powershell
$env:OPENAI_API_KEY = "your-api-key"
$env:OPENAI_MODEL = "gpt-6-luna"
```

You can also pass `--model` on each command. An explicit `--model` takes precedence over `OPENAI_MODEL`.

Do not commit API keys to the project or put them in source files.

## Recommended complete workflow

The standard workflow uses six seats and overwrites the same reviewable files each run:

This is the reccomended configuration.

```powershell
py cube_draft_lab.py pack-full .\threecolorparty_enriched.csv `
  --state draft_state.json `
  --model gpt-6-luna `
  --seed 7
```

Omit `--seed` for a random draft. Keep the seed when you want to reproduce a run.

This command starts a six-seat draft, runs every pick, builds six 40-card decks, runs the seven deck judges, runs the three draft advisors, and writes historical guidance for the next run.

Standard output files:

- `draft_state.json` — complete resumable draft state and built decks.
- `draft_audit.json` — card-conservation, pack-passing, fallback, pool, and deck checks.
- `deck1.txt` through `deck6.txt` — generated Moxfield-style decklists.
- `deck_review.md` — seven-judge deck-quality review.
- `draft_feedback.md` — draft-process feedback by seat.
- `draft_feedback_summary.txt` — short strengths and weaknesses summary.
- `draft_context_skill.md` — generalized historical guidance used only by a future draft.
- `draft_review_skill.md` — complete evidence uploaded for advisor retrieval.

The commands intentionally reuse these filenames so the project remains easy to review. Use a different `--state` only when you explicitly want to preserve a separate run.

## Prepare card data

A CSV with a `name` column is enough for basic importing. AI decisions and judging are much better with `mana_cost`, `cmc`, `colors`, `type_line`, and `oracle_text`.

To enrich a cube from Scryfall:

```powershell
py enrich_cube.py .\Threecolorparty.csv --out .\threecolorparty_enriched.csv
```

The enrichment script preserves cube rows and adds Scryfall ID, oracle text, mana cost, type line, colors, and set data.

## Stateful draft commands

Start a resumable six-seat draft:

```powershell
py cube_draft_lab.py pack-start .\threecolorparty_enriched.csv `
  --state draft_state.json `
  --players 6 `
  --packs 3 `
  --pack-size 15 `
  --seed 7
```

Advance one pick for every seat:

```powershell
py cube_draft_lab.py pack-step --state draft_state.json --model gpt-6-luna
```

Complete an already-started draft:

```powershell
py cube_draft_lab.py pack-run --state draft_state.json --model gpt-6-luna
```

Inspect one seat's current pool:

```powershell
py cube_draft_lab.py pack-pool --state draft_state.json --seat 1
```

Build decks from a completed state:

```powershell
py cube_draft_lab.py pack-build --state draft_state.json --model gpt-6-luna
```

Regenerate the audit:

```powershell
py cube_draft_lab.py pack-audit --state draft_state.json --out draft_audit.json
```

The coordinator receives only the previous run's static `draft_context_skill.md`, never live advice about the current pick. It returns legal slot selections plus one short sentence per pick. If a model call or JSON response fails, unresolved seats are retried and deterministic recovery is used only as a last resort; the draft state is not cancelled.

## Draft feedback

Review a completed state with all three advisors:

```powershell
py draft_feedback.py `
  --state draft_state.json `
  --model gpt-6-luna `
  --out draft_feedback.md
```

Generate only the historical context skill:

```powershell
py draft_feedback.py `
  --state draft_state.json `
  --model gpt-6-luna `
  --context-only `
  --context-out draft_context_skill.md
```

Advisor evidence is written to `draft_review_skill.md`, uploaded through the OpenAI Files API, indexed in a temporary vector store, and retrieved with Responses `file_search`. Complete drafted card lists are included in the skill, and the temporary vector store is deleted after review.

## Deck review

The deck review uses seven judges: mana curve; mana costs and land support; aggression or anti-aggro; finishing power; synergy; sideboard and rebuild recommendations; and three-color archetype fit as a tiebreaker.

Judges compare all supplied decks. The land judge receives oracle text for cards from the enriched CSV plus explicit mana-ability text for basics, shocks, fetches, surveil lands, and triomes.

Review six generated decks:

```powershell
py deck_review.py `
  .\deck1.txt .\deck2.txt .\deck3.txt `
  .\deck4.txt .\deck5.txt .\deck6.txt `
  --oracle-csv .\threecolorparty_enriched.csv `
  --model gpt-6-luna `
  --out deck_review.md
```

Four-deck reviews are also supported:

```powershell
py deck_review.py .\deck1.txt .\deck2.txt .\deck3.txt .\deck4.txt `
  --oracle-csv .\threecolorparty_enriched.csv `
  --model gpt-6-luna `
  --out deck_review.md
```

The report renderer puts a blank line before and after every Markdown header. Judge output budgets scale with the number of decks.

## Moxfield export

Export one generated deck:

```powershell
py cube_draft_lab.py moxfield-export `
  --state draft_state.json `
  --seat 1 `
  --out moxfield_seat1.txt
```

Generated `deckN.txt` files are plain-text decklists suitable for import. Basic lands may repeat, and all card counts are preserved in the text output.

## Playtesting

### PLAYTESTING DOES NOT WORK PROPERLY AND IS STILL UNDER DEVELOPMENT

Run deterministic AI-vs-AI playtesting:

```powershell
py playtest_engine.py `
  --state draft_state.json `
  --rules-pdf ".\MagicCompRules 20260807.pdf" `
  --model gpt-6-luna `
  --out playtest_result.json
```

View the replay:

```powershell
py replay_viewer.py --file playtest_result.json
```

Open the printed local URL.

Play one seat manually against the AI:

```powershell
py human_playtest.py `
  --state draft_state.json `
  --rules-pdf ".\MagicCompRules 20260807.pdf" `
  --human-player 1 `
  --model gpt-6-luna `
  --out human_playtest_result.json
```

Run the browser playtest UI:

```powershell
py human_playtest_web.py `
  --state draft_state.json `
  --rules-pdf ".\MagicCompRules 20260807.pdf" `
  --human-player 1 `
  --model gpt-6-luna
```

Open `http://127.0.0.1:8771`.

Run the general two-player game UI:

```powershell
py mtg_game_ui.py `
  --deck1 .\deck1.txt `
  --deck2 .\deck2.txt `
  --catalog .\threecolorparty_enriched.csv `
  --mode human-ai `
  --model gpt-6-luna
```

Open `http://127.0.0.1:8787`. Available modes are `human-human`, `human-ai`, and `ai-ai`. AI actions are written to `mtg_replay.json`.

## Other draft modes

Run the lightweight draft simulator:

```powershell
py cube_draft_lab.py run .\threecolorparty_enriched.csv `
  --players 8 `
  --packs 3 `
  --pack-size 15 `
  --seed 7 `
  --out draft_result.json
```

Add `--ai --model gpt-6-luna` to use the AI draft agents. Add `--enrich` when the source needs Scryfall enrichment during import.

### Under Development

Start the local human draft launcher:

```powershell
py cube_draft_lab.py human .\threecolorparty_enriched.csv `
  --players 8 `
  --packs 3 `
  --pack-size 15 `
  --port 8765
```

Open the printed `http://127.0.0.1:8765` address. You are seat 1; the other seats draft automatically.

## Tracing

The OpenAI provider supports optional LangSmith tracing for ordinary model calls, deck building, draft coordination, deck judges, playtests, and game UI calls.

Install LangSmith:

```powershell
py -m pip install langsmith
```

Enable tracing in the current PowerShell session:

```powershell
$env:LANGSMITH_TRACING = "true"
$env:LANGSMITH_API_KEY = "your-langsmith-key"
$env:LANGSMITH_PROJECT = "cube-draft-lab"
```

Optional endpoint override:

```powershell
$env:LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"
```

Tracing is disabled unless both `LANGSMITH_TRACING` and `LANGSMITH_API_KEY` are set. File-search/vector-store model calls work, but their upload and retrieval lifecycle is not emitted as separate LangSmith spans yet.

## Rate limits and incomplete responses

If a response reports `status: incomplete` and `reason: max_output_tokens`, the model used its output allowance for reasoning before producing JSON. The project uses larger, seat-scaled budgets for picks, deck building, judges, and feedback, and keeps structured responses compact.

If you receive HTTP 429 errors:

- Confirm the API key and account limits.
- Avoid launching multiple full workflows simultaneously.
- Run one phase at a time when diagnosing: draft, build, then review.
- Use the same standard output filenames instead of creating many parallel copies.
- Wait for the provider's retry window before repeating a failed phase.

The draft coordinator retries malformed responses and preserves accepted picks. The local engine remains authoritative over legality and can recover a missing pick; recovered picks are recorded in `draft_audit.json`.

## Validation and tests

Compile the main modules:

```powershell
py -m py_compile ai_agents.py pack_draft.py cube_draft_lab.py deck_review.py draft_feedback.py
```

Run the test suite:

```powershell
py -m unittest -q
```

## Important project files

- `cube_draft_lab.py` — main CLI and lightweight simulator.
- `pack_draft.py` — resumable six-seat draft, recovery, deck building, and deck text output.
- `deck_review.py` — seven comparative deck judges.
- `deck_review_primers.md` — judge-specific rubrics.
- `draft_feedback.py` — three post-draft advisors and historical context generation.
- `ai_agents.py` — OpenAI Responses API provider, JSON handling, uploads, vector stores, and optional tracing.
- `draft_audit.py` — integrity and quality reporting.
- `threecolorparty_enriched.csv` — enriched card catalog for the standard workflow.
- `MagicCompRules 20260807.pdf` — searchable rules reference for playtest tools.
- `rules.md` and `agent_architecture.md` — rules and architecture references.

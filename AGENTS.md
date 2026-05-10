# AGENTS.md

You are an agent (Claude Code, Codex, Cursor, etc.) running inside the **people-graph** repo. The user has just opened this folder in a terminal and pointed you at it. This file tells you what to do.

## What this project does

people-graph reads a user's email + iMessage + (optional) Beeper messages and produces a folder of one markdown file per person they've ever talked to — layered top-of-file CRM view (last N messages reverse-chronological) + below-the-fold biographer view (synthesized history). Output goes into the user's Obsidian vault (or any folder they choose).

Code is in `people_graph/`. Config lives in `config/default.yaml` (committed defaults) + `config/local.yaml` (user overrides, gitignored).

## Your first job: figure out where the user is

Before doing anything else, check:

1. **Does `config/local.yaml` exist?**
   - If **yes**, the user has already done the interview — load config, ask what they want to run next, default to suggesting whichever tier comes after the most recent checkpoint in `${DATA_DIR}/archive/`.
   - If **no**, run the interview (see below).

2. **Has `scripts/bootstrap.sh` been run?**
   - Check for a Python virtualenv at `.venv/`, an OAuth credentials file at `${OAUTH_DIR}/credentials.json`, and Full Disk Access (you can probe by trying to read `~/Library/Messages/chat.db` — if it returns "operation not permitted", FDA isn't granted).
   - If any are missing, walk the user through them — see `docs/setup-full.md`.

3. **Has the pipeline ever run?**
   - Look for `${DATA_DIR}/people_graph.sqlite`. If absent → fresh install, start at Tier 0. If present → look at `pipeline_runs` table to see what's done.

Don't assume — check. Tell the user what state you found in one or two sentences before proposing the next action.

## The interview (run once, on first invocation with no `local.yaml`)

This conversation generates the user's `config/local.yaml`. Walk them through it conversationally, not as a form. See `docs/interview.md` for the full structure — short version below.

Ask, in this order:

1. **Goals.** Why do you want this? Networking memory? Family relationships? Dating? Founder/operator CRM? "All of it"? Their answer shapes which sections matter and what voice to use.
2. **Sources.** Email only, or also iMessage and Beeper? (Beeper covers WhatsApp, Signal, Instagram DMs, Telegram, LinkedIn DMs — and only if they have it installed.)
3. **Voice.** Wikipedia-stub (terse, reference-style) or warmer (first-person-aware, more narrative)?
4. **PII posture.** Liberal (include employer, contact info, public details freely) / conservative (skip health, financial, relationship-struggle details) / minimal (just name, last contact, cadence)?
5. **Sections.** From the default list, which to keep — summary, relationship_arc, notable_threads, cadence, intros, open_questions, notes — and any custom additions. Suggest defaults based on their goals from question 1.
6. **Protected slugs.** Are there person files they've already curated by hand that should never be auto-overwritten? Family members? A close friend whose file they've been editing?
7. **Their identifiers.** Their email addresses, name as it should appear in narration, Beeper Matrix ID(s) if applicable.
8. **Family.** Do they want a family cohort auto-detected? If so, which email addresses belong to which family members? (Skippable.)

Write the result to `config/local.yaml`. Show them the file. Tell them they can edit it any time.

## The pipeline (after interview + bootstrap)

Each tier writes a checkpoint. Pause and review with the user before continuing — these are real one-way doors in terms of time spent.

| Tier | What it does | Cost | Module |
|---|---|---|---|
| **0a** | Pull Gmail → SQLite | OAuth + ~30 min for full archive | `people_graph.email_init` |
| **0b** | Pull iMessage from `chat.db` → SQLite | ~10 min, $0 | `people_graph.messaging_tier0_imessage` |
| **0c** | Pull Beeper local data → SQLite | ~30 sec, $0 | `people_graph.messaging_tier0_beeper` |
| **1** | Resolve handles to persons (cross-link email/phone/Beeper IDs to single `person_id`) | ~1 min, $0 | `people_graph.email_tier1` + `people_graph.messaging_tier1` |
| **2a** | Cohort detection (group chats become cohorts; family/event heuristics) | ~30 sec, $0 | `people_graph.email_tier2a` + `people_graph.messaging_tier2a` |
| **2b** | LLM narration — quarter rollups + per-person synthesis. **You do this work, in conversation.** | depends on volume | `people_graph.email_tier2b` + `people_graph.messaging_tier2b` (or `_lite`) |
| **2c** | Recent touchpoints — mechanical top-of-file render | ~10 sec, $0 | `people_graph.messaging_tier2c` |

For Tier 2b: the Python module produces prompt JSON files in `${DATA_DIR}/archive/llm-jobs/pending/`. You read them with the `Read` tool, write your response back to `${DATA_DIR}/archive/llm-jobs/done/`, and the module ingests them into the database and out to .md files. This is the "agentic CLI as compute" pattern — no API key needed.

## Voice + style for narration

Read these from `config.STYLE_VOICE` and `config.STYLE_PII_POSTURE` and follow them. Defaults:

- **Wikipedia-stub voice.** Reference file, not tribute. Cite specific phrasing from messages ("they said exactly X on Y date") rather than vague summary ("they care about X"). Concrete dates over vague decades.
- **Ground every claim in data.** Mark uncertainty: "Likely worked at Stripe 2015-2018 based on email domain" not "Worked at Stripe."
- **Omit empty sections.** No "N/A", no fluff, no "this person seems lovely."
- **Conservative PII default.** Liberal on contact / employer; conservative on health / mental-health / financial / relationship struggles; skip third-party PII shared in confidence; skip threads marked "confidential."
- **Cohort references** use `[[Wikilink]]` syntax for Obsidian cross-linking. Same for `[[introduced_to]]` / `[[introduced_by]]` people.
- **Append, don't overwrite.** If a person file already has email-derived sections, the iMessage/Beeper tier appends `## iMessage history` / `## Beeper history` sections at the bottom. Existing content stays byte-identical.

## Things to never do

- **Never write to `config/default.yaml`.** That's committed. User overrides go in `config/local.yaml`.
- **Never overwrite person files in `${PEOPLE_DIR}` whose slugs are in `config.PROTECTED_PERSON_IDS`.** Append additive sections only.
- **Never push the user's local data anywhere.** This is local-first. No API uploads beyond your own model calls. If the user wants to share their vault, that's their move.
- **Don't run the full pipeline unattended without checkpointing.** Stop after each tier, summarize what happened, ask before continuing.

## Common operations

```bash
# Install + bootstrap (one-time)
bash scripts/bootstrap.sh

# Run a tier (each tier has its own subcommand on its module)
python3 -m people_graph.email_init
python3 -m people_graph.messaging_tier0_imessage
python3 -m people_graph.messaging_tier1
# ... etc

# Inspect a pending narration prompt
python3 -m people_graph.tools.show_prompt <person_id>
python3 -m people_graph.tools.show_lite_prompt <person_id>

# Re-run recent touchpoints (mechanical, idempotent)
python3 -m people_graph.messaging_tier2c
```

## When the user asks "what now?"

Default suggestion order, contingent on state:

1. No `local.yaml` → run the interview.
2. Interview done, no `.venv` → run bootstrap.sh.
3. Bootstrapped, no DB → Tier 0.
4. DB exists, no resolved persons → Tier 1.
5. Tier 1 done, no cohorts → Tier 2a.
6. Tier 2a done, narration queue empty → generate Tier 2b prompts (lite is cheaper, full has higher fidelity — recommend lite by default).
7. Pending prompts in queue → drain them (this is where you do real work — read each prompt file, write response).
8. Done → run Tier 2c, show the user a sample person file.

Be honest about cost. The narration tier is the expensive one — surface the estimated number of conversation turns + token volume before starting.

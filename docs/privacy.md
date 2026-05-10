# Privacy

The short version is on the README. This is the long version.

## What stays on your machine

Everything except what you actively send to a model.

- **The SQLite database** (`${DATA_DIR}/people_graph.sqlite`) — message metadata, message bodies, person resolutions, cohort tables. Lives at `~/.people-graph/` by default. Never leaves your disk unless you copy it.
- **Markdown person files** (`${VAULT_BASE}/people/{slug}.md`) — narrated output. Lives in your Obsidian vault or wherever you pointed `paths.vault_base`. Never leaves your disk.
- **OAuth tokens** (`${OAUTH_DIR}/token.json`) — your Gmail access credentials. Lives at `~/.config/people-graph/`. Never leaves your disk.
- **Raw exports** (`${DATA_DIR}/archive/raw/`) — JSON dumps from sampling and Tier 0 ingest. Diagnostic only; safe to delete after pipeline runs.
- **Prompt + response queues** (`${DATA_DIR}/archive/llm-jobs/{pending,done}/`) — JSON files containing the prompts the agent writes responses for. Pending prompts contain message excerpts; once narrated, the response is the .md content.

The project does not contact any server we control. There is no "people-graph cloud." There is no telemetry. There is no analytics.

## What hits a model

Only the LLM-tier prompts you choose to run.

- **Tier 2b** (per-person quarter rollups + narration) generates JSON prompt files in `${DATA_DIR}/archive/llm-jobs/pending/`. When you, in your agentic CLI, read a prompt file and write a response, the prompt content is sent to whichever model is powering your CLI session (Anthropic API for Claude Code, OpenAI for Codex, etc.).
- **Tier 0, 1, 2a, 2c** are all local — no LLM calls. Just SQL.

You decide which prompts to send, and to which model. If you don't want a person narrated, don't generate a prompt for them.

## What goes into a typical prompt

A Tier 2b narration prompt for one person typically contains:

- The person's name, email addresses, phone numbers, Beeper handles
- 20 quarters' worth of summarized message metadata (counts, date ranges, topics)
- ~5-15 representative message excerpts per quarter, with timestamps and direction
- Their existing person.md file content (so the model can append rather than overwrite)
- Aggregate metrics across all sources

The Lite path sends a similar shape but with fewer per-quarter excerpts and no rollup pre-pass.

If any of this content includes PII you don't want exposed to a model API, you can:

1. Set `style.pii_posture: minimal` in `config/local.yaml` — drops most narrative-heavy content, sends only metadata.
2. Skip individual people by adding their slug to `protected_person_ids` (the pipeline won't queue them).
3. Edit prompt files directly before responding — they're plain JSON in `${DATA_DIR}/archive/llm-jobs/pending/`.

## The Full Disk Access caveat (macOS, iMessage tier only)

The iMessage tier reads `~/Library/Messages/chat.db` directly. macOS protects this file behind Full Disk Access (FDA). To grant it:

> System Settings → Privacy & Security → Full Disk Access → Add Terminal (or the app you launch your CLI from — iTerm, Warp, Ghostty, etc.)

Once granted, your terminal app — and any process it spawns, including this pipeline — can read `chat.db`. **It can also read other things in the system that are normally protected.** That's how FDA works; macOS doesn't have a "FDA for one specific file" knob.

You can:
- Revoke FDA when you're done with the iMessage tier (just remove Terminal from the FDA list).
- Skip iMessage entirely (set sources to email-only in the interview).
- Use a separate "scratch" terminal app that has FDA, so your day-to-day terminal doesn't.

The Lite path has none of this — it doesn't read local files.

## Beeper local data (macOS)

Beeper stores its bridged messages in `~/Library/Application Support/BeeperTexts/` — SQLite databases just like iMessage. No FDA needed; it's in your user library, not protected.

## What `git` sees

`config/local.yaml` is in `.gitignore`. So are `*.sqlite`, `*.db`, `archive/llm-jobs/`, `credentials.json`, `token.json`, `.env`, `.venv`, generated data dirs.

If you fork this repo and start committing, **double-check before pushing** — your `git status` should never list any of those paths. If it does, something has been moved or the `.gitignore` is stale.

## Deletion

To wipe your local people-graph data entirely:

```bash
rm -rf ~/.people-graph                 # SQLite DB, prompt queues, raw exports
rm -rf ~/.config/people-graph          # OAuth tokens
rm -rf <your vault>/people/            # the person markdown files (only if you don't want them)
```

The `config/local.yaml` in your repo stays unless you delete it. So does the cloned/unzipped repo itself.

If you also want to revoke Gmail access on Google's end:

> https://myaccount.google.com/permissions → find "people-graph" (or whatever you named your OAuth client) → Remove access.

## What this project does not, and will not, do

- Send your data to a server we run. (We don't run one.)
- Auto-share or sync your vault.
- Add tracking, telemetry, or analytics.
- Phone home for "license verification" or "version checks" — not even one HTTP request.

If a future version of this project changes any of that, it'll be flagged in the changelog with the same kind of clarity you're reading now.

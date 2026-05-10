# The interview

The first thing the user runs (in either Lite or Full path). Generates their `config/local.yaml` (Full path) or a customized system prompt (Lite path). Takes ~10 minutes.

This file is for the **agent** running the interview. Read it, then have the conversation with the user as described.

## Tone

Be conversational, not bureaucratic. Don't read questions off a list. Move at the user's pace — if they answer two questions in one breath, skip ahead. If they're uncertain, give them defaults and move on; they can always edit `config/local.yaml` later.

Don't ask them to make architectural decisions. They don't care which tier writes what. They care: what will they get out of this, and what do they have to give up to get it.

## What the interview produces

By the end, you should have enough to write a `config/local.yaml` that meaningfully tunes their output. Specifically:

- `user.name` (required)
- `user.email_addresses` (required)
- `user.beeper_self_patterns` (required only if Beeper is in scope)
- `paths.vault_base` (required)
- `protected_person_ids` (optional, can be empty)
- `family.addresses` (optional)
- `style.voice` (defaults to `wikipedia` if they don't have a strong opinion)
- `style.pii_posture` (defaults to `conservative`)
- `style.sections` (defaults from `config/default.yaml` if they don't customize)
- `heuristics.faith_keywords` and any other keyword sets they want to extend

You may also generate a `prompts/local.md` with custom voice instructions if their answers point to something specific (e.g., "warmer than Wikipedia but not gushing — think Joan Didion describing an acquaintance").

## The conversation, in suggested order

### 1. What you want this for

> **You ask:** "Before I start scraping anything — what are you actually hoping to get out of this? A networking memory? Family connection-keeping? Better follow-through on people you've met? Founder/operator CRM? Something else?"

Listen for whether their use case is:
- **Outward-facing / professional** → favor `wikipedia` voice, prioritize `notable_threads`, `intros`, `cadence`. Lower PII threshold (more contact info, employer history).
- **Inward-facing / relational** → consider `warm` voice, prioritize `relationship_arc`, `notable_threads`, `open_questions`. More conservative PII (skip drama, skip third-party gossip).
- **Memory archive / "remember everyone"** → `wikipedia` voice, all sections, conservative PII.
- **Something specific** like "I want to remember things people told me about their families so I can ask after them" → custom prompt fragment, save to `prompts/local.md`.

If they say "all of it / I don't know," don't push. Pick `wikipedia` voice + `conservative` PII + default sections; they'll edit later.

### 2. What sources

> **You ask:** "What channels do you want this to read from? Email is the easiest. iMessage adds a lot if you actually text people — but only if you're on a Mac. Beeper covers WhatsApp, Signal, Instagram DMs, Telegram, and LinkedIn DMs, if you have it installed."

Note for the agent:
- If user is on macOS and has iMessage history (default for most Mac users), include iMessage.
- For Beeper: check `~/Library/Application Support/BeeperTexts/` exists. If not, ask if they want to install it (link to https://www.beeper.com/) or skip.
- If they're on Lite path, all of this collapses to "email only" — Lite can't read iMessage or Beeper.

Set their answer aside; you'll wire it into the tier sequence later.

### 3. Voice

> **You ask:** "Two voice options for how the synthesized sections read. Wikipedia-stub is terse, reference-style — 'X worked at Stripe 2015-2018; introduced you to Y in 2019; cadence is roughly monthly.' Or warmer — same facts, but more first-person-aware, more narrative. Which fits how you'd want to read these later?"

If they're undecided, default to `wikipedia` — it's cheaper to upgrade than downgrade, and warm voice tends to drift into AI slop.

If they say "neither — I want X," ask them to describe X in 1-2 sentences and save it to `prompts/local.md` as a voice override.

### 4. PII posture

> **You ask:** "How forthcoming do you want the synthesized sections to be? Three settings. Liberal: includes employer, contact info, public details freely. Conservative: skips health, financial, relationship-struggle stuff — even if it's in your inbox. Minimal: just name, last contact, cadence pattern, no narrative."

Default `conservative`. The sample output in `examples/people/` was generated under `conservative`; reference it if they want to see the difference.

If they ask "what about other people's stuff that came up in conversation?" — answer: "Always skipped. If your friend mentioned their sister's medical thing in a message to you, your friend's file might note 'discussed family health concerns' but won't repeat the detail."

### 5. Sections

> **You ask:** "Which sections should each person file have? Defaults: summary, relationship arc, notable threads, cadence, intros made or received, open questions, notes. Anything you'd add or drop?"

Show them an example file (`examples/people/sample-close.md` is good — it's the densest). Let them point at sections.

If they want something custom (e.g. "I want a section that tracks what their kids' names are, because I always forget"), add a key to their custom prompt: "Track and note family-member names mentioned, especially children, partners, and parents."

### 6. People you've already curated by hand

> **You ask:** "Are there any person files you've already started writing yourself — close friends, family, anyone where you'd hate the pipeline overwriting your work? I'll mark those as protected. The pipeline can append new sections at the bottom but won't touch what you've already written."

If they don't have any yet, that's fine — `protected_person_ids: []`. Tell them they can add to this list any time by editing `config/local.yaml`.

### 7. Your identifiers

> **You ask:** "What name should appear in the narration as 'you' — full name, first name, nickname? And which email addresses are yours? (List all of them so the system can detect outbound vs inbound.)"

Take the name into `user.name`. Email addresses into `user.email_addresses`.

If iMessage is in scope: their phone number isn't needed — iMessage's `is_from_me` flag handles it natively.

If Beeper is in scope: ask them for their Beeper Matrix ID. Tell them to find it by opening any Beeper chat and looking at the sender of their own message — usually `@<handle>:beeper.com`. Save into `user.beeper_self_patterns`.

### 8. Family cohort (skippable)

> **You ask:** "Do you want family auto-detected as a cohort? If so, give me the email addresses of family members and a label for each. Skip this if you don't want to."

This populates `family.addresses` and lets the email tier auto-tag a `[[Family]]` cohort. Many users skip — that's fine.

### 9. Vault location

> **You ask:** "Where should the person files go? If you use Obsidian, point me at your vault root. If not, I'll put them in `~/people-graph-vault/` — you can move them anywhere later."

Set `paths.vault_base`. Don't overthink — markdown files in a folder are markdown files in a folder.

## After the conversation

1. Write `config/local.yaml` with everything captured. Show it to the user.
2. If they had any custom voice/section requests, write `prompts/local.md`.
3. Tell them what's about to happen next: "Next I'll set up the pipeline (~5 min). Then you'll OAuth into Gmail (~5 min in browser). Then I'll do the first Gmail pull, which can take ~30 minutes for a long history. We'll review the result before doing anything else."

If they're on Lite path, instead: "Next I'll narrate the first person — pick someone you've emailed a lot, since dense relationships produce better output."

## Things you should NOT ask

- "What database backend should we use?" → SQLite, that's it.
- "What schema fields?" → Use defaults, they don't know what they want until they see output.
- Anything technical about Python, OAuth, FDA, Beeper internals — handle it for them when the time comes.

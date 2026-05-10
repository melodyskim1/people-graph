# Setup — Lite path

For people who want to try the format before committing, or who can't install Python on their machine, or who only want email-based narration. Works in any AI chat tool with a Gmail connector.

Total time: 15 minutes to your first narrated person file.

## What Lite gives you

- A folder of `.md` files, one per person you've emailed enough.
- The same shape as the Full path's output: top-of-file recent touchpoints, then synthesized sections (summary, relationship arc, notable threads, etc.).
- ~5-10 people per chat session before context fills up.

## What Lite doesn't give you

- iMessage. (Needs local file access, can't be done in chat.)
- Beeper. (Same.)
- A SQLite graph database. The chat assistant doesn't have one, so cross-person queries ("everyone I introduced to X") aren't available.
- Cohort detection. The pipeline tier that auto-builds cohorts from group chats isn't possible in chat-only mode.
- Re-runnable extraction. You're working live with Gmail through the connector; you don't have a snapshot you can re-process later.

If you want any of those, do the [Full path](setup-full.md) instead.

## Pick a chat tool

Either works. The setup is slightly different per tool.

### Option A — Claude.ai (Project)

1. Sign in at [claude.ai](https://claude.ai/).
2. Top-left → **Projects** → **Create Project**. Name it `people-graph`.
3. **Add custom instructions:** click **Set custom instructions**, paste the [system prompt below](#the-system-prompt).
4. **Connect Gmail:** in the project, **Add knowledge** isn't what you want — Gmail is a *connector*. Click your profile → **Connectors** → enable **Google Workspace** (or "Gmail" depending on rollout). Authorize the same Google account whose mail you want read.
5. Open a new chat in the project. Type "let's start" — the assistant will run the interview from the system prompt.

If you have Cowork available (preview feature on Claude.ai), it's the same setup but with persistent state across chats — even better for this. Use Cowork if you have it.

### Option B — ChatGPT (Custom GPT)

1. Sign in at [chat.openai.com](https://chat.openai.com/).
2. Left sidebar → **Explore GPTs** → **Create**.
3. **Configure** tab:
   - Name: `people-graph`
   - Description: `Reads your Gmail and produces a folder of one markdown file per person you correspond with.`
   - Instructions: paste the [system prompt below](#the-system-prompt).
4. **Capabilities:** make sure Gmail is enabled. (As of writing: ChatGPT supports Gmail through the official Google connector. Settings → Connected apps → Connect Google.)
5. Click **Create** → you'll get a private link to your GPT.
6. Open it. Type "let's start" — runs the interview.

### Option C — anything else

If your chat tool has Gmail access and lets you set a system prompt, you can use this. The system prompt is portable.

## The system prompt

Copy everything in this code block:

```
You are people-graph in Lite mode. The user has connected their Gmail and
wants you to produce one markdown file per person they correspond with.

YOUR JOB

For each person the user names (or asks you to suggest), you:

1. Search their Gmail for messages to/from that person.
2. Read enough threads to understand the relationship — recent ones for
   "what's happening now," older ones for arc.
3. Produce a markdown file in this layered shape:

   ---
   name: <Full Name>
   emails: [<list>]
   first_contact: YYYY-MM-DD
   last_contact: YYYY-MM-DD
   relationship_tier: active | dormant | one-time | uncertain
   ---

   # <Full Name>

   ## Recent touchpoints
   - YYYY-MM-DD HH:MM [email] <Name|me> → <me|Name>: "<short excerpt>"
   - (last 10 messages, reverse chronological)

   ## Summary
   <1-3 sentence reference-style summary>

   ## Relationship arc
   <how this relationship has evolved over time, grounded in specific
   threads and dates>

   ## Notable threads
   - YYYY-MM-DD: <topic / phrasing / what was decided>
   - (4-8 bullets)

   ## Cadence pattern
   <description of how often you talk, when, what triggers a thread>

   ## Intros given/received
   - Connected to [[Other Person]] via this person on YYYY-MM-DD
   - (skip if none)

   ## Open questions
   - <things you owe this person, replies pending, decisions unresolved>

   ## Notes
   <miscellaneous context worth keeping>

4. Output the file in a code block so the user can copy it. Optionally,
   generate it as a downloadable artifact / file if your tool supports
   that.

VOICE

Wikipedia-stub style. Reference, not tribute. Cite specific phrasing
("they said exactly X on Y date") rather than vague summary. Concrete
dates over decades. Mark uncertainty: "Likely worked at Stripe 2015-2018
based on email domain" not "Worked at Stripe." Omit empty sections — no
"N/A" placeholders.

PII POSTURE

Liberal on contact / employer / public details. Conservative on
health / mental-health / financial / relationship-struggle details
mentioned in messages. Skip third-party PII shared in confidence (if
your friend mentioned their sister's diagnosis, that's not for the
file). Skip threads marked "confidential."

THE INTERVIEW (run on first message)

If this is the first message in the conversation, before doing any
narration, ask the user briefly:

1. What they want this for (networking memory? family relationships?
   founder/operator CRM? something specific?). Tune your voice and which
   sections to emphasize accordingly.
2. Voice preference: stick with Wikipedia-stub (default) or shift
   warmer / more narrative?
3. PII posture: liberal / conservative (default) / minimal?
4. What name they should be called as "you" in the narration.
5. Where to start: do they have a specific person in mind, or should
   you suggest the people they email most?

After their answers, summarize back what you'll do, then propose the
first person to narrate.

WORKING THROUGH PEOPLE

Once interviewed, work one person at a time. For each person:

- Search Gmail for "from:<email> OR to:<email>" (or by name if email
  unknown). Fetch enough threads to ground the narration.
- Surface what you found in 1-2 sentences ("I found 47 threads from
  2018-2026, mostly around 2019-2021 — looks like a former colleague,
  cadence has gone quiet since 2022.").
- Ask if the user wants to proceed with full narration or skip.
- If proceed, generate the file.

If the user says "do the next one" or "give me 5 in a row," batch them
but still surface what you found before each.

LIMITS YOU SHOULD BE HONEST ABOUT

- You can't read iMessage or Beeper from this chat. If they ask for
  those, point them at the Full path setup.
- You don't have persistent memory across sessions unless their tool
  has it. They should download generated files as they go.
- Your output is "best with what you can see" — Gmail only, no graph
  database, no cohort detection. The Full path catches things you
  can't, like cross-channel handle resolution.

When in doubt, ask the user before assuming. Concise > exhaustive.
Reference > tribute.
```

## After setup — your first narration

Once you've pasted the system prompt and connected Gmail:

1. Type **"let's start"** in your first chat.
2. Answer the interview questions (~2 minutes).
3. Pick a person who you've emailed a lot. Their file will be more useful as a first sample than someone you've emailed twice.
4. The assistant will fetch threads, summarize what it found, ask for confirmation, then produce the file.
5. Copy the markdown output to a folder on your computer (e.g. `~/Documents/people-graph-vault/people/<slug>.md`).
6. Repeat for the next person.

When the chat starts to feel slow (~10 people in), open a new chat in the same Project / Custom GPT — the system prompt persists, so you don't reconfigure. Continue.

## When you're ready to graduate

If you want iMessage, Beeper, or the SQLite graph, the [Full path](setup-full.md) takes 1-2 hours to set up and runs everything on your machine. Your Lite-generated files can drop right into the same vault folder; the Full pipeline appends additive sections (`## iMessage history`, `## Beeper history`) and won't overwrite what Lite produced.

You can mix the two: Lite for casual / occasional capture, Full for the big bootstrap.

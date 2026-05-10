# people-graph

Read your email, iMessage, and (optionally) Beeper messages. Get back a folder of one markdown file per human you've ever talked to, layered like this:

- **At the top — what was just said.** The last ~10 messages from this person across every channel, reverse chronological, with timestamps. Glance before a meeting; see exactly where you left off.
- **Below — who this person is.** A synthesized account of your history: notable threads, cadence patterns, life events you picked up in passing, introductions you made or received, things you still owe them.

It's the thing CRMs keep promising — actually remembering the people in your life across the channels you talk to them on. Output is plain markdown, designed for [Obsidian](https://obsidian.md/) but works anywhere markdown does.

See [`examples/people/`](examples/people/) for what the output looks like.

---

## Two ways to use this

| | **Lite** | **Full** |
|---|---|---|
| Time to first output | ~15 min | ~1-2 hr setup, then unattended |
| Install anything? | No | Yes (Python, OAuth, FDA) |
| Sources | Email (Gmail) | Email + iMessage + Beeper |
| Output volume | ~10 people per chat session | ~hundreds, full pipeline |
| What you get | A folder of .md files | A SQLite graph + .md files + a re-runnable pipeline |
| Where it runs | Any AI chat with Gmail access (Claude.ai, ChatGPT, etc.) | Any agentic CLI (Claude Code, Codex, Cursor, etc.) |
| Good for | Trying the format, email-only, no terminal | Actually living with it long-term |

If you're not sure, **start with Lite.** You'll see what your output looks like in 15 minutes and can graduate to Full if you want the rest.

---

## Lite path — paste a prompt, connect Gmail, narrate

→ [`docs/setup-lite-chat.md`](docs/setup-lite-chat.md)

Works in any AI chat tool that has a Gmail connector — Claude.ai Projects, ChatGPT Custom GPTs, etc. You paste in a system prompt, the assistant interviews you about what you want, then walks through your contacts one at a time. Output is .md files you can download.

No code runs on your machine. Your email stays in Google's hands; only the prompts you choose to send go to a model.

---

## Full path — clone, bootstrap, run

→ [`docs/setup-full.md`](docs/setup-full.md)

Download the zip from [Releases](../../releases), unzip, run `scripts/bootstrap.sh` from Terminal. The script walks you through:

1. Python virtual environment + dependencies
2. Google Cloud OAuth (one-time, ~10 min in a browser)
3. Full Disk Access for Terminal (so the iMessage tier can read `chat.db`)
4. Optional: detect Beeper installation for WhatsApp/Signal/Instagram/Telegram/LinkedIn DMs

Then open the folder in your agentic CLI of choice — Claude Code, Codex, Cursor, anything that reads [`AGENTS.md`](AGENTS.md). The agent runs an interview about what fields and voice you want, generates your config, and runs the pipeline.

Pipeline is staged — you review checkpoints between tiers, decide whether to continue. Nothing is irreversible.

---

## What's in the box

```
people-graph/
├── README.md               # this file
├── AGENTS.md               # in-repo system prompt for agentic CLIs
├── docs/
│   ├── setup-full.md
│   ├── setup-lite-chat.md
│   ├── interview.md        # the customization conversation
│   └── privacy.md
├── examples/people/        # 3 redacted sample person files
├── people_graph/           # the Python package
├── config/
│   ├── default.yaml
│   └── local.yaml.example  # template for your overrides (gitignored once filled in)
├── prompts/                # extracted instruction templates
├── scripts/bootstrap.sh
└── requirements.txt
```

---

## Privacy posture

→ [`docs/privacy.md`](docs/privacy.md) for the full version.

Short version:

- **Everything stays on your machine.** SQLite, person files, OAuth tokens, message exports — all local.
- **The only thing that hits a model is the prompts you send.** No data is uploaded to any service we control (we don't run a service).
- **macOS gotcha:** the iMessage tier needs Full Disk Access for Terminal, because that's where `~/Library/Messages/chat.db` lives. The script walks you through granting it. You can revoke it after.
- **PII rules are a config knob.** Set `style.pii_posture` to `liberal`, `conservative`, or `minimal` depending on how forthcoming you want narration to be.

---

## What's not in v1

- **Live sync.** This is a one-time bootstrap. Re-run periodically; we don't run a daemon.
- **Attachments / images.** Heavy, low signal. Maybe later.
- **Beeper-bridged iMessage.** Beeper doesn't bridge it; iMessage goes through the native pipeline instead.
- **Cross-channel threading.** Detecting "they switched from email to iMessage in 2023" is interesting and expensive. Skipped.
- **Non-macOS.** iMessage needs `~/Library/Messages/chat.db`, which means Mac. The Lite path works anywhere.

---

## License

[MIT](LICENSE).

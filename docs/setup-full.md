# Setup — Full path

For Mac users who want the whole pipeline: email + iMessage + (optional) Beeper, with a real database, a re-runnable pipeline, and hundreds of person files at the end.

Total time: 1-2 hours, most of it OAuth and the first Gmail pull. Active attention: ~30 minutes; the rest is "wait while it ingests."

If any step fails or doesn't match what you see, **stop and ask in the GitHub Issues** rather than improvising — these instructions assume a stock macOS setup and bend in places where it isn't.

## What you'll need

- A Mac (this path doesn't work on Windows — iMessage requires `~/Library/Messages/chat.db`).
- A Google account whose Gmail you want to read.
- ~10 GB free disk for SQLite + raw exports (real number depends on your inbox size).
- One of: [Claude Code](https://claude.com/claude-code), [Codex CLI](https://github.com/openai/codex), [Cursor's agent mode](https://cursor.com/), or any CLI agent that reads `AGENTS.md`. We've tested Claude Code most. Codex works.
- Optional: [Beeper](https://www.beeper.com/) installed, if you want WhatsApp/Signal/Instagram DMs/Telegram/LinkedIn DMs included.

## Step 1 — Download the zip

Go to [Releases](../../releases), download the latest `people-graph-vX.Y.Z.zip`.

Double-click to unzip. Move the unzipped folder somewhere you'll remember — `~/Documents/people-graph/` is a fine default.

## Step 2 — Open Terminal in that folder

The easiest way:

1. Open Finder.
2. Navigate to the `people-graph` folder.
3. Right-click the folder → **New Terminal at Folder**. (If you don't see that option: System Settings → Keyboard → Keyboard Shortcuts → Services → Files and Folders → check "New Terminal at Folder.")

Or, if you're comfortable with Terminal: `cd ~/Documents/people-graph` (or wherever you put it).

You should see something like `you@your-mac people-graph %` in the prompt.

## Step 3 — Run bootstrap.sh

```bash
bash scripts/bootstrap.sh
```

This will:

1. Check you have Python 3.10+. If not, prompts to install via [Homebrew](https://brew.sh/) (which it'll install if needed).
2. Create a Python virtual environment at `.venv/`.
3. Install the Python dependencies into the venv.
4. Walk you through Google OAuth (next step).
5. Check Full Disk Access (next step).
6. Detect Beeper if installed.

Read whatever it prints. If it asks "do you want me to run X?" — answer yes unless it doesn't make sense to you, in which case ask a friend or open an issue.

When it's done, the prompt should say:

```
✓ Python venv ready
✓ Dependencies installed
✓ OAuth configured
✓ Full Disk Access granted   (or: skipping iMessage)
✓ Beeper detected            (or: not detected, skipping)

You're ready. Open this folder in Claude Code, Codex, Cursor, or another
agentic CLI. The agent will read AGENTS.md and pick up from here.
```

## Step 4 — Google OAuth (~10 minutes, in browser)

This is the most fiddly part. Take it slow.

You're going to:
- Create a Google Cloud project (free).
- Enable the Gmail API on it.
- Create an OAuth client (free).
- Download a `credentials.json` file.
- Drop it where the script tells you.

The bootstrap script will pause here and walk you through it. The clickable steps:

1. Go to <https://console.cloud.google.com/>.
2. Top bar: dropdown that says "Select a project" → **New Project**. Name it whatever (`people-graph` is fine). Click Create.
3. Wait ~10 seconds for the project to provision. Make sure it's selected (top bar dropdown).
4. In the left nav: **APIs & Services** → **Library**. Search for **Gmail API**. Click it. Click **Enable**.
5. Left nav: **APIs & Services** → **OAuth consent screen**.
   - User Type: **External**. Click Create.
   - App name: `people-graph` (or whatever).
   - User support email: your email.
   - Developer contact: your email.
   - Click **Save and Continue** through the next screens. You don't need to add scopes here; the OAuth flow itself will request them.
   - On Test Users: click **Add Users** and add your own email. Click Save.
6. Left nav: **APIs & Services** → **Credentials**.
   - **+ Create Credentials** → **OAuth client ID**.
   - Application type: **Desktop app**.
   - Name: `people-graph`.
   - Click Create.
   - You'll see a popup with Client ID + Client Secret. **Click "Download JSON"** → save the file.
7. The downloaded file is named something like `client_secret_<random-id>.json`. Rename it to `credentials.json` and move it to `~/.config/people-graph/credentials.json`. The bootstrap script can do this for you if you give it the download path.

Once `credentials.json` is in place, the script will run a quick test OAuth flow:

- A browser window opens with "Sign in with Google."
- Pick the Gmail account you want to read.
- Google warns "people-graph hasn't been verified by Google." This is expected for any personal-use OAuth client. Click **Advanced** → **Go to people-graph (unsafe)**. (It's only "unsafe" because Google hasn't reviewed an unpublished app — it's your own app, talking to your own account.)
- Approve the requested scopes (Gmail readonly).
- Browser shows "The authentication flow has completed."

Token is saved to `~/.config/people-graph/token.json`. You won't have to do this again unless you revoke access or it expires.

## Step 5 — Full Disk Access (only if you want iMessage)

iMessage history lives in `~/Library/Messages/chat.db`. macOS protects that file behind Full Disk Access. To grant it to your terminal:

1. **System Settings** → **Privacy & Security** → **Full Disk Access**.
2. Click the **+** button (you may need to authenticate).
3. Add your terminal app: Terminal.app (`/System/Applications/Utilities/Terminal.app`), or whichever terminal you use (iTerm, Warp, Ghostty, etc.).
4. Toggle it on if it isn't already.
5. **Quit and reopen your terminal app fully** — FDA only takes effect on next launch.
6. Re-run `bash scripts/bootstrap.sh` — it will re-check FDA. Should now pass.

If you don't want to grant FDA, skip the iMessage tier — the rest of the pipeline still works on email + Beeper.

You can revoke FDA after the pipeline runs. The data lives in your local SQLite DB; you don't need ongoing access.

See [`docs/privacy.md`](privacy.md) for what FDA implies.

## Step 6 — Open the folder in your agentic CLI

```bash
# If you're using Claude Code:
claude

# If you're using Codex:
codex

# Cursor: open the folder in Cursor, then start a chat in agent mode.
```

The CLI will read `AGENTS.md` automatically. The agent will:

1. Tell you what it found (config state, whether the pipeline has run, etc.).
2. Run the interview if `config/local.yaml` doesn't exist yet.
3. Walk you through the pipeline tier by tier, pausing for review at each checkpoint.

You're handed off to the agent at this point. From here, talk to the agent in plain English: "let's start with email," "show me a sample person file," "skip Beeper for now," "redo the narration with the warm voice instead." The agent has the full context of the project from `AGENTS.md`.

## What can go wrong

- **OAuth "verification not complete" or "blocked": app not verified.** Google has an aggressive default for unpublished OAuth apps. Click Advanced → "Go to (unsafe)." If your Google Workspace admin has disabled this, you'll need an admin override or a personal Gmail account.
- **`bash scripts/bootstrap.sh: command not found`.** You're not in the people-graph folder. `cd ~/Documents/people-graph` (or wherever you unzipped).
- **`python3: command not found`.** macOS Sequoia and later ship without Python by default in some configurations. Run `xcode-select --install` to get the developer tools, which includes Python 3. Or `brew install python3` if you have Homebrew.
- **`chat.db: operation not permitted`** during the iMessage tier. FDA isn't granted, or the terminal wasn't fully relaunched after granting. Quit Terminal entirely (Cmd+Q), reopen, retry.
- **Beeper detected but no messages found.** Beeper hasn't synced your accounts, or you have only server-bridged accounts (the old architecture). Open Beeper, log into the networks you want bridged, wait for sync, retry.
- **Gmail pull is taking forever.** Long histories take a long time. ~30 min for a 50k-message archive is normal. The script prints progress; if it hasn't moved in 10+ min, Ctrl-C and re-run — it picks up where it left off.

## What's next

Once you've run through the interview and Tier 0 + 1 + 2a, your SQLite has all the structure. Tier 2b (LLM narration) is the part that takes real time — it's a per-person back-and-forth with the agent that consumes context.

Plan for ~50 person files per agent session before context fills up. Multiple sessions over a week or two are normal for a heavy contact graph.

After Tier 2c, run `python3 -m people_graph.messaging_tier2c` again any time you want to refresh the "Recent touchpoints" section at the top of every file. Mechanical and free; safe to schedule nightly with `cron` if you want.

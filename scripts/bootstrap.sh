#!/usr/bin/env bash
# people-graph bootstrap
#
# Idempotent setup script. Safe to run multiple times. Walks the user through:
#   1. Python check + venv
#   2. Dependencies
#   3. Google OAuth credentials
#   4. Full Disk Access check (for iMessage)
#   5. Beeper detection
#
# Run from the repo root: `bash scripts/bootstrap.sh`

set -e

# ─── Pretty output helpers ──────────────────────────────────────────────

if [ -t 1 ] && command -v tput >/dev/null 2>&1 && [ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]; then
    BOLD=$(tput bold); DIM=$(tput dim); RESET=$(tput sgr0)
    GREEN=$(tput setaf 2); YELLOW=$(tput setaf 3); RED=$(tput setaf 1); BLUE=$(tput setaf 4)
else
    BOLD=""; DIM=""; RESET=""; GREEN=""; YELLOW=""; RED=""; BLUE=""
fi

step()  { printf "\n${BOLD}${BLUE}%s${RESET}\n" "$1"; }
ok()    { printf "${GREEN}✓${RESET} %s\n" "$1"; }
warn()  { printf "${YELLOW}!${RESET} %s\n" "$1"; }
err()   { printf "${RED}✗${RESET} %s\n" "$1" >&2; }
ask()   { printf "${BOLD}?${RESET} %s " "$1"; }

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

OAUTH_DIR="${HOME}/.config/people-graph"
DATA_DIR="${HOME}/.people-graph"

# ─── Step 0 — sanity ────────────────────────────────────────────────────

step "Checking environment"

if [ "$(uname)" != "Darwin" ]; then
    warn "This script is built for macOS. Email-only mode might still work,"
    warn "but iMessage/Beeper tiers are macOS-only. Continuing anyway."
fi

ok "Repo root: ${REPO_ROOT}"

# ─── Step 1 — Python ────────────────────────────────────────────────────

step "Checking Python"

if ! command -v python3 >/dev/null 2>&1; then
    err "python3 not found."
    echo "  Install with: xcode-select --install   (gets you Python 3 + dev tools)"
    echo "  Or:           brew install python      (if you have Homebrew)"
    exit 1
fi

PY_VERSION=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
PY_MAJOR=$(python3 -c 'import sys; print(sys.version_info.major)')
PY_MINOR=$(python3 -c 'import sys; print(sys.version_info.minor)')

if [ "$PY_MAJOR" -lt 3 ] || { [ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 10 ]; }; then
    err "Python 3.10+ required (you have $PY_VERSION)."
    echo "  Upgrade with: brew install python@3.12"
    exit 1
fi

ok "Python $PY_VERSION"

# ─── Step 2 — venv ──────────────────────────────────────────────────────

step "Setting up virtual environment"

if [ -d ".venv" ]; then
    ok "venv already exists at .venv/"
else
    python3 -m venv .venv
    ok "Created .venv/"
fi

# shellcheck disable=SC1091
source .venv/bin/activate

# ─── Step 3 — dependencies ──────────────────────────────────────────────

step "Installing dependencies"

pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt
ok "Dependencies installed"

# ─── Step 4 — directories ───────────────────────────────────────────────

step "Creating data + oauth directories"

mkdir -p "$OAUTH_DIR"
mkdir -p "$DATA_DIR/archive/llm-jobs/pending"
mkdir -p "$DATA_DIR/archive/llm-jobs/done"
mkdir -p "$DATA_DIR/archive/raw"
ok "OAuth dir:  $OAUTH_DIR"
ok "Data dir:   $DATA_DIR"

# ─── Step 5 — OAuth credentials ─────────────────────────────────────────

step "Checking Google OAuth credentials"

CREDS_PATH="$OAUTH_DIR/credentials.json"

if [ -f "$CREDS_PATH" ]; then
    ok "credentials.json found at $CREDS_PATH"
else
    cat <<EOF

  ${BOLD}You need a credentials.json from Google Cloud Console.${RESET}
  This is a one-time, ~10 minute setup. Walkthrough:

  1. Open ${BLUE}https://console.cloud.google.com/${RESET} in your browser.
  2. Top bar → Select Project → New Project. Name it 'people-graph'.
  3. Wait for project to provision, make sure it's selected.
  4. Left nav → APIs & Services → Library → search 'Gmail API' → Enable.
  5. Left nav → APIs & Services → OAuth consent screen:
     - User type: External → Create
     - App name: people-graph
     - User support + Developer contact: your email
     - Save and Continue through scope/test-user pages
     - Test Users → Add Users → add your own email → Save
  6. Left nav → APIs & Services → Credentials:
     - + Create Credentials → OAuth client ID
     - Application type: Desktop app
     - Name: people-graph → Create
     - DOWNLOAD JSON (top right of the popup, or 'Download OAuth client' icon)
  7. The downloaded file is named 'client_secret_<long-id>.json'.
     Move it to:  ${BOLD}$CREDS_PATH${RESET}

  When the file is in place, re-run this script.

EOF
    ask "Have you completed the steps above and placed credentials.json? [y/N]"
    read -r answer
    if [ "$answer" != "y" ] && [ "$answer" != "Y" ]; then
        warn "Skipping OAuth for now. Re-run when ready."
    elif [ -f "$CREDS_PATH" ]; then
        ok "credentials.json detected"
    else
        err "Still don't see $CREDS_PATH — make sure the path matches exactly."
        warn "Continuing; you can re-run this script later."
    fi
fi

# Token cache check
TOKEN_PATH="$OAUTH_DIR/token.json"
if [ -f "$TOKEN_PATH" ]; then
    ok "OAuth token cached. Gmail access ready."
else
    if [ -f "$CREDS_PATH" ]; then
        warn "No token cached yet. First Gmail API call will trigger browser auth."
    fi
fi

# ─── Step 6 — Full Disk Access (iMessage) ───────────────────────────────

step "Checking Full Disk Access (for iMessage tier)"

CHAT_DB="$HOME/Library/Messages/chat.db"

if [ ! -f "$CHAT_DB" ]; then
    warn "No iMessage database at $CHAT_DB."
    warn "You can skip the iMessage tier — email-only and Beeper still work."
elif python3 -c "import sqlite3; sqlite3.connect('$CHAT_DB').execute('SELECT 1 FROM message LIMIT 1').fetchone()" >/dev/null 2>&1; then
    ok "Full Disk Access granted. iMessage tier ready."
else
    cat <<EOF

  ${BOLD}Full Disk Access is not granted to this terminal.${RESET}
  iMessage tier won't work without it.

  To grant:
  1. ${BOLD}System Settings → Privacy & Security → Full Disk Access${RESET}
  2. Click '+' (authenticate if prompted)
  3. Add your terminal app:
       Terminal:   /System/Applications/Utilities/Terminal.app
       iTerm:      /Applications/iTerm.app
       Warp/etc:   the .app bundle in /Applications
  4. Toggle it ON.
  5. ${BOLD}Quit and reopen${RESET} your terminal app fully (FDA only takes
     effect on next launch).
  6. Re-run this script.

  If you don't want iMessage, skip — email-only mode still works.

EOF
    warn "iMessage tier disabled until FDA is granted."
fi

# ─── Step 7 — Beeper detection ──────────────────────────────────────────

step "Checking Beeper"

BEEPER_DIR="$HOME/Library/Application Support/BeeperTexts"

if [ -d "$BEEPER_DIR" ]; then
    ok "Beeper detected at $BEEPER_DIR"
    NETWORKS=$(ls "$BEEPER_DIR" 2>/dev/null | grep -E '^local-' | tr '\n' ' ')
    if [ -n "$NETWORKS" ]; then
        ok "Local-bridged networks: $NETWORKS"
    else
        warn "No local-bridged networks found. Open Beeper, log in to networks"
        warn "you want bridged (WhatsApp, Signal, Instagram, Telegram, LinkedIn),"
        warn "wait for sync, re-run this script."
    fi
else
    warn "Beeper not installed. Skipping that tier."
    warn "If you want WhatsApp/Signal/Instagram/Telegram/LinkedIn DMs,"
    warn "install Beeper from https://www.beeper.com/ and re-run."
fi

# ─── Done ───────────────────────────────────────────────────────────────

step "Bootstrap complete"

cat <<EOF

  Next: open this folder in an agentic CLI.

  ${BOLD}Claude Code:${RESET}    ${DIM}claude${RESET}
  ${BOLD}Codex CLI:${RESET}      ${DIM}codex${RESET}
  ${BOLD}Cursor:${RESET}         open this folder in Cursor, agent mode

  The agent will read AGENTS.md and pick up from here.

  If config/local.yaml doesn't exist yet, the agent will run an interview
  to generate it (~10 min). Then it'll walk you through the pipeline.

EOF

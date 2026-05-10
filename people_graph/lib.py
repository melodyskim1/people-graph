"""Shared library for the people-graph pipeline (email + messaging).

Schema, path helpers, parsing utilities, sender-taxonomy heuristics,
Apple-time / Matrix-time helpers, iMessage attributedBody decoder,
Gmail OAuth glue.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import date, datetime
from pathlib import Path

from people_graph import config
from people_graph.config import (
    DATA_DIR,
    DB_PATH,
    EVENTS_DIR,
    GROUPS_DIR,
    OAUTH_DIR,
    PEOPLE_DIR,
    PROTECTED_DOMAINS,
    RAW_DIR,
    VAULT_BASE,
)

# ─── Paths & constants ──────────────────────────────────────────────────────────

HOME = Path.home()

PASS_A_JSON = RAW_DIR / "pass_a_checkpoint.json"
PASS_B_MD = RAW_DIR / "pass_b_ghosted.md"
AUTO_DELETE_JSON = RAW_DIR / "passa_auto_delete_senders.json"
PIPELINE_LOG_MD = RAW_DIR / "pipeline_log.md"

IMESSAGE_DB = HOME / "Library" / "Messages" / "chat.db"
BEEPER_TEXTS = HOME / "Library" / "Application Support" / "BeeperTexts"
BEEPER_INDEX_DB = BEEPER_TEXTS / "index.db"
BEEPER_ACCOUNT_DB = BEEPER_TEXTS / "account.db"
BEEPER_LOCAL_BRIDGES = ["instagram", "whatsapp", "telegram", "twitter", "linkedin"]

# Reaction prefixes Apple prepends to tapback messages.
TAPBACK_RE = re.compile(
    r'^(Loved|Liked|Disliked|Laughed at|Emphasized|Questioned|Reacted|'
    r'Removed (a |an )?(like|emphasis) from) ',
    re.I,
)


# ─── Slug + quarter helpers ─────────────────────────────────────────────────────

def slugify(s: str, fallback: str = "unknown") -> str:
    if not s:
        return fallback
    n = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()
    n = re.sub(r"[^a-z0-9]+", "-", n).strip("-")
    return n or fallback


def quarter_of(d: str) -> str:
    """ISO date string → 'YYYY-Qn'. Empty / malformed → '?'."""
    return f"{d[:4]}-Q{(int(d[5:7]) - 1) // 3 + 1}" if d and len(d) >= 7 else "?"


# ─── History cutoff helper ──────────────────────────────────────────────────────

def history_cutoff_iso(years: int = config.MESSAGE_HISTORY_YEARS) -> str:
    """Return ISO date string for `today - {years} years`."""
    today = date.today()
    try:
        return today.replace(year=today.year - years).isoformat()
    except ValueError:  # leap-day edge
        return today.replace(year=today.year - years, day=28).isoformat()


# ─── Person file path resolution ────────────────────────────────────────────────

def find_person_file(person_id: str, canonical_name: str | None = None) -> Path | None:
    """Look up an existing person.md by slug, with name-fallback."""
    primary = PEOPLE_DIR / f"{person_id}.md"
    if primary.exists():
        return primary
    if canonical_name:
        alt = PEOPLE_DIR / f"{slugify(canonical_name.split()[0] if canonical_name else '')}.md"
        if alt.exists() and alt != primary:
            return alt
    return None


# ─── Pipeline log writer ────────────────────────────────────────────────────────

def write_pipeline_log(tier_label: str, summary: str) -> None:
    """Append a tier-completion section to the human-readable pipeline log."""
    PIPELINE_LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    block = f"\n\n## {tier_label} — {date.today().isoformat()}\n\n{summary}\n"
    with PIPELINE_LOG_MD.open("a") as f:
        f.write(block)


# ─── 1:1 message fetch ──────────────────────────────────────────────────────────

def fetch_one_to_one_messages(conn, person_id: str) -> list[tuple]:
    """All 1:1 messages for this person (any source, any direction).

    Returns rows of (date, network, is_from_me, text, msgtype). Includes
    outbound messages that match by chat-membership when sender_handle_id
    is the user's own handle.
    """
    handles = [r[0] for r in conn.execute(
        "SELECT handle_id FROM handles WHERE person_id=?", (person_id,)
    )]
    if not handles:
        return []
    placeholders = ",".join(["?"] * len(handles))
    return conn.execute(
        f"""SELECT m.date, c.network, m.is_from_me, m.text, m.msgtype
            FROM messages m JOIN chats c ON c.chat_id = m.chat_id
            WHERE c.chat_type='single'
              AND (m.sender_handle_id IN ({placeholders}) OR
                   (m.is_from_me=1 AND m.chat_id IN
                     (SELECT chat_id FROM chat_participants WHERE handle_id IN ({placeholders}))))
            ORDER BY m.date""",
        handles + handles,
    ).fetchall()


# ─── Schema (email side) ────────────────────────────────────────────────────────

EMAIL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS correspondents (
    email                TEXT PRIMARY KEY,
    display_name         TEXT,
    from_field_raw       TEXT,
    inbound_count        INTEGER NOT NULL DEFAULT 0,
    inbound_oldest       TEXT,
    inbound_newest       TEXT,
    outbound_count       INTEGER NOT NULL DEFAULT 0,
    outbound_oldest      TEXT,
    outbound_newest      TEXT,
    reply_rate           REAL,
    relationship_days    INTEGER,
    days_since_contact   INTEGER,
    ghosted_count        INTEGER NOT NULL DEFAULT 0,
    sender_class         TEXT,
    has_unsub            INTEGER,
    tier                 TEXT,
    relationship_tier    TEXT,
    sample_subjects      TEXT,
    person_id            TEXT,
    notes                TEXT
);
CREATE INDEX IF NOT EXISTS idx_correspondents_tier  ON correspondents(tier);
CREATE INDEX IF NOT EXISTS idx_correspondents_class ON correspondents(sender_class);
CREATE INDEX IF NOT EXISTS idx_correspondents_person ON correspondents(person_id);

CREATE TABLE IF NOT EXISTS people (
    person_id            TEXT PRIMARY KEY,
    canonical_name       TEXT NOT NULL,
    primary_email        TEXT,
    all_emails           TEXT,
    obsidian_filename    TEXT,
    created_at           TEXT,
    updated_at           TEXT
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id            TEXT PRIMARY KEY,
    date                 TEXT NOT NULL,
    subject              TEXT,
    from_email           TEXT,
    to_emails            TEXT,
    cc_emails            TEXT,
    participant_count    INTEGER,
    user_replied         INTEGER,
    is_ghosted           INTEGER,
    has_body             INTEGER DEFAULT 0,
    body_text            TEXT,
    gmail_link           TEXT,
    source               TEXT
);
CREATE INDEX IF NOT EXISTS idx_threads_from ON threads(from_email);
CREATE INDEX IF NOT EXISTS idx_threads_date ON threads(date);

CREATE TABLE IF NOT EXISTS cohorts (
    cohort_id            TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    description          TEXT,
    detected_via         TEXT,
    confidence           REAL,
    obsidian_filename    TEXT
);

CREATE TABLE IF NOT EXISTS cohort_members (
    cohort_id            TEXT,
    person_id            TEXT,
    PRIMARY KEY (cohort_id, person_id)
);

CREATE TABLE IF NOT EXISTS events (
    event_id             TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    date                 TEXT,
    event_type           TEXT,
    location             TEXT,
    description          TEXT,
    detected_via         TEXT,
    obsidian_filename    TEXT
);

CREATE TABLE IF NOT EXISTS event_attendees (
    event_id             TEXT,
    person_id            TEXT,
    role                 TEXT,
    PRIMARY KEY (event_id, person_id)
);

CREATE TABLE IF NOT EXISTS intros (
    intro_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    date                 TEXT,
    introducer_person_id TEXT,
    introduced_a_person_id TEXT,
    introduced_b_person_id TEXT,
    user_was_introduced_to TEXT,
    thread_id            TEXT,
    confidence           REAL,
    extraction_method    TEXT
);

CREATE TABLE IF NOT EXISTS life_events (
    life_event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id            TEXT,
    date                 TEXT,
    event_type           TEXT,
    subject              TEXT,
    detail               TEXT,
    thread_id            TEXT,
    confidence           REAL,
    source               TEXT
);

CREATE TABLE IF NOT EXISTS birthdays_inferred (
    person_id            TEXT PRIMARY KEY,
    date_mmdd            TEXT,
    confidence           REAL,
    evidence             TEXT,
    source               TEXT
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    tier                 TEXT,
    started_at           TEXT,
    completed_at         TEXT,
    inputs_summary       TEXT,
    outputs_summary      TEXT,
    notes                TEXT
);
"""


# ─── Schema (messaging side) ────────────────────────────────────────────────────

MESSAGING_SCHEMA_SQL = """
-- A handle is any way a person can be addressed: email, phone, beeper-network ID.
-- correspondents.email is one kind of handle; this generalizes.
CREATE TABLE IF NOT EXISTS handles (
    handle_id           TEXT PRIMARY KEY,    -- 'email:foo@bar.com' | 'phone:+15551234' | 'beeper:instagram:abc' | 'imessage:+15551234' | 'imessage:foo@bar.com'
    handle_type         TEXT,                -- 'email' | 'phone' | 'beeper' | 'matrix'
    network             TEXT,                -- 'gmail' | 'imessage' | 'beeper-instagram' | 'beeper-whatsapp' | etc.
    raw_value           TEXT,                -- the underlying email / phone / beeper user ID
    person_id           TEXT,                -- FK to people; nullable until resolved
    display_name        TEXT,
    notes               TEXT
);
CREATE INDEX IF NOT EXISTS idx_handles_person ON handles(person_id);
CREATE INDEX IF NOT EXISTS idx_handles_network ON handles(network);

-- A chat is a conversation context (1:1 or group). Can be iMessage or Beeper.
CREATE TABLE IF NOT EXISTS chats (
    chat_id             TEXT PRIMARY KEY,    -- 'imessage:<chat.guid>' | 'beeper:<roomID>'
    source              TEXT,                -- 'imessage' | 'beeper'
    network             TEXT,                -- 'imessage' | 'beeper-instagram' | etc.
    chat_type           TEXT,                -- 'single' | 'group'
    name                TEXT,                -- group-chat title if any
    participant_count   INTEGER,
    first_message_date  TEXT,
    last_message_date   TEXT,
    message_count       INTEGER,
    cohort_id           TEXT                 -- nullable; auto-set for groups in tier 2a
);
CREATE INDEX IF NOT EXISTS idx_chats_source ON chats(source);
CREATE INDEX IF NOT EXISTS idx_chats_network ON chats(network);

CREATE TABLE IF NOT EXISTS chat_participants (
    chat_id             TEXT,
    handle_id           TEXT,
    PRIMARY KEY (chat_id, handle_id)
);

CREATE TABLE IF NOT EXISTS messages (
    message_id          TEXT PRIMARY KEY,    -- 'imessage:<rowid>' | 'beeper:<event_id>'
    chat_id             TEXT NOT NULL,
    sender_handle_id    TEXT,
    date                TEXT NOT NULL,       -- ISO 'YYYY-MM-DD HH:MM:SS' (local time)
    text                TEXT,
    is_from_me          INTEGER,
    has_attachments     INTEGER,
    reply_to_message_id TEXT,
    msgtype             TEXT                 -- 'text' | 'image' | 'video' | 'file' | 'notice' | 'reaction'
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_handle_id);

-- Per-person, per-quarter LLM summary (Tier 2b LLM #1).
CREATE TABLE IF NOT EXISTS person_rollups (
    person_id           TEXT,
    source              TEXT,                -- 'imessage' | 'beeper-instagram' | etc.
    period              TEXT,                -- 'YYYY-Q1' | 'YYYY-Q2' | ...
    message_count       INTEGER,
    summary             TEXT,
    notable_topics      TEXT,                -- JSON
    notable_dates       TEXT,                -- JSON
    PRIMARY KEY (person_id, source, period)
);
"""


def init_email_schema(conn: sqlite3.Connection) -> None:
    """Apply email-side schema (idempotent)."""
    conn.executescript(EMAIL_SCHEMA_SQL)
    conn.commit()


def init_messaging_schema(conn: sqlite3.Connection) -> None:
    """Apply messaging-side schema (idempotent). Email schema must already exist."""
    conn.executescript(MESSAGING_SCHEMA_SQL)
    conn.commit()


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    """Open the SQLite DB and ensure both email + messaging schemas are applied.

    The original pipeline split this into two functions; we apply both here so
    Tier 0 pipelines work either way.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    init_email_schema(conn)
    init_messaging_schema(conn)
    return conn


# ─── Pass A parsing ─────────────────────────────────────────────────────────────

# "Display Name" <email@host>  /  Display Name <email@host>  /  bare email
FROM_FIELD_RE = re.compile(r'^\s*(?:"?(?P<name>[^"<>]*?)"?\s*)?<?(?P<email>[^<>\s]+@[^<>\s]+)>?\s*$')


def parse_from_field(raw: str | None) -> tuple[str | None, str | None]:
    """Return (display_name, email) from a From-style field. Best-effort."""
    if not raw:
        return None, None
    m = FROM_FIELD_RE.match(raw.strip())
    if not m:
        return None, None
    name = (m.group("name") or "").strip().strip('"').strip()
    email = (m.group("email") or "").strip().lower()
    return (name or None), (email or None)


def load_pass_a(path: Path = PASS_A_JSON) -> dict:
    """Pass A JSON: {'processed_years': [...], 'senders': {email: {...}}}."""
    with path.open() as f:
        return json.load(f)


def load_auto_delete_set(path: Path = AUTO_DELETE_JSON) -> set[str]:
    """Combined set of senders already classified DELETE in v9 bucketing."""
    with path.open() as f:
        d = json.load(f)
    out = set()
    for k in ("auto_delete", "delete_most_keep_first"):
        for e in d.get(k, []):
            out.add(e.lower().strip())
    return out


# ─── Pass B parsing (markdown table of ghosted threads) ─────────────────────────

GHOSTED_HEADING = "## Ghosted threads — reply or close?"
GMAIL_THREAD_RE = re.compile(r"https://mail\.google\.com/mail/#all/([0-9a-f]+)")


def parse_pass_b(path: Path = PASS_B_MD) -> list[dict]:
    """Parse the ghosted-threads markdown table into thread dicts."""
    text = path.read_text()
    if GHOSTED_HEADING not in text:
        return []
    section = text.split(GHOSTED_HEADING, 1)[1]

    rows = []
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        # skip header + separator
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 5:
            continue
        date_cell = cells[0]
        if date_cell in ("Date", "----------") or date_cell.startswith("---"):
            continue
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_cell):
            continue
        from_cell, subject_cell, _waiting, link_cell = cells[1], cells[2], cells[3], cells[4]
        name, email = parse_from_field(from_cell)
        m = GMAIL_THREAD_RE.search(link_cell)
        thread_id = m.group(1) if m else None
        if not thread_id or not email:
            continue
        rows.append({
            "thread_id": thread_id,
            "date": date_cell,
            "subject": subject_cell,
            "from_email": email,
            "from_name": name,
            "gmail_link": m.group(0),
        })
    return rows


# ─── Sender taxonomy heuristics ─────────────────────────────────────────────────

NOTIFICATION_LOCAL_RE = re.compile(
    r"^(noreply|no-reply|donotreply|do-not-reply|notifications?|notify|alerts?|mailer|"
    r"mailman|bounce|postmaster|automated|system|admin|webmaster|root|daemon|news|"
    r"newsletter|marketing|promo|promotions?|offers?|deals?|updates?)(\+|$|@|\.|-|_)",
    re.IGNORECASE,
)
NOTIFICATION_DOMAIN_RE = re.compile(
    r"@(.*\.)?(mailer|notifications?|em|mail|email|reply|response|rsvp|"
    r"send|sender|smtp|news|newsletter|delivery|marketing|broadcast|relay|"
    r"campaigns?|promo|messaging)\.[a-z]+",
    re.IGNORECASE,
)
TRANSACTIONAL_SUBJECT_RE = re.compile(
    r"^(re:\s*)?(your\s+)?(order|receipt|confirmation|statement|invoice|reminder|"
    r"shipped|shipping|tracking|delivery|payment|refund|bill|booking|reservation|"
    r"appointment|verification|verify|security\s+alert|password|2fa|account\s+activity)",
    re.IGNORECASE,
)
# Match by suffix — `welcome.aexp.com` matches `aexp.com`, `respond.kaiserpermanente.org`
# matches `kaiserpermanente.org`. Subdomained service mail is the common case.
KNOWN_TRANSACTIONAL_DOMAINS = {
    "stripe.com", "eventbrite.com", "amazon.com", "amazon.in", "ebay.com",
    "paypal.com", "venmo.com", "square.com", "squarespace.com", "shopify.com",
    "doordash.com", "ubereats.com", "uber.com", "lyft.com", "airbnb.com",
    "booking.com", "expedia.com", "hotels.com", "marriott.com", "hilton.com",
    "delta.com", "united.com", "aa.com", "americanairlines.com", "southwest.com",
    "americanexpress.com", "aexp.com", "chase.com", "bankofamerica.com", "citi.com",
    "wellsfargo.com", "schwab.com", "fidelity.com", "vanguard.com", "intuit.com",
    "turbotax.intuit.com", "quickbooks.intuit.com", "github.com", "gitlab.com",
    "linkedin.com", "twitter.com", "x.com", "google.com", "googlegroups.com",
    "calendar.google.com", "appleid.apple.com", "apple.com", "icloud.com",
    "dropbox.com", "docusign.net", "hellosign.com",
    # Big-corp billing/notification domains seen in spot-checks:
    "toyota.com", "verizon.com", "verizonwireless.com", "att.com", "tmobile.com",
    "experian.com", "equifax.com", "transunion.com",
    "kaiserpermanente.org", "anthem.com", "bcbs.com", "unitedhealth.com", "uhc.com",
    "cigna.com", "aetna.com", "humana.com",
    "comcast.com", "xfinity.com", "spectrum.net", "cox.net", "centurylink.com",
    "wayfair.com", "homedepot.com", "lowes.com", "bestbuy.com", "target.com",
    "walgreens.com", "cvs.com", "walmart.com", "costco.com",
    "ticketmaster.com", "stubhub.com", "axs.com", "dice.fm",
    "yelp.com", "opentable.com", "resy.com",
    "instagram.com", "facebook.com", "facebookmail.com", "tiktok.com",
    "substack.com", "medium.com", "patreon.com", "kickstarter.com",
    "zoom.us", "slack.com", "notion.so", "figma.com", "asana.com",
    "trello.com", "atlassian.com", "monday.com",
    "rsvpify.com", "splash.com", "partiful.com", "paperless-post.com",
    "experian.com", "creditkarma.com", "mint.com",
    "robinhood.com", "coinbase.com",
    "ssa.gov", "treasury.gov", "irs.gov", "usps.com", "fedex.com", "ups.com",
    "gust.com",
}
PERSONAL_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com",
    "aol.com", "aim.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "protonmail.com", "proton.me", "pm.me",
    "fastmail.com", "fastmail.fm", "tutanota.com", "tutanota.de",
    "mail.com", "gmx.com", "gmx.us", "zoho.com",
}
# "First Last", "First Last Last", "First M Last" (middle initial allowed)
HUMAN_NAME_RE = re.compile(
    r"^[A-Z][a-zà-ÿ'’\-]+(?:\s+(?:[A-Z]\.?|[A-Z][a-zà-ÿ'’\-]+)){1,3}$"
)
# "Last, First" / "Last, First M"
HUMAN_NAME_COMMA_RE = re.compile(
    r"^[A-Z][a-zà-ÿ'’\-]+,\s+[A-Z][a-zà-ÿ'’\-]+(?:\s+[A-Z]\.?)?$"
)
NON_HUMAN_NAME_TOKENS = {
    "team", "support", "info", "hello", "hi", "service", "services",
    "help", "contact", "admin", "noreply", "billing", "alerts", "alert",
    "donations", "donation", "safety", "marketing", "sales", "customer",
    "music", "media", "group", "groups", "llc", "inc", "ltd", "pty", "gmbh",
    "co", "corp", "corporation", "company", "studio", "studios",
    "account", "accounts", "security", "hr", "recruiting", "hiring",
    "news", "newsletter", "notify", "notifications", "notification",
    "response", "reply", "replies", "no-reply", "no_reply",
    "press", "publicity", "communications", "communications",
    "office", "operations", "ops",
}
# Long random local-part (alias / hash forwarders) — even at gmail.com.
SUSPICIOUS_LOCAL_PART_RE = re.compile(r"^[a-z0-9]{20,}$|\+[a-z0-9]{15,}@|^k\+m[a-z0-9]{30,}")


def domain_of(email: str) -> str:
    return email.split("@", 1)[1].lower() if "@" in email else ""


def domain_suffix_match(domain: str, known: set[str]) -> bool:
    """True if `domain` equals or is a subdomain of any entry in `known`."""
    if not domain:
        return False
    if domain in known:
        return True
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in known:
            return True
    return False


def looks_like_human_name(display_name: str | None) -> bool:
    if not display_name:
        return False
    name = display_name.strip().strip('"').strip()
    if not name or "@" in name:
        return False
    if name == name.upper() and len(name) > 3:
        return False
    low = name.lower()
    # Check tokens — split on whitespace and on commas/punctuation
    tokens = re.split(r"[\s,;:|/\-]+", low)
    if any(tok in NON_HUMAN_NAME_TOKENS for tok in tokens if tok):
        return False
    return bool(HUMAN_NAME_RE.match(name) or HUMAN_NAME_COMMA_RE.match(name))


def is_personal_mail_address(email: str, local: str) -> bool:
    """At a personal-mail domain AND the local part isn't an alias/forwarder hash."""
    dom = domain_of(email)
    if dom not in PERSONAL_MAIL_DOMAINS:
        return False
    if SUSPICIOUS_LOCAL_PART_RE.search(email):
        return False
    if NOTIFICATION_LOCAL_RE.match(local):
        return False
    return True


def classify_sender(
    email: str,
    display_name: str | None,
    has_unsub: bool,
    sample_subjects: list[str],
    auto_delete_set: set[str],
) -> str:
    """Return sender_class: human | newsletter | notification | transactional | spam | uncertain.

    Order matters. Cheapest-confident signals first.
    """
    e = email.lower()
    dom = domain_of(e)
    local = e.split("@", 1)[0] if "@" in e else e

    # Hard override: senders we've already triaged as bulk-DELETE in v9 bucketing.
    if e in auto_delete_set:
        return "newsletter" if has_unsub else "notification"

    # Role-based local part wins over display name (Toyota Financial-style cases).
    if NOTIFICATION_LOCAL_RE.match(local) or NOTIFICATION_DOMAIN_RE.search(e):
        return "notification"

    # Transactional/corporate domain (suffix match catches subdomains).
    if domain_suffix_match(dom, KNOWN_TRANSACTIONAL_DOMAINS):
        return "transactional"

    # has_unsub is a strong signal — but only AFTER we've ruled out notification/
    # transactional, so service mail with unsub doesn't get mislabeled as newsletter.
    if has_unsub:
        return "newsletter"

    # Subject-based transactional signal (low-volume threshold)
    if sample_subjects and any(TRANSACTIONAL_SUBJECT_RE.match(s or "") for s in sample_subjects[:5]):
        return "transactional"

    # Personal-mail-domain fast track: @gmail.com / @yahoo.com / etc. without
    # role-based local part = treat as human even if display name is missing/odd.
    if is_personal_mail_address(e, local):
        return "human"

    if looks_like_human_name(display_name):
        return "human"

    return "uncertain"


def assign_tier_zero(sender_class: str, inbound_count: int, email: str) -> str:
    """Tier 0 tier assignment (Tier 1 will refine humans into directory vs archive)."""
    if domain_of(email) in PROTECTED_DOMAINS:
        return "excluded"
    if sender_class == "human" and inbound_count >= 2:
        return "directory_candidate"  # Tier 1 will split into directory/archive
    if sender_class == "human" and inbound_count == 1:
        return "archive"
    return "excluded"


# ─── Misc ───────────────────────────────────────────────────────────────────────

def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ts_to_date(ms: int | None) -> str | None:
    if not ms:
        return None
    return date.fromtimestamp(ms / 1000).isoformat()


# ─── Gmail OAuth ────────────────────────────────────────────────────────────────

CLIENT_SECRET = OAUTH_DIR / "client_secret.json"
TOKEN_CACHE = OAUTH_DIR / "gmail-execute-token.json"
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",  # subsumes readonly
    "https://www.googleapis.com/auth/gmail.settings.basic",
]


def gmail_service():
    """Return an authenticated Gmail API client. Refreshes token if needed."""
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = None
    if TOKEN_CACHE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_CACHE), GMAIL_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_CACHE.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


# ─── Anthropic client + token cost tracking ─────────────────────────────────────

# Opus 4.7 pricing (USD per 1M tokens)
OPUS_INPUT_PRICE = 15.00
OPUS_OUTPUT_PRICE = 75.00
OPUS_CACHE_WRITE_PRICE = 18.75   # 1.25× input
OPUS_CACHE_READ_PRICE = 1.50     # 0.10× input
OPUS_MODEL = "claude-opus-4-7"


def anthropic_client():
    import anthropic
    return anthropic.Anthropic()


def estimate_cost_usd(usage) -> float:
    """Compute cost from an Anthropic usage object."""
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    return (
        inp * OPUS_INPUT_PRICE / 1_000_000
        + out * OPUS_OUTPUT_PRICE / 1_000_000
        + cache_write * OPUS_CACHE_WRITE_PRICE / 1_000_000
        + cache_read * OPUS_CACHE_READ_PRICE / 1_000_000
    )


# ─── Handle helpers (messaging side) ────────────────────────────────────────────

def make_handle_id(handle_type: str, network: str, raw_value: str) -> str:
    """Canonical handle_id format. handle_type='email'|'phone'|'beeper'|'matrix'."""
    rv = raw_value.strip().lower()
    if handle_type == "email":
        return f"email:{rv}"
    if handle_type == "phone":
        # normalize phone to digits only with leading + if present
        digits = re.sub(r"[^\d+]", "", rv)
        return f"phone:{digits}"
    if handle_type == "matrix":
        return f"matrix:{rv}"
    return f"{network}:{rv}"


def upsert_handle(conn, handle_id: str, handle_type: str, network: str, raw_value: str,
                   display_name: str | None = None) -> str:
    conn.execute(
        """INSERT INTO handles (handle_id, handle_type, network, raw_value, display_name)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(handle_id) DO UPDATE SET
             display_name = COALESCE(excluded.display_name, handles.display_name)""",
        (handle_id, handle_type, network, raw_value, display_name),
    )
    return handle_id


# ─── Connection helpers (read-only / immutable for source DBs) ──────────────────

def open_readonly(path: Path) -> sqlite3.Connection:
    """Open a SQLite DB read-only (for source data we don't want to lock or mutate)."""
    uri = f"file:{path}?mode=ro"
    return sqlite3.connect(uri, uri=True)


# ─── Apple-time helpers (for iMessage chat.db) ──────────────────────────────────

APPLE_EPOCH_OFFSET = 978307200  # seconds between 1970-01-01 and 2001-01-01


def apple_ns_to_iso(apple_date: int | None) -> str | None:
    """Apple Catalyst stores message.date as nanoseconds-since-2001 in chat.db.
    Older rows (pre-Mavericks) used seconds-since-2001. Detect by magnitude.
    """
    if apple_date in (None, 0):
        return None
    if apple_date > 10**12:                # nanoseconds
        secs = apple_date / 1_000_000_000 + APPLE_EPOCH_OFFSET
    else:                                   # seconds
        secs = apple_date + APPLE_EPOCH_OFFSET
    try:
        return datetime.fromtimestamp(secs).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


# ─── Beeper time helpers ────────────────────────────────────────────────────────

def matrix_ms_to_iso(ms: int | None) -> str | None:
    """Beeper Matrix mx_room_messages.timestamp is milliseconds since Unix epoch."""
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def megabridge_ns_to_iso(ns: int | None) -> str | None:
    """Megabridge message.timestamp is nanoseconds since Unix epoch."""
    if not ns:
        return None
    try:
        return datetime.fromtimestamp(ns / 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


# ─── iMessage attributedBody decoder ────────────────────────────────────────────

# Apple's `attributedBody` column is a typedstream-encoded NSAttributedString.
# The plain text body appears after a class hierarchy preamble. This pragmatic
# parser tested on 100% of a 12-sample including emoji.

_NSSTRING_PATTERNS = [
    re.compile(rb'NSString\x01\x94\x84\x01\+'),  # most common
    re.compile(rb'NSString.{0,8}\+', re.DOTALL),  # fallback
]


def decode_attributed_body(blob: bytes | None) -> str | None:
    """Extract message text from a typedstream-encoded NSAttributedString blob."""
    if not blob:
        return None
    pos = None
    for pat in _NSSTRING_PATTERNS:
        m = pat.search(blob)
        if m:
            pos = m.end()
            break
    if pos is None or pos >= len(blob):
        return None
    b0 = blob[pos]
    if b0 < 0x80:
        length = b0
        pos += 1
    elif b0 == 0x81:
        if pos + 2 >= len(blob):
            return None
        length = int.from_bytes(blob[pos + 1:pos + 3], "little")
        pos += 3
    elif b0 == 0x82:
        if pos + 4 >= len(blob):
            return None
        length = int.from_bytes(blob[pos + 1:pos + 5], "little")
        pos += 5
    else:
        return None
    if pos + length > len(blob):
        length = max(0, len(blob) - pos)
    try:
        return blob[pos:pos + length].decode("utf-8", errors="replace")
    except Exception:
        return None

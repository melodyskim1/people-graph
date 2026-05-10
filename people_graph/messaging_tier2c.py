"""Tier 2c: Recent touchpoints — Section B of the layered people file.

For each directory person, pulls last N messages across all sources, formats
reverse-chronological with timestamps, and inserts/replaces a `## Recent
touchpoints` section at the top of their `people/{slug}.md`.

Mechanical, no LLM. Idempotent: re-runnable to refresh.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

from people_graph.config import DB_PATH, PEOPLE_DIR, RECENT_MESSAGE_LIMIT
from people_graph.lib import now_iso, open_db


# ─── Section management ─────────────────────────────────────────────────────────

SECTION_HEADER = "## Recent touchpoints"
SECTION_END_RE = re.compile(r"\n## ", re.MULTILINE)


def split_frontmatter(content: str) -> tuple[str, str]:
    """Return (frontmatter_block_with_delims, rest). If no frontmatter, ('', content)."""
    if content.startswith("---\n"):
        # find closing ---
        end = content.find("\n---\n", 4)
        if end != -1:
            return content[: end + 5], content[end + 5 :]
    return "", content


def find_recent_touchpoints_section(rest: str) -> tuple[int, int] | None:
    """Find the [start, end) byte range of a `## Recent touchpoints` block, or None."""
    m = re.search(r"^## Recent touchpoints\b", rest, re.MULTILINE)
    if not m:
        return None
    start = m.start()
    # find next ## that is at start of line, after start
    next_m = re.search(r"\n## ", rest[m.end() :])
    if next_m:
        end = m.end() + next_m.start() + 1  # +1 to keep the leading \n with body
    else:
        end = len(rest)
    return (start, end)


def render_recent_touchpoints_block(rows: list, person_label: str) -> str:
    """rows: [(date_iso, network, sender_handle, is_from_me, text)]"""
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [SECTION_HEADER, f"*Updated: {today}*", ""]
    if not rows:
        lines.append("_No messages in the recent history window._")
        lines.append("")
        return "\n".join(lines) + "\n"
    for date_iso, network, sender, is_from_me, text in rows:
        # Compact date display (drop seconds + leading zeros where helpful)
        try:
            dt = datetime.fromisoformat(date_iso) if isinstance(date_iso, str) else date_iso
            d_compact = dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            d_compact = str(date_iso)
        # Direction
        direction = "me → them" if is_from_me else "them → me"
        # Body — strip and trim
        body = (text or "").replace("\r", "").strip()
        body = re.sub(r"\s+", " ", body)
        if len(body) > 200:
            body = body[:197] + "…"
        if not body:
            body = "_(media / no text)_"
        lines.append(f"- `{d_compact}` [{network}] {direction}: {body}")
    lines.append("")
    return "\n".join(lines) + "\n"


def write_recent_touchpoints_for_person(conn, person_id: str, file_path: Path,
                                         person_label: str, limit: int = RECENT_MESSAGE_LIMIT) -> bool:
    """Pull last N messages across all sources for this person, render, splice into file."""
    # Get all handles for this person; messages where sender_handle_id IS one of those
    # OR (is_from_me=1 AND chat_id participants include one of those handles).
    handles = [r[0] for r in conn.execute(
        "SELECT handle_id FROM handles WHERE person_id = ?", (person_id,)
    )]
    if not handles:
        return False
    placeholders = ",".join(["?"] * len(handles))

    # Find chat_ids where this person participates
    chat_ids = [r[0] for r in conn.execute(
        f"SELECT DISTINCT chat_id FROM chat_participants WHERE handle_id IN ({placeholders})",
        handles,
    )]
    if not chat_ids:
        # Could still have email correspondents — skip messages, return False
        return False
    chat_placeholders = ",".join(["?"] * len(chat_ids))

    # Pull last N messages from those chats where:
    #   - message is from this person (sender_handle_id IN handles), OR
    #   - is_from_me=1 (user → them)
    # Skip messages with empty text + no media indicator.
    rows = conn.execute(
        f"""SELECT m.date, c.network, m.sender_handle_id, m.is_from_me, m.text
            FROM messages m
            JOIN chats c ON c.chat_id = m.chat_id
            WHERE m.chat_id IN ({chat_placeholders})
              AND (m.sender_handle_id IN ({placeholders}) OR m.is_from_me = 1)
              AND c.chat_type = 'single'                  -- skip group-chat messages for 1:1 view
            ORDER BY m.date DESC
            LIMIT ?""",
        chat_ids + handles + [limit],
    ).fetchall()

    if not rows:
        return False

    block = render_recent_touchpoints_block(rows, person_label)

    # Read existing file, splice
    content = file_path.read_text() if file_path.exists() else ""
    fm, rest = split_frontmatter(content)
    existing = find_recent_touchpoints_section(rest)
    if existing:
        s, e = existing
        new_rest = rest[:s] + block + rest[e:]
    else:
        # Insert at top of body, after any leading blank line
        new_rest = block + ("\n" if not rest.startswith("\n") else "") + rest
    file_path.write_text(fm + new_rest)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--limit", type=int, default=RECENT_MESSAGE_LIMIT)
    ap.add_argument("--only", default=None,
                    help="comma-separated person_ids to update; default = all existing files")
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier2c] starting at {started}")
    conn = open_db(Path(args.db))
    try:
        # Identify which person_ids to update
        if args.only:
            slugs = args.only.split(",")
        else:
            slugs = [p.stem for p in PEOPLE_DIR.glob("*.md")]
            # Exclude known non-person files (events/, groups/ subdirs handled by glob)
        print(f"[tier2c] candidate person files: {len(slugs)}")

        # Build slugified-name → person_id map for fallback resolution
        import re as _re, unicodedata as _ud
        def _slugify(s):
            if not s: return ""
            n = _ud.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()
            return _re.sub(r"[^a-z0-9]+", "-", n).strip("-")
        name_slug_to_pid = {}
        for pid, name in conn.execute("SELECT person_id, canonical_name FROM people"):
            if name:
                name_slug_to_pid.setdefault(_slugify(name), pid)
                # Also map first-token (eg 'alex' from 'Alex Park')
                first = _slugify(name).split("-")[0]
                if first:
                    name_slug_to_pid.setdefault(first, pid)

        n_updated = 0
        n_skipped = 0
        for slug in slugs:
            file_path = PEOPLE_DIR / f"{slug}.md"
            if not file_path.exists():
                continue
            # Map slug → person_id (exact, then canonical-name fallback)
            row = conn.execute(
                "SELECT person_id, canonical_name FROM people WHERE person_id = ?", (slug,)
            ).fetchone()
            if not row and slug in name_slug_to_pid:
                pid = name_slug_to_pid[slug]
                row = conn.execute(
                    "SELECT person_id, canonical_name FROM people WHERE person_id = ?", (pid,)
                ).fetchone()
            if not row:
                n_skipped += 1
                continue
            person_id, canonical_name = row
            ok = write_recent_touchpoints_for_person(
                conn, person_id, file_path, canonical_name or slug, limit=args.limit
            )
            if ok:
                n_updated += 1
            else:
                n_skipped += 1

        print(f"[tier2c] updated: {n_updated}, skipped: {n_skipped}")
        completed = now_iso()
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('comms-2c', ?, ?, ?, ?)""",
            (started, completed, f"slugs={len(slugs)}", f"updated={n_updated}, skipped={n_skipped}"),
        )
        conn.commit()
        print(f"[tier2c] done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

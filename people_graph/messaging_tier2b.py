"""Tier 2b: per-person quarter rollups + narration. Prompt-file workflow.

Subcommands:
  prep-rollups --person <pid>     # writes one prompt file per active quarter
  ingest-rollups [--person ...]   # reads response files, INSERTs into person_rollups
  prep-narration --person <pid>   # writes one narration prompt with all rollups
  ingest-narration                # reads narration responses, splices ## iMessage history / ## Beeper history sections into people/{slug}.md

The LLM work itself happens in the Claude Code conversation: read prompt files, write response files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from people_graph.config import DB_PATH, MAX_PER_QUARTER, PEOPLE_DIR, USER_NAME
from people_graph.lib import (
    TAPBACK_RE,
    fetch_one_to_one_messages,
    find_person_file,
    now_iso,
    open_db,
    quarter_of,
)
from people_graph.llm import list_pending, read_response, write_prompt


ROLLUP_INSTRUCTIONS = """You're summarizing one quarter of one-to-one conversation between {USER_NAME} and another person.

Input: a sample of messages from that quarter, marked `me:` ({USER_NAME}) or `them:` (the other person), with timestamps.

Output exactly this JSON shape (no prose around it):

{{
  "summary": "100-200 words. Concrete, factual, citing specific phrasing where helpful. Names topics not platitudes. What did they talk about? What changed in the relationship this quarter? What plans or decisions surfaced?",
  "notable_topics": ["array of 2-5 specific topics — be concrete, not generic"],
  "notable_dates": [{{"date": "YYYY-MM-DD or YYYY-MM", "what": "1-line description of an event, decision, or plan that's worth remembering"}}]
}}

Voice rules:
- Wikipedia-stub voice. Reference, not tribute.
- Cite actual phrasing in quotes when it's signature.
- Skip pleasantries / day-to-day chitchat unless they're the entire content of the quarter.
- If the quarter is mostly small-talk with no real signal, say so honestly: "Light touch quarter — coordination only, no significant updates."
- Don't invent. If you can't tell what something refers to, write "unclear" rather than guessing.
- PII: liberal on contact / employer; conservative on health / mental-health / financial / relationship struggles.
""".format(USER_NAME=USER_NAME)

NARRATION_INSTRUCTIONS = """You're writing an `## iMessage history` (or `## Beeper history`) section for an existing Obsidian person file. The file already has email-derived narration (Summary, Relationship arc, etc.) — you're appending a new section, not replacing what's there.

You'll receive: aggregate metrics for this person on this source, plus per-quarter rollups (~20 quarters of summaries + topics + dates).

Output exactly this JSON shape:

{
  "section_title": "iMessage history" | "Beeper history",
  "frontmatter_additions": {
    "imessage_count_inbound": 1234,
    "imessage_count_outbound": 567,
    "imessage_first_contact": "YYYY-MM-DD",
    "imessage_last_contact": "YYYY-MM-DD"
  },
  "body_markdown": "## iMessage history\\n\\n### Summary\\n[2-4 sentences synthesizing the multi-quarter arc on this source.]\\n\\n### Cadence\\n[1-2 sentences on shape: bursts, gaps, peaks, current state.]\\n\\n### Notable threads / dates\\n- YYYY-MM-DD: ...\\n- YYYY-MM-DD: ...\\n\\n### Topics over time\\n[3-7 bullet topics that span multiple quarters, or evolved.]\\n\\n### Recent state\\n[1-2 sentences on the most recent 1-2 quarters specifically.]\\n"
}

Voice rules:
- Synthesize across quarters; don't just list every quarter.
- Cross-reference with the email-derived sections above (which you can see in the prompt) — don't repeat them, complement them.
- If iMessage data adds something the email sections miss (e.g., this person is much more active on iMessage than email), make that explicit.
- Concrete > generic. Cite specific topics + dates.
"""


# ─── prep-rollups ──────────────────────────────────────────────────────────────

def prep_rollups(conn, person_id: str, max_per_quarter: int = MAX_PER_QUARTER) -> int:
    rows = fetch_one_to_one_messages(conn, person_id)
    if not rows:
        print(f"[prep-rollups] no handles for {person_id}", file=sys.stderr)
        return 0

    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for d, net, fm, text, mtype in rows:
        if not text or len(text.strip()) < 2 or TAPBACK_RE.match(text.strip()):
            continue
        if mtype not in ("text", None):
            continue
        q = quarter_of(d)
        grouped[(net, q)].append({
            "date": d, "dir": "me" if fm else "them",
            "text": re.sub(r"\s+", " ", text.strip())[:250],
        })

    canonical = (conn.execute("SELECT canonical_name FROM people WHERE person_id=?", (person_id,)).fetchone() or [person_id])[0]

    n_written = 0
    for (network, quarter), msgs in sorted(grouped.items()):
        if not msgs:
            continue
        # Sample if oversized
        sampled = False; total = len(msgs)
        if len(msgs) > max_per_quarter:
            n = max_per_quarter
            third = n // 3
            mid = (len(msgs) - third) // 2
            msgs = msgs[:third] + msgs[mid:mid + third] + msgs[-(n - 2 * third):]
            sampled = True
        bid = f"{person_id}-{network}-{quarter}"
        write_prompt("tier2b-rollup", bid, {
            "stage": "tier2b_rollup",
            "batch_id": bid,
            "instructions": ROLLUP_INSTRUCTIONS,
            "data": {
                "person_id": person_id,
                "canonical_name": canonical,
                "source": network,
                "period": quarter,
                "message_count": total,
                "sampled": sampled,
                "messages": msgs,
            },
        })
        n_written += 1
    return n_written


# ─── ingest-rollups ────────────────────────────────────────────────────────────

def ingest_rollups(conn, person_id: str | None = None) -> dict:
    pending = list_pending("tier2b-rollup")
    n_ingested = 0
    n_missing = 0
    for ppath in pending:
        # Filter by person if requested
        if person_id and not ppath.name.startswith(f"tier2b-rollup-{person_id}-"):
            continue
        resp = read_response(ppath)
        if resp is None:
            n_missing += 1
            continue
        try:
            prompt = json.loads(ppath.read_text())
            data = prompt["data"]
        except Exception:
            continue
        result = resp.get("result") or resp
        conn.execute(
            """INSERT INTO person_rollups (person_id, source, period, message_count, summary, notable_topics, notable_dates)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(person_id, source, period) DO UPDATE SET
                 message_count=excluded.message_count, summary=excluded.summary,
                 notable_topics=excluded.notable_topics, notable_dates=excluded.notable_dates""",
            (data["person_id"], data["source"], data["period"], data["message_count"],
             result.get("summary", ""),
             json.dumps(result.get("notable_topics") or []),
             json.dumps(result.get("notable_dates") or [])),
        )
        n_ingested += 1
    conn.commit()
    return {"ingested": n_ingested, "missing": n_missing}


# ─── prep-narration ────────────────────────────────────────────────────────────

def prep_narration(conn, person_id: str) -> int:
    canonical = (conn.execute("SELECT canonical_name FROM people WHERE person_id=?", (person_id,)).fetchone() or [person_id])[0]
    rollups = conn.execute(
        "SELECT source, period, message_count, summary, notable_topics, notable_dates FROM person_rollups WHERE person_id=? ORDER BY source, period",
        (person_id,)
    ).fetchall()
    if not rollups:
        return 0
    by_source: dict[str, list[dict]] = defaultdict(list)
    for src, period, mc, summary, topics, dates in rollups:
        by_source[src].append({
            "period": period, "message_count": mc, "summary": summary,
            "notable_topics": json.loads(topics or "[]"),
            "notable_dates": json.loads(dates or "[]"),
        })

    # Per-source aggregate stats
    agg = {}
    for src in by_source:
        # Pull from messages for first/last/in/out
        net_filter = src
        row = conn.execute(
            """SELECT COUNT(*) FILTER (WHERE m.is_from_me=0) as inbound,
                      COUNT(*) FILTER (WHERE m.is_from_me=1) as outbound,
                      MIN(m.date) as first, MAX(m.date) as last
               FROM messages m JOIN chats c ON c.chat_id=m.chat_id
               WHERE c.network = ?
                 AND (m.sender_handle_id IN (SELECT handle_id FROM handles WHERE person_id=?)
                      OR (m.is_from_me=1 AND m.chat_id IN
                          (SELECT chat_id FROM chat_participants WHERE handle_id IN (SELECT handle_id FROM handles WHERE person_id=?))))""",
            (net_filter, person_id, person_id),
        ).fetchone()
        agg[src] = {"inbound": row[0] or 0, "outbound": row[1] or 0,
                    "first_contact": (row[2] or "")[:10] if row[2] else None,
                    "last_contact": (row[3] or "")[:10] if row[3] else None}

    # Existing person file content (so the prompt can complement, not duplicate)
    fp = PEOPLE_DIR / f"{person_id}.md"
    existing = fp.read_text() if fp.exists() else ""

    n = 0
    for src in by_source:
        bid = f"{person_id}-{src}"
        write_prompt("tier2b-narrate", bid, {
            "stage": "tier2b_narrate",
            "batch_id": bid,
            "instructions": NARRATION_INSTRUCTIONS,
            "data": {
                "person_id": person_id,
                "canonical_name": canonical,
                "source": src,
                "aggregate": agg[src],
                "rollups": by_source[src],
                "existing_person_file": existing[:8000],  # cap at 8k chars
            },
        })
        n += 1
    return n


# ─── ingest-narration ──────────────────────────────────────────────────────────

SECTION_RE = re.compile(r"\n## (?P<title>iMessage history|Beeper history|.+history)\b", re.I)


def splice_section(file_text: str, section_title: str, new_body: str) -> str:
    """Replace existing `## {section_title}` block (if any) or append at end."""
    pattern = re.compile(rf"\n## {re.escape(section_title)}\b.*?(?=\n## |\Z)", re.DOTALL | re.I)
    if pattern.search(file_text):
        return pattern.sub("\n" + new_body.rstrip() + "\n", file_text)
    # Append at end (with a leading blank line)
    if not file_text.endswith("\n"):
        file_text += "\n"
    return file_text + "\n" + new_body.rstrip() + "\n"


def update_frontmatter(file_text: str, additions: dict) -> str:
    """Merge `additions` into YAML frontmatter (lossy: simple key:value lines)."""
    if not file_text.startswith("---\n"):
        return file_text
    end = file_text.find("\n---\n", 4)
    if end == -1:
        return file_text
    fm_block = file_text[4:end]
    lines = fm_block.splitlines()
    # Track existing keys
    existing_keys = set()
    for line in lines:
        m = re.match(r"^([a-zA-Z0-9_]+):", line)
        if m:
            existing_keys.add(m.group(1))
    # Append missing keys
    new_lines = list(lines)
    for k, v in additions.items():
        if k in existing_keys:
            continue
        if isinstance(v, str):
            new_lines.append(f"{k}: {v}")
        else:
            new_lines.append(f"{k}: {json.dumps(v)}")
    new_fm = "\n".join(new_lines)
    return "---\n" + new_fm + "\n---\n" + file_text[end + 5:]


def ingest_narration(conn, person_id: str | None = None) -> dict:
    pending = list_pending("tier2b-narrate")
    n_ok = 0; n_missing = 0
    for ppath in pending:
        if person_id and not (
            ppath.name.startswith(f"tier2b-narrate-{person_id}-")
            or ppath.name.startswith(f"tier2b-narrate-lite-{person_id}.")
        ):
            continue
        resp = read_response(ppath)
        if resp is None:
            n_missing += 1
            continue
        try:
            prompt = json.loads(ppath.read_text())
            data = prompt["data"]
        except Exception:
            continue
        result = resp.get("result") or resp
        section_title = result.get("section_title", "iMessage history")
        body = result.get("body_markdown", "")
        fm_adds = result.get("frontmatter_additions", {})

        slug = data["person_id"]
        # Prefer the file path stored in the prompt (lite path) if it still exists.
        fp_str = data.get("existing_file_path")
        fp = Path(fp_str) if fp_str and Path(fp_str).exists() else find_person_file(slug, data.get("canonical_name"))
        if fp is None:
            print(f"[ingest-narration] no person file for {slug}; skipping", file=sys.stderr)
            continue
        text = fp.read_text()
        text = update_frontmatter(text, fm_adds)
        text = splice_section(text, section_title, body)
        fp.write_text(text)
        n_ok += 1
    return {"narrations_written": n_ok, "missing": n_missing}


# ─── CLI ───────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    sub = ap.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("prep-rollups")
    pr.add_argument("--person", required=True)

    ir = sub.add_parser("ingest-rollups")
    ir.add_argument("--person", default=None)

    pn = sub.add_parser("prep-narration")
    pn.add_argument("--person", required=True)

    ina = sub.add_parser("ingest-narration")
    ina.add_argument("--person", default=None)

    args = ap.parse_args()
    conn = open_db(Path(args.db))
    try:
        if args.cmd == "prep-rollups":
            n = prep_rollups(conn, args.person)
            print(f"[prep-rollups] {args.person}: {n} prompt files written")
        elif args.cmd == "ingest-rollups":
            r = ingest_rollups(conn, args.person)
            for k, v in r.items():
                print(f"  {k}: {v}")
        elif args.cmd == "prep-narration":
            n = prep_narration(conn, args.person)
            print(f"[prep-narration] {args.person}: {n} narration prompt(s) written")
        elif args.cmd == "ingest-narration":
            r = ingest_narration(conn, args.person)
            for k, v in r.items():
                print(f"  {k}: {v}")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

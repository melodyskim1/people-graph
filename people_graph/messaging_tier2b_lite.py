"""Tier 2b LITE path: single-prompt narration per person (no quarter rollups).

For mid/low-volume persons, the quarter-rollup intermediate is overkill. This
version produces ONE prompt per person with sampled messages spread across the
config.MESSAGE_HISTORY_YEARS window, and asks for the same `## iMessage history`
section directly.

Subcommands:
  prep --person <pid>    # writes one narration prompt
  prep-all --queue PATH  # batch from a queue JSON

Reuses the existing `ingest-narration` from messaging_tier2b.py (same response shape).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from people_graph.config import DB_PATH, MAX_LITE, PEOPLE_DIR, USER_NAME
from people_graph.lib import (
    TAPBACK_RE,
    fetch_one_to_one_messages,
    find_person_file,
    open_db,
)
from people_graph.llm import write_prompt


LITE_INSTRUCTIONS = """You're writing the `## iMessage history` section to append to an existing Obsidian person file.

The existing file already has email-derived narration (Summary, Relationship arc, etc.) — you're appending a NEW section, not replacing what's there. Cross-reference the email-derived sections in the prompt; don't duplicate them.

You'll receive: the existing person file content, aggregate iMessage metrics, and a sampled set of messages spread across the history window (oldest → newest, marked `me:`/`them:` with timestamps).

Output exactly this JSON shape (no prose around it):

{{
  "section_title": "iMessage history",
  "frontmatter_additions": {{
    "imessage_count_inbound": 0,
    "imessage_count_outbound": 0,
    "imessage_first_contact": "YYYY-MM-DD",
    "imessage_last_contact": "YYYY-MM-DD"
  }},
  "body_markdown": "## iMessage history\\n\\n### Summary\\n[2-4 sentences synthesizing what iMessage adds to the email picture for {USER_NAME}.]\\n\\n### Cadence\\n[1-2 sentences on shape: bursts, gaps, current state.]\\n\\n### Notable threads / dates\\n- YYYY-MM-DD: ...\\n- YYYY-MM-DD: ...\\n\\n### Topics over time\\n[3-7 bullet topics, evolved over the years.]\\n\\n### Recent state\\n[1-2 sentences on the most recent quarters.]\\n"
}}

Voice rules:
- Wikipedia-stub voice. Reference, not tribute.
- Cite specific phrasing in quotes when it's signature.
- Skip pleasantries unless they're the entire content.
- If iMessage history is light/coordination-only, say so honestly.
- Don't invent. If you can't tell what something refers to, write "unclear" rather than guessing.
- PII: liberal on contact / employer / current life context; conservative on health / mental-health / financial / relationship struggles.
- Notable threads / dates: 5-12 entries max. Pick the ones that matter for relationship memory, not just any-old-text.
- Topics over time: name themes that recur (career arcs, geographic moves, shared interests, intro patterns) — not 1-quarter blips.
""".format(USER_NAME=USER_NAME)


def sample_messages(conn, person_id: str, max_total: int = MAX_LITE) -> tuple[list[dict], dict]:
    """Pull all messages for this person; sample down to max_total spread evenly."""
    rows = fetch_one_to_one_messages(conn, person_id)
    if not rows:
        return [], {}

    cleaned = []
    inbound = outbound = 0
    first = last = None
    for d, net, fm, text, mtype in rows:
        if fm:
            outbound += 1
        else:
            inbound += 1
        if first is None or d < first:
            first = d
        if last is None or d > last:
            last = d
        if not text or len(text.strip()) < 2 or TAPBACK_RE.match(text.strip()):
            continue
        if mtype not in ("text", None):
            continue
        cleaned.append({
            "date": d, "net": net, "dir": "me" if fm else "them",
            "text": re.sub(r"\s+", " ", text.strip())[:250],
        })

    # Sample evenly across the chronologically-sorted list
    sampled = cleaned
    if len(cleaned) > max_total:
        step = len(cleaned) / max_total
        sampled = [cleaned[int(i * step)] for i in range(max_total)]

    metrics = {
        "inbound": inbound, "outbound": outbound,
        "first_contact": (first or "")[:10] if first else None,
        "last_contact": (last or "")[:10] if last else None,
        "total_messages": len(cleaned),
        "sampled_to": len(sampled),
        "sampled": len(sampled) < len(cleaned),
    }
    return sampled, metrics


def prep_one(conn, person_id: str, max_msgs: int = MAX_LITE) -> bool:
    canonical = (conn.execute("SELECT canonical_name FROM people WHERE person_id=?", (person_id,)).fetchone() or [person_id])[0]

    fp = find_person_file(person_id, canonical)
    if fp is None:
        print(f"[lite] no person file for {person_id}; skipping", file=sys.stderr)
        return False

    samples, metrics = sample_messages(conn, person_id, max_total=max_msgs)
    if not samples:
        return False

    write_prompt("tier2b-narrate-lite", person_id, {
        "stage": "tier2b_narrate_lite",
        "batch_id": person_id,
        "instructions": LITE_INSTRUCTIONS,
        "data": {
            "person_id": person_id,
            "canonical_name": canonical,
            "source": "imessage",
            "metrics": metrics,
            "messages": samples,
            "existing_person_file": fp.read_text()[:8000],
            "existing_file_path": str(fp),
        },
    })
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("prep")
    p1.add_argument("--person", required=True)
    p1.add_argument("--max-msgs", type=int, default=MAX_LITE)
    p2 = sub.add_parser("prep-many")
    p2.add_argument("--persons", required=True, help="Comma-separated person_ids")
    p2.add_argument("--max-msgs", type=int, default=MAX_LITE)
    p3 = sub.add_parser("prep-from-queue")
    p3.add_argument("--queue", required=True, help="JSON file of [pid, name, inbound, outbound, file_slug] tuples")
    p3.add_argument("--max-msgs", type=int, default=MAX_LITE)
    p3.add_argument("--limit", type=int, default=30)

    args = ap.parse_args()
    conn = open_db(Path(args.db))
    if args.cmd == "prep":
        ok = prep_one(conn, args.person, max_msgs=args.max_msgs)
        print(f"prep {args.person}: {'ok' if ok else 'skipped'}")
    elif args.cmd == "prep-many":
        n_ok = 0
        for pid in args.persons.split(","):
            if prep_one(conn, pid.strip(), max_msgs=args.max_msgs):
                n_ok += 1
        print(f"prepped {n_ok}/{len(args.persons.split(','))} prompts")
    elif args.cmd == "prep-from-queue":
        with open(args.queue) as f:
            queue = json.load(f)
        n_ok = 0
        for entry in queue[:args.limit]:
            pid = entry[0]
            if prep_one(conn, pid, max_msgs=args.max_msgs):
                n_ok += 1
        print(f"prepped {n_ok}/{min(len(queue), args.limit)} prompts")
    conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

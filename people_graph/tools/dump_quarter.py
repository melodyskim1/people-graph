"""Dump one person's per-quarter messages as a single compact JSON for rollup generation.

For each quarter:
  - Pull all 1:1 messages (sender_handle in this person's set OR is_from_me=1 in their chats)
  - Keep messages with text content (skip pure tapbacks / reactions / empty)
  - For oversized quarters, sample chronologically: first third + middle third + last third
  - Write to JSON keyed by quarter

Output: /tmp/rollup-input-{person_id}.json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from people_graph.config import DB_PATH, MAX_PER_QUARTER

TAPBACK_RE = re.compile(r'^(Loved|Liked|Disliked|Laughed at|Emphasized|Questioned|Reacted|Removed (a |an )?(like|emphasis) from) ', re.I)


def quarter_of(date_str: str) -> str:
    if not date_str or len(date_str) < 7:
        return "?"
    y = date_str[:4]
    m = int(date_str[5:7])
    q = (m - 1) // 3 + 1
    return f"{y}-Q{q}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--person", required=True)
    ap.add_argument("--max-per-quarter", type=int, default=MAX_PER_QUARTER)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    handles = [r[0] for r in conn.execute(
        "SELECT handle_id FROM handles WHERE person_id=?", (args.person,)
    )]
    if not handles:
        print(f"no handles for {args.person}", file=sys.stderr)
        sys.exit(1)
    placeholders = ",".join(["?"] * len(handles))

    rows = conn.execute(
        f"""SELECT m.date, c.network, m.is_from_me, m.text, m.msgtype
            FROM messages m JOIN chats c ON c.chat_id = m.chat_id
            WHERE c.chat_type='single'
              AND (m.sender_handle_id IN ({placeholders}) OR
                   (m.is_from_me=1 AND m.chat_id IN
                     (SELECT chat_id FROM chat_participants WHERE handle_id IN ({placeholders}))))
            ORDER BY m.date""",
        handles + handles,
    ).fetchall()

    # Group by quarter, filter out empty / tapback-only
    by_q: dict[str, list[dict]] = defaultdict(list)
    skipped_tapbacks = 0
    for d, net, fm, text, mtype in rows:
        if not text:
            continue
        t = text.strip()
        if not t or len(t) < 2:
            continue
        if TAPBACK_RE.match(t):
            skipped_tapbacks += 1
            continue
        if mtype not in ("text", None):
            continue
        q = quarter_of(d)
        # Compact form
        compact = re.sub(r"\s+", " ", t)[:300]
        by_q[q].append({
            "date": d,
            "net": net,
            "dir": "me" if fm else "them",
            "text": compact,
        })

    # For oversized quarters, sample
    sample_notes = {}
    for q in list(by_q.keys()):
        msgs = by_q[q]
        if len(msgs) > args.max_per_quarter:
            n = args.max_per_quarter
            third = n // 3
            head = msgs[:third]
            mid_start = (len(msgs) - third) // 2
            middle = msgs[mid_start:mid_start + third]
            tail = msgs[-(n - 2 * third):]
            sample_notes[q] = f"sampled {len(head)+len(middle)+len(tail)} of {len(msgs)}"
            by_q[q] = head + middle + tail

    # Person metadata for the prompt
    person_row = conn.execute(
        "SELECT canonical_name FROM people WHERE person_id=?", (args.person,)
    ).fetchone()
    canonical_name = person_row[0] if person_row else args.person

    out_path = Path(args.out or f"/tmp/rollup-input-{args.person}.json")
    out_data = {
        "person_id": args.person,
        "canonical_name": canonical_name,
        "skipped_tapbacks": skipped_tapbacks,
        "sample_notes": sample_notes,
        "quarters": dict(sorted(by_q.items())),
    }
    out_path.write_text(json.dumps(out_data, indent=1))
    print(f"wrote {out_path}")
    print(f"  quarters: {len([k for k in by_q if not k.endswith('__SAMPLED')])}")
    print(f"  total messages: {sum(len(v) for k,v in by_q.items() if not k.endswith('__SAMPLED'))}")
    print(f"  skipped tapbacks: {skipped_tapbacks}")


if __name__ == "__main__":
    main()

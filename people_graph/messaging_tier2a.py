"""Tier 2a: cohort import + per-person aggregate metrics.

For each group chat → create a cohort row. Compute per-person message totals
across all sources.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from people_graph.config import DB_PATH
from people_graph.lib import now_iso, open_db, slugify


def import_group_chats_as_cohorts(conn) -> dict:
    counts = defaultdict(int)
    rows = conn.execute(
        """SELECT chat_id, source, network, name, participant_count,
                  first_message_date, last_message_date, message_count
           FROM chats WHERE chat_type = 'group'"""
    ).fetchall()
    print(f"[tier2a] group chats: {len(rows):,}")

    used_slugs = set(r[0] for r in conn.execute("SELECT cohort_id FROM cohorts"))

    for chat_id, source, network, name, pcount, first_d, last_d, mcount in rows:
        # Skip tiny groups
        if (mcount or 0) < 5:
            counts["skipped_low_volume"] += 1
            continue
        # Build slug
        base = slugify(name, fallback="unnamed-cohort") if name else slugify(f"{network}-group-{chat_id[-12:]}", fallback="unnamed-cohort")
        slug = base; n = 2
        while slug in used_slugs:
            slug = f"{base}-{n}"; n += 1
        used_slugs.add(slug)

        description = (
            f"{source}/{network} group chat"
            + (f" '{name}'" if name else "")
            + f"; {pcount or 0} participants, {mcount} messages "
            + f"({first_d or '?'} → {last_d or '?'})"
        )
        conn.execute(
            """INSERT INTO cohorts (cohort_id, name, description, detected_via, confidence)
               VALUES (?, ?, ?, ?, 0.95)
               ON CONFLICT(cohort_id) DO UPDATE SET
                 name=excluded.name, description=excluded.description""",
            (slug, name or slug.replace("-", " ").title(), description, f"{source}_group_chat"),
        )
        # Link the chat to the cohort
        conn.execute("UPDATE chats SET cohort_id = ? WHERE chat_id = ?", (slug, chat_id))
        # Add members from chat_participants → person_id
        for handle_id, in conn.execute(
            "SELECT handle_id FROM chat_participants WHERE chat_id = ?", (chat_id,)
        ):
            row = conn.execute(
                "SELECT person_id FROM handles WHERE handle_id = ?", (handle_id,)
            ).fetchone()
            if row and row[0]:
                conn.execute(
                    "INSERT OR IGNORE INTO cohort_members (cohort_id, person_id) VALUES (?, ?)",
                    (slug, row[0]),
                )
        counts["cohorts_inserted"] += 1
    conn.commit()
    return dict(counts)


def compute_aggregate_metrics(conn) -> dict:
    """Compute per-person aggregate counts. Stash on `people` table notes column for now."""
    # We can use a temporary view or just compute on demand. For now, no schema change.
    # Just print top 20 to verify shape.
    rows = conn.execute(
        """SELECT h.person_id, c.network, c.source, COUNT(*) as msg_count, SUM(m.is_from_me) as out_count
           FROM messages m
           JOIN chats c ON c.chat_id = m.chat_id
           LEFT JOIN handles h ON h.handle_id = m.sender_handle_id
           WHERE m.is_from_me = 0 AND h.person_id IS NOT NULL
           GROUP BY h.person_id, c.network
           ORDER BY msg_count DESC LIMIT 30"""
    ).fetchall()
    print("[tier2a] top 30 (person, network) by inbound message count:")
    for pid, net, src, count, out in rows[:30]:
        # Look up canonical name
        nm = conn.execute("SELECT canonical_name FROM people WHERE person_id=?", (pid,)).fetchone()
        nm = nm[0] if nm else "?"
        print(f"    {pid[:30]:30s}  {nm[:30]:30s}  {net:20s}  in={count}")
    return {"top_30_persons_listed": len(rows)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier2a] starting at {started}")
    conn = open_db(Path(args.db))
    try:
        cohort_summary = import_group_chats_as_cohorts(conn)
        print("[tier2a] cohort import:")
        for k, v in cohort_summary.items():
            print(f"          {k:36s} {v:>10}")
        agg_summary = compute_aggregate_metrics(conn)

        completed = now_iso()
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('comms-2a', ?, ?, ?, ?)""",
            (started, completed, "group chats → cohorts", str({**cohort_summary, **agg_summary})),
        )
        conn.commit()
        print(f"[tier2a] done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

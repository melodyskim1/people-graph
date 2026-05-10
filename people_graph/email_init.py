"""Tier 0: parse Pass A + Pass B, run sender taxonomy, seed the SQLite graph DB.

No network, no LLM. Idempotent (re-running UPSERTs).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from people_graph.config import DB_PATH, USER_EMAILS
from people_graph.lib import (
    PIPELINE_LOG_MD,
    assign_tier_zero,
    classify_sender,
    load_auto_delete_set,
    load_pass_a,
    now_iso,
    open_db,
    parse_from_field,
    parse_pass_b,
    ts_to_date,
)


def upsert_correspondents(conn, pass_a: dict, auto_delete: set[str]) -> dict:
    """Insert/update one row per Pass A sender. Returns counters."""
    senders = pass_a["senders"]
    counts = Counter()

    rows = []
    for email, rec in senders.items():
        email_l = email.lower().strip()
        from_field = rec.get("from_field") or ""
        display_name, _parsed_email = parse_from_field(from_field)

        has_unsub = bool(rec.get("has_unsub"))
        sample_subjects = rec.get("subjects", []) or []
        inbound_count = int(rec.get("count", 0) or 0)
        oldest_date = rec.get("oldest_date")

        sender_class = classify_sender(
            email_l, display_name, has_unsub, sample_subjects, auto_delete
        )
        tier = assign_tier_zero(sender_class, inbound_count, email_l)

        counts[f"class:{sender_class}"] += 1
        counts[f"tier:{tier}"] += 1

        rows.append((
            email_l,
            display_name,
            from_field,
            inbound_count,
            oldest_date,
            None,  # inbound_newest — Tier 1 fills
            sender_class,
            1 if has_unsub else 0,
            tier,
            json.dumps(sample_subjects[:10]),  # cap to keep row size sane
        ))

    conn.executemany(
        """
        INSERT INTO correspondents (
            email, display_name, from_field_raw,
            inbound_count, inbound_oldest, inbound_newest,
            sender_class, has_unsub, tier, sample_subjects
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
            display_name    = excluded.display_name,
            from_field_raw  = excluded.from_field_raw,
            inbound_count   = excluded.inbound_count,
            inbound_oldest  = excluded.inbound_oldest,
            sender_class    = excluded.sender_class,
            has_unsub       = excluded.has_unsub,
            tier            = excluded.tier,
            sample_subjects = excluded.sample_subjects
        """,
        rows,
    )
    counts["pass_a_rows"] = len(rows)
    return dict(counts)


def upsert_ghosted_threads(conn) -> dict:
    """Insert ghosted threads from Pass B + bump correspondents.ghosted_count."""
    threads = parse_pass_b()
    if not threads:
        return {"pass_b_threads": 0}

    # Insert threads
    thread_rows = []
    for t in threads:
        thread_rows.append((
            t["thread_id"],
            t["date"],
            t["subject"],
            t["from_email"],
            None,  # to_emails (Tier 2a)
            None,  # cc_emails (Tier 2a)
            None,  # participant_count
            0,     # user_replied — by definition false for ghosted
            1,     # is_ghosted
            t["gmail_link"],
            "pass_b_ghosted",
        ))
    conn.executemany(
        """
        INSERT INTO threads (
            thread_id, date, subject, from_email,
            to_emails, cc_emails, participant_count,
            user_replied, is_ghosted, gmail_link, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(thread_id) DO NOTHING
        """,
        thread_rows,
    )

    # Aggregate ghosted_count per sender
    per_sender = Counter(t["from_email"] for t in threads)
    bump_rows = [(count, email) for email, count in per_sender.items()]
    conn.executemany(
        "UPDATE correspondents SET ghosted_count = ? WHERE email = ?",
        bump_rows,
    )

    # For ghosted-thread senders not in correspondents (e.g., the user's own
    # address showing up on their own ghosted threads), insert a stub row so
    # we don't lose them.
    cur = conn.execute("SELECT email FROM correspondents")
    known = {r[0] for r in cur.fetchall()}
    missing = []
    for email, count in per_sender.items():
        if email not in known:
            # Stub: no inbound count, but a ghosted_count
            missing.append((email, count))
    if missing:
        conn.executemany(
            """
            INSERT INTO correspondents (email, ghosted_count, sender_class, tier)
            VALUES (?, ?, 'uncertain', 'archive')
            ON CONFLICT(email) DO UPDATE SET ghosted_count = excluded.ghosted_count
            """,
            missing,
        )

    return {
        "pass_b_threads": len(threads),
        "pass_b_unique_senders": len(per_sender),
        "stubs_inserted_for_ghosted_only": len(missing),
    }


def log_run(conn, started, completed, inputs_summary, outputs_summary, notes=""):
    conn.execute(
        """
        INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary, notes)
        VALUES ('0', ?, ?, ?, ?, ?)
        """,
        (started, completed, inputs_summary, outputs_summary, notes),
    )


def write_pipeline_log(summary: dict):
    """Append a human-readable log entry to archive/raw/pipeline_log.md."""
    PIPELINE_LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    line = f"\n## Tier 0 — {summary['completed_at']}\n\n```json\n{json.dumps(summary, indent=2)}\n```\n"
    with PIPELINE_LOG_MD.open("a") as f:
        f.write(line)


def main():
    ap = argparse.ArgumentParser(description="Tier 0: seed the people-graph SQLite DB.")
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier-0] starting at {started}")
    print(f"[tier-0] DB: {args.db}")

    conn = open_db(Path(args.db))
    try:
        pass_a = load_pass_a()
        auto_delete = load_auto_delete_set()
        print(f"[tier-0] Pass A senders: {len(pass_a['senders']):,}")
        print(f"[tier-0] Auto-delete overrides: {len(auto_delete):,}")

        counts_a = upsert_correspondents(conn, pass_a, auto_delete)
        conn.commit()
        print("[tier-0] Pass A loaded.")
        for k in sorted(counts_a):
            print(f"          {k:32s} {counts_a[k]:>6,}")

        counts_b = upsert_ghosted_threads(conn)
        conn.commit()
        print("[tier-0] Pass B loaded.")
        for k, v in counts_b.items():
            print(f"          {k:32s} {v:>6,}")

        completed = now_iso()
        summary = {
            "started_at": started,
            "completed_at": completed,
            "pass_a": counts_a,
            "pass_b": counts_b,
            "db_path": args.db,
        }
        log_run(
            conn, started, completed,
            inputs_summary=f"Pass A senders={len(pass_a['senders'])}; auto_delete={len(auto_delete)}",
            outputs_summary=json.dumps({**counts_a, **counts_b}),
        )
        conn.commit()
        write_pipeline_log(summary)
        print(f"[tier-0] done. Log appended to {PIPELINE_LOG_MD}")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

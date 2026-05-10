"""Tier 0: import iMessage chat.db into people-graph SQLite.

Reads ~/Library/Messages/chat.db (read-only). Filters to last
config.MESSAGE_HISTORY_YEARS years. Inserts chats, handles, messages. No LLM.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

from people_graph.config import DB_PATH
from people_graph.lib import (
    IMESSAGE_DB,
    apple_ns_to_iso,
    decode_attributed_body,
    history_cutoff_iso,
    make_handle_id,
    now_iso,
    open_db,
    open_readonly,
    upsert_handle,
)


def detect_handle_type(raw: str) -> tuple[str, str]:
    """Return (handle_type, normalized_value). raw can be email or phone."""
    raw = (raw or "").strip()
    if "@" in raw:
        return ("email", raw.lower())
    # Phone — strip all but digits and +
    import re
    digits = re.sub(r"[^\d+]", "", raw)
    return ("phone", digits)


def import_imessage(conn, source_db: Path = IMESSAGE_DB, since_iso: str | None = None) -> dict:
    """Run Tier 0 iMessage import. Idempotent (UPSERTs)."""
    if since_iso is None:
        since_iso = history_cutoff_iso()
    print(f"[tier0-imessage] cutoff: {since_iso}")
    src = open_readonly(source_db)

    # ─── Pass 1: Chats with at least one message after cutoff ────────────────
    chats = src.execute(
        """SELECT c.ROWID, c.guid, c.chat_identifier, c.display_name, c.style
           FROM chat c
           WHERE EXISTS (
             SELECT 1 FROM chat_message_join cmj
             JOIN message m ON m.ROWID = cmj.message_id
             WHERE cmj.chat_id = c.ROWID
               AND datetime(m.date/1000000000 + 978307200, 'unixepoch', 'localtime') >= ?
           )""",
        (since_iso,),
    ).fetchall()
    print(f"[tier0-imessage] chats with activity since cutoff: {len(chats):,}")

    chat_count = 0
    for rowid, guid, ident, dname, style in chats:
        chat_id = f"imessage:{guid or ident}"
        chat_type = "group" if (style == 43 or (ident or "").startswith("chat")) else "single"
        # Get participant handles for this chat
        participants = src.execute(
            """SELECT h.id FROM handle h
               JOIN chat_handle_join chj ON chj.handle_id = h.ROWID
               WHERE chj.chat_id = ?""",
            (rowid,),
        ).fetchall()
        participant_ids = [p[0] for p in participants if p[0]]

        # First/last message dates + count for this chat (within window)
        agg = src.execute(
            """SELECT MIN(m.date), MAX(m.date), COUNT(*)
               FROM chat_message_join cmj
               JOIN message m ON m.ROWID = cmj.message_id
               WHERE cmj.chat_id = ?
                 AND datetime(m.date/1000000000 + 978307200, 'unixepoch', 'localtime') >= ?""",
            (rowid, since_iso),
        ).fetchone()
        first_apple, last_apple, msg_count = agg
        first_iso = apple_ns_to_iso(first_apple)
        last_iso = apple_ns_to_iso(last_apple)

        conn.execute(
            """INSERT INTO chats (chat_id, source, network, chat_type, name,
                                  participant_count, first_message_date, last_message_date, message_count)
               VALUES (?, 'imessage', 'imessage', ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 chat_type=excluded.chat_type, name=excluded.name,
                 participant_count=excluded.participant_count,
                 first_message_date=excluded.first_message_date,
                 last_message_date=excluded.last_message_date,
                 message_count=excluded.message_count""",
            (chat_id, chat_type, dname, len(participant_ids), first_iso, last_iso, msg_count or 0),
        )

        # Insert handles + chat_participants
        for raw in participant_ids:
            ht, norm = detect_handle_type(raw)
            handle_id = make_handle_id(ht, "imessage", norm)
            upsert_handle(conn, handle_id, ht, "imessage", norm)
            conn.execute(
                "INSERT OR IGNORE INTO chat_participants (chat_id, handle_id) VALUES (?, ?)",
                (chat_id, handle_id),
            )
        chat_count += 1
    conn.commit()
    print(f"[tier0-imessage] chat rows upserted: {chat_count:,}")

    # ─── Pass 2: Messages within window ──────────────────────────────────────
    # We pull all in-window messages with their chat_id (via chat_message_join)
    # and the sender handle (NULL for outbound = is_from_me=1)
    print("[tier0-imessage] pass 2: messages ...")
    t0 = time.time()
    cursor = src.execute(
        """SELECT m.ROWID, c.guid, c.chat_identifier, h.id AS sender,
                  m.text, m.attributedBody, m.is_from_me, m.date,
                  m.cache_has_attachments
           FROM message m
           JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
           JOIN chat c ON c.ROWID = cmj.chat_id
           LEFT JOIN handle h ON h.ROWID = m.handle_id
           WHERE datetime(m.date/1000000000 + 978307200, 'unixepoch', 'localtime') >= ?""",
        (since_iso,),
    )

    n = 0
    n_decoded = 0
    n_text = 0
    n_empty = 0
    batch = []
    for rid, c_guid, c_ident, sender, text, attr, is_from_me, apple_date, has_attach in cursor:
        chat_id = f"imessage:{c_guid or c_ident}"
        date_iso = apple_ns_to_iso(apple_date)
        if date_iso is None:
            continue
        # Body extraction
        body = text
        if not body and attr:
            body = decode_attributed_body(attr)
            if body:
                n_decoded += 1
        elif body:
            n_text += 1
        if not body:
            n_empty += 1
        # Sender handle (None for outbound)
        sender_handle_id = None
        if sender:
            ht, norm = detect_handle_type(sender)
            sender_handle_id = make_handle_id(ht, "imessage", norm)
            # Already upserted in pass 1, but be safe
            upsert_handle(conn, sender_handle_id, ht, "imessage", norm)
        message_id = f"imessage:{rid}"
        msgtype = "image" if has_attach else "text"
        batch.append((
            message_id, chat_id, sender_handle_id, date_iso, body,
            int(bool(is_from_me)), int(bool(has_attach)), msgtype,
        ))
        n += 1
        if len(batch) >= 2000:
            conn.executemany(
                """INSERT INTO messages (message_id, chat_id, sender_handle_id, date, text,
                                          is_from_me, has_attachments, msgtype)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(message_id) DO NOTHING""",
                batch,
            )
            conn.commit()
            batch = []
            if n % 50000 == 0:
                print(f"    [imsg] {n:,} messages processed ({time.time()-t0:.0f}s)")
    if batch:
        conn.executemany(
            """INSERT INTO messages (message_id, chat_id, sender_handle_id, date, text,
                                      is_from_me, has_attachments, msgtype)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(message_id) DO NOTHING""",
            batch,
        )
        conn.commit()

    summary = {
        "chats": chat_count,
        "messages_total": n,
        "messages_with_text_column": n_text,
        "messages_decoded_from_attributedBody": n_decoded,
        "messages_empty": n_empty,
        "wall_seconds": round(time.time() - t0),
    }
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--since", default=None,
                    help="ISO date YYYY-MM-DD; default = today - config.MESSAGE_HISTORY_YEARS")
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier0-imessage] starting at {started}")
    conn = open_db(Path(args.db))
    try:
        summary = import_imessage(conn, since_iso=args.since)
        for k, v in summary.items():
            print(f"          {k:36s} {v:>10}")
        completed = now_iso()
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('comms-0a', ?, ?, ?, ?)""",
            (started, completed, "iMessage chat.db", str(summary)),
        )
        conn.commit()
        print(f"[tier0-imessage] done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

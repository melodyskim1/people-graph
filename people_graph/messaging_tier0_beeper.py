"""Tier 0: import Beeper messages into people-graph SQLite.

Reads two source DBs:
  - ~/Library/Application Support/BeeperTexts/index.db (metadata: rooms, mx_room_messages)
  - ~/Library/Application Support/BeeperTexts/account.db (Matrix events: bodies)

Filters to local-* networks (Instagram, WhatsApp, Telegram, Twitter, LinkedIn) and
the last config.MESSAGE_HISTORY_YEARS years. Server-bridged ghost rooms (no
`local-` prefix) are ignored.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

from people_graph.config import BEEPER_SELF_PATTERNS, DB_PATH
from people_graph.lib import (
    BEEPER_ACCOUNT_DB,
    BEEPER_INDEX_DB,
    BEEPER_LOCAL_BRIDGES,
    history_cutoff_iso,
    make_handle_id,
    matrix_ms_to_iso,
    now_iso,
    open_db,
    open_readonly,
    upsert_handle,
)


def parse_account_to_network(account_id: str) -> str | None:
    """`local-instagram_ba_W8x...` → `beeper-instagram`. Returns None if not a local bridge."""
    if not account_id or not account_id.startswith("local-"):
        return None
    # `local-XXX_ba_*` → XXX
    m = re.match(r"local-([^_]+)_", account_id)
    if not m:
        return None
    network = m.group(1)
    if network not in BEEPER_LOCAL_BRIDGES:
        return None
    return f"beeper-{network}"


def _is_self_sender(sender: str | None) -> bool:
    """True if `sender` matches any of the configured beeper-self patterns."""
    if not sender:
        return False
    for pat in BEEPER_SELF_PATTERNS:
        if pat.search(sender):
            return True
    return False


def import_beeper(conn, since_iso: str | None = None) -> dict:
    if since_iso is None:
        since_iso = history_cutoff_iso()
    cutoff_ms = int(time.mktime(time.strptime(since_iso, "%Y-%m-%d")) * 1000)
    print(f"[tier0-beeper] cutoff: {since_iso}")

    idx = open_readonly(BEEPER_INDEX_DB)
    acct = open_readonly(BEEPER_ACCOUNT_DB)

    # Map roomID → (network, threadJSON)
    print("[tier0-beeper] enumerating local-* threads ...")
    room_to_network = {}
    room_meta = {}
    for tid, accountID, thread_json in idx.execute(
        "SELECT threadID, accountID, thread FROM threads WHERE accountID LIKE 'local-%'"
    ):
        net = parse_account_to_network(accountID)
        if not net:
            continue
        room_to_network[tid] = net
        try:
            meta = json.loads(thread_json) if thread_json else {}
        except Exception:
            meta = {}
        room_meta[tid] = meta
    print(f"[tier0-beeper] local-bridge rooms: {len(room_to_network):,}")

    # Build per-room aggregates from mx_room_messages within cutoff
    print("[tier0-beeper] aggregating per-room metrics from mx_room_messages ...")
    chat_first = defaultdict(lambda: 10**18)
    chat_last = defaultdict(int)
    chat_count = defaultdict(int)
    msg_meta = []
    for room_id, event_id, sender, ts, mtype in idx.execute(
        """SELECT roomID, eventID, senderContactID, timestamp, type FROM mx_room_messages
           WHERE type IN ('TEXT','REPLY','IMAGE','VIDEO','FILE','NOTICE','AUDIO')"""
    ):
        if room_id not in room_to_network:
            continue
        if ts < cutoff_ms:
            continue
        chat_first[room_id] = min(chat_first[room_id], ts)
        chat_last[room_id] = max(chat_last[room_id], ts)
        chat_count[room_id] += 1
        msg_meta.append((room_id, event_id, sender, ts, mtype))
    print(f"[tier0-beeper] in-window message metadata rows: {len(msg_meta):,}")

    # Load matching bodies from account.db local_events into a dict by event_id
    print("[tier0-beeper] loading bodies from account.db local_events ...")
    rooms_in_use = set(chat_count.keys())
    bodies = {}     # event_id -> (text, msgtype)
    senders_by_event = {}
    for room_id, event_id, sender, content, evtype in acct.execute(
        """SELECT room_id, event_id, sender, content, type FROM local_events
           WHERE type = 'm.room.message'"""
    ):
        if room_id not in rooms_in_use:
            continue
        try:
            txt = content.decode("utf-8") if isinstance(content, (bytes, bytearray)) else str(content)
            j = json.loads(txt)
        except Exception:
            continue
        body = j.get("body", "") or ""
        msgtype = (j.get("msgtype") or "").replace("m.", "")
        bodies[event_id] = (body, msgtype, sender)
    print(f"[tier0-beeper] bodies decoded from account.db: {len(bodies):,}")

    # Insert chats
    print("[tier0-beeper] writing chat rows ...")
    n_chats = 0
    for room_id, network in room_to_network.items():
        if chat_count[room_id] == 0:
            continue
        meta = room_meta.get(room_id, {})
        # Type & participant_count from thread JSON, fallback to mx_room_state if needed
        chat_type = "group" if meta.get("type") == "group" else "single"
        title = meta.get("title") or meta.get("name") or None
        # Participant count from thread JSON's `participants.items`
        pcount = 0
        parts = meta.get("participants") or {}
        if isinstance(parts, dict) and parts.get("items"):
            pcount = len(parts["items"])
        chat_id = f"beeper:{room_id}"
        conn.execute(
            """INSERT INTO chats (chat_id, source, network, chat_type, name,
                                  participant_count, first_message_date, last_message_date, message_count)
               VALUES (?, 'beeper', ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 chat_type=excluded.chat_type, name=excluded.name,
                 participant_count=excluded.participant_count,
                 first_message_date=excluded.first_message_date,
                 last_message_date=excluded.last_message_date,
                 message_count=excluded.message_count""",
            (chat_id, network, chat_type, title, pcount,
             matrix_ms_to_iso(chat_first[room_id]),
             matrix_ms_to_iso(chat_last[room_id]),
             chat_count[room_id]),
        )
        # Participants from thread JSON items
        if isinstance(parts, dict) and parts.get("items"):
            for item in parts["items"]:
                handle_raw = item.get("id") or item.get("contactID") or ""
                if not handle_raw:
                    continue
                display = item.get("fullName") or item.get("username") or None
                handle_id = make_handle_id("matrix", network, handle_raw)
                upsert_handle(conn, handle_id, "matrix", network, handle_raw, display_name=display)
                conn.execute(
                    "INSERT OR IGNORE INTO chat_participants (chat_id, handle_id) VALUES (?, ?)",
                    (chat_id, handle_id),
                )
        n_chats += 1
    conn.commit()
    print(f"[tier0-beeper] chat rows written: {n_chats:,}")

    # Insert messages
    print("[tier0-beeper] writing message rows ...")
    batch = []
    n_msg = 0
    n_with_body = 0
    n_empty = 0
    for room_id, event_id, sender, ts, mtype in msg_meta:
        network = room_to_network[room_id]
        chat_id = f"beeper:{room_id}"
        body_tuple = bodies.get(event_id)
        if body_tuple:
            body, msgtype, body_sender = body_tuple
            n_with_body += 1
            sender = sender or body_sender
        else:
            body, msgtype = None, mtype.lower()
            n_empty += 1
        # Sender handle
        sender_handle_id = None
        is_from_me = 0
        if sender:
            if _is_self_sender(sender):
                is_from_me = 1
            sender_handle_id = make_handle_id("matrix", network, sender)
            # Don't upsert here — would slow loop. Insert in bulk later.
        date_iso = matrix_ms_to_iso(ts)
        message_id = f"beeper:{event_id}"
        msgtype_clean = msgtype if msgtype in ("text", "image", "video", "file", "notice", "audio") else "text"
        batch.append((message_id, chat_id, sender_handle_id, date_iso, body,
                      is_from_me, 0, msgtype_clean))
        n_msg += 1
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
    if batch:
        conn.executemany(
            """INSERT INTO messages (message_id, chat_id, sender_handle_id, date, text,
                                      is_from_me, has_attachments, msgtype)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(message_id) DO NOTHING""",
            batch,
        )
        conn.commit()

    # Backfill sender handles for any sender_handle_ids referenced by messages
    # but not yet in handles (cheap one-time pass)
    print("[tier0-beeper] backfilling sender handles ...")
    sender_rows = conn.execute(
        """SELECT DISTINCT m.sender_handle_id, c.network
           FROM messages m JOIN chats c ON c.chat_id = m.chat_id
           WHERE m.sender_handle_id IS NOT NULL"""
    ).fetchall()
    for handle_id, network in sender_rows:
        # Parse raw value out of handle_id format "{network}:{raw}"
        if ":" in handle_id:
            _, raw = handle_id.split(":", 1)
        else:
            raw = handle_id
        upsert_handle(conn, handle_id, "matrix", network, raw)
    conn.commit()

    return {
        "rooms": len(room_to_network),
        "chats_written": n_chats,
        "messages_total": n_msg,
        "messages_with_body": n_with_body,
        "messages_empty": n_empty,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--since", default=None,
                    help="ISO date YYYY-MM-DD; default = today - config.MESSAGE_HISTORY_YEARS")
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier0-beeper] starting at {started}")
    conn = open_db(Path(args.db))
    try:
        summary = import_beeper(conn, since_iso=args.since)
        for k, v in summary.items():
            print(f"          {k:36s} {v:>10}")
        completed = now_iso()
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('comms-0b', ?, ?, ?, ?)""",
            (started, completed, "Beeper index.db + account.db", str(summary)),
        )
        conn.commit()
        print(f"[tier0-beeper] done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

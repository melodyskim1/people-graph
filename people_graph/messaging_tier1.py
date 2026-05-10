"""Tier 1: person resolution across email + iMessage + Beeper handles.

Reads macOS Contacts.app database for phone/email → name lookup.
Cross-links iMessage / Beeper handles to existing email-derived `people`
where possible; creates new persons for unresolved handles.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from people_graph.config import DB_PATH
from people_graph.lib import HOME, now_iso, open_db, open_readonly, slugify


def normalize_phone(raw: str) -> str:
    """Strip non-digit chars, keep leading +."""
    raw = (raw or "").strip()
    digits = re.sub(r"[^\d+]", "", raw)
    return digits


def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower()


def load_contacts() -> dict[str, str]:
    """Read both AddressBook source DBs; return {handle_id → full_name}."""
    address_book_dir = HOME / "Library" / "Application Support" / "AddressBook" / "Sources"
    handle_to_name: dict[str, str] = {}
    for src_dir in address_book_dir.iterdir():
        db = src_dir / "AddressBook-v22.abcddb"
        if not db.exists():
            continue
        try:
            conn = open_readonly(db)
        except Exception as e:
            print(f"[tier1] could not open contacts db {db}: {e}", file=sys.stderr)
            continue
        # Pull people + phone numbers
        for fn, ln, nick, phone in conn.execute(
            """SELECT r.ZFIRSTNAME, r.ZLASTNAME, r.ZNICKNAME, p.ZFULLNUMBER
               FROM ZABCDRECORD r JOIN ZABCDPHONENUMBER p ON p.ZOWNER = r.Z_PK
               WHERE p.ZFULLNUMBER IS NOT NULL"""
        ):
            full_name = " ".join(p for p in (fn, ln) if p) or nick or "Unknown"
            phone_norm = normalize_phone(phone)
            if phone_norm:
                handle_to_name[f"phone:{phone_norm}"] = full_name
        # Pull people + email addresses
        for fn, ln, nick, em in conn.execute(
            """SELECT r.ZFIRSTNAME, r.ZLASTNAME, r.ZNICKNAME, e.ZADDRESS
               FROM ZABCDRECORD r JOIN ZABCDEMAILADDRESS e ON e.ZOWNER = r.Z_PK
               WHERE e.ZADDRESS IS NOT NULL"""
        ):
            full_name = " ".join(p for p in (fn, ln) if p) or nick or "Unknown"
            em_norm = normalize_email(em)
            if em_norm:
                handle_to_name[f"email:{em_norm}"] = full_name
        conn.close()
    return handle_to_name


def resolve_handles(conn, contacts: dict[str, str]) -> dict:
    """For each handle without a person_id, try to assign one.

    Resolution order:
      1. Email handle → existing `correspondents.person_id` (exact email match)
      2. Phone handle → contacts lookup → search existing `people.canonical_name`
      3. Otherwise → create new person from contact name (or fallback to handle local-part)
    """
    counts = defaultdict(int)
    handles = conn.execute(
        "SELECT handle_id, handle_type, network, raw_value, display_name, person_id FROM handles WHERE person_id IS NULL"
    ).fetchall()
    print(f"[tier1] handles to resolve: {len(handles):,}")

    # Build a lookup: existing canonical_name -> person_id
    name_to_pid: dict[str, str] = {}
    for pid, name in conn.execute("SELECT person_id, canonical_name FROM people"):
        if name:
            name_to_pid[slugify(name)] = pid

    new_persons = []

    for handle_id, htype, network, raw, display_name, _ in handles:
        # Strategy 1: Email match against existing correspondents
        if htype == "email":
            row = conn.execute(
                "SELECT person_id FROM correspondents WHERE email = ?", (raw,)
            ).fetchone()
            if row and row[0]:
                conn.execute(
                    "UPDATE handles SET person_id = ? WHERE handle_id = ?",
                    (row[0], handle_id),
                )
                counts["email_to_existing_correspondent"] += 1
                continue

        # Strategy 2: Lookup contacts for a name
        contact_name = contacts.get(handle_id)
        if not contact_name and htype == "phone":
            # Try variant: with/without country code prefix
            digits = raw.lstrip("+")
            for variant in (
                f"phone:+{digits}",
                f"phone:+1{digits}" if not digits.startswith("1") else None,
                f"phone:{digits[-10:]}" if len(digits) >= 10 else None,
            ):
                if variant and variant in contacts:
                    contact_name = contacts[variant]
                    break

        # Strategy 3: existing person with matching name?
        if contact_name:
            pid_guess = slugify(contact_name)
            if pid_guess in name_to_pid:
                conn.execute(
                    "UPDATE handles SET person_id = ?, display_name = COALESCE(display_name, ?) WHERE handle_id = ?",
                    (name_to_pid[pid_guess], contact_name, handle_id),
                )
                counts["contacts_match_to_existing_person"] += 1
                continue

            # Strategy 4: create new person from contact name
            new_pid = pid_guess
            base = new_pid; n = 2
            while new_pid in name_to_pid:
                new_pid = f"{base}-{n}"; n += 1
            new_persons.append((new_pid, contact_name, raw, json.dumps([raw])))
            name_to_pid[new_pid] = new_pid
            conn.execute(
                "UPDATE handles SET person_id = ?, display_name = COALESCE(display_name, ?) WHERE handle_id = ?",
                (new_pid, contact_name, handle_id),
            )
            counts["new_person_from_contacts"] += 1
            continue

        # Strategy 5: nothing matches — create a stub person from raw handle
        if htype == "email":
            local = raw.split("@")[0]
        elif htype == "phone":
            local = raw.lstrip("+")
        else:
            local = raw.split("@")[0] if "@" in raw else raw
        local = local[:30]
        new_pid = slugify(local) or "unknown"
        base = new_pid; n = 2
        while new_pid in name_to_pid:
            new_pid = f"{base}-{n}"; n += 1
        new_persons.append((new_pid, display_name or local, raw, json.dumps([raw])))
        name_to_pid[new_pid] = new_pid
        conn.execute(
            "UPDATE handles SET person_id = ? WHERE handle_id = ?",
            (new_pid, handle_id),
        )
        counts["stub_from_handle"] += 1

    # Insert new people
    now = now_iso()
    for pid, name, raw, all_emails in new_persons:
        conn.execute(
            """INSERT INTO people (person_id, canonical_name, primary_email, all_emails, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(person_id) DO NOTHING""",
            (pid, name, raw if "@" in raw else None, all_emails, now, now),
        )
    conn.commit()
    counts["new_people_inserted"] = len(new_persons)
    return dict(counts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier1] starting at {started}")
    print("[tier1] loading macOS Contacts ...")
    contacts = load_contacts()
    print(f"[tier1] contact handles loaded: {len(contacts):,}")

    conn = open_db(Path(args.db))
    try:
        summary = resolve_handles(conn, contacts)
        for k, v in summary.items():
            print(f"          {k:36s} {v:>10}")
        completed = now_iso()
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('comms-1', ?, ?, ?, ?)""",
            (started, completed, f"contacts={len(contacts)}", str(summary)),
        )
        conn.commit()
        print(f"[tier1] done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

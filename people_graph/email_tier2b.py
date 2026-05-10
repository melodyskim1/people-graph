"""Tier 2b: body enrichment + per-person Obsidian file generation.

Steps (per spec §4 Tier 2b):
  1. For each directory person, pick ~10-30 high-signal threads.
  2. Fetch their bodies via Gmail API (format=full, text/plain parts).
  3. Prepare per-person prompt files for Claude (in this Code session).
  4. Run intro extraction on flagged candidate threads.
  5. Run life-event confirmation on subject-regex hits with body data.
  6. Ingest responses → write Obsidian person/event/cohort files.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import json
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

from people_graph import config
from people_graph.config import (
    DB_PATH,
    EVENTS_DIR,
    GROUPS_DIR,
    PEOPLE_DIR,
    PROTECTED_PERSON_IDS,
    USER_NAME,
)
from people_graph.lib import (
    PIPELINE_LOG_MD,
    gmail_service,
    now_iso,
    open_db,
)
from people_graph.llm import (
    list_pending,
    read_response,
    write_prompt,
)
from people_graph.email_tier1 import _with_backoff, internal_date_to_isodate, get_header


# ─── Step 1: select high-signal threads per person ──────────────────────────────

def select_threads_for_person(conn, person_id: str, max_threads: int = 25) -> list[str]:
    """Pick ~10-25 high-signal threads for body fetching."""
    # All emails for this person
    rows = conn.execute(
        "SELECT email FROM correspondents WHERE person_id=?", (person_id,)
    ).fetchall()
    if not rows:
        return []
    emails = [r[0] for r in rows]
    placeholders = ",".join(["?"] * len(emails))

    selected: dict[str, dict] = {}

    # 1a) All threads with life-event subject hits where this person is involved.
    le_rows = conn.execute(
        f"""SELECT DISTINCT t.thread_id, t.date, t.subject, t.from_email, t.participant_count
            FROM threads t
            JOIN life_events le ON le.thread_id = t.thread_id
            WHERE t.from_email IN ({placeholders})""",
        emails,
    ).fetchall()
    for tid, d, subj, fr, pc in le_rows:
        selected[tid] = {"reason": "life_event", "date": d, "subject": subj, "pc": pc}

    # 1b) First + last contact thread (by date) involving the person
    fc_rows = conn.execute(
        f"""SELECT thread_id, date, subject, from_email, participant_count
            FROM threads WHERE from_email IN ({placeholders})
            ORDER BY date ASC LIMIT 1""",
        emails,
    ).fetchall()
    lc_rows = conn.execute(
        f"""SELECT thread_id, date, subject, from_email, participant_count
            FROM threads WHERE from_email IN ({placeholders})
            ORDER BY date DESC LIMIT 1""",
        emails,
    ).fetchall()
    for tag, rs in (("first_contact", fc_rows), ("last_contact", lc_rows)):
        for tid, d, subj, fr, pc in rs:
            if tid not in selected:
                selected[tid] = {"reason": tag, "date": d, "subject": subj, "pc": pc}

    # 1c) Threads with 3+ participants (intro / event candidates)
    grp_rows = conn.execute(
        f"""SELECT thread_id, date, subject, from_email, participant_count
            FROM threads WHERE from_email IN ({placeholders})
              AND participant_count >= 3
            ORDER BY date DESC LIMIT 5""",
        emails,
    ).fetchall()
    for tid, d, subj, fr, pc in grp_rows:
        if tid not in selected:
            selected[tid] = {"reason": "group_thread", "date": d, "subject": subj, "pc": pc}

    # 1d) Top by date span (longest "active" relationships) — pick 5 spread across years
    all_rows = conn.execute(
        f"""SELECT thread_id, date, subject, from_email, participant_count
            FROM threads WHERE from_email IN ({placeholders})
            ORDER BY date""",
        emails,
    ).fetchall()
    # Year-stratified sample
    by_year = defaultdict(list)
    for tid, d, subj, fr, pc in all_rows:
        if d:
            by_year[d[:4]].append((tid, d, subj, pc))
    for yr, lst in by_year.items():
        # pick the middle item from each year
        if len(selected) >= max_threads:
            break
        item = lst[len(lst)//2]
        tid, d, subj, pc = item
        if tid not in selected:
            selected[tid] = {"reason": f"year_{yr}", "date": d, "subject": subj, "pc": pc}

    # Trim to max_threads, prioritizing life_event > first_contact/last_contact > group > year
    priority = {"life_event": 0, "first_contact": 1, "last_contact": 1, "group_thread": 2}
    items = sorted(
        selected.items(),
        key=lambda kv: (priority.get(kv[1]["reason"], 5), kv[1].get("date") or ""),
    )
    return [tid for tid, _ in items[:max_threads]]


# ─── Step 2: fetch bodies ───────────────────────────────────────────────────────

def _decode_part(part: dict) -> str:
    """Recursively pull text/plain content out of a Gmail message payload part."""
    out = []
    mime = part.get("mimeType", "")
    body = part.get("body") or {}
    data = body.get("data")
    if mime.startswith("text/plain") and data:
        try:
            out.append(base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace"))
        except Exception:
            pass
    elif mime.startswith("text/html") and data and not out:
        try:
            html = base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
            text = re.sub(r"<[^>]+>", " ", html)
            text = html_lib.unescape(text)
            text = re.sub(r"\s+", " ", text)
            out.append(text)
        except Exception:
            pass
    for sub in part.get("parts", []) or []:
        out.append(_decode_part(sub))
    return "\n".join(s for s in out if s)


def fetch_message_full(svc_factory, mid: str) -> str | None:
    """Get the text/plain (fallback HTML) body of one message."""
    svc = svc_factory()
    try:
        m = _with_backoff(lambda: svc.users().messages().get(
            userId="me", id=mid, format="full"
        ).execute())
    except Exception as e:
        print(f"    [warn] body fetch failed for {mid}: {e}", file=sys.stderr)
        return None
    payload = m.get("payload") or {}
    text = _decode_part(payload).strip()
    # Trim quoted reply chains aggressively for token economy.
    text = re.sub(r"\nOn .{0,80} wrote:\n.*", "\n", text, flags=re.DOTALL)
    text = re.sub(r"\n>+ .*\n", "\n", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text[:6000]  # cap per-message body to ~6k chars


def fetch_bodies_for_threads(svc_factory, conn, thread_ids: list[str], workers: int = 4):
    """For each thread, fetch ONE representative message body (the first one).
    Threads are stored in `threads` table; we update body_text + has_body."""
    local = threading.local()

    def get_svc():
        if not hasattr(local, "svc"):
            local.svc = svc_factory()
        return local.svc

    # Find a representative message ID per thread (use threads.get for thread → first message ID).
    def get_thread_first_msg(tid):
        try:
            t = _with_backoff(lambda: get_svc().users().threads().get(
                userId="me", id=tid, format="metadata"
            ).execute())
            msgs = t.get("messages") or []
            if not msgs:
                return None
            return msgs[0].get("id")
        except Exception as e:
            print(f"    [warn] thread.get failed for {tid}: {e}", file=sys.stderr)
            return None

    print(f"    [bodies] fetching bodies for {len(thread_ids):,} threads ...")
    n_done = 0
    n_filled = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Phase A: get first message id for each thread
        first_msg_ids = {}
        for tid, mid in zip(thread_ids, pool.map(get_thread_first_msg, thread_ids)):
            if mid:
                first_msg_ids[tid] = mid
            n_done += 1
            if n_done % 200 == 0:
                print(f"    [bodies] thread→msg {n_done}/{len(thread_ids)}")

        # Phase B: fetch bodies in parallel
        def body(tid_mid):
            tid, mid = tid_mid
            return tid, fetch_message_full(get_svc, mid)
        n_done = 0
        for tid, text in pool.map(body, first_msg_ids.items()):
            n_done += 1
            if text:
                conn.execute(
                    "UPDATE threads SET body_text=?, has_body=1, source='tier_2b_body' WHERE thread_id=?",
                    (text, tid),
                )
                n_filled += 1
            if n_done % 200 == 0:
                conn.commit()
                print(f"    [bodies] body fetch {n_done}/{len(first_msg_ids)}")
    conn.commit()
    return n_filled


# ─── Step 3: per-person prompt prep ─────────────────────────────────────────────

PERSON_FILE_INSTRUCTIONS = """You are generating an Obsidian person file for {USER_NAME}'s vault, derived from
their email archive. You have: structured metrics, subject lines, and body excerpts from a
selected subset of meaningful threads.

# Critical constraints

- Ground every claim in the data. Don't invent.
- Mark uncertainty explicitly. "Likely worked at Stripe 2015-2018 based on email domain" not "Worked at Stripe."
- Be terse. Reference file, not tribute. Wikipedia-stub voice.
- If a section has no data, omit it — don't write "N/A" or fluff.
- PII handling:
  - Contact info (phone, address, employer): liberal — extract if useful for relationship memory
  - Health/medical: conservative — note dates and vague topic ("recovery period spring 2019") not diagnostic detail
  - Third-party PII (people mentioned by this person who aren't {USER_NAME}): conservative — note relationships, not specifics
  - Confidential threads: skip entirely

# Output format — respond with a JSON object:

{{
  "frontmatter": {{
    "name": "...",
    "person_id": "...",
    "emails": ["..."],
    "phone": "... (omit if unknown)",
    "address": "... (omit if unknown)",
    "employer_current": "...",
    "employer_history": ["@stripe.com 2015-2018 (likely Stripe)"],
    "birthday": "MM-DD if inferred",
    "first_contact": "YYYY-MM-DD",
    "last_contact": "YYYY-MM-DD",
    "days_since_contact": 0,
    "inbound_count": 0,
    "outbound_count": 0,
    "reply_rate": 0.0,
    "relationship_tier": "active|dormant|one-time|uncertain",
    "introduced_by": "[[Name]] (omit if unknown)",
    "introduced_to": ["[[Name]]"],
    "cohorts": ["[[Cohort Name]]"],
    "events": ["[[Event Name]]"],
    "tags": ["person/active", "person/professional"]
  }},
  "body_markdown": "..."   // markdown body (without frontmatter), starting with `# Name`
}}

The body_markdown should follow this template (omit sections with no data):

# [Name]

## Summary
[1-3 sentences. Who this person is to {USER_NAME}. Honest about uncertainty.]

## Relationship arc
[2-5 sentences on temporal shape: when started, bursts, gaps, current state.]

## Likely employer history
[Bullet list. Only if domain shifts suggest job changes.]

## Life events
[Chronological. Subject + date + LLM-confirmed detail if available.]

## Notable threads
[3-7 high-signal threads. Date + brief description.]

## Cadence pattern
[One-line description of rhythm.]

## Intro graph
[If they introduced {USER_NAME} to anyone or vice versa.]

## Open questions
[Bullet list of uncertainties for {USER_NAME} to confirm.]

## Notes
[Any LLM-extracted color from bodies that doesn't fit elsewhere. Conservative on PII.]
""".format(USER_NAME=USER_NAME)


def prepare_person_prompts(conn, only_person: str | None = None) -> int:
    """Write one prompt JSON per directory person."""
    where = "tier='directory' AND person_id IS NOT NULL"
    params = []
    if only_person:
        where += " AND person_id = ?"
        params.append(only_person)
    correspondent_rows = conn.execute(
        f"""SELECT person_id, GROUP_CONCAT(email, '|'), MAX(canonical_name)
            FROM correspondents c LEFT JOIN people p USING (person_id)
            WHERE {where}
            GROUP BY person_id""",
        params,
    ).fetchall()

    written = 0
    for person_id, emails_pipe, canonical_name in correspondent_rows:
        if not person_id or person_id in PROTECTED_PERSON_IDS:
            continue
        emails = (emails_pipe or "").split("|")

        # Aggregate metrics
        agg = conn.execute(
            f"""SELECT SUM(inbound_count), SUM(outbound_count),
                       MIN(inbound_oldest), MAX(inbound_newest),
                       MIN(outbound_oldest), MAX(outbound_newest),
                       MIN(reply_rate), MAX(reply_rate),
                       MIN(days_since_contact), MAX(relationship_tier)
                FROM correspondents WHERE person_id = ?""",
            (person_id,),
        ).fetchone()
        ic, oc, io, in_, oo, on, rr_min, rr_max, dsc, rt = agg

        # Sample subjects across all emails for this person
        subj_rows = conn.execute(
            f"""SELECT sample_subjects FROM correspondents WHERE person_id = ?""",
            (person_id,),
        ).fetchall()
        all_subjects = []
        for (sj,) in subj_rows:
            try:
                all_subjects.extend(json.loads(sj or "[]")[:5])
            except Exception:
                pass

        # Life events for this person
        le_rows = conn.execute(
            """SELECT date, event_type, subject, confidence FROM life_events WHERE person_id = ?
               ORDER BY date""",
            (person_id,),
        ).fetchall()
        life_events = [
            {"date": d, "type": et, "subject": s, "confidence": c}
            for d, et, s, c in le_rows
        ]

        # Cohort/event memberships
        cohorts = [r[0] for r in conn.execute(
            "SELECT c.name FROM cohorts c JOIN cohort_members m USING(cohort_id) WHERE m.person_id=?",
            (person_id,),
        ).fetchall()]
        events = [r[0] for r in conn.execute(
            "SELECT e.name FROM events e JOIN event_attendees a USING(event_id) WHERE a.person_id=?",
            (person_id,),
        ).fetchall()]

        # Body excerpts from selected threads (already fetched in step 2)
        body_rows = conn.execute(
            f"""SELECT thread_id, date, subject, body_text FROM threads
                WHERE has_body = 1 AND from_email IN ({','.join(['?']*len(emails))})
                ORDER BY date""",
            emails,
        ).fetchall()
        thread_excerpts = [
            {"thread_id": tid, "date": d, "subject": s, "body": (b or "")[:3000]}
            for tid, d, s, b in body_rows[:25]
        ]

        record = {
            "person_id": person_id,
            "canonical_name": canonical_name,
            "emails": emails,
            "metrics": {
                "inbound_count": ic, "outbound_count": oc,
                "inbound_oldest": io, "inbound_newest": in_,
                "outbound_oldest": oo, "outbound_newest": on,
                "reply_rate": rr_max,
                "days_since_contact": dsc,
                "relationship_tier": rt,
            },
            "sample_subjects": all_subjects[:30],
            "life_events": life_events,
            "cohort_memberships": cohorts,
            "event_memberships": events,
            "thread_excerpts": thread_excerpts,
        }

        write_prompt("tier2b-person", person_id, {
            "stage": "tier2b_person_file",
            "batch_id": person_id,
            "instructions": PERSON_FILE_INSTRUCTIONS,
            "data": record,
        })
        written += 1
    return written


def ingest_person_responses(conn) -> dict:
    """Read per-person response JSON, write Obsidian .md files + update people table."""
    PEOPLE_DIR.mkdir(parents=True, exist_ok=True)
    pending = list_pending("tier2b-person")
    written = 0
    skipped = 0
    missing = 0
    now = now_iso()
    for prompt_path in pending:
        resp = read_response(prompt_path)
        if resp is None:
            missing += 1
            continue
        person_id = prompt_path.stem.replace("tier2b-person-", "").replace(".prompt", "")
        if person_id in PROTECTED_PERSON_IDS:
            skipped += 1
            continue
        result = resp.get("result") or resp
        fm = result.get("frontmatter") or {}
        body = result.get("body_markdown") or ""
        # Compose YAML frontmatter
        out = ["---"]
        for k, v in fm.items():
            if v in (None, "", []):
                continue
            if isinstance(v, list):
                out.append(f"{k}:")
                for item in v:
                    out.append(f"  - {json.dumps(item) if not isinstance(item, str) else item}")
            else:
                out.append(f"{k}: {json.dumps(v) if not isinstance(v, str) else v}")
        out.append("---")
        out.append("")
        out.append(body.strip())
        slug = re.sub(r"[^a-z0-9-]+", "-", person_id.lower()).strip("-")
        out_path = PEOPLE_DIR / f"{slug}.md"
        out_path.write_text("\n".join(out) + "\n")
        conn.execute(
            "UPDATE people SET obsidian_filename=?, updated_at=? WHERE person_id=?",
            (out_path.name, now, person_id),
        )
        written += 1
    conn.commit()
    return {"person_files_written": written, "skipped_existing": skipped, "missing_responses": missing}


# ─── Main ───────────────────────────────────────────────────────────────────────

def write_pipeline_log(summary: dict):
    PIPELINE_LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    line = f"\n## Tier 2b — {summary['completed_at']}\n\n```json\n{json.dumps(summary, indent=2, default=str)}\n```\n"
    with PIPELINE_LOG_MD.open("a") as f:
        f.write(line)


def main():
    ap = argparse.ArgumentParser(description="Tier 2b: body fetch + per-person Obsidian files.")
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--phase", choices=["select", "fetch_bodies", "prepare", "ingest"], required=True,
                    help="select: pick threads; fetch_bodies: get bodies; prepare: write prompts; ingest: write .md files")
    ap.add_argument("--person", default=None, help="Limit to one person_id (debug)")
    ap.add_argument("--max-per-person", type=int, default=20)
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier-2b] phase={args.phase} starting at {started}")
    conn = open_db(Path(args.db))
    summary = {"started_at": started, "phase": args.phase}

    try:
        if args.phase == "select":
            people = [r[0] for r in conn.execute(
                "SELECT DISTINCT person_id FROM correspondents WHERE tier='directory' AND person_id IS NOT NULL"
            ).fetchall()]
            if args.person:
                people = [args.person]
            print(f"[tier-2b] picking threads for {len(people):,} people ...")
            all_tids = set()
            person_threads = {}
            for pid in people:
                tids = select_threads_for_person(conn, pid, max_threads=args.max_per_person)
                person_threads[pid] = tids
                all_tids.update(tids)
            sel_path = Path(args.db).parent / "tier2b_selected_threads.json"
            sel_path.write_text(json.dumps({"thread_ids": sorted(all_tids), "per_person": person_threads}))
            print(f"[tier-2b] selected {len(all_tids):,} unique threads → {sel_path}")
            summary["unique_threads"] = len(all_tids)
            summary["people"] = len(people)

        elif args.phase == "fetch_bodies":
            sel_path = Path(args.db).parent / "tier2b_selected_threads.json"
            sel = json.loads(sel_path.read_text())
            tids = sel["thread_ids"]
            n = fetch_bodies_for_threads(gmail_service, conn, tids, workers=4)
            summary["bodies_fetched"] = n

        elif args.phase == "prepare":
            n = prepare_person_prompts(conn, only_person=args.person)
            summary["prompts_written"] = n
            print(f"[tier-2b] {n} per-person prompts written")

        elif args.phase == "ingest":
            r = ingest_person_responses(conn)
            for k, v in r.items():
                print(f"          {k:30s} {v}")
            summary.update(r)

        completed = now_iso()
        summary["completed_at"] = completed
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('2b', ?, ?, ?, ?)""",
            (started, completed, json.dumps({"phase": args.phase}), json.dumps(summary, default=str)),
        )
        conn.commit()
        write_pipeline_log(summary)
        print(f"[tier-2b] phase {args.phase} done.")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

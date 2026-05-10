"""Tier 1: bidirectional metadata + recency completion.

Steps (per spec §4):
  1. Pull all sent mail (Gmail API metadata).
  2. Update correspondents.outbound_count / outbound_oldest / outbound_newest.
  3. Fetch newest inbound date per human.
  4. Compute reply_rate, relationship_days, days_since_contact.
  5. Assign relationship_tier and directory/archive tier.
  6. Subject-regex life events.
  7. Birthday inference (best-effort cross-person density).
  8. LLM entity resolution for directory candidates.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from people_graph.config import DB_PATH, PROTECTED_DOMAINS, USER_EMAILS
from people_graph.lib import (
    PIPELINE_LOG_MD,
    domain_of,
    gmail_service,
    now_iso,
    open_db,
    parse_from_field,
)
from people_graph.llm import (
    DONE_DIR,
    list_pending,
    parse_loose_json,
    read_response,
    write_prompt,
)

# ─── Helpers ────────────────────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"<?([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})>?")


def parse_address_list(header: str | None) -> list[tuple[str | None, str]]:
    """Return [(name, email)] from a To/Cc/Bcc header value."""
    if not header:
        return []
    out = []
    # Split on comma, but only outside of quoted strings.
    parts = re.split(r",(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", header)
    for p in parts:
        name, email = parse_from_field(p.strip())
        if email:
            out.append((name, email))
    return out


def get_header(msg, name):
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return None


def internal_date_to_isodate(ms_str):
    if not ms_str:
        return None
    try:
        return date.fromtimestamp(int(ms_str) / 1000).isoformat()
    except Exception:
        return None


# ─── Step 1+2: Sent-mail pull ───────────────────────────────────────────────────

def list_message_ids(svc, query: str) -> list[str]:
    """List all Gmail message IDs matching the query."""
    ids = []
    page_token = None
    pages = 0
    while True:
        kwargs = dict(userId="me", q=query, maxResults=500)
        if page_token:
            kwargs["pageToken"] = page_token
        resp = svc.users().messages().list(**kwargs).execute()
        for m in resp.get("messages", []) or []:
            ids.append(m["id"])
        page_token = resp.get("nextPageToken")
        pages += 1
        if pages % 5 == 0:
            print(f"    [list] {len(ids):,} so far ({pages} pages)")
        if not page_token:
            break
    return ids


def _with_backoff(fn, *args, max_retries=6, **kwargs):
    """Retry on Gmail 403/429 (rate limit) with exponential backoff."""
    import random
    delay = 1.0
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            msg = str(e)
            if "rateLimitExceeded" in msg or "userRateLimitExceeded" in msg or "429" in msg or "quota" in msg.lower():
                time.sleep(delay + random.uniform(0, delay * 0.3))
                delay = min(delay * 2, 30)
                continue
            raise
    raise RuntimeError("max retries exceeded")


def fetch_metadata_batch(svc_factory, ids: list[str], headers=("To", "Cc", "Bcc", "From", "Date", "Subject"), workers: int = 4):
    """Fetch metadata for a list of message IDs in parallel with backoff."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    local = threading.local()

    def get_svc():
        if not hasattr(local, "svc"):
            local.svc = svc_factory()
        return local.svc

    def one(mid):
        try:
            return _with_backoff(
                lambda: get_svc().users().messages().get(
                    userId="me", id=mid, format="metadata",
                    metadataHeaders=list(headers),
                ).execute()
            )
        except Exception as e:
            print(f"    [warn] fetch failed for {mid}: {e}", file=sys.stderr)
            return None

    out = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, mid) for mid in ids]
        for fut in as_completed(futures):
            r = fut.result()
            if r is not None:
                out.append(r)
            done += 1
            if done % 1000 == 0:
                print(f"    [meta] {done:,}/{len(ids):,}")
    return out


def aggregate_sent(messages) -> dict:
    """Aggregate sent-mail metadata per recipient. Returns {email: stats}."""
    user_emails_set = {e.lower() for e in USER_EMAILS}
    per = defaultdict(lambda: {"count": 0, "oldest": None, "newest": None, "names": Counter()})
    for m in messages:
        date_iso = internal_date_to_isodate(m.get("internalDate"))
        if not date_iso:
            continue
        recipients = []
        for hname in ("To", "Cc", "Bcc"):
            for nm, em in parse_address_list(get_header(m, hname)):
                recipients.append((nm, em.lower()))
        # Deduplicate within a single message — one recipient counts once even if To+Cc.
        seen = set()
        for nm, em in recipients:
            if em in seen or em in user_emails_set:
                continue
            seen.add(em)
            s = per[em]
            s["count"] += 1
            if not s["oldest"] or date_iso < s["oldest"]:
                s["oldest"] = date_iso
            if not s["newest"] or date_iso > s["newest"]:
                s["newest"] = date_iso
            if nm:
                s["names"][nm] += 1
    return per


def upsert_outbound(conn, agg: dict) -> int:
    """Update correspondents with outbound stats; insert if missing."""
    rows = []
    for email, stats in agg.items():
        # Pick the most-common display name we sent to (best heuristic)
        nm = stats["names"].most_common(1)[0][0] if stats["names"] else None
        rows.append((email, nm, stats["count"], stats["oldest"], stats["newest"]))
    conn.executemany(
        """
        INSERT INTO correspondents (email, display_name, outbound_count, outbound_oldest, outbound_newest, sender_class, tier)
        VALUES (?, ?, ?, ?, ?, 'uncertain', 'archive')
        ON CONFLICT(email) DO UPDATE SET
            outbound_count   = excluded.outbound_count,
            outbound_oldest  = excluded.outbound_oldest,
            outbound_newest  = excluded.outbound_newest,
            display_name     = COALESCE(correspondents.display_name, excluded.display_name)
        """,
        rows,
    )
    return len(rows)


# ─── Step 3: Newest inbound per human ───────────────────────────────────────────

def fetch_newest_inbound_dates(svc_factory, emails: list[str], workers: int = 4) -> dict[str, str]:
    """Per-email newest inbound YYYY-MM-DD. Parallel with backoff."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading
    local = threading.local()

    def get_svc():
        if not hasattr(local, "svc"):
            local.svc = svc_factory()
        return local.svc

    def one(em):
        try:
            svc = get_svc()
            resp = _with_backoff(lambda: svc.users().messages().list(
                userId="me", q=f"from:{em}", maxResults=1
            ).execute())
            msgs = resp.get("messages") or []
            if not msgs:
                return em, None
            m = _with_backoff(lambda: svc.users().messages().get(
                userId="me", id=msgs[0]["id"], format="minimal"
            ).execute())
            return em, internal_date_to_isodate(m.get("internalDate"))
        except Exception as e:
            print(f"    [warn] recency failed for {em}: {e}", file=sys.stderr)
            return em, None

    out = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, em) for em in emails]
        for fut in as_completed(futures):
            em, d = fut.result()
            if d:
                out[em] = d
            done += 1
            if done % 500 == 0:
                print(f"    [recency] {done:,}/{len(emails):,}")
    return out


# ─── Steps 4-6: Derived fields, relationship tier, directory split ──────────────

def compute_derived_and_tier(conn) -> dict:
    """Compute reply_rate, relationship_days, days_since_contact, relationship_tier, tier."""
    today = date.today().isoformat()
    rows = conn.execute(
        """
        SELECT email, sender_class, inbound_count, inbound_oldest, inbound_newest,
               outbound_count, outbound_oldest, outbound_newest, has_unsub
        FROM correspondents
        """
    ).fetchall()

    counts = Counter()
    updates = []
    for email, cls, ic, io, in_, oc, oo, on, has_unsub in rows:
        ic = ic or 0
        oc = oc or 0

        # reply_rate: outbound / inbound, capped at 1.0
        reply_rate = None
        if ic > 0:
            reply_rate = min((oc / ic), 1.0)

        # relationship_days: span from earliest known contact to latest
        starts = [d for d in (io, oo) if d]
        ends = [d for d in (in_, on) if d]
        rel_days = None
        if starts and ends:
            try:
                s = min(starts); e = max(ends)
                rel_days = (date.fromisoformat(e) - date.fromisoformat(s)).days
            except Exception:
                pass

        # days_since_contact
        last = max(ends) if ends else None
        dsc = None
        if last:
            try:
                dsc = (date.fromisoformat(today) - date.fromisoformat(last)).days
            except Exception:
                pass

        # relationship_tier
        total = ic + oc
        if dsc is not None and dsc <= 365 and total >= 3:
            rt = "active"
        elif dsc is not None and dsc > 365 and total >= 5:
            rt = "dormant"
        elif total < 3:
            rt = "one-time"
        else:
            rt = "uncertain"

        # tier (refine from Tier 0)
        if domain_of(email) in PROTECTED_DOMAINS:
            tier = "excluded"
        elif cls == "human":
            is_directory = (
                rt == "active"
                or total >= 10
                or (reply_rate is not None and reply_rate >= 0.5 and total >= 5)
            )
            tier = "directory" if is_directory else "archive"
        elif cls in ("newsletter", "notification", "transactional"):
            tier = "excluded"
        elif cls == "uncertain" and oc >= 1:
            # We've emailed them — they might be human even if Pass A taxonomy missed.
            tier = "directory" if (oc + ic) >= 5 else "archive"
        else:
            tier = "excluded"

        counts[f"rt:{rt}"] += 1
        counts[f"tier:{tier}"] += 1
        updates.append((reply_rate, rel_days, dsc, rt, tier, email))

    conn.executemany(
        """UPDATE correspondents SET
              reply_rate = ?, relationship_days = ?, days_since_contact = ?,
              relationship_tier = ?, tier = ?
           WHERE email = ?""",
        updates,
    )
    counts["rows_updated"] = len(updates)
    return dict(counts)


# ─── Step 7: Subject-regex life events ──────────────────────────────────────────

LIFE_EVENT_PATTERNS = [
    ("wedding",     re.compile(r"\b(wedding|getting married|tying the knot|save the date|nuptials)\b", re.I)),
    ("engagement",  re.compile(r"\b(engaged|engagement|she said yes|he said yes|popping the question)\b", re.I)),
    ("baby",        re.compile(r"\b(baby|expecting|pregnant|newborn|birth announcement|gender reveal|it'?s a (boy|girl))\b", re.I)),
    ("new_job",     re.compile(r"\b(new job|new role|joining|leaving|moving on|excited to announce|next chapter|new gig)\b", re.I)),
    ("move",        re.compile(r"\b(moving to|relocating|new address|new home|new apartment)\b", re.I)),
    ("memorial",    re.compile(r"\b(memorial|funeral|passed away|in memoriam|celebration of life|condolences)\b", re.I)),
    ("graduation",  re.compile(r"\b(graduated|graduation|commencement|defended|defense|Ph\.?D)\b", re.I)),
    ("promotion",   re.compile(r"\b(promoted|promotion|new title)\b", re.I)),
]


def run_subject_life_events(conn) -> int:
    """Scan correspondents.sample_subjects + ghosted threads for life-event hits."""
    # Idempotent: drop prior subject-regex hits before re-running.
    conn.execute("DELETE FROM life_events WHERE source='subject_regex'")
    inserted = 0

    # From sample_subjects on correspondents
    rows = conn.execute(
        "SELECT email, sample_subjects, inbound_oldest FROM correspondents WHERE sample_subjects IS NOT NULL AND tier IN ('directory','archive')"
    ).fetchall()
    for email, subjects_json, oldest in rows:
        try:
            subjects = json.loads(subjects_json) if subjects_json else []
        except Exception:
            subjects = []
        for s in subjects or []:
            for ev_type, pat in LIFE_EVENT_PATTERNS:
                if pat.search(s or ""):
                    conn.execute(
                        """INSERT INTO life_events
                           (person_id, date, event_type, subject, confidence, source)
                           VALUES (NULL, ?, ?, ?, 0.7, 'subject_regex')""",
                        (oldest, ev_type, s),
                    )
                    inserted += 1
                    break

    # From ghosted threads
    rows = conn.execute(
        "SELECT thread_id, date, subject, from_email FROM threads WHERE is_ghosted=1"
    ).fetchall()
    for tid, dt, subj, fr in rows:
        for ev_type, pat in LIFE_EVENT_PATTERNS:
            if pat.search(subj or ""):
                conn.execute(
                    """INSERT INTO life_events
                       (person_id, date, event_type, subject, thread_id, confidence, source)
                       VALUES (NULL, ?, ?, ?, ?, 0.7, 'subject_regex')""",
                    (dt, ev_type, subj, tid),
                )
                inserted += 1
                break
    return inserted


# ─── Step 9: LLM entity resolution ──────────────────────────────────────────────

ENTITY_RES_INSTRUCTIONS = """You are helping resolve which email correspondents are the same human being.

You'll receive a batch of correspondents from one person's email archive. Each has:
- email address
- display name (best inferred — sometimes None)
- raw From: header value
- inbound message count
- a few sample subject lines they appeared on
- date of oldest known message

Many people have multiple email addresses (gmail + work + old work). Cluster them.

Be conservative. Only cluster when there's strong evidence:
- Identical / near-identical display names AND overlapping subject contexts
- Same person's name with different email providers (gmail.com → @work.com)
- Email aliases that are obviously the same person (firstname@x.com vs first.last@x.com)

Do NOT cluster on weak signals:
- Common first names alone (many "Sarahs")
- Generic display names ("Customer Support" — these are systems, not people)
- Different domains with no name overlap

Output JSON:
{
  "clusters": [
    {
      "canonical_name": "First Last",
      "person_id": "first-last",   // kebab-case slug, must be unique within the response
      "emails": ["a@x.com", "b@y.com"],
      "confidence": 0.0-1.0,
      "reasoning": "1-line why"
    },
    ...
  ],
  "singletons": ["solo@example.com", ...]   // correspondents that are their own person, no clustering
}

Every input email must appear in exactly one cluster or in singletons.
"""


def prepare_entity_resolution_prompts(conn, batch_size: int = 50) -> int:
    """Write prompt files for Claude (in this Code session) to resolve clusters."""
    rows = conn.execute(
        """SELECT email, display_name, from_field_raw, sender_class,
                  inbound_count, outbound_count, sample_subjects, inbound_oldest
           FROM correspondents WHERE tier='directory'
           ORDER BY (COALESCE(inbound_count,0)+COALESCE(outbound_count,0)) DESC"""
    ).fetchall()
    print(f"    [prep] {len(rows)} directory correspondents → batches of {batch_size}")
    written = 0
    for batch_idx in range(0, len(rows), batch_size):
        batch = rows[batch_idx:batch_idx + batch_size]
        items = []
        for em, nm, ff, cls, ic, oc, subs_json, oldest in batch:
            try:
                subs = json.loads(subs_json)[:3] if subs_json else []
            except Exception:
                subs = []
            items.append({
                "email": em,
                "display_name": nm,
                "from_field_raw": ff,
                "inbound_count": ic or 0,
                "outbound_count": oc or 0,
                "sample_subjects": subs,
                "oldest_date": oldest,
            })
        bid = f"{batch_idx // batch_size + 1:03d}"
        write_prompt("tier1-entres", bid, {
            "stage": "tier1_entity_resolution",
            "batch_id": bid,
            "instructions": ENTITY_RES_INSTRUCTIONS,
            "data": items,
            "expected_response_schema": {
                "clusters": [{
                    "canonical_name": "First Last",
                    "person_id": "first-last",
                    "emails": ["a@x.com"],
                    "confidence": "0.0-1.0",
                    "reasoning": "1-line",
                }],
                "singletons": ["solo@example.com"],
            },
        })
        written += 1
    print(f"    [prep] wrote {written} prompt files to {DONE_DIR.parent / 'pending'}")
    return written


def ingest_entity_resolution_responses(conn) -> dict:
    """Read response files, write people + correspondents.person_id."""
    pending = list_pending("tier1-entres")
    person_ids_used = set()
    all_assignments = []  # [(email, person_id, canonical_name)]
    by_pid = defaultdict(lambda: {"emails": [], "name": None})
    n_resp = 0
    n_missing = 0

    def slugify(s):
        s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
        return s or "unknown"

    for prompt_path in pending:
        resp = read_response(prompt_path)
        if resp is None:
            n_missing += 1
            print(f"    [ingest] missing response for {prompt_path.name}")
            continue
        n_resp += 1
        result = resp.get("result") or resp  # accept either {result: {...}} or {clusters, singletons}
        for cluster in result.get("clusters", []):
            pid = slugify(cluster.get("person_id") or cluster.get("canonical_name"))
            base = pid; n = 2
            while pid in person_ids_used:
                pid = f"{base}-{n}"; n += 1
            person_ids_used.add(pid)
            canonical = cluster.get("canonical_name") or pid.replace("-", " ").title()
            for em in cluster.get("emails", []):
                em = em.lower()
                all_assignments.append((em, pid, canonical))
                by_pid[pid]["emails"].append(em)
                by_pid[pid]["name"] = canonical
        for em in result.get("singletons", []):
            em = em.lower()
            row = conn.execute("SELECT display_name FROM correspondents WHERE email=?", (em,)).fetchone()
            dn = row[0] if row else None
            base = slugify(dn) if dn else slugify(em.split("@")[0])
            pid = base; n = 2
            while pid in person_ids_used:
                pid = f"{base}-{n}"; n += 1
            person_ids_used.add(pid)
            canonical = dn or pid.replace("-", " ").title()
            all_assignments.append((em, pid, canonical))
            by_pid[pid]["emails"].append(em)
            by_pid[pid]["name"] = canonical

    now = now_iso()
    for pid, info in by_pid.items():
        conn.execute(
            """INSERT INTO people (person_id, canonical_name, primary_email, all_emails, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(person_id) DO UPDATE SET
                 canonical_name = excluded.canonical_name,
                 primary_email  = excluded.primary_email,
                 all_emails     = excluded.all_emails,
                 updated_at     = excluded.updated_at""",
            (pid, info["name"], info["emails"][0], json.dumps(info["emails"]), now, now),
        )
    for em, pid, _ in all_assignments:
        conn.execute("UPDATE correspondents SET person_id=? WHERE email=?", (pid, em))

    return {
        "responses_ingested": n_resp,
        "missing_responses": n_missing,
        "people_rows": len(by_pid),
        "assignments": len(all_assignments),
    }


# ─── Main ───────────────────────────────────────────────────────────────────────

def write_pipeline_log(summary: dict):
    PIPELINE_LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    line = f"\n## Tier 1 — {summary['completed_at']}\n\n```json\n{json.dumps(summary, indent=2)}\n```\n"
    with PIPELINE_LOG_MD.open("a") as f:
        f.write(line)


def main():
    ap = argparse.ArgumentParser(description="Tier 1: bidirectional metadata + entity resolution.")
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--skip-sent", action="store_true", help="Skip sent-mail pull (use cached state)")
    ap.add_argument("--skip-recency", action="store_true", help="Skip inbound recency fetch")
    ap.add_argument("--skip-llm", action="store_true", help="Skip entity-resolution prep/ingest")
    ap.add_argument("--llm-mode", choices=["prepare", "ingest"], default=None,
                    help="LLM step: 'prepare' writes prompt files; 'ingest' reads response files")
    ap.add_argument("--limit-sent", type=int, default=None, help="Cap sent-mail messages fetched (debug)")
    args = ap.parse_args()

    started = now_iso()
    print(f"[tier-1] starting at {started}")
    conn = open_db(Path(args.db))
    summary = {"started_at": started, "db_path": args.db}

    try:
        if not args.skip_sent:
            print("[tier-1] step 1: pulling sent-mail message IDs ...")
            svc = gmail_service()
            ids = list_message_ids(svc, "in:sent")
            print(f"[tier-1] sent message IDs: {len(ids):,}")
            if args.limit_sent:
                ids = ids[: args.limit_sent]
                print(f"[tier-1] LIMITED to {len(ids):,} for debug")
            print("[tier-1] step 2: fetching sent metadata (parallel) ...")
            t0 = time.time()
            messages = fetch_metadata_batch(gmail_service, ids, workers=10)
            print(f"[tier-1] fetched {len(messages):,} in {time.time()-t0:.0f}s")
            print("[tier-1] aggregating recipients ...")
            agg = aggregate_sent(messages)
            print(f"[tier-1] unique recipients: {len(agg):,}")
            n = upsert_outbound(conn, agg)
            conn.commit()
            summary["sent_messages"] = len(messages)
            summary["sent_recipients"] = len(agg)
            summary["sent_upserts"] = n

        if not args.skip_recency:
            print("[tier-1] step 3: fetching newest inbound per human (parallel) ...")
            humans = [r[0] for r in conn.execute(
                "SELECT email FROM correspondents WHERE sender_class='human'"
            ).fetchall()]
            print(f"[tier-1] humans to query: {len(humans):,}")
            t0 = time.time()
            recency = fetch_newest_inbound_dates(gmail_service, humans, workers=10)
            print(f"[tier-1] fetched recency for {len(recency):,} in {time.time()-t0:.0f}s")
            for em, d in recency.items():
                conn.execute("UPDATE correspondents SET inbound_newest=? WHERE email=?", (d, em))
            conn.commit()
            summary["inbound_recency_filled"] = len(recency)

        print("[tier-1] step 4-6: derived fields + relationship tier + directory split ...")
        derived = compute_derived_and_tier(conn)
        conn.commit()
        for k, v in derived.items():
            print(f"          {k:32s} {v:>6,}")
        summary["derived"] = derived

        print("[tier-1] step 7: subject-regex life events ...")
        n_le = run_subject_life_events(conn)
        conn.commit()
        print(f"          life_events_inserted              {n_le:>6,}")
        summary["life_events_inserted"] = n_le

        if not args.skip_llm:
            if args.llm_mode == "prepare":
                print("[tier-1] step 9 (prepare): writing entity-resolution prompts ...")
                n = prepare_entity_resolution_prompts(conn)
                summary["entres_prompts_written"] = n
            elif args.llm_mode == "ingest":
                print("[tier-1] step 9 (ingest): reading entity-resolution responses ...")
                ll = ingest_entity_resolution_responses(conn)
                conn.commit()
                for k, v in ll.items():
                    print(f"          {k:32s} {v}")
                summary["entres_ingest"] = ll
            else:
                print("[tier-1] step 9 skipped — pass --llm-mode prepare|ingest to run it")

        completed = now_iso()
        summary["completed_at"] = completed
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('1', ?, ?, ?, ?)""",
            (started, completed, json.dumps({"db": args.db}), json.dumps(summary, default=str)),
        )
        conn.commit()
        write_pipeline_log(summary)
        print(f"[tier-1] done. Log: {PIPELINE_LOG_MD}")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

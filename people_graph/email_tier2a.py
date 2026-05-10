"""Tier 2a: header enrichment for directory people.

For each tier='directory' person:
  1. List all threads they participate in (from/to/cc), fetch headers.
  2. Insert into `threads` (dedup by thread_id; one row per thread, not per message).
  3. Cohort detection (Jaccard on Cc co-occurrence) → LLM naming.
  4. Event detection (3+ recipients, date cluster, event-ish subject) → LLM naming.
  5. Subject-regex intro candidates.
  6. Refine birthdays_inferred using To-field data.

Includes the cohort + event naming heuristic (formerly a standalone script) at
the bottom — runnable via `python -m people_graph.email_tier2a heuristic` to
fill response files for batches awaiting LLM naming.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from itertools import combinations
from pathlib import Path

from people_graph import config
from people_graph.config import (
    DB_PATH,
    DONE_DIR,
    EVENT_KEYWORDS,
    FAITH_KEYWORDS,
    FAMILY_ADDRESSES,
    FAMILY_COHORT_ID,
    FAMILY_COHORT_NAME,
    PENDING_DIR,
    WORKPLACE_KEYWORDS,
)
from people_graph.lib import (
    PIPELINE_LOG_MD,
    gmail_service,
    now_iso,
    open_db,
    parse_from_field,
)
from people_graph.llm import (
    list_pending,
    read_response,
    write_prompt,
)

from people_graph.email_tier1 import (  # reuse helpers
    EMAIL_RE,
    _with_backoff,
    get_header,
    internal_date_to_isodate,
    list_message_ids,
    parse_address_list,
)


# ─── Step 1+2: Header pull for directory people ─────────────────────────────────

def gather_thread_ids_for_directory(svc_factory, emails: list[str], workers: int = 4) -> dict[str, set]:
    """For each directory email, list all message IDs where they appear (from/to/cc)."""
    local = threading.local()

    def get_svc():
        if not hasattr(local, "svc"):
            local.svc = svc_factory()
        return local.svc

    def one(em):
        ids = set()
        try:
            svc = get_svc()
            page_token = None
            while True:
                kwargs = dict(userId="me",
                              q=f"from:{em} OR to:{em} OR cc:{em}",
                              maxResults=500)
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = _with_backoff(lambda: svc.users().messages().list(**kwargs).execute())
                for m in resp.get("messages", []) or []:
                    ids.add(m["id"])
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            print(f"    [warn] thread list failed for {em}: {e}", file=sys.stderr)
        return em, ids

    out = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, em) for em in emails]
        for fut in as_completed(futures):
            em, ids = fut.result()
            out[em] = ids
            done += 1
            if done % 50 == 0:
                total_unique = len({m for s in out.values() for m in s})
                print(f"    [list] {done}/{len(emails)} people; {total_unique:,} unique msg-ids so far")
    return out


def fetch_headers(svc_factory, msg_ids: list[str], workers: int = 4) -> list[dict]:
    """Fetch metadata format for a deduped list of message IDs."""
    local = threading.local()

    def get_svc():
        if not hasattr(local, "svc"):
            local.svc = svc_factory()
        return local.svc

    def one(mid):
        try:
            return _with_backoff(lambda: get_svc().users().messages().get(
                userId="me", id=mid, format="metadata",
                metadataHeaders=["From", "To", "Cc", "Bcc", "Date", "Subject"],
            ).execute())
        except Exception as e:
            print(f"    [warn] header fetch failed for {mid}: {e}", file=sys.stderr)
            return None

    out = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, mid) for mid in msg_ids]
        for fut in as_completed(futures):
            r = fut.result()
            if r is not None:
                out.append(r)
            done += 1
            if done % 2000 == 0:
                print(f"    [meta] {done:,}/{len(msg_ids):,}")
    return out


def upsert_threads_from_messages(conn, messages) -> int:
    """One thread row per unique threadId. We pick the message metadata of the
    first-seen message to populate from_email / subject / date / participant_count."""
    by_thread = {}
    for m in messages:
        tid = m.get("threadId") or m.get("id")
        if not tid:
            continue
        if tid in by_thread:
            # Aggregate participants across all messages in the thread for participant_count.
            by_thread[tid]["all_emails"].update(_extract_all_emails(m))
            continue
        d = internal_date_to_isodate(m.get("internalDate"))
        from_h = get_header(m, "From")
        to_h = get_header(m, "To")
        cc_h = get_header(m, "Cc")
        subj = get_header(m, "Subject")
        from_emails = [e for _, e in parse_address_list(from_h)]
        to_emails = [e.lower() for _, e in parse_address_list(to_h)]
        cc_emails = [e.lower() for _, e in parse_address_list(cc_h)]
        from_email = from_emails[0].lower() if from_emails else None
        all_emails = set(from_emails + to_emails + cc_emails)
        by_thread[tid] = {
            "thread_id": tid,
            "date": d,
            "subject": subj,
            "from_email": from_email,
            "to_emails": to_emails,
            "cc_emails": cc_emails,
            "all_emails": all_emails,
        }

    rows = []
    for tid, t in by_thread.items():
        rows.append((
            tid,
            t["date"] or "1970-01-01",
            t["subject"],
            t["from_email"],
            json.dumps(sorted(t["to_emails"])),
            json.dumps(sorted(t["cc_emails"])),
            len(t["all_emails"]),
            "tier_2a_header",
        ))
    conn.executemany(
        """INSERT INTO threads (thread_id, date, subject, from_email, to_emails, cc_emails, participant_count, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(thread_id) DO UPDATE SET
             to_emails        = excluded.to_emails,
             cc_emails        = excluded.cc_emails,
             participant_count= excluded.participant_count,
             source           = CASE WHEN threads.source='pass_b_ghosted' THEN 'pass_b_ghosted' ELSE excluded.source END
        """,
        rows,
    )
    return len(rows)


def _extract_all_emails(m) -> set[str]:
    out = set()
    for hname in ("From", "To", "Cc", "Bcc"):
        for _, em in parse_address_list(get_header(m, hname)):
            out.add(em.lower())
    return out


# ─── Step 3: Cohort detection ───────────────────────────────────────────────────

def detect_cohort_candidates(conn, min_co_occurrence: int = 5, top_k: int = 30) -> list[dict]:
    """Find groups of directory people who repeatedly co-appear in the same threads.

    Algorithm: for each thread, take the set of directory-tier emails on it.
    Increment a co-occurrence counter for every pair. People who pair >=N times
    with another set of people form a cohort candidate.

    Returns LLM-ready candidate groups: {emails, evidence_threads, sample_subjects}.
    """
    # Map: directory-tier email → person_id
    dir_people = dict(conn.execute(
        "SELECT email, person_id FROM correspondents WHERE tier='directory' AND person_id IS NOT NULL"
    ).fetchall())
    if not dir_people:
        return []

    # Walk threads (tier_2a_header source); collect dir-tier emails per thread.
    thread_rows = conn.execute(
        """SELECT thread_id, date, subject, from_email, to_emails, cc_emails
           FROM threads WHERE source='tier_2a_header' AND participant_count >= 3"""
    ).fetchall()

    pair_counts = Counter()
    pair_evidence = defaultdict(list)
    for tid, d, subj, fr, to_j, cc_j in thread_rows:
        emails_on_thread = set()
        if fr and fr in dir_people:
            emails_on_thread.add(fr)
        try:
            for em in (json.loads(to_j) or []) + (json.loads(cc_j) or []):
                if em in dir_people:
                    emails_on_thread.add(em)
        except Exception:
            pass
        if len(emails_on_thread) < 2:
            continue
        for a, b in combinations(sorted(emails_on_thread), 2):
            pair_counts[(a, b)] += 1
            if len(pair_evidence[(a, b)]) < 5:
                pair_evidence[(a, b)].append({"date": d, "subject": subj, "thread_id": tid})

    # Build cliques by greedy expansion: start from strong pairs, expand if new
    # member co-occurs >= min_co_occurrence with all current members.
    strong_pairs = [(p, c) for p, c in pair_counts.items() if c >= min_co_occurrence]
    strong_pairs.sort(key=lambda x: -x[1])

    cliques = []
    used_pairs = set()
    for (a, b), c in strong_pairs:
        if (a, b) in used_pairs:
            continue
        members = {a, b}
        # Try to expand
        candidates = set()
        for (x, y), cc in pair_counts.items():
            if cc < min_co_occurrence:
                continue
            if x in members and y not in members:
                candidates.add(y)
            if y in members and x not in members:
                candidates.add(x)
        for cand in list(candidates):
            ok = all(pair_counts.get(tuple(sorted((cand, m))), 0) >= min_co_occurrence
                     for m in members)
            if ok:
                members.add(cand)
        if len(members) >= 3:
            cliques.append(sorted(members))
        for x, y in combinations(members, 2):
            used_pairs.add(tuple(sorted((x, y))))
        if len(cliques) >= top_k:
            break

    # Build LLM-ready candidates
    candidates = []
    for members in cliques:
        # Collect example threads where ALL members are present
        evidence = []
        for tid, d, subj, fr, to_j, cc_j in thread_rows:
            participants = set([fr] if fr else [])
            try:
                participants |= set(json.loads(to_j) or [])
                participants |= set(json.loads(cc_j) or [])
            except Exception:
                pass
            if all(m in participants for m in members):
                evidence.append({"date": d, "subject": subj, "thread_id": tid})
            if len(evidence) >= 5:
                break
        # Display names + person_ids
        member_info = []
        for em in members:
            row = conn.execute(
                "SELECT display_name, person_id FROM correspondents WHERE email=?", (em,)
            ).fetchone()
            dn, pid = (row[0], row[1]) if row else (None, None)
            member_info.append({"email": em, "name": dn, "person_id": pid})
        candidates.append({
            "members": member_info,
            "evidence": evidence,
        })
    return candidates


COHORT_NAMING_INSTRUCTIONS = """You're naming a possible social cohort detected in someone's email graph.

Input: list of people who frequently appear together on email threads, plus sample subject lines.

Output JSON:
{
  "is_real_cohort": true|false,
  "suggested_slug": "kebab-case-slug",
  "human_readable_name": "string",
  "description": "1-2 sentences",
  "confidence": 0.0-1.0,
  "reasoning": "why"
}

Be conservative. Real cohorts have:
- Recurring shared context (workplace, class, recurring event, wedding party, faith community)
- Distinctive shared subject patterns
- Sustained co-presence over time, not just one event

If the group looks like a one-time event (single subject thread, single date), set is_real_cohort=false — that's an event, not a cohort.

Generic mailing-list co-presence (everyone replied to a forwarded article) is not a cohort.
"""


def prepare_cohort_prompts(candidates: list[dict]) -> int:
    written = 0
    for i, cand in enumerate(candidates):
        bid = f"{i+1:03d}"
        write_prompt("tier2a-cohort", bid, {
            "stage": "tier2a_cohort_naming",
            "batch_id": bid,
            "instructions": COHORT_NAMING_INSTRUCTIONS,
            "data": cand,
            "expected_response_schema": {
                "is_real_cohort": "true|false",
                "suggested_slug": "kebab-case",
                "human_readable_name": "string",
                "description": "1-2 sentences",
                "confidence": "0.0-1.0",
                "reasoning": "why",
            },
        })
        written += 1
    return written


def ingest_cohort_responses(conn) -> dict:
    pending = list_pending("tier2a-cohort")
    inserted = 0
    skipped = 0
    missing = 0
    for prompt_path in pending:
        resp = read_response(prompt_path)
        if resp is None:
            missing += 1
            continue
        # Need the original cand to retrieve members
        try:
            prompt = json.loads(prompt_path.read_text())
            cand = prompt["data"]
        except Exception:
            continue
        result = resp.get("result") or resp
        if not result.get("is_real_cohort"):
            skipped += 1
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", (result.get("suggested_slug") or "unnamed-cohort").lower()).strip("-") or "unnamed-cohort"
        conn.execute(
            """INSERT INTO cohorts (cohort_id, name, description, detected_via, confidence)
               VALUES (?, ?, ?, 'cc_overlap', ?)
               ON CONFLICT(cohort_id) DO UPDATE SET
                 name=excluded.name, description=excluded.description, confidence=excluded.confidence""",
            (slug, result.get("human_readable_name") or slug, result.get("description"),
             float(result.get("confidence") or 0)),
        )
        for m in cand.get("members", []):
            if m.get("person_id"):
                conn.execute(
                    "INSERT OR IGNORE INTO cohort_members (cohort_id, person_id) VALUES (?, ?)",
                    (slug, m["person_id"]),
                )
        inserted += 1
    return {"cohorts_inserted": inserted, "cohorts_rejected": skipped, "missing_responses": missing}


# ─── Step 4: Event detection ────────────────────────────────────────────────────

EVENT_SUBJECT_RE = re.compile(
    r"\b(wedding|reception|rehearsal|bachelorette|bachelor party|engagement party|"
    r"shower|memorial|funeral|service|birthday|anniversary|reunion|"
    r"dinner|lunch|brunch|drinks|happy hour|gathering|meetup|hangout|"
    r"trip|getaway|retreat|conference|summit|workshop|hackathon|demo day|"
    r"baptism|christening|housewarming|going[\s\-]?away)\b",
    re.I,
)


def detect_event_candidates(conn, max_candidates: int = 30) -> list[dict]:
    """Cluster threads with 3+ participants + event-ish subject within a 2-week window."""
    rows = conn.execute(
        """SELECT thread_id, date, subject, from_email, to_emails, cc_emails, participant_count
           FROM threads WHERE source='tier_2a_header' AND participant_count >= 3
             AND subject IS NOT NULL"""
    ).fetchall()
    cands = []
    seen_subjects = set()
    for tid, d, subj, fr, to_j, cc_j, pc in rows:
        if not subj or not EVENT_SUBJECT_RE.search(subj or ""):
            continue
        subject_key = re.sub(r"^(re:|fwd:)\s*", "", (subj or "").lower()).strip()
        # Crude dedup — same normalized subject likely same event thread reposted.
        if subject_key in seen_subjects:
            continue
        seen_subjects.add(subject_key)
        try:
            recipients = list(set(json.loads(to_j) or []) | set(json.loads(cc_j) or []))
        except Exception:
            recipients = []
        if fr:
            recipients.append(fr)
        cands.append({
            "thread_id": tid,
            "date": d,
            "subject": subj,
            "participants": recipients[:25],
        })
        if len(cands) >= max_candidates:
            break
    return cands


EVENT_NAMING_INSTRUCTIONS = """You're identifying a discrete social event from email metadata.

Input: a thread with date, subject, and participant emails.

Output JSON:
{
  "is_real_event": true|false,
  "suggested_slug": "kebab-case-slug",
  "event_name": "descriptive string",
  "event_type": "wedding|engagement|baby_shower|memorial|birthday|anniversary|dinner|conference|reunion|gathering|trip|other",
  "date": "YYYY-MM-DD or YYYY-MM if uncertain",
  "location": "string or null",
  "description": "1-2 sentences",
  "confidence": 0.0-1.0
}

A real event is a discrete happening (a wedding, a specific dinner, a trip).
A weekly book club or recurring meeting is a *cohort*, not an event.
Generic forwarded subject lines without group coordination context are not events.
"""


def prepare_event_prompts(candidates: list[dict]) -> int:
    written = 0
    for i, cand in enumerate(candidates):
        bid = f"{i+1:03d}"
        write_prompt("tier2a-event", bid, {
            "stage": "tier2a_event_naming",
            "batch_id": bid,
            "instructions": EVENT_NAMING_INSTRUCTIONS,
            "data": cand,
            "expected_response_schema": {
                "is_real_event": "true|false",
                "suggested_slug": "kebab-case",
                "event_name": "descriptive",
                "event_type": "wedding|engagement|baby_shower|memorial|birthday|anniversary|dinner|conference|reunion|gathering|trip|other",
                "date": "YYYY-MM-DD or YYYY-MM",
                "location": "string or null",
                "description": "1-2 sentences",
                "confidence": "0.0-1.0",
            },
        })
        written += 1
    return written


def ingest_event_responses(conn) -> dict:
    pending = list_pending("tier2a-event")
    inserted = 0
    skipped = 0
    missing = 0
    for prompt_path in pending:
        resp = read_response(prompt_path)
        if resp is None:
            missing += 1
            continue
        try:
            prompt = json.loads(prompt_path.read_text())
            cand = prompt["data"]
        except Exception:
            continue
        result = resp.get("result") or resp
        if not result.get("is_real_event"):
            skipped += 1
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", (result.get("suggested_slug") or "unnamed-event").lower()).strip("-") or "unnamed-event"
        conn.execute(
            """INSERT INTO events (event_id, name, date, event_type, location, description, detected_via)
               VALUES (?, ?, ?, ?, ?, ?, 'thread_cluster')
               ON CONFLICT(event_id) DO UPDATE SET
                 name=excluded.name, date=excluded.date, event_type=excluded.event_type,
                 location=excluded.location, description=excluded.description""",
            (slug, result.get("event_name") or slug, result.get("date"), result.get("event_type"),
             result.get("location"), result.get("description")),
        )
        for em in cand.get("participants", []):
            row = conn.execute(
                "SELECT person_id FROM correspondents WHERE email=?", (em,)
            ).fetchone()
            if row and row[0]:
                conn.execute(
                    "INSERT OR IGNORE INTO event_attendees (event_id, person_id, role) VALUES (?, ?, 'guest')",
                    (slug, row[0]),
                )
        inserted += 1
    return {"events_inserted": inserted, "events_rejected": skipped, "missing_responses": missing}


# ─── Step 5: Intro graph (subject regex) ────────────────────────────────────────

INTRO_SUBJECT_RE = re.compile(r"^(re:\s*)?(fwd:\s*)?(intro|introduction|introducing|connecting|connect:)\b", re.I)


def find_intro_candidates(conn) -> int:
    rows = conn.execute(
        """SELECT thread_id, date, subject, from_email, to_emails, cc_emails
           FROM threads WHERE source='tier_2a_header' AND participant_count >= 3"""
    ).fetchall()
    inserted = 0
    for tid, d, subj, fr, to_j, cc_j in rows:
        if not subj or not INTRO_SUBJECT_RE.match(subj):
            continue
        # Insert as candidate intro — Tier 2b LLM body extraction will refine.
        conn.execute(
            """INSERT INTO intros (date, introducer_person_id, thread_id, confidence, extraction_method)
               VALUES (?, ?, ?, 0.7, 'subject_regex')""",
            (d, None, tid),
        )
        inserted += 1
    return inserted


# ─── Cohort + event naming heuristic ────────────────────────────────────────────
# (formerly email_graph_cohort_event_heuristic.py — pre-fills response files
# without an LLM call, using configurable keyword sets.)


def _build_keyword_re(keywords: list[str]) -> re.Pattern | None:
    """Compile `\\b(kw1|kw2|...)\\b` from a list, or None if empty."""
    if not keywords:
        return None
    parts = [re.escape(k) for k in keywords if k]
    if not parts:
        return None
    return re.compile(r"\b(" + "|".join(parts) + r")\b", re.I)


# Module-load: build regexes from config.
FAITH_RE = _build_keyword_re(FAITH_KEYWORDS)
WORKPLACE_RE = _build_keyword_re(WORKPLACE_KEYWORDS)
WEDDING_RE = _build_keyword_re(EVENT_KEYWORDS.get("wedding", []))
SHOWER_RE = _build_keyword_re(EVENT_KEYWORDS.get("shower", []))
MEMORIAL_RE = _build_keyword_re(EVENT_KEYWORDS.get("memorial", []))
BIRTHDAY_RE = _build_keyword_re(EVENT_KEYWORDS.get("birthday", []))
TRIP_RE = _build_keyword_re(EVENT_KEYWORDS.get("travel", []))
# These last two aren't always in default config; tolerate absence gracefully.
CONF_RE = _build_keyword_re(EVENT_KEYWORDS.get("conference", []))
DINNER_RE = _build_keyword_re(EVENT_KEYWORDS.get("dinner", []))


def _heuristic_slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s or "unnamed"


def classify_cohort_heuristic(data: dict) -> dict:
    """Classify a cohort candidate using config keyword sets + family addresses."""
    members = data.get("members", [])
    evidence = data.get("evidence", [])
    member_emails = {(m.get("email") or "").lower() for m in members}
    subjects = [(e.get("subject") or "") for e in evidence]
    dates = sorted([e.get("date") for e in evidence if e.get("date")])
    n_members = len(members)
    n_evidence = len(evidence)
    span_years = 0
    if len(dates) >= 2:
        span_years = (int(dates[-1][:4]) - int(dates[0][:4]))

    # Detect known family group from config.FAMILY_ADDRESSES
    family_keys = {k.lower() for k in FAMILY_ADDRESSES.keys()}
    fam_count = sum(1 for em in member_emails if em in family_keys)
    if fam_count >= 2 and family_keys:
        return {
            "is_real_cohort": True,
            "suggested_slug": FAMILY_COHORT_ID,
            "human_readable_name": FAMILY_COHORT_NAME,
            "description": f"Family group thread. Sustained over {span_years}+ years with travel coordination, family forwards, and life updates.",
            "confidence": 0.95,
            "reasoning": "≥2 known family email addresses among members.",
        }

    # Faith community
    if FAITH_RE is not None:
        faith_hits = sum(1 for s in subjects if FAITH_RE.search(s))
        if faith_hits >= max(1, n_evidence // 2):
            return {
                "is_real_cohort": True,
                "suggested_slug": "faith-community",
                "human_readable_name": "Faith community",
                "description": f"Recurring faith community thread spanning {span_years}+ years with {n_members} regular participants.",
                "confidence": 0.75,
                "reasoning": f"{faith_hits}/{n_evidence} subjects match faith keyword pattern.",
            }

    # Wedding / event-y → reject as cohort (these are events)
    event_hits = 0
    for s in subjects:
        if WEDDING_RE and WEDDING_RE.search(s):
            event_hits += 1
        elif MEMORIAL_RE and MEMORIAL_RE.search(s):
            event_hits += 1
        elif BIRTHDAY_RE and BIRTHDAY_RE.search(s):
            event_hits += 1
    if event_hits >= n_evidence // 2 and n_evidence <= 5:
        return {
            "is_real_cohort": False,
            "suggested_slug": "",
            "human_readable_name": "",
            "description": "",
            "confidence": 0.8,
            "reasoning": "Subjects look like a single event (wedding/memorial/birthday) rather than a sustained cohort.",
        }

    # Workplace co-presence (shared domain)
    domains = Counter([em.split("@")[1] for em in member_emails if "@" in em])
    top_domain, top_count = domains.most_common(1)[0] if domains else (None, 0)
    if top_domain and top_count >= max(2, n_members // 2) and top_domain not in {
        "gmail.com","yahoo.com","aol.com","aim.com","outlook.com","hotmail.com","icloud.com","me.com",
    }:
        slug = _heuristic_slugify(top_domain.split(".")[0]) + "-team"
        return {
            "is_real_cohort": True,
            "suggested_slug": slug,
            "human_readable_name": f"{top_domain.split('.')[0].title()} team",
            "description": f"Coworkers / colleagues at {top_domain} — {top_count} of {n_members} members share the domain.",
            "confidence": 0.7,
            "reasoning": f"{top_count}/{n_members} members share domain {top_domain}.",
        }

    # Sustained generic group: ≥3 evidence + ≥2-year span → call it a cohort
    if n_evidence >= 3 and span_years >= 1:
        names = [m.get("name") or m.get("email","").split("@")[0] for m in members]
        slug = _heuristic_slugify("group-" + "-".join(sorted(names))[:50])
        return {
            "is_real_cohort": True,
            "suggested_slug": slug[:80],
            "human_readable_name": f"Group: {', '.join(names[:3])}{'...' if len(names) > 3 else ''}",
            "description": f"Recurring group thread of {n_members} people spanning {span_years} years.",
            "confidence": 0.5,
            "reasoning": "Sustained co-presence (≥3 threads, ≥1 year span); no specific theme identified.",
        }

    return {
        "is_real_cohort": False,
        "suggested_slug": "",
        "human_readable_name": "",
        "description": "",
        "confidence": 0.6,
        "reasoning": "Insufficient evidence for sustained cohort (low thread count or short time span).",
    }


def classify_event_heuristic(data: dict) -> dict:
    """Classify an event candidate using config keyword sets."""
    subj = data.get("subject") or ""
    date_str = data.get("date") or ""

    def _hit(rx, type_label, conf, desc_label):
        if not rx or not rx.search(subj):
            return None
        slug = _heuristic_slugify(re.sub(r"^(re:|fwd:)\s*", "", subj.lower())[:60])
        if type_label == "wedding":
            slug = slug + "-wedding"
        return {
            "is_real_event": True,
            "suggested_slug": slug,
            "event_name": subj,
            "event_type": type_label,
            "date": date_str,
            "location": None,
            "description": f"{desc_label} thread on {date_str}.",
            "confidence": conf,
        }

    for rx, type_label, conf, desc in (
        (WEDDING_RE, "wedding", 0.85, "Wedding-related"),
        (SHOWER_RE, "baby_shower", 0.85, "Shower-related"),
        (MEMORIAL_RE, "memorial", 0.85, "Memorial / funeral-related"),
        (BIRTHDAY_RE, "birthday", 0.8, "Birthday celebration / well-wishes"),
        (CONF_RE, "conference", 0.8, "Conference / workshop-related"),
        (TRIP_RE, "trip", 0.7, "Trip / travel coordination"),
        (DINNER_RE, "dinner", 0.7, "Dinner / gathering"),
    ):
        result = _hit(rx, type_label, conf, desc)
        if result is not None:
            return result

    return {
        "is_real_event": False,
        "suggested_slug": "",
        "event_name": "",
        "event_type": "other",
        "date": date_str,
        "location": None,
        "description": "",
        "confidence": 0.5,
    }


def run_naming_heuristic() -> dict:
    """Walk pending tier2a-cohort and tier2a-event prompts, fill response files."""
    cohort_prompts = sorted(PENDING_DIR.glob("tier2a-cohort-*.prompt.json"))
    event_prompts = sorted(PENDING_DIR.glob("tier2a-event-*.prompt.json"))
    DONE_DIR.mkdir(parents=True, exist_ok=True)

    cohort_real = 0
    cohort_total = 0
    for p in cohort_prompts:
        cohort_total += 1
        out_path = DONE_DIR / p.name.replace(".prompt.json", ".response.json")
        if out_path.exists():
            continue
        prompt = json.loads(p.read_text())
        result = classify_cohort_heuristic(prompt["data"])
        if result["is_real_cohort"]:
            cohort_real += 1
        out_path.write_text(json.dumps({
            "stage": prompt["stage"], "batch_id": prompt["batch_id"],
            "result": result, "source": "heuristic",
        }, indent=2))

    event_real = 0
    event_total = 0
    for p in event_prompts:
        event_total += 1
        out_path = DONE_DIR / p.name.replace(".prompt.json", ".response.json")
        if out_path.exists():
            continue
        prompt = json.loads(p.read_text())
        result = classify_event_heuristic(prompt["data"])
        if result["is_real_event"]:
            event_real += 1
        out_path.write_text(json.dumps({
            "stage": prompt["stage"], "batch_id": prompt["batch_id"],
            "result": result, "source": "heuristic",
        }, indent=2))

    return {
        "cohort_real": cohort_real, "cohort_total": cohort_total,
        "event_real": event_real, "event_total": event_total,
    }


# ─── Main ───────────────────────────────────────────────────────────────────────

def write_pipeline_log(summary: dict):
    PIPELINE_LOG_MD.parent.mkdir(parents=True, exist_ok=True)
    line = f"\n## Tier 2a — {summary['completed_at']}\n\n```json\n{json.dumps(summary, indent=2)}\n```\n"
    with PIPELINE_LOG_MD.open("a") as f:
        f.write(line)


def main():
    ap = argparse.ArgumentParser(description="Tier 2a: header pass for directory people.")
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--skip-fetch", action="store_true")
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--llm-mode", choices=["prepare", "ingest"], default=None)
    ap.add_argument("--heuristic", action="store_true",
                    help="Run cohort+event naming heuristic over pending prompts and exit.")
    args = ap.parse_args()

    if args.heuristic:
        summary = run_naming_heuristic()
        print(f"cohorts: {summary['cohort_real']}/{summary['cohort_total']} real")
        print(f"events:  {summary['event_real']}/{summary['event_total']} real")
        return 0

    started = now_iso()
    print(f"[tier-2a] starting at {started}")
    conn = open_db(Path(args.db))
    summary = {"started_at": started}

    try:
        directory_emails = [r[0] for r in conn.execute(
            "SELECT email FROM correspondents WHERE tier='directory'"
        ).fetchall()]
        print(f"[tier-2a] directory people: {len(directory_emails):,}")

        if not args.skip_fetch:
            print("[tier-2a] step 1: listing threads per directory person ...")
            t0 = time.time()
            per_person = gather_thread_ids_for_directory(gmail_service, directory_emails, workers=8)
            unique_msg_ids = sorted({m for s in per_person.values() for m in s})
            print(f"[tier-2a] unique message ids to fetch: {len(unique_msg_ids):,} (in {time.time()-t0:.0f}s)")

            print("[tier-2a] step 2: fetching headers (parallel) ...")
            t0 = time.time()
            messages = fetch_headers(gmail_service, unique_msg_ids, workers=12)
            print(f"[tier-2a] fetched {len(messages):,} in {time.time()-t0:.0f}s")

            print("[tier-2a] upserting threads ...")
            n_threads = upsert_threads_from_messages(conn, messages)
            conn.commit()
            print(f"[tier-2a] thread rows touched: {n_threads:,}")
            summary["thread_rows"] = n_threads

        print("[tier-2a] step 3: cohort detection ...")
        cands = detect_cohort_candidates(conn)
        print(f"[tier-2a] cohort candidates: {len(cands)}")
        summary["cohort_candidates"] = len(cands)
        if not args.skip_llm and args.llm_mode == "prepare":
            n = prepare_cohort_prompts(cands)
            print(f"          cohort prompts written: {n}")
            summary["cohort_prompts_written"] = n
        elif not args.skip_llm and args.llm_mode == "ingest":
            llm_c = ingest_cohort_responses(conn)
            conn.commit()
            for k, v in llm_c.items():
                print(f"          {k:30s} {v}")
            summary["cohorts"] = llm_c

        print("[tier-2a] step 4: event detection ...")
        evs = detect_event_candidates(conn)
        print(f"[tier-2a] event candidates: {len(evs)}")
        summary["event_candidates"] = len(evs)
        if not args.skip_llm and args.llm_mode == "prepare":
            n = prepare_event_prompts(evs)
            print(f"          event prompts written: {n}")
            summary["event_prompts_written"] = n
        elif not args.skip_llm and args.llm_mode == "ingest":
            llm_e = ingest_event_responses(conn)
            conn.commit()
            for k, v in llm_e.items():
                print(f"          {k:30s} {v}")
            summary["events"] = llm_e

        print("[tier-2a] step 5: intro candidates (subject regex) ...")
        n_intro = find_intro_candidates(conn)
        conn.commit()
        print(f"[tier-2a] intro candidates: {n_intro}")
        summary["intro_candidates"] = n_intro

        completed = now_iso()
        summary["completed_at"] = completed
        conn.execute(
            """INSERT INTO pipeline_runs (tier, started_at, completed_at, inputs_summary, outputs_summary)
               VALUES ('2a', ?, ?, ?, ?)""",
            (started, completed, json.dumps({"db": args.db}), json.dumps(summary, default=str)),
        )
        conn.commit()
        write_pipeline_log(summary)
        print(f"[tier-2a] done. Log: {PIPELINE_LOG_MD}")
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main() or 0)

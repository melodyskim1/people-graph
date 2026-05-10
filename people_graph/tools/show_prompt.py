"""Print a compact view of a tier2b person prompt.

Usage: python3 -m people_graph.tools.show_prompt <person_id>
Prints just the data (no instructions, trimmed bodies) for the LLM to consume.
"""

import json
import sys

from people_graph.config import PENDING_DIR


def main():
    if len(sys.argv) < 2:
        print("usage: show_prompt.py <person_id> [<person_id> ...]")
        sys.exit(1)

    for person_id in sys.argv[1:]:
        path = PENDING_DIR / f"tier2b-person-{person_id}.prompt.json"
        if not path.exists():
            print(f"### NOT FOUND: {person_id}")
            continue
        d = json.load(open(path))
        data = d["data"]
        print(f"### {data['person_id']}  |  {data['canonical_name']}")
        print(f"emails:  {data['emails']}")
        m = data.get("metrics") or {}
        rr = m.get("reply_rate") or 0
        last = max([x for x in [m.get("inbound_newest"), m.get("outbound_newest")] if x] or ["?"])
        first = min([x for x in [m.get("inbound_oldest"), m.get("outbound_oldest")] if x] or ["?"])
        print(f"metrics: in={m.get('inbound_count')} out={m.get('outbound_count')} reply={rr:.2f} "
              f"first={first} last={last} dsc={m.get('days_since_contact')} tier={m.get('relationship_tier')}")
        print(f"cohorts: {data.get('cohort_memberships') or []}")
        print(f"events:  {data.get('event_memberships') or []}")
        if data.get("life_events"):
            print("life_events:")
            for le in data["life_events"]:
                print(f"  - {le.get('date')} | {le.get('event_type')} | {le.get('subject')!r} (conf={le.get('confidence')})")
        subs = data.get("sample_subjects") or []
        if subs:
            print("sample_subjects:")
            for s in subs[:15]:
                print(f"  - {s!r}")
        excerpts = data.get("thread_excerpts") or []
        if excerpts:
            print(f"thread_excerpts ({len(excerpts)}):")
            for t in excerpts:
                b = (t.get("body") or "")[:400].replace("\n", " ")
                print(f"  [{t.get('date')}] {t.get('subject', '')!r}")
                if b:
                    print(f"     {b}")
        print()


if __name__ == "__main__":
    main()

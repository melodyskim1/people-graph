"""Print a compact view of one or more lite-narration prompt files.
Strips instructions + existing_person_file (which is already accessible via Read).
"""

import json
import sys

from people_graph.config import PENDING_DIR


def main():
    if len(sys.argv) < 2:
        print("usage: show_lite_prompt.py <person_id> [<person_id> ...]")
        sys.exit(1)
    for pid in sys.argv[1:]:
        f = PENDING_DIR / f"tier2b-narrate-lite-{pid}.prompt.json"
        if not f.exists():
            print(f"### NOT FOUND: {pid}")
            continue
        d = json.loads(f.read_text())["data"]
        print(f"### {d['person_id']}  |  {d['canonical_name']}  ({d['source']})")
        print(f"file: {d.get('existing_file_path')}")
        m = d.get("metrics", {})
        print(f"metrics: in={m.get('inbound')} out={m.get('outbound')} "
              f"first={m.get('first_contact')} last={m.get('last_contact')} "
              f"total={m.get('total_messages')} sampled_to={m.get('sampled_to')}")
        print()
        print("--- existing person file (preview) ---")
        ex = d.get("existing_person_file", "")[:1500]
        print(ex)
        print()
        print("--- messages ---")
        for msg in d.get("messages", []):
            print(f"  {msg['date'][:16]}  {msg['dir']:>4}: {msg['text'][:180]}")
        print()


if __name__ == "__main__":
    main()

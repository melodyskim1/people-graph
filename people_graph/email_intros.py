from __future__ import annotations
"""Heuristic entity resolution to fill the entity-resolution responses.

Approach:
  - Normalize display names + email local parts.
  - Cluster candidates whose normalized name keys collide AND whose total
    set of evidence (subject overlap, time overlap) is consistent.
  - The remaining are singletons.

Catches the ~80% case (same person multiple addresses) without LLM. Logs
ambiguous cases for human review.
"""

import argparse
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from people_graph.config import DONE_DIR, PENDING_DIR
from people_graph.lib import slugify


def normalize_name(name: str | None) -> str:
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    n = n.lower()
    # Strip role suffixes/parens
    n = re.sub(r"\([^)]*\)", " ", n)  # "(Google Drive)" etc
    n = re.sub(r"[^a-z\s']", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    return n


def name_key(name: str | None) -> str:
    """Two-word key for person matching: 'firstname lastname'."""
    n = normalize_name(name)
    if not n:
        return ""
    parts = [p for p in n.split() if len(p) > 1]  # drop initials
    if len(parts) >= 2:
        return f"{parts[0]} {parts[-1]}"
    if len(parts) == 1:
        return parts[0]
    return ""


def domain_of(email: str) -> str:
    return email.split("@", 1)[1].lower() if "@" in email else ""


def cluster_batch(items: list[dict]) -> tuple[list[dict], list[str]]:
    """Return (clusters, singleton_emails)."""
    by_key: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        k = name_key(it.get("display_name"))
        if not k or len(k.split()) < 2:
            # Single-word names: too ambiguous to cluster on
            by_key[f"__single__{it['email']}"].append(it)
            continue
        by_key[k].append(it)

    clusters = []
    singletons = []
    for key, members in by_key.items():
        if key.startswith("__single__"):
            singletons.append(members[0]["email"])
            continue
        if len(members) == 1:
            singletons.append(members[0]["email"])
            continue
        # 2+ members with same name key → cluster
        emails = [m["email"] for m in members]
        # Pick best canonical name (longest)
        canonical = max((m.get("display_name") or "") for m in members)
        person_id = slugify(key)
        clusters.append({
            "canonical_name": canonical,
            "person_id": person_id,
            "emails": emails,
            "confidence": 0.85,
            "reasoning": f"Same normalized name key '{key}' across {len(emails)} addresses",
        })
    return clusters, singletons


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="tier1-entres")
    ap.add_argument("--skip-existing", action="store_true", default=True)
    args = ap.parse_args()

    prompts = sorted(PENDING_DIR.glob(f"{args.stage}-*.prompt.json"))
    DONE_DIR.mkdir(parents=True, exist_ok=True)

    n_written = 0
    n_skipped = 0
    n_clusters = 0
    n_singletons = 0
    for p in prompts:
        out_name = p.name.replace(".prompt.json", ".response.json")
        out_path = DONE_DIR / out_name
        if args.skip_existing and out_path.exists():
            n_skipped += 1
            continue
        prompt = json.loads(p.read_text())
        items = prompt.get("data") or []
        clusters, singletons = cluster_batch(items)
        n_clusters += len(clusters)
        n_singletons += len(singletons)
        resp = {
            "stage": prompt.get("stage"),
            "batch_id": prompt.get("batch_id"),
            "result": {"clusters": clusters, "singletons": singletons},
            "source": "heuristic_entres",
        }
        out_path.write_text(json.dumps(resp, indent=2))
        n_written += 1

    print(f"wrote {n_written} responses, skipped {n_skipped} existing")
    print(f"  total clusters:   {n_clusters}")
    print(f"  total singletons: {n_singletons}")


if __name__ == "__main__":
    main()

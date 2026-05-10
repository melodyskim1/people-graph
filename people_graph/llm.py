"""LLM-via-Claude-Code workflow.

Each LLM step writes one or more prompt JSON files to `archive/llm-jobs/pending/`.
Claude (in this Claude Code session) reads each prompt, produces a response, and
writes it to `archive/llm-jobs/done/`. An ingest function reads the response files
and updates SQLite.

This avoids needing an Anthropic API key — the LLM work happens via the assistant
in this conversation.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from people_graph.config import DONE_DIR, PENDING_DIR


def ensure_dirs():
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    DONE_DIR.mkdir(parents=True, exist_ok=True)


def write_prompt(stage: str, batch_id: str, payload: dict) -> Path:
    ensure_dirs()
    p = PENDING_DIR / f"{stage}-{batch_id}.prompt.json"
    p.write_text(json.dumps(payload, indent=2, default=str))
    return p


def list_pending(stage: str | None = None) -> list[Path]:
    ensure_dirs()
    pat = f"{stage}-*.prompt.json" if stage else "*.prompt.json"
    return sorted(PENDING_DIR.glob(pat))


def list_done(stage: str | None = None) -> list[Path]:
    ensure_dirs()
    pat = f"{stage}-*.response.json" if stage else "*.response.json"
    return sorted(DONE_DIR.glob(pat))


def read_response(prompt_path: Path) -> dict | None:
    """Given a prompt path, return the matching response dict (or None if not yet written)."""
    name = prompt_path.name.replace(".prompt.json", ".response.json")
    rp = DONE_DIR / name
    if not rp.exists():
        return None
    try:
        return json.loads(rp.read_text())
    except Exception as e:
        print(f"[llm] could not parse {rp}: {e}")
        return None


def parse_loose_json(text: str) -> dict:
    """Strip code fences if present, then json.loads."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)

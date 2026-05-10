"""Configuration loader for people-graph.

Loads `config/default.yaml` and optionally overlays `config/local.yaml`
(deep-merged) from the repo root. Resolves ${HOME}, ${VAULT_BASE},
${PROJECT_DIR}, ${DATA_DIR} variable substitutions in path strings.

Exposes a singleton `CONFIG` dict and a set of convenience constants.
Importing this module never fails when config/local.yaml is missing —
that's the normal state for a fresh checkout.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml


# ─── Locate the repo root ───────────────────────────────────────────────────────

# people_graph/config.py → repo root is the parent of the people_graph/ directory.
_THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = _THIS_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"
DEFAULT_YAML = CONFIG_DIR / "default.yaml"
LOCAL_YAML = CONFIG_DIR / "local.yaml"


# ─── Loaders + merging ──────────────────────────────────────────────────────────

def _deep_merge(base: dict, overlay: dict) -> dict:
    """Recursively merge `overlay` into `base`. Returns a new dict."""
    out = dict(base)
    for k, v in overlay.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        return {}
    return data


def _load_config() -> dict:
    base = _load_yaml(DEFAULT_YAML)
    overlay = _load_yaml(LOCAL_YAML)
    return _deep_merge(base, overlay)


CONFIG: dict = _load_config()


# ─── Path resolution ────────────────────────────────────────────────────────────

_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def _resolve_path_str(value: str, extra_vars: dict | None = None) -> str:
    """Resolve ${VAR} substitutions plus ~ expansion in a path string."""
    if value is None:
        return value
    extra_vars = extra_vars or {}
    env = dict(os.environ)
    env.update(extra_vars)

    def repl(m):
        name = m.group(1)
        if name in extra_vars:
            return str(extra_vars[name])
        if name in env:
            return env[name]
        # leave it for os.path.expandvars to handle (or just leave literal)
        return m.group(0)

    s = _VAR_RE.sub(repl, value)
    s = os.path.expandvars(s)
    s = os.path.expanduser(s)
    return s


def _path(value: str, extra_vars: dict | None = None) -> Path:
    return Path(_resolve_path_str(value, extra_vars))


# ─── Convenience constants ──────────────────────────────────────────────────────

_paths_cfg = CONFIG.get("paths", {}) or {}
_user_cfg = CONFIG.get("user", {}) or {}
_time_cfg = CONFIG.get("time_windows", {}) or {}
_sampling_cfg = CONFIG.get("sampling", {}) or {}
_heur_cfg = CONFIG.get("heuristics", {}) or {}
_family_cfg = CONFIG.get("family", {}) or {}
_style_cfg = CONFIG.get("style", {}) or {}

VAULT_BASE: Path = _path(_paths_cfg.get("vault_base", "${HOME}/people-graph-vault"))
DATA_DIR: Path = _path(
    _paths_cfg.get("data_dir", "${HOME}/.people-graph"),
    extra_vars={"VAULT_BASE": str(VAULT_BASE)},
)
OAUTH_DIR: Path = _path(
    _paths_cfg.get("oauth_dir", "${HOME}/.config/people-graph"),
    extra_vars={"VAULT_BASE": str(VAULT_BASE), "DATA_DIR": str(DATA_DIR)},
)

PEOPLE_DIR: Path = VAULT_BASE / _paths_cfg.get("people_subdir", "people")
EVENTS_DIR: Path = VAULT_BASE / _paths_cfg.get("events_subdir", "people/events")
GROUPS_DIR: Path = VAULT_BASE / _paths_cfg.get("groups_subdir", "people/groups")

DB_PATH: Path = DATA_DIR / "people_graph.sqlite"
PENDING_DIR: Path = DATA_DIR / "archive" / "llm-jobs" / "pending"
DONE_DIR: Path = DATA_DIR / "archive" / "llm-jobs" / "done"
RAW_DIR: Path = DATA_DIR / "archive" / "raw"


# ─── User identity ──────────────────────────────────────────────────────────────

USER_NAME: str = _user_cfg.get("name") or "you"
USER_EMAILS: list = list(_user_cfg.get("email_addresses") or [])

# Pre-compile beeper-self regexes (or store the patterns as compiled objects).
BEEPER_SELF_PATTERNS: list = []
for _pat in (_user_cfg.get("beeper_self_patterns") or []):
    try:
        BEEPER_SELF_PATTERNS.append(re.compile(_pat))
    except re.error:
        # Skip patterns that don't compile rather than blow up at import.
        pass


# ─── Time windows + sampling ────────────────────────────────────────────────────

MESSAGE_HISTORY_YEARS: int = int(_time_cfg.get("message_history_years") or 5)
EMAIL_HISTORY_YEARS = _time_cfg.get("email_history_years")  # may be None

MAX_PER_QUARTER: int = int(_sampling_cfg.get("max_per_quarter") or 120)
MAX_LITE: int = int(_sampling_cfg.get("max_lite") or 150)
RECENT_MESSAGE_LIMIT: int = int(_sampling_cfg.get("recent_message_limit") or 10)
MIN_MSGS_NARRATE_MESSAGING: int = int(_sampling_cfg.get("min_messages_to_narrate_messaging") or 100)
MIN_MSGS_NARRATE_EMAIL: int = int(_sampling_cfg.get("min_messages_to_narrate_email") or 25)


# ─── Protection lists ───────────────────────────────────────────────────────────

PROTECTED_PERSON_IDS: set = set(CONFIG.get("protected_person_ids") or [])
PROTECTED_DOMAINS: set = set(CONFIG.get("protected_domains") or [])
PROTECTED_SENDER_PATTERNS: list = list(CONFIG.get("protected_sender_patterns") or [])


# ─── Heuristic keyword sets ─────────────────────────────────────────────────────

FAITH_KEYWORDS: list = list(_heur_cfg.get("faith_keywords") or [])
WORKPLACE_KEYWORDS: list = list(_heur_cfg.get("workplace_keywords") or [])
EVENT_KEYWORDS: dict = dict(_heur_cfg.get("event_keywords") or {})


# ─── Family ─────────────────────────────────────────────────────────────────────

FAMILY_ADDRESSES: dict = dict(_family_cfg.get("addresses") or {})
FAMILY_COHORT_ID: str = _family_cfg.get("cohort_id") or "family"
FAMILY_COHORT_NAME: str = _family_cfg.get("cohort_name") or "Family"


# ─── Output style ───────────────────────────────────────────────────────────────

STYLE_VOICE: str = _style_cfg.get("voice") or "wikipedia"
STYLE_PII_POSTURE: str = _style_cfg.get("pii_posture") or "conservative"
STYLE_SECTIONS: list = list(_style_cfg.get("sections") or [])

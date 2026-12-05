"""Project-wide configuration: paths and YAML config loading.

Credential policy (plan §7.1, hard requirement): no secret is ever read from
or written to a file anywhere in this project. Config files may name the
environment variable a client should read (see config/agent_config.yaml
-> credentials); only require_env() supplies the actual value, straight from
the process environment. There is deliberately no .env file and nothing here
reads one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]

CONFIG_DIR = PROJECT_ROOT / "config"

# One codebase, several paper accounts. TRADING_PROFILE (unset = "main") picks
# whose files a process reads and writes: "main" keeps the original paths, any
# other profile lives under profiles/<name>/ with its own data/ and reports/,
# and config/profiles/<name>/*.yaml is merged over the base config (the
# credentials section there names that account's own env vars).
PROFILE = (os.environ.get("TRADING_PROFILE") or "main").strip().lower()
MAIN_PROFILE = "main"


def profile_root(profile: str = PROFILE) -> Path:
    return PROJECT_ROOT if profile == MAIN_PROFILE else PROJECT_ROOT / "profiles" / profile


DATA_DIR = profile_root() / "data"
RAW_DATA_DIR = DATA_DIR / "raw"
PROCESSED_DATA_DIR = DATA_DIR / "processed"
RECOMMENDATIONS_DIR = DATA_DIR / "recommendations"
APPROVALS_DIR = DATA_DIR / "approvals"
TRADES_DIR = DATA_DIR / "trades"
PERFORMANCE_DIR = DATA_DIR / "performance"
# Third-party reference data (sector, fundamentals, earnings dates) is the same
# for every account, so every profile shares the main cache.
REFERENCE_DIR = PROJECT_ROOT / "data" / "reference"

REPORTS_DIR = profile_root() / "reports"
LOGS_DIR = PROJECT_ROOT / "logs"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_yaml(name: str, profile: str = PROFILE) -> dict[str, Any]:
    path = CONFIG_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"Missing config file: {path}")
    data = yaml.safe_load(path.read_text()) or {}
    overlay = CONFIG_DIR / "profiles" / profile / name
    if profile != MAIN_PROFILE and overlay.exists():
        data = _deep_merge(data, yaml.safe_load(overlay.read_text()) or {})
    return data


def load_watchlist() -> list[str]:
    return list(_load_yaml("watchlist.yaml").get("tickers", []))


def load_risk_limits(profile: str = PROFILE) -> dict[str, Any]:
    return _load_yaml("risk_limits.yaml", profile)


def load_agent_config(profile: str = PROFILE) -> dict[str, Any]:
    return _load_yaml("agent_config.yaml", profile)


def alpaca_credential_env_vars(profile: str = PROFILE) -> tuple[str, str]:
    """The env var NAMES holding a profile's Alpaca keys (never the values)."""
    creds = load_agent_config(profile).get("credentials") or {}
    return (
        creds.get("alpaca_key_id_env_var", "APCA_API_KEY_ID"),
        creds.get("alpaca_secret_key_env_var", "APCA_API_SECRET_KEY"),
    )


def configured_profiles() -> list[str]:
    """main plus every profile with a config/profiles/<name>/ directory."""
    extra = sorted(p.name for p in (CONFIG_DIR / "profiles").glob("*") if p.is_dir())
    return [MAIN_PROFILE] + [p for p in extra if p != MAIN_PROFILE]


def require_env(var_name: str) -> str:
    """Read a required credential from the environment; fail fast if missing.

    Never falls back to a file, a default, or a prompt — secrets live only in
    the process environment for the life of the run (plan §7.1).
    """
    value = os.environ.get(var_name)
    if not value:
        raise RuntimeError(
            f"Required environment variable {var_name!r} is not set. "
            "Set it in your shell/session environment — never in a file."
        )
    return value

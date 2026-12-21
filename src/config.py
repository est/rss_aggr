"""TOML configuration loading and validation."""
from __future__ import annotations

from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib


def _check_int(config: dict, section: str, key: str, *, minimum: int = 0):
    value = config.get(section, {}).get(key)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(
            f"config [{section}] {key} must be an integer >= {minimum}, got {value!r}"
        )


def _check_bool(config: dict, section: str, key: str):
    value = config.get(section, {}).get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"config [{section}] {key} must be a boolean, got {value!r}")


def _check_str(config: dict, section: str, key: str):
    value = config.get(section, {}).get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"config [{section}] {key} must be a string, got {value!r}")


def validate_config(config: dict) -> dict:
    """Validate known config keys and fail loudly on malformed values.

    Unknown keys are ignored for forward compatibility, but known keys with
    wrong types/ranges are rejected instead of silently degrading behaviour.
    """
    if not isinstance(config, dict):
        raise ValueError("config root must be a table")

    ai = config.get("ai")
    if ai is not None and not isinstance(ai, dict):
        raise ValueError("config [ai] must be a table")
    _check_bool(config, "ai", "enabled")
    _check_str(config, "ai", "provider")
    _check_str(config, "ai", "model")
    _check_str(config, "ai", "base_url")
    _check_str(config, "ai", "api_key_env")

    for key in ("timeout_seconds", "keep_days", "max_workers", "full_text_timeout_seconds"):
        _check_int(config, "fetch", key, minimum=1)
    _check_int(config, "fetch", "full_text_min_chars", minimum=0)
    _check_int(config, "fetch", "full_text_max_per_feed", minimum=0)
    _check_str(config, "fetch", "user_agent")
    mode = config.get("fetch", {}).get("full_text_mode")
    if mode is not None and mode not in ("off", "short", "always"):
        raise ValueError(
            f"config [fetch] full_text_mode must be off|short|always, got {mode!r}"
        )

    skip_titles = config.get("filter", {}).get("skip_titles")
    if skip_titles is not None and (
        not isinstance(skip_titles, list)
        or any(not isinstance(item, str) for item in skip_titles)
    ):
        raise ValueError("config [filter] skip_titles must be a list of strings")
    _check_str(config, "filter", "skip_prompt")
    for key in (
        "skip_no_full_text",
        "quality_filter",
        "skip_link_roundups",
    ):
        _check_bool(config, "filter", key)
    for key in ("min_full_text_chars", "no_full_text_after", "quality_reject_after"):
        _check_int(config, "filter", key, minimum=0)

    for key in (
        "max_feeds",
        "max_articles",
        "max_entries_per_feed",
        "max_backlog",
        "fetch_interval_hours",
        "disable_after_failures",
    ):
        _check_int(config, "limits", key, minimum=0)
    for key in ("max_workers", "freshness_hours", "fetch_deadline_seconds"):
        _check_int(config, "limits", key, minimum=1)

    categories = config.get("category", [])
    if not isinstance(categories, list):
        raise ValueError("config [[category]] must be an array of tables")
    for item in categories:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("each [[category]] must have a string name")

    storage = config.get("storage")
    if storage is not None and not isinstance(storage, dict):
        raise ValueError("config [storage] must be a table")
    return config


def load_config(path: str | Path = "config.toml") -> dict:
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    return validate_config(data)

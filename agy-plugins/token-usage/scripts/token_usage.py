#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Parse Antigravity conversation transcripts and report token/model/cost usage.

Zero-dependency Python 3 (3.9+) module and CLI that computes uncached input,
cache read, optional cache write, output, thinking (informational), total
tokens, and API-equivalent USD cost (with cache savings and unpriced tracking)
per model for an Antigravity conversation, including any spawned subagents
whose transcripts are accessible.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cost_attribution  # noqa: E402
import history_index  # noqa: E402
import preferences  # noqa: E402
import speed_telemetry  # noqa: E402
import unified_rollup  # noqa: E402

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)

SUBAGENT_TOOL_NAMES = frozenset({"invoke_subagent", "run_workflow"})

# Match a UUID near known conversation-ID markers in tool responses.
SUBAGENT_ID_CONTEXT_RE = re.compile(
    r"(?:conversation[_ ]?id|conversation://)[^0-9a-f]{0,24}"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

# Matches <app_data>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl
TRANSCRIPT_SUBPATH = Path(".system_generated") / "logs" / "transcript.jsonl"
TRANSCRIPT_FULL_SUBPATH = Path(".system_generated") / "logs" / "transcript_full.jsonl"

DEFAULT_APP_DATA_SUBDIRS = (
    "antigravity-cli",
    "antigravity",
    "antigravity-ide",
)

MAX_TRANSCRIPT_BYTES = 256 * 1024 * 1024  # 256 MiB defensive cap for regular files

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_CONTROL_CHARS_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_MD_ESCAPE_RE = re.compile(r"([\\|`\[\]<>*_~$])")

DEFAULT_ALL_HOURS = 24.0
_ALL_DEFAULT_SENTINEL = "__DEFAULT__"
_BREAKDOWN_DEFAULT_SENTINEL = object()
BUCKET_WINDOW_ALIASES: Dict[str, str] = {
    "5h": "5h",
    "5hr": "5h",
    "5-hour": "5h",
    "5hour": "5h",
    "weekly": "weekly",
    "week": "weekly",
}
BUCKET_DURATIONS: Dict[str, timedelta] = {
    "5h": timedelta(hours=5),
    "weekly": timedelta(days=7),
}
_MAX_QUOTA_WINDOW_DAYS = 366.0
_QUOTA_WINDOW_DURATION_RE = re.compile(
    r"^(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$",
    re.IGNORECASE,
)
_QUOTA_HOUR_BUCKET_ALIAS_RE = re.compile(
    r"^(?P<num>\d+(?:\.\d+)?)(?:\s*-\s*|\s*)(?:hr|hrs|hour|hours)$",
    re.IGNORECASE,
)
_SHORT_DURATION_WINDOW_LABEL_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?-(?:Minute|Hour|Day)|Daily|Weekly|Monthly)$",
    re.IGNORECASE,
)
_WINDOW_SPEC_HELP = (
    "expected hours, '<N>h', '<N>d', '5h', 'weekly', 'bucket:<dur>', '<N>-hour', or 'all'"
)
PBTXT_TITLE_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')

CONTEXT_WARNING_PERCENT = 80.0

DEFAULT_MODEL_CATALOG_PATH = Path(__file__).resolve().parent / "model_catalog.json"
DEFAULT_PRICING_CATALOG_PATH = DEFAULT_MODEL_CATALOG_PATH
MODEL_PRICING_MAX_RATE = 10_000.0
_PROVIDER_PREFIXES = ("models/", "google/", "anthropic/", "openai/")
_SAFE_DATE_SUFFIX_RE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")
_SAFE_PREVIEW_DATE_SUFFIX_RE = re.compile(r"-preview-\d{2}-\d{2}$")
_SAFE_VERSION_SUFFIX_RE = re.compile(r"-(?:00[1-9]|latest)$")
_SAFE_EFFORT_SUFFIX_RE = re.compile(r"-(?:xhigh|high|medium|low|max)$")
_BUILTIN_PRICING_CATALOG_CACHE: Optional[Dict[str, Any]] = None


def _parse_env_model_context_limits(
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, int]:
    """Parse TOKEN_USAGE_MODEL_CONTEXT_LIMITS JSON mapping into {prefix: positive int}."""
    environ = env if env is not None else os.environ
    raw = environ.get("TOKEN_USAGE_MODEL_CONTEXT_LIMITS")
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    limits: Dict[str, int] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            continue
        limits[key.strip().lower()] = val
    return limits


def resolve_model_max_context(
    model: Optional[str],
    override_max_tokens: Optional[int] = None,
    runtime_max_tokens: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Resolve maximum context window tokens and source for the given model."""
    if override_max_tokens is not None:
        if isinstance(override_max_tokens, bool) or not isinstance(override_max_tokens, int) or override_max_tokens <= 0:
            raise ValueError(
                f"max_context_tokens must be a positive integer, got {override_max_tokens!r}"
            )
        return override_max_tokens, "override"

    if (
        runtime_max_tokens is not None
        and not isinstance(runtime_max_tokens, bool)
        and isinstance(runtime_max_tokens, int)
        and runtime_max_tokens > 0
    ):
        return runtime_max_tokens, "runtime"

    model_raw = model.strip() if isinstance(model, str) else ""
    model_key = model_raw.lower()
    if not model_key:
        return None, None

    env_limits = _parse_env_model_context_limits(env)
    if env_limits:
        if model_key in env_limits:
            return env_limits[model_key], "env_override"
        best_prefix: Optional[str] = None
        for prefix in env_limits:
            if model_key.startswith(prefix):
                if best_prefix is None or len(prefix) > len(best_prefix):
                    best_prefix = prefix
        if best_prefix is not None:
            return env_limits[best_prefix], "env_override"

    catalog = (
        pricing_catalog
        if pricing_catalog is not None
        else load_pricing_catalog(env=env)
    )
    context_limits: Mapping[str, int] = catalog.get("context_limits") or {}
    context_prefixes: Sequence[Tuple[str, int]] = catalog.get("context_prefixes") or ()
    placeholders: Mapping[str, str] = catalog.get("placeholders") or {}

    candidates = _model_slug_candidates(model_raw, placeholders)
    for cand in candidates:
        if cand in context_limits:
            return context_limits[cand], "model_catalog"

    for cand in candidates:
        cur = cand
        for _ in range(4):
            nxt = _strip_safe_model_suffix(cur)
            if not nxt:
                break
            cur = nxt
            if cur in context_limits:
                return context_limits[cur], "model_catalog"

    for cand in candidates:
        for prefix, limit in context_prefixes:
            if cand.startswith(prefix):
                return limit, "model_catalog"

    return None, None


def _parse_pricing_rate(value: Any) -> Optional[float]:
    """Validate a USD-per-1M-tokens rate (finite non-boolean in [0, 10000])."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    rate = float(value)
    if not math.isfinite(rate) or rate < 0.0 or rate > MODEL_PRICING_MAX_RATE:
        return None
    return rate


def _first_present_rate(mapping: Mapping[str, Any], keys: Tuple[str, ...]) -> Tuple[bool, Optional[float]]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return True, _parse_pricing_rate(mapping[key])
    return False, None


def _normalize_pricing_phase(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return None
    inp = _parse_pricing_rate(raw.get("input"))
    cache_present, cache = _first_present_rate(raw, ("cache", "cache_read", "cacheRead"))
    out = _parse_pricing_rate(raw.get("output"))
    if inp is None or not cache_present or cache is None or out is None:
        return None
    if inp == 0.0 and out == 0.0:
        return None
    cw_present, cw = _first_present_rate(
        raw, ("cache_write", "cacheWrite", "cache_creation", "cacheCreation")
    )
    if cw_present and cw is None:
        return None
    cache_write = cw if cw_present and cw is not None else inp

    from_dt: Optional[datetime] = None
    if raw.get("from") is not None:
        from_dt = _parse_iso_timestamp(raw.get("from"))
        if from_dt is None:
            return None
    until_dt: Optional[datetime] = None
    if raw.get("until") is not None:
        until_dt = _parse_iso_timestamp(raw.get("until"))
        if until_dt is None:
            return None
    if from_dt is None and until_dt is None:
        return None
    if from_dt is not None and until_dt is not None and from_dt >= until_dt:
        return None
    return {
        "from_dt": from_dt,
        "until_dt": until_dt,
        "input": inp,
        "cache": cache,
        "cache_write": cache_write,
        "output": out,
    }


def _normalize_pricing_entry(
    raw: Any,
    matched_model: str,
    source: str,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return None
    inp = _parse_pricing_rate(raw.get("input"))
    cache_present, cache = _first_present_rate(raw, ("cache", "cache_read", "cacheRead"))
    out = _parse_pricing_rate(raw.get("output"))
    if inp is None or not cache_present or cache is None or out is None:
        return None
    if inp == 0.0 and out == 0.0:
        return None
    cw_present, cw = _first_present_rate(
        raw, ("cache_write", "cacheWrite", "cache_creation", "cacheCreation")
    )
    if cw_present and cw is None:
        return None
    cache_write = cw if cw_present and cw is not None else inp

    phases: List[Dict[str, Any]] = []
    raw_phases = raw.get("phases")
    if isinstance(raw_phases, list):
        for ph in raw_phases:
            normalized_ph = _normalize_pricing_phase(ph)
            if normalized_ph is not None:
                phases.append(normalized_ph)

    return {
        "input": inp,
        "cache": cache,
        "cache_write": cache_write,
        "output": out,
        "phases": phases,
        "matched_model": matched_model,
        "source": source,
    }


def _parse_positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _parse_pricing_payload(
    payload: Any,
    source: str,
) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "pricing": {},
        "context_limits": {},
        "context_prefixes": [],
        "placeholders": {},
        "model_families": {},
        "channel": None,
        "catalog_version": None,
    }
    if not isinstance(payload, Mapping):
        return empty

    pricing: Dict[str, Dict[str, Any]] = {}
    context_limits: Dict[str, int] = {}
    model_families: Dict[str, str] = {}

    if isinstance(payload.get("models"), Mapping):
        for key, val in payload["models"].items():
            if not isinstance(key, str) or not key.strip() or not isinstance(val, Mapping):
                continue
            norm_key = key.strip().lower()
            raw_fam = val.get("family")
            if isinstance(raw_fam, str) and raw_fam.strip():
                model_families[norm_key] = raw_fam.strip().lower()
            max_ctx = _parse_positive_int(val.get("max_context_tokens"))
            if max_ctx is not None:
                context_limits[norm_key] = max_ctx
            raw_pricing_block = val.get("pricing") if isinstance(val.get("pricing"), Mapping) else val
            entry = _normalize_pricing_entry(raw_pricing_block, matched_model=norm_key, source=source)
            if entry is not None:
                raw_ch = val.get("channel_pricing")
                if isinstance(raw_ch, Mapping):
                    ch_map: Dict[str, Dict[str, Any]] = {}
                    for ch_name, ch_val in raw_ch.items():
                        if not isinstance(ch_name, str) or not ch_name.strip():
                            continue
                        ch_entry = _normalize_pricing_entry(
                            ch_val, matched_model=norm_key, source=f"{source}:{ch_name.strip().lower()}"
                        )
                        if ch_entry is not None:
                            ch_map[ch_name.strip().lower()] = ch_entry
                    if ch_map:
                        entry["channel_pricing"] = ch_map
                pricing[norm_key] = entry
    else:
        if "pricing" in payload:
            raw_pricing = payload.get("pricing")
        elif "placeholders" in payload or "context_prefixes" in payload:
            raw_pricing = {}
        else:
            raw_pricing = payload

        if isinstance(raw_pricing, Mapping):
            for key, val in raw_pricing.items():
                if not isinstance(key, str) or not key.strip():
                    continue
                norm_key = key.strip().lower()
                if isinstance(val, Mapping):
                    max_ctx = _parse_positive_int(val.get("max_context_tokens"))
                    if max_ctx is not None:
                        context_limits[norm_key] = max_ctx
                entry = _normalize_pricing_entry(val, matched_model=norm_key, source=source)
                if entry is not None:
                    pricing[norm_key] = entry

    context_prefixes: List[Tuple[str, int]] = []
    raw_prefixes = payload.get("context_prefixes")
    if isinstance(raw_prefixes, Mapping):
        for key, val in raw_prefixes.items():
            if not isinstance(key, str) or not key.strip():
                continue
            limit = _parse_positive_int(val)
            if limit is not None:
                context_prefixes.append((key.strip().lower(), limit))

    placeholders: Dict[str, str] = {}
    raw_placeholders = payload.get("placeholders")
    if isinstance(raw_placeholders, Mapping):
        for key, val in raw_placeholders.items():
            if not isinstance(key, str) or not key.strip():
                continue
            if not isinstance(val, Mapping):
                continue
            target_id = val.get("modelId")
            if isinstance(target_id, str) and target_id.strip():
                placeholders[key.strip().upper()] = target_id.strip().lower()

    raw_ver = payload.get("catalogVersion")
    catalog_version = (
        raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
    )
    raw_channel = payload.get("channel")
    channel = (
        raw_channel.strip().lower()
        if isinstance(raw_channel, str) and raw_channel.strip()
        else None
    )
    return {
        "pricing": pricing,
        "context_limits": context_limits,
        "context_prefixes": context_prefixes,
        "placeholders": placeholders,
        "model_families": model_families,
        "channel": channel,
        "catalog_version": catalog_version,
    }


def _load_builtin_pricing_catalog() -> Dict[str, Any]:
    global _BUILTIN_PRICING_CATALOG_CACHE
    if _BUILTIN_PRICING_CATALOG_CACHE is not None:
        return _BUILTIN_PRICING_CATALOG_CACHE
    try:
        raw_text = DEFAULT_MODEL_CATALOG_PATH.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, json.JSONDecodeError):
        _BUILTIN_PRICING_CATALOG_CACHE = {
            "pricing": {},
            "context_limits": {},
            "context_prefixes": [],
            "placeholders": {},
            "model_families": {},
            "channel": None,
            "catalog_version": None,
        }
        return _BUILTIN_PRICING_CATALOG_CACHE

    _BUILTIN_PRICING_CATALOG_CACHE = _parse_pricing_payload(payload, source="catalog")
    return _BUILTIN_PRICING_CATALOG_CACHE


def _merge_catalog_prefixes(
    base: Sequence[Tuple[str, int]],
    override: Sequence[Tuple[str, int]],
) -> List[Tuple[str, int]]:
    if not override:
        return list(base)
    override_keys = {k for k, _ in override}
    return list(override) + [(k, v) for k, v in base if k not in override_keys]


MAX_CATALOG_BYTES = 4 * 1024 * 1024


def _read_bounded_catalog_json(
    path: Path,
    *,
    strict_raise: bool = False,
    allow_symlinks: bool = False,
    check_host_owner_mode: bool = False,
) -> Optional[Mapping[str, Any]]:
    """Read a JSON model/pricing catalog enforcing regular file and 4 MiB cap."""
    raw_str = str(path)
    try:
        if not allow_symlinks and os.name == "nt":
            lst = os.lstat(raw_str)
            if unified_rollup._is_reparse_or_symlink(lst):
                if strict_raise:
                    raise ValueError(f"Pricing file must not be a symlink or reparse point: {path}")
                return None
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        if not allow_symlinks:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(raw_str, flags)
    except FileNotFoundError:
        if strict_raise:
            raise FileNotFoundError(f"Pricing file not found: {path}") from None
        return None
    except OSError as exc:
        if strict_raise:
            raise ValueError(f"Cannot open pricing file {path}: {exc}") from exc
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            if strict_raise:
                raise ValueError(f"Pricing file must be a regular file: {path}")
            return None
        if check_host_owner_mode and hasattr(os, "getuid"):
            if st.st_uid not in unified_rollup._trusted_system_uids() or not unified_rollup.is_safe_posix_mode(st):
                if strict_raise:
                    raise ValueError(f"Pricing file has unsafe owner or permissions: {path}")
                return None
        if st.st_size > MAX_CATALOG_BYTES:
            if strict_raise:
                raise ValueError(f"Pricing file exceeds {MAX_CATALOG_BYTES // (1024 * 1024)} MiB limit: {path}")
            return None
        chunks: List[bytes] = []
        total = 0
        while total <= MAX_CATALOG_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_CATALOG_BYTES:
            if strict_raise:
                raise ValueError(f"Pricing file exceeds {MAX_CATALOG_BYTES // (1024 * 1024)} MiB limit: {path}")
            return None
        raw_text = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        if strict_raise:
            raise ValueError(f"Failed to read pricing file {path}: {exc}") from exc
        return None
    finally:
        os.close(fd)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        if strict_raise:
            raise ValueError(f"Invalid JSON in pricing file {path}: {exc}") from exc
        return None
    if not isinstance(payload, Mapping):
        if strict_raise:
            raise ValueError(f"Pricing file {path} must contain a JSON object.")
        return None
    return payload


def load_pricing_catalog(
    pricing_file: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Load the bundled model catalog merged with host.json, env, and explicit catalog files."""
    builtin = _load_builtin_pricing_catalog()
    pricing: Dict[str, Dict[str, Any]] = dict(builtin["pricing"])
    context_limits: Dict[str, int] = dict(builtin.get("context_limits") or {})
    context_prefixes: List[Tuple[str, int]] = list(builtin.get("context_prefixes") or [])
    placeholders: Dict[str, str] = dict(builtin["placeholders"])
    model_families: Dict[str, str] = dict(builtin.get("model_families") or {})
    channel: Optional[str] = builtin.get("channel")
    catalog_version: Optional[str] = builtin["catalog_version"]
    is_custom_host_catalog = False
    is_custom_catalog = False

    environ = env if env is not None else os.environ

    # Precedence: explicit pricing_file > env vars > host.json model_catalog > bundled.
    host_cat_path = preferences.get_host_model_catalog_path(env=environ)
    if host_cat_path:
        host_payload = _read_bounded_catalog_json(
            Path(host_cat_path),
            strict_raise=False,
            allow_symlinks=False,
            check_host_owner_mode=True,
        )
        if host_payload is not None:
            parsed = _parse_pricing_payload(host_payload, source="pricing_file")
            if (
                parsed["pricing"]
                or parsed["placeholders"]
                or parsed["context_limits"]
                or parsed["context_prefixes"]
            ):
                pricing.update(parsed["pricing"])
                context_limits.update(parsed["context_limits"])
                context_prefixes = _merge_catalog_prefixes(
                    context_prefixes, parsed["context_prefixes"]
                )
                placeholders.update(parsed["placeholders"])
                model_families.update(parsed.get("model_families") or {})
                if parsed["channel"]:
                    channel = parsed["channel"]
                if parsed["catalog_version"]:
                    catalog_version = parsed["catalog_version"]
                is_custom_host_catalog = True
                is_custom_catalog = True

    for env_var in ("TOKEN_USAGE_MODEL_CATALOG", "TOKEN_USAGE_PRICING_FILE"):
        env_file = environ.get(env_var)
        if isinstance(env_file, str) and env_file.strip():
            env_path = Path(env_file.strip()).expanduser()
            env_payload = _read_bounded_catalog_json(env_path, strict_raise=False, allow_symlinks=True)
            if isinstance(env_payload, Mapping):
                parsed = _parse_pricing_payload(env_payload, source="pricing_file")
                if (
                    parsed["pricing"]
                    or parsed["placeholders"]
                    or parsed["context_limits"]
                    or parsed["context_prefixes"]
                ):
                    pricing.update(parsed["pricing"])
                    context_limits.update(parsed["context_limits"])
                    context_prefixes = _merge_catalog_prefixes(
                        context_prefixes, parsed["context_prefixes"]
                    )
                    placeholders.update(parsed["placeholders"])
                    model_families.update(parsed.get("model_families") or {})
                    if parsed["channel"]:
                        channel = parsed["channel"]
                    if parsed["catalog_version"]:
                        catalog_version = parsed["catalog_version"]
                    is_custom_catalog = True

    if pricing_file is not None:
        if not isinstance(pricing_file, str) or not pricing_file.strip():
            raise ValueError(f"Invalid pricing_file: {pricing_file!r}")
        explicit_path = Path(pricing_file.strip()).expanduser()
        explicit_payload = _read_bounded_catalog_json(explicit_path, strict_raise=True, allow_symlinks=True)
        assert explicit_payload is not None
        parsed = _parse_pricing_payload(explicit_payload, source="pricing_file")
        if not parsed["pricing"]:
            raise ValueError(
                f"Pricing file {explicit_path} contains no valid pricing entries."
            )
        pricing.update(parsed["pricing"])
        context_limits.update(parsed["context_limits"])
        context_prefixes = _merge_catalog_prefixes(
            context_prefixes, parsed["context_prefixes"]
        )
        placeholders.update(parsed["placeholders"])
        model_families.update(parsed.get("model_families") or {})
        if parsed["channel"]:
            channel = parsed["channel"]
        if parsed["catalog_version"]:
            catalog_version = parsed["catalog_version"]
        is_custom_catalog = True

    return {
        "pricing": pricing,
        "context_limits": context_limits,
        "context_prefixes": context_prefixes,
        "placeholders": placeholders,
        "model_families": model_families,
        "channel": channel,
        "catalog_version": catalog_version,
        "is_custom_host_catalog": is_custom_host_catalog,
        "is_custom_catalog": is_custom_catalog,
    }


load_model_catalog = load_pricing_catalog


def _parse_env_model_pricing(
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Parse TOKEN_USAGE_MODEL_PRICING JSON mapping into {model_or_prefix: rate dict}."""
    environ = env if env is not None else os.environ
    raw = environ.get("TOKEN_USAGE_MODEL_PRICING")
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    overrides: Dict[str, Dict[str, Any]] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not key.strip():
            continue
        norm_key = key.strip().lower()
        entry = _normalize_pricing_entry(val, matched_model=norm_key, source="env_override")
        if entry is not None:
            overrides[norm_key] = entry
    return overrides


def _resolve_pricing_at(
    entry: Mapping[str, Any],
    at_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    phases = entry.get("phases") or []
    inp = entry["input"]
    cache = entry["cache"]
    cache_write = entry["cache_write"]
    out = entry["output"]
    if phases:
        ts = _utc_now(at_dt)
        for ph in phases:
            from_dt = ph.get("from_dt")
            until_dt = ph.get("until_dt")
            if (from_dt is None or ts >= from_dt) and (until_dt is None or ts < until_dt):
                inp = ph["input"]
                cache = ph["cache"]
                cache_write = ph["cache_write"]
                out = ph["output"]
                break
    return {
        "input": float(inp),
        "cache": float(cache),
        "cache_write": float(cache_write),
        "output": float(out),
        "matched_model": str(entry["matched_model"]),
        "source": str(entry["source"]),
    }


def _model_slug_candidates(model_raw: str, placeholders: Mapping[str, str]) -> List[str]:
    ordered: List[str] = []
    seen: Set[str] = set()

    def _add(cand: str) -> None:
        c = cand.strip().lower()
        if c and c not in seen:
            seen.add(c)
            ordered.append(c)

    raw_lower = model_raw.strip().lower()
    _add(raw_lower)

    ph_target = placeholders.get(model_raw.strip().upper())
    if ph_target:
        _add(ph_target)

    for base in list(ordered):
        for prefix in _PROVIDER_PREFIXES:
            if base.startswith(prefix):
                stripped = base[len(prefix) :].strip()
                if stripped:
                    _add(stripped)
                    if stripped.upper() in placeholders:
                        _add(placeholders[stripped.upper()])

    for base in list(ordered):
        if any(ch in base for ch in ("(", ")", " ")):
            slug = re.sub(r"[^a-z0-9.]+", "-", base.replace("(", " ").replace(")", " ")).strip("-")
            if slug:
                _add(slug)
                if "claude" in slug:
                    _add(slug.replace(".", "-"))

    return ordered


def _strip_safe_model_suffix(model_key: str) -> Optional[str]:
    for pattern in (
        _SAFE_PREVIEW_DATE_SUFFIX_RE,
        _SAFE_DATE_SUFFIX_RE,
        _SAFE_VERSION_SUFFIX_RE,
    ):
        updated = pattern.sub("", model_key)
        if updated and updated != model_key:
            return updated
    for suffix in ("-preview", "-thinking"):
        if model_key.endswith(suffix):
            updated = model_key[: -len(suffix)]
            if updated:
                return updated
    updated = _SAFE_EFFORT_SUFFIX_RE.sub("", model_key)
    if updated and updated != model_key:
        return updated
    return None


def _select_channel_entry(
    entry: Mapping[str, Any],
    billing_channel: Optional[str],
) -> Mapping[str, Any]:
    if not billing_channel:
        return entry
    ch_map = entry.get("channel_pricing")
    if isinstance(ch_map, Mapping):
        ch_entry = ch_map.get(billing_channel)
        if isinstance(ch_entry, Mapping):
            return ch_entry
    return entry


def resolve_model_pricing(
    model: Optional[str],
    at_dt: Optional[datetime] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    billing_channel: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Resolve USD-per-1M-tokens pricing rates and source for the given model."""
    if not isinstance(model, str):
        return None, None
    model_raw = model.strip()
    model_key = model_raw.lower()
    if not model_key or model_key == "unknown":
        return None, None

    env_overrides = _parse_env_model_pricing(env)
    if env_overrides:
        if model_key in env_overrides:
            resolved = _resolve_pricing_at(env_overrides[model_key], at_dt=at_dt)
            return resolved, resolved["source"]
        best_prefix: Optional[str] = None
        for prefix in env_overrides:
            if model_key.startswith(prefix):
                if best_prefix is None or len(prefix) > len(best_prefix):
                    best_prefix = prefix
        if best_prefix is not None:
            resolved = _resolve_pricing_at(env_overrides[best_prefix], at_dt=at_dt)
            return resolved, resolved["source"]

    catalog = (
        pricing_catalog
        if pricing_catalog is not None
        else load_pricing_catalog(env=env)
    )
    pricing_map: Mapping[str, Any] = catalog.get("pricing") or {}
    placeholders: Mapping[str, str] = catalog.get("placeholders") or {}
    if not pricing_map:
        return None, None

    environ = env if env is not None else os.environ
    eff_channel = (
        billing_channel.strip().lower()
        if isinstance(billing_channel, str) and billing_channel.strip()
        else (environ.get("TOKEN_USAGE_BILLING_CHANNEL") or "").strip().lower() or None
    )

    candidates = _model_slug_candidates(model_raw, placeholders)
    for cand in candidates:
        if cand in pricing_map:
            chosen = _select_channel_entry(pricing_map[cand], eff_channel)
            resolved = _resolve_pricing_at(chosen, at_dt=at_dt)
            return resolved, resolved["source"]

    for cand in candidates:
        cur = cand
        for _ in range(4):
            nxt = _strip_safe_model_suffix(cur)
            if not nxt:
                break
            cur = nxt
            if cur in pricing_map:
                chosen = _select_channel_entry(pricing_map[cur], eff_channel)
                resolved = _resolve_pricing_at(chosen, at_dt=at_dt)
                return resolved, resolved["source"]

    return None, None


def compute_token_cost(
    input_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    output_tokens: int,
    rate: Mapping[str, Any],
) -> Dict[str, float]:
    """Compute API-equivalent USD cost breakdown and cache savings for token counts."""
    inp = max(0, int(input_tokens or 0))
    cr = max(0, int(cache_read_tokens or 0))
    cc = max(0, int(cache_creation_tokens or 0))
    out = max(0, int(output_tokens or 0))

    in_rate = float(rate["input"])
    cr_rate = float(rate["cache"])
    cw_rate = float(rate["cache_write"])
    out_rate = float(rate["output"])

    input_cost = (inp / 1_000_000.0) * in_rate
    cache_read_cost = (cr / 1_000_000.0) * cr_rate
    cache_write_cost = (cc / 1_000_000.0) * cw_rate
    output_cost = (out / 1_000_000.0) * out_rate
    total_cost = input_cost + cache_read_cost + cache_write_cost + output_cost
    cache_savings = (cr / 1_000_000.0) * max(0.0, in_rate - cr_rate)

    return {
        "input_cost_usd": input_cost,
        "cache_read_cost_usd": cache_read_cost,
        "cache_write_cost_usd": cache_write_cost,
        "output_cost_usd": output_cost,
        "cost_usd": total_cost,
        "cache_savings_usd": cache_savings,
    }


def _round_cost(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    if not math.isfinite(val):
        return None
    return round(val, 6)


def _pricing_meta_from_rate(rate: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "input_per_1m": float(rate["input"]),
        "cache_read_per_1m": float(rate["cache"]),
        "cache_write_per_1m": float(rate["cache_write"]),
        "output_per_1m": float(rate["output"]),
        "matched_model": str(rate["matched_model"]),
        "source": str(rate["source"]),
    }


def resolve_auto_compact_limit(
    model: Optional[str],
    max_tokens: Optional[int],
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Return the size at which Antigravity compacts on its own, and its source.

    The default is set by Antigravity's servers and is neither documented nor
    recorded in transcripts, so it is reported as unknown unless the user set
    AGY_CLI_AUTO_COMPACT_OVERRIDE (a token count, a K or M shorthand, or a
    percentage of the model's window). The status line needs none of this,
    because agy sends it a percentage of the real limit.
    """
    if max_tokens is None or max_tokens <= 0:
        return None, None
    environ = env if env is not None else os.environ
    raw = (environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE") or "").strip()
    match = re.fullmatch(r"([0-9]{1,12}(?:\.[0-9]{1,6})?)([kKmM%]?)", raw)
    if match:
        scale = {"": 1, "k": 1_000, "m": 1_000_000, "%": max_tokens / 100}[match.group(2).lower()]
        limit = int(float(match.group(1)) * scale)
        if limit > 0:
            return min(limit, max_tokens), "env"
    return None, "unknown"


def build_context_window_info(
    used_tokens: int,
    input_tokens: int,
    model: Optional[str],
    max_tokens: Optional[int] = None,
    source: Optional[str] = None,
    runtime_used_percent: Optional[float] = None,
    auto_compact_limit: Optional[int] = None,
    auto_compact_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Build structured context window utilization metadata.

    `used_percent` is a share of the model's window. `auto_compact_used_percent`
    is a share of the size at which the harness compacts, which can be much
    smaller; it is what the high-usage warnings go by when it is known.
    """
    used = max(0, int(used_tokens or 0))
    inp = max(0, int(input_tokens or 0))
    out = max(0, used - inp)
    if max_tokens is not None and max_tokens > 0:
        if used > 0 or runtime_used_percent is None:
            used_percent: Optional[float] = round((used / max_tokens) * 100.0, 1)
        else:
            used_percent = round(float(runtime_used_percent), 1)
        remaining_tokens: Optional[int] = max(0, max_tokens - used)
    else:
        used_percent = (
            round(float(runtime_used_percent), 1)
            if runtime_used_percent is not None
            else None
        )
        remaining_tokens = None
    compact_percent: Optional[float] = None
    if runtime_used_percent is not None:
        # The harness already measures this against its own auto-compact limit.
        compact_percent = round(float(runtime_used_percent), 1)
        auto_compact_limit, auto_compact_source = None, "runtime"
    elif auto_compact_limit is not None and auto_compact_limit > 0:
        if auto_compact_source == "default" and used > auto_compact_limit:
            # Still uncompacted past the default, so this session has a larger one.
            auto_compact_limit, auto_compact_source = None, "unknown"
        else:
            compact_percent = round((used / auto_compact_limit) * 100.0, 1)
    return {
        "used_tokens": used,
        "input_tokens": inp,
        "output_tokens": out,
        "max_tokens": max_tokens,
        "used_percent": used_percent,
        "remaining_tokens": remaining_tokens,
        "auto_compact_limit_tokens": auto_compact_limit,
        "auto_compact_limit_source": auto_compact_source,
        "auto_compact_used_percent": compact_percent,
        "model": model,
        "source": source,
    }


def find_agy_executable(
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Locate an executable agy CLI binary, or return None if unavailable."""
    environ = env if env is not None else os.environ
    home = Path(environ.get("HOME") or str(Path.home()))
    candidates: List[str] = []

    if isinstance(agy_bin, str) and agy_bin.strip():
        candidates.append(agy_bin.strip())
    env_agy_bin = (environ.get("AGY_BIN") or "").strip()
    if env_agy_bin:
        candidates.append(env_agy_bin)
    # Explicit user env (AGY_BIN) > host.json cli_bin > host-injected ANTIGRAVITY_AGENTAPI_EXE.
    if not ((isinstance(agy_bin, str) and agy_bin.strip()) or env_agy_bin):
        hc_cli = preferences.load_host_config(env=environ)["overrides"].get("cli_bin")
        if isinstance(hc_cli, str) and hc_cli.strip():
            candidates.append(hc_cli.strip())
    env_agentapi = (environ.get("ANTIGRAVITY_AGENTAPI_EXE") or "").strip()
    if env_agentapi:
        candidates.append(env_agentapi)

    which_path = shutil.which("agy", path=environ.get("PATH") if env is not None else None)
    if which_path:
        candidates.append(which_path)

    candidates.append(str(home / ".local" / "bin" / "agy"))
    candidates.append("/usr/local/bin/agy")

    seen: Set[str] = set()
    for raw in candidates:
        expanded = str(Path(raw).expanduser())
        norm = os.path.normpath(expanded)
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None


def _utc_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_resets_in(delta_seconds: float) -> str:
    if delta_seconds <= 0:
        return "now"
    if delta_seconds < 60:
        return "<1m"
    total_minutes = int(delta_seconds // 60)
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, mins = divmod(total_minutes, 60)
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_timestamp(raw_ts: Any) -> Optional[datetime]:
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    # Ignore epoch sentinel values emitted for uninitialized buckets.
    if dt.year <= 1971:
        return None
    return dt


def _parse_reset_time(raw_ts: Any, now: datetime) -> Tuple[Optional[str], Optional[str]]:
    dt = _parse_iso_timestamp(raw_ts)
    if dt is None:
        return None, None
    formatted = _format_utc_iso(dt)
    resets_in = _format_resets_in((dt - now).total_seconds())
    return formatted, resets_in


def _parse_quota_window_duration(window: str) -> Optional[timedelta]:
    """Parse a rolling quota window string ('5h', '20h', 'weekly', '<N>m|h|d') into a timedelta."""
    lowered = (window or "").strip().lower()
    if not lowered:
        return None
    if lowered in ("weekly", "week"):
        return timedelta(days=7)
    if lowered in ("daily", "day"):
        return timedelta(days=1)
    known = BUCKET_DURATIONS.get(lowered)
    if known is not None:
        return known
    m = _QUOTA_WINDOW_DURATION_RE.match(lowered)
    if not m:
        return None
    try:
        val = float(m.group("num"))
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    unit = m.group("unit").lower()
    if unit.startswith("m"):
        seconds = val * 60.0
    elif unit.startswith("h"):
        seconds = val * 3600.0
    else:
        seconds = val * 86400.0
    if not math.isfinite(seconds) or seconds <= 0 or seconds > _MAX_QUOTA_WINDOW_DAYS * 86400.0:
        return None
    return timedelta(seconds=seconds)


def _duration_to_canonical_window(dur: timedelta, raw_window: str = "") -> str:
    """Format a parsed quota window duration as a compact canonical key ('5h', '20h', 'weekly', '30d')."""
    raw = (raw_window or "").strip().lower()
    if raw in ("weekly", "week"):
        return "weekly"
    if raw in ("daily", "day"):
        return "daily"
    m = _QUOTA_WINDOW_DURATION_RE.match(raw) if raw else None
    if m:
        val = float(m.group("num"))
        unit = m.group("unit").lower()[0]
        return f"{val:g}{unit}"
    secs = dur.total_seconds()
    if abs(secs - 7 * 86400.0) < 1e-6:
        return "weekly"
    if secs >= 86400.0 and abs(secs % 86400.0) < 1e-6:
        return f"{secs / 86400.0:g}d"
    if secs >= 3600.0 and abs(secs % 3600.0) < 1e-6:
        return f"{secs / 3600.0:g}h"
    return f"{secs / 60.0:g}m"


def _format_duration_window_label(
    window: str,
    window_minutes: Optional[float] = None,
) -> Optional[str]:
    """Format a recognized quota window duration into a display label ('5-Hour', '20-Hour', 'Weekly')."""
    raw = (window or "").strip().lower()
    if raw in ("weekly", "week"):
        return "Weekly"
    if raw in ("daily", "day"):
        return "Daily"
    if raw and _parse_quota_window_duration(raw) is not None:
        m = _QUOTA_WINDOW_DURATION_RE.match(raw)
        if m:
            val = float(m.group("num"))
            unit = m.group("unit").lower()[0]
            if unit == "h":
                return f"{val:g}-Hour"
            if unit == "d":
                return f"{val:g}-Day"
            return f"{val:g}-Minute"
    if (
        isinstance(window_minutes, (int, float))
        and not isinstance(window_minutes, bool)
        and math.isfinite(float(window_minutes))
        and 0 < float(window_minutes) <= _MAX_QUOTA_WINDOW_DAYS * 1440.0
    ):
        mins = float(window_minutes)
        if abs(mins - 300.0) < 1e-6:
            return "5-Hour"
        if abs(mins - 10080.0) < 1e-6:
            return "Weekly"
        if mins >= 1440.0 and abs(mins % 1440.0) < 1e-6:
            return f"{mins / 1440.0:g}-Day"
        if mins >= 60.0 and abs(mins % 60.0) < 1e-6:
            return f"{mins / 60.0:g}-Hour"
        return f"{mins:g}-Minute"
    return None


def _is_short_duration_window_label(label: str) -> bool:
    return bool(_SHORT_DURATION_WINDOW_LABEL_RE.match((label or "").strip()))


def _format_duration_prose(dur: timedelta, mode: str = "") -> str:
    """Format a bucket duration for fallback window notes ('5 hours', '20 hours', '7 days (168 hours)')."""
    secs = dur.total_seconds()
    if mode == "weekly" or abs(secs - 7 * 86400.0) < 1e-6:
        return "7 days (168 hours)"
    if secs >= 86400.0 and abs(secs % 86400.0) < 1e-6:
        days = secs / 86400.0
        hours = secs / 3600.0
        d_unit = "day" if days == 1.0 else "days"
        return f"{days:g} {d_unit} ({hours:g} hours)"
    if secs >= 3600.0 and abs(secs % 3600.0) < 1e-6:
        hours = secs / 3600.0
        h_unit = "hour" if hours == 1.0 else "hours"
        return f"{hours:g} {h_unit}"
    mins = secs / 60.0
    m_unit = "minute" if mins == 1.0 else "minutes"
    return f"{mins:g} {m_unit}"


def parse_time_window_spec(raw: Optional[str]) -> Dict[str, Any]:
    """Parse a CLI/MCP time window spec (hours, '<N>h', '<N>d', '5h', 'weekly', 'bucket:<dur>', '<N>-hour', or 'all')."""
    if raw is None or raw == _ALL_DEFAULT_SENTINEL:
        return {"mode": "hours", "spec": "24", "hours": DEFAULT_ALL_HOURS}
    if not isinstance(raw, str):
        raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
    text = raw.strip()
    if not text:
        raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
    lowered = text.lower()
    if lowered in ("all", "all-time", "alltime", "ever"):
        return {"mode": "all", "spec": "all", "hours": None}
    if lowered in BUCKET_WINDOW_ALIASES:
        canonical = BUCKET_WINDOW_ALIASES[lowered]
        hours = BUCKET_DURATIONS[canonical].total_seconds() / 3600.0
        return {"mode": canonical, "spec": canonical, "hours": hours, "is_quota_window": True}
    if lowered.startswith("bucket:"):
        inner = lowered[len("bucket:") :].strip()
        if inner in BUCKET_WINDOW_ALIASES:
            canonical = BUCKET_WINDOW_ALIASES[inner]
            hours = BUCKET_DURATIONS[canonical].total_seconds() / 3600.0
            return {"mode": canonical, "spec": canonical, "hours": hours, "is_quota_window": True}
        hm = _QUOTA_HOUR_BUCKET_ALIAS_RE.match(inner)
        if hm:
            inner = f"{hm.group('num')}h"
        dur = _parse_quota_window_duration(inner)
        if dur is None:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
        canonical = _duration_to_canonical_window(dur, raw_window=inner)
        spec = canonical if canonical in BUCKET_DURATIONS else f"bucket:{canonical}"
        return {
            "mode": canonical,
            "spec": spec,
            "hours": dur.total_seconds() / 3600.0,
            "is_quota_window": True,
        }
    hm = _QUOTA_HOUR_BUCKET_ALIAS_RE.match(lowered)
    if hm:
        dur = _parse_quota_window_duration(f"{hm.group('num')}h")
        if dur is None:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
        canonical = _duration_to_canonical_window(dur, raw_window=f"{hm.group('num')}h")
        spec = canonical if canonical in BUCKET_DURATIONS else f"bucket:{canonical}"
        return {
            "mode": canonical,
            "spec": spec,
            "hours": dur.total_seconds() / 3600.0,
            "is_quota_window": True,
        }
    if lowered.endswith("d") and len(lowered) > 1:
        try:
            days_val = float(lowered[:-1])
        except ValueError as exc:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.") from exc
        if not math.isfinite(days_val) or days_val <= 0:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
        return {
            "mode": "hours",
            "spec": f"{days_val:g}d",
            "hours": days_val * 24.0,
            "days": days_val,
        }
    if lowered.endswith("h") and len(lowered) > 1:
        try:
            hours_val = float(lowered[:-1])
        except ValueError as exc:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.") from exc
        if not math.isfinite(hours_val) or hours_val <= 0:
            raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
        return {"mode": "hours", "spec": f"{hours_val:g}h", "hours": hours_val}
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"Invalid time window {raw!r}: {_WINDOW_SPEC_HELP}.")
    return {"mode": "hours", "spec": f"{val:g}", "hours": val}


def resolve_time_window(
    spec: Optional[str],
    quota_data: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    no_quota: bool = False,
) -> Tuple[Dict[str, Any], datetime, datetime]:
    """Resolve a time window spec into JSON-safe metadata and UTC (since, until) bounds."""
    until_dt = _utc_now(now)
    parsed = parse_time_window_spec(spec)
    mode = parsed["mode"]

    if mode == "all":
        since_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return (
            {
                "spec": "all",
                "mode": "all",
                "label": "All Time",
                "hours": None,
                "since": None,
                "until": _format_utc_iso(until_dt),
                "reset_time": None,
                "bucket_groups": [],
                "fallback_reason": None,
            },
            since_dt,
            until_dt,
        )

    if mode == "hours":
        hours = float(parsed["hours"])
        since_dt = until_dt - timedelta(hours=hours)
        if parsed.get("days") is not None:
            days = float(parsed["days"])
            d_unit = "day" if days == 1.0 else "days"
            label = f"Last {days:g} {d_unit}"
        else:
            unit = "hour" if hours == 1.0 else "hours"
            label = f"Last {hours:g} {unit}"
        return (
            {
                "spec": parsed["spec"],
                "mode": "hours",
                "label": label,
                "hours": hours,
                "since": _format_utc_iso(since_dt),
                "until": _format_utc_iso(until_dt),
                "reset_time": None,
                "bucket_groups": [],
                "fallback_reason": None,
            },
            since_dt,
            until_dt,
        )

    duration = BUCKET_DURATIONS.get(mode) or _parse_quota_window_duration(mode)
    if duration is None:
        raise ValueError(f"Invalid time window {spec!r}: {_WINDOW_SPEC_HELP}.")
    duration_label = _format_duration_prose(duration, mode=mode)
    label = f"Current {_window_label(mode, mode)} Rolling Bucket"

    all_matching: List[Dict[str, Any]] = []
    active_matching: List[Dict[str, Any]] = []
    if quota_data is not None and quota_data.get("available"):
        for group in quota_data.get("groups") or []:
            if not isinstance(group, Mapping):
                continue
            group_name = str(group.get("name") or "Quota").strip() or "Quota"
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, Mapping):
                    continue
                bucket_dur = _bucket_duration(bucket)
                if bucket_dur is None or abs(bucket_dur.total_seconds() - duration.total_seconds()) > 1.0:
                    continue
                reset_dt = _parse_iso_timestamp(bucket.get("reset_time"))
                if reset_dt is None:
                    continue
                start_dt = reset_dt - duration
                raw_frac = bucket.get("remaining_fraction", 1.0)
                if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                    frac = 1.0
                else:
                    frac = max(0.0, min(1.0, float(raw_frac)))
                raw_pct = bucket.get("remaining_percent")
                if isinstance(raw_pct, bool) or not isinstance(raw_pct, (int, float)):
                    rem_pct = round(frac * 100.0, 1)
                else:
                    rem_pct = float(raw_pct)
                entry = {
                    "group": group_name,
                    "window": mode,
                    "remaining_percent": rem_pct,
                    "start_dt": start_dt,
                    "reset_dt": reset_dt,
                    "since": _format_utc_iso(start_dt),
                    "reset_time": _format_utc_iso(reset_dt),
                    "resets_in": _format_resets_in((reset_dt - until_dt).total_seconds()),
                }
                all_matching.append(entry)
                if frac < 1.0 or (start_dt < until_dt - timedelta(seconds=60) and reset_dt >= until_dt):
                    active_matching.append(entry)

    def _public_bucket_groups(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "group": e["group"],
                "window": e["window"],
                "remaining_percent": e["remaining_percent"],
                "since": e["since"],
                "reset_time": e["reset_time"],
                "resets_in": e["resets_in"],
            }
            for e in entries
        ]

    selected = active_matching if active_matching else all_matching
    if selected:
        selected.sort(key=lambda e: (e["start_dt"], e["reset_dt"], e["group"]))
        since_dt = min(selected[0]["start_dt"], until_dt)
        reset_time = selected[0]["reset_time"]
        bucket_groups = _public_bucket_groups(selected)
        fallback_reason: Optional[str] = None
    else:
        since_dt = until_dt - duration
        reset_time = None
        bucket_groups = []
        if no_quota:
            fallback_reason = f"--no-quota specified; using trailing {duration_label}"
        elif quota_data is not None and not quota_data.get("available"):
            err = quota_data.get("error") or "unknown error"
            fallback_reason = f"quota unavailable ({err}); using trailing {duration_label}"
        else:
            fallback_reason = (
                f"no {mode} quota bucket reported by agy usage; using trailing {duration_label}"
            )

    hours = max(0.0, (until_dt - since_dt).total_seconds() / 3600.0)
    max_hours = round(duration.total_seconds() / 3600.0, 2)
    return (
        {
            "spec": parsed["spec"],
            "mode": mode,
            "label": label,
            "hours": round(hours, 2),
            "max_hours": max_hours,
            "since": _format_utc_iso(since_dt),
            "until": _format_utc_iso(until_dt),
            "reset_time": reset_time,
            "bucket_groups": bucket_groups,
            "fallback_reason": fallback_reason,
        },
        since_dt,
        until_dt,
    )


_BUCKET_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify_bucket_part(text: str) -> str:
    slug = _BUCKET_SLUG_RE.sub("-", (text or "").strip().lower()).strip("-")
    return slug or "bucket"


def _bucket_duration(bucket: Mapping[str, Any]) -> Optional[timedelta]:
    raw_mins = bucket.get("window_minutes")
    if (
        isinstance(raw_mins, (int, float))
        and not isinstance(raw_mins, bool)
        and math.isfinite(float(raw_mins))
        and 0 < float(raw_mins) <= _MAX_QUOTA_WINDOW_DAYS * 1440.0
    ):
        return timedelta(minutes=float(raw_mins))
    win = str(bucket.get("window") or "").strip().lower()
    dur = _parse_quota_window_duration(win)
    if dur is not None:
        return dur
    raw_hours = bucket.get("max_hours")
    if (
        isinstance(raw_hours, (int, float))
        and not isinstance(raw_hours, bool)
        and math.isfinite(float(raw_hours))
        and 0 < float(raw_hours) <= _MAX_QUOTA_WINDOW_DAYS * 24.0
    ):
        return timedelta(hours=float(raw_hours))
    return None


def _bucket_max_hours(bucket: Mapping[str, Any]) -> Optional[float]:
    dur = _bucket_duration(bucket)
    if dur is not None and dur.total_seconds() > 0:
        return round(dur.total_seconds() / 3600.0, 2)
    return None


def _short_quota_group_label(group_name: str) -> str:
    cleaned = re.sub(r"\s+models?$", "", (group_name or "").strip(), flags=re.IGNORECASE).strip()
    lowered = cleaned.lower()
    if "claude" in lowered and "gpt" in lowered:
        return "Claude/GPT"
    return cleaned or "Quota"


def _short_quota_window_label(bucket: Mapping[str, Any]) -> str:
    win = str(bucket.get("window") or "").strip().lower()
    if win in ("weekly", "week"):
        return "Weekly"
    if win in ("daily", "day"):
        return "Daily"
    dur = _parse_quota_window_duration(win)
    if dur is not None:
        return _duration_to_canonical_window(dur, raw_window=win)
    raw_mins = bucket.get("window_minutes")
    if (
        isinstance(raw_mins, (int, float))
        and not isinstance(raw_mins, bool)
        and math.isfinite(float(raw_mins))
        and 0 < float(raw_mins) <= _MAX_QUOTA_WINDOW_DAYS * 1440.0
    ):
        canon = _duration_to_canonical_window(timedelta(minutes=float(raw_mins)))
        return "Weekly" if canon == "weekly" else canon
    return str(bucket.get("window_label") or bucket.get("name") or win or "Quota").strip()


def extract_quota_buckets(quota_data: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return normalized selectable rolling usage buckets from a quota payload."""
    if not isinstance(quota_data, Mapping) or not quota_data.get("available"):
        return []
    groups = [g for g in (quota_data.get("groups") or []) if isinstance(g, Mapping)]
    grouped_valid: List[Tuple[Mapping[str, Any], List[Tuple[Mapping[str, Any], float]]]] = []
    for group in groups:
        valid_buckets: List[Tuple[Mapping[str, Any], float]] = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, Mapping):
                continue
            max_hours = _bucket_max_hours(bucket)
            if max_hours is None or max_hours <= 0:
                continue
            valid_buckets.append((bucket, max_hours))
        if valid_buckets:
            grouped_valid.append((group, valid_buckets))

    multi_group = len(grouped_valid) > 1
    out: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for group, valid_buckets in grouped_valid:
        group_name = str(group.get("name") or "Quota").strip() or "Quota"
        raw_gdesc = group.get("description")
        group_desc = raw_gdesc.strip() if isinstance(raw_gdesc, str) and raw_gdesc.strip() else None
        short_group = _short_quota_group_label(group_name)
        for bucket, max_hours in valid_buckets:
            win = str(bucket.get("window") or "other").strip().lower() or "other"
            raw_mins = bucket.get("window_minutes")
            win_mins = (
                float(raw_mins)
                if isinstance(raw_mins, (int, float))
                and not isinstance(raw_mins, bool)
                and math.isfinite(float(raw_mins))
                and float(raw_mins) > 0
                else None
            )
            win_label = str(
                bucket.get("window_label")
                or _window_label(win, str(bucket.get("name") or ""), window_minutes=win_mins)
            ).strip()
            raw_id = bucket.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                base_id = raw_id.strip()
            else:
                base_id = f"{_slugify_bucket_part(group_name)}-{_slugify_bucket_part(win if win != 'other' else win_label)}"
            bid = base_id
            suffix = 2
            while bid.lower() in seen_ids:
                bid = f"{base_id}-{suffix}"
                suffix += 1
            seen_ids.add(bid.lower())

            short_win = _short_quota_window_label(bucket)
            pill_label = f"{short_group} {short_win}" if multi_group else short_win
            raw_rem = bucket.get("remaining_percent")
            rem_pct = float(raw_rem) if isinstance(raw_rem, (int, float)) and not isinstance(raw_rem, bool) else None
            raw_used = bucket.get("used_percent")
            used_pct = float(raw_used) if isinstance(raw_used, (int, float)) and not isinstance(raw_used, bool) else None

            out.append(
                {
                    "id": bid,
                    "label": pill_label,
                    "group": group_name,
                    "group_description": group_desc,
                    "window": win,
                    "window_label": win_label,
                    "max_hours": max_hours,
                    "remaining_percent": rem_pct,
                    "used_percent": used_pct,
                    "reset_time": bucket.get("reset_time"),
                    "resets_in": bucket.get("resets_in"),
                }
            )
    return out


def resolve_model_family(
    model: Optional[str],
    pricing_catalog: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Resolve a model's provider family ('gemini', 'claude', 'gpt', etc.)."""
    if not isinstance(model, str) or not model.strip():
        return None
    catalog = pricing_catalog if pricing_catalog is not None else load_pricing_catalog()
    families: Mapping[str, str] = catalog.get("model_families") or {}
    placeholders: Mapping[str, str] = catalog.get("placeholders") or {}
    candidates = _model_slug_candidates(model.strip(), placeholders)
    for cand in candidates:
        if cand in families:
            return families[cand]
    for cand in candidates:
        cur = cand
        for _ in range(4):
            nxt = _strip_safe_model_suffix(cur)
            if not nxt:
                break
            cur = nxt
            if cur in families:
                return families[cur]
    for cand in candidates:
        if "claude" in cand or "anthropic" in cand:
            return "claude"
        if "gemini" in cand or cand.startswith(("orchestrator-neon", "orchestrator-carbon", "orchestrator-argon", "orchestrator-worker")):
            return "gemini"
        if cand.startswith(("gpt-", "gpt5", "o1-", "o3-", "o4-", "codex-")) or "openai" in cand:
            return "gpt"
    return None


def build_quota_bucket_model_filter(
    bucket: Mapping[str, Any],
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    all_buckets: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Optional[Callable[[str], bool]]:
    """Return a model predicate for a quota bucket, or None if it covers all models."""
    del all_buckets
    group = str(bucket.get("group") or "").strip().lower()
    bid = str(bucket.get("id") or "").strip().lower()
    gdesc = str(bucket.get("group_description") or "").strip().lower()
    if not group or group in ("all", "all models", "quota"):
        return None

    target_families: Set[str] = set()
    if "gemini" in group or bid.startswith("gemini-"):
        target_families.add("gemini")
    if "claude" in group:
        target_families.add("claude")
    if "gpt" in group or "openai" in group:
        target_families.add("gpt")
    if (
        (bid.startswith("3p-") or "third-party" in group or "third party" in group)
        and not target_families
    ):
        target_families.update({"claude", "gpt"})
    if not target_families and gdesc:
        if "gemini" in gdesc:
            target_families.add("gemini")
        if "claude" in gdesc:
            target_families.add("claude")
        if "gpt" in gdesc or "openai" in gdesc:
            target_families.add("gpt")

    if not target_families:
        raise ValueError(
            f"Unrecognised quota bucket group {bucket.get('group')!r}; cannot determine which models consume it."
        )

    catalog = pricing_catalog if pricing_catalog is not None else load_pricing_catalog()
    cache: Dict[str, bool] = {}

    def _matches(model_name: str) -> bool:
        key = str(model_name or "")
        hit = cache.get(key)
        if hit is not None:
            return hit
        fam = resolve_model_family(key, pricing_catalog=catalog)
        res = fam in target_families if fam is not None else False
        cache[key] = res
        return res

    return _matches


def quota_has_expired_reset(
    quota_data: Optional[Mapping[str, Any]],
    now: Optional[datetime] = None,
) -> bool:
    """Return True if any bucket in an available quota payload has a reset_time <= now."""
    if not isinstance(quota_data, Mapping) or not quota_data.get("available"):
        return False
    ts = _utc_now(now)
    for group in quota_data.get("groups") or []:
        if not isinstance(group, Mapping):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, Mapping):
                continue
            reset_dt = _parse_iso_timestamp(bucket.get("reset_time"))
            if reset_dt is not None and reset_dt <= ts:
                return True
    return False


def resolve_quota_bucket_window(
    bucket_id: str,
    quota_data: Optional[Mapping[str, Any]],
    now: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], datetime, datetime, Dict[str, Any]]:
    """Resolve a specific quota bucket ID into window metadata, UTC bounds, and bucket info."""
    if not isinstance(bucket_id, str) or not bucket_id.strip():
        raise ValueError("quota_bucket must be a non-empty string.")
    wanted = bucket_id.strip()
    until_dt = _utc_now(now)

    if quota_data is None or not quota_data.get("available"):
        err = (quota_data.get("error") if isinstance(quota_data, Mapping) else None) or "quota unavailable"
        raise ValueError(f"Cannot filter by quota bucket {wanted!r}: {err}.")

    buckets = extract_quota_buckets(quota_data)
    chosen: Optional[Dict[str, Any]] = None
    wanted_lower = wanted.lower()
    for b in buckets:
        if b["id"].lower() == wanted_lower:
            chosen = b
            break
    if chosen is None:
        avail = ", ".join(b["id"] for b in buckets)
        if avail:
            raise ValueError(
                f"Unknown quota bucket {wanted!r}. Available buckets: {avail}."
            )
        raise ValueError(f"Unknown quota bucket {wanted!r}: no rolling quota buckets reported.")

    max_hours = float(chosen["max_hours"])
    duration = timedelta(hours=max_hours)
    reset_dt = _parse_iso_timestamp(chosen.get("reset_time"))
    fallback_reason: Optional[str] = None
    if reset_dt is not None and reset_dt > until_dt:
        since_dt = min(reset_dt - duration, until_dt)
        reset_time: Optional[str] = _format_utc_iso(reset_dt)
        resets_in = _format_resets_in((reset_dt - until_dt).total_seconds())
    elif reset_dt is not None:
        since_dt = max(reset_dt, until_dt - duration)
        reset_time = None
        resets_in = None
        fallback_reason = (
            f"quota data is stale for {chosen['label']} "
            f"(reset at {_format_utc_iso(reset_dt)} has passed); "
            "showing elapsed usage since reset"
        )
    elif chosen.get("used_percent") == 0.0:
        since_dt = until_dt
        reset_time = None
        resets_in = None
        fallback_reason = (
            f"reset time unavailable for {chosen['label']} (0% used); showing empty window"
        )
    else:
        since_dt = until_dt - duration
        reset_time = None
        resets_in = None
        fallback_reason = (
            f"reset time unavailable for {chosen['label']}; using trailing {max_hours:g}h"
        )

    hours = max(0.0, (until_dt - since_dt).total_seconds() / 3600.0)
    public_bucket = {
        "id": chosen["id"],
        "label": chosen["label"],
        "group": chosen["group"],
        "window": chosen["window"],
        "window_label": chosen["window_label"],
        "max_hours": max_hours,
        "remaining_percent": chosen["remaining_percent"],
        "used_percent": chosen["used_percent"],
        "reset_time": reset_time,
        "resets_in": resets_in,
    }
    wlabel = str(chosen["window_label"] or "").strip()
    if _is_short_duration_window_label(wlabel):
        label = f"{chosen['group']} · {wlabel} Rolling Bucket"
    else:
        label = f"{chosen['group']} · {wlabel or 'Quota'}"
    window_info: Dict[str, Any] = {
        "spec": chosen["id"],
        "mode": "quota_bucket",
        "label": label,
        "hours": round(hours, 2),
        "max_hours": max_hours,
        "since": _format_utc_iso(since_dt),
        "until": _format_utc_iso(until_dt),
        "reset_time": reset_time,
        "bucket_groups": [
            {
                "group": chosen["group"],
                "window": chosen["window"],
                "remaining_percent": chosen["remaining_percent"],
                "since": _format_utc_iso(since_dt),
                "reset_time": reset_time,
                "resets_in": resets_in,
            }
        ],
        "quota_bucket": public_bucket,
        "fallback_reason": fallback_reason,
    }
    return window_info, since_dt, until_dt, chosen


def _window_sort_key(
    window: str,
    idx: int,
    window_minutes: Optional[float] = None,
) -> Tuple[int, float, int]:
    dur = _parse_quota_window_duration(window)
    if (
        dur is None
        and isinstance(window_minutes, (int, float))
        and not isinstance(window_minutes, bool)
        and math.isfinite(float(window_minutes))
        and 0 < float(window_minutes) <= _MAX_QUOTA_WINDOW_DAYS * 1440.0
    ):
        dur = timedelta(minutes=float(window_minutes))
    if dur is not None:
        return (0, dur.total_seconds(), idx)
    return (1, 0.0, idx)


def _window_label(
    window: str,
    fallback_name: str,
    window_minutes: Optional[float] = None,
) -> str:
    formatted = _format_duration_window_label(window, window_minutes=window_minutes)
    if formatted:
        return formatted
    return fallback_name or window or "Quota"


def _unavailable_quota(error: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    ts = _utc_now(now)
    return {
        "available": False,
        "source": "agy usage --json",
        "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": None,
        "summary_text": None,
        "groups": [],
        "error": error,
    }


def _clean_subprocess_error(output: str, returncode: int) -> str:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith("Failed to start:"):
            msg = line
            return msg[:177] + "..." if len(msg) > 180 else msg
    for line in reversed(lines):
        if "read-only file system" in line.lower():
            msg = line
            return msg[:177] + "..." if len(msg) > 180 else msg
    if lines:
        msg = lines[-1]
        return msg[:177] + "..." if len(msg) > 180 else msg
    return f"agy usage exited with status {returncode}"


def parse_agy_usage_json(
    payload: Any,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Normalize JSON output from `agy usage --json` into a structured quota dict."""
    ts = _utc_now(now)
    if not isinstance(payload, Mapping):
        return _unavailable_quota("Unexpected non-object quota JSON payload", now=ts)

    status = payload.get("status")
    if isinstance(status, str) and status and status.upper() != "SUCCESS":
        err = payload.get("error") or payload.get("response") or f"status={status}"
        return _unavailable_quota(str(err).strip()[:180], now=ts)

    command = payload.get("command")
    data: Optional[Mapping[str, Any]] = None
    if isinstance(command, Mapping) and isinstance(command.get("data"), Mapping):
        data = command["data"]
    elif isinstance(payload.get("data"), Mapping):
        data = payload["data"]

    data_desc: Optional[str] = None
    raw_groups: List[Any] = []
    if data is not None:
        raw_desc = data.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            data_desc = raw_desc.strip()
        if isinstance(data.get("groups"), list):
            raw_groups = data["groups"]

    normalized_groups: List[Dict[str, Any]] = []
    for group in raw_groups:
        if not isinstance(group, Mapping):
            continue
        group_name = str(group.get("name") or "Quota").strip() or "Quota"
        raw_group_desc = group.get("description")
        group_desc = raw_group_desc.strip() if isinstance(raw_group_desc, str) and raw_group_desc.strip() else None
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            raw_buckets = []

        indexed_buckets: List[Tuple[Tuple[int, float, int], Dict[str, Any]]] = []
        for idx, bucket in enumerate(raw_buckets):
            if not isinstance(bucket, Mapping):
                continue
            raw_frac = bucket.get("remaining_fraction")
            if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                continue
            frac = max(0.0, min(1.0, float(raw_frac)))
            remaining_percent = round(frac * 100.0, 1)
            used_percent = round((1.0 - frac) * 100.0, 1)
            window = str(bucket.get("window") or "").strip()
            raw_win_mins = bucket.get("window_minutes")
            win_mins = (
                float(raw_win_mins)
                if isinstance(raw_win_mins, (int, float))
                and not isinstance(raw_win_mins, bool)
                and math.isfinite(float(raw_win_mins))
                and float(raw_win_mins) > 0
                else None
            )
            bucket_name = str(bucket.get("name") or "").strip()
            bucket_id = str(bucket.get("id") or "").strip() or None
            raw_b_desc = bucket.get("description")
            bucket_desc = (
                raw_b_desc.strip()
                if isinstance(raw_b_desc, str) and raw_b_desc.strip()
                else None
            )
            reset_time, resets_in = _parse_reset_time(bucket.get("reset_time"), ts)
            bucket_entry: Dict[str, Any] = {
                "id": bucket_id,
                "name": bucket_name or _window_label(window, "", window_minutes=win_mins),
                "description": bucket_desc,
                "window": window or "other",
                "window_label": _window_label(window, bucket_name, window_minutes=win_mins),
                "remaining_fraction": frac,
                "remaining_percent": remaining_percent,
                "used_percent": used_percent,
                "reset_time": reset_time,
                "resets_in": resets_in,
            }
            if win_mins is not None:
                bucket_entry["window_minutes"] = win_mins

            indexed_buckets.append(
                (
                    _window_sort_key(window, idx, window_minutes=win_mins),
                    bucket_entry,
                )
            )

        indexed_buckets.sort(key=lambda item: item[0])
        normalized_groups.append(
            {
                "name": group_name,
                "description": group_desc,
                "buckets": [item[1] for item in indexed_buckets],
            }
        )

    raw_response = payload.get("response")
    summary_text = (
        raw_response.strip()
        if isinstance(raw_response, str) and raw_response.strip()
        else None
    )

    return {
        "available": True,
        "source": "agy usage --json",
        "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": data_desc,
        "summary_text": summary_text,
        "groups": normalized_groups,
        "error": None,
    }


def _extract_json_object(stdout: str) -> Optional[Any]:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def fetch_quota_usage(
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_seconds: float = 8.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch 5-hour and weekly rolling quota via `agy usage --json`."""
    ts = _utc_now(now)
    exe = find_agy_executable(agy_bin=agy_bin, env=env)
    if not exe:
        return _unavailable_quota("agy executable not found", now=ts)

    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except subprocess.TimeoutExpired:
        return _unavailable_quota(f"agy usage timed out after {timeout_seconds:g}s", now=ts)
    except OSError as exc:
        return _unavailable_quota(f"Failed to execute agy usage: {exc}", now=ts)

    if proc.returncode != 0:
        combined_err = (proc.stderr or "") + "\n" + (proc.stdout or "")
        return _unavailable_quota(
            _clean_subprocess_error(combined_err, proc.returncode),
            now=ts,
        )

    payload = _extract_json_object(proc.stdout)
    if payload is None:
        return _unavailable_quota("agy usage --json returned non-JSON output", now=ts)

    return parse_agy_usage_json(payload, now=ts)


def _safe_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


_VALID_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_conversation_id(conversation_id: str) -> str:
    cid = conversation_id.strip()
    if not cid:
        raise ValueError("conversation_id must not be empty")
    if ".." in cid or not _VALID_CONVERSATION_ID_RE.match(cid):
        raise ValueError(
            f"Invalid conversation_id (must be a single safe identifier): {conversation_id!r}"
        )
    return cid


def _resolve_home_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the user home directory portably across POSIX and Windows."""
    environ = env if env is not None else os.environ
    home = environ.get("HOME")
    if isinstance(home, str) and home.strip():
        return Path(home.strip())
    userprofile = environ.get("USERPROFILE")
    if isinstance(userprofile, str) and userprofile.strip():
        return Path(userprofile.strip())
    homedrive = environ.get("HOMEDRIVE")
    homepath = environ.get("HOMEPATH")
    if isinstance(homedrive, str) and isinstance(homepath, str) and homedrive.strip() and homepath.strip():
        return Path(homedrive.strip() + homepath.strip())
    return Path.home()


def _os_app_data_bases(env: Optional[Mapping[str, str]] = None) -> List[Path]:
    """Return OS-native config/data base directories for dynamic discovery."""
    environ = env if env is not None else os.environ
    home = _resolve_home_dir(environ)
    bases: List[Path] = []
    if sys.platform == "darwin":
        bases.append(home / "Library" / "Application Support")
    elif os.name == "nt":
        appdata = environ.get("APPDATA")
        localappdata = environ.get("LOCALAPPDATA")
        bases.append(Path(appdata.strip()) if isinstance(appdata, str) and appdata.strip() else home / "AppData" / "Roaming")
        bases.append(Path(localappdata.strip()) if isinstance(localappdata, str) and localappdata.strip() else home / "AppData" / "Local")
    else:
        xdg_cfg = environ.get("XDG_CONFIG_HOME")
        xdg_data = environ.get("XDG_DATA_HOME")
        bases.append(Path(xdg_cfg.strip()) if isinstance(xdg_cfg, str) and xdg_cfg.strip() else home / ".config")
        bases.append(Path(xdg_data.strip()) if isinstance(xdg_data, str) and xdg_data.strip() else home / ".local" / "share")
    return bases


def _resolve_within(candidate: Path, root: Path) -> Optional[Path]:
    """Resolve candidate and return it only if contained within resolved root."""
    try:
        resolved_root = root.resolve()
        resolved_cand = candidate.resolve()
    except OSError:
        return None
    if not resolved_cand.is_relative_to(resolved_root):
        return None
    return resolved_cand


def _max_transcript_bytes(env: Optional[Mapping[str, str]] = None) -> int:
    environ = env if env is not None else os.environ
    raw = environ.get("TOKEN_USAGE_MAX_TRANSCRIPT_BYTES")
    if isinstance(raw, str) and raw.strip():
        try:
            val = int(raw.strip())
            if val > 0:
                return val
        except ValueError:
            pass
    return MAX_TRANSCRIPT_BYTES


def _explicit_allowed_app_data_norms(env: Optional[Mapping[str, str]] = None) -> Set[str]:
    environ = env if env is not None else os.environ
    extra = environ.get("TOKEN_USAGE_ALLOWED_APP_DATA_DIRS")
    out: Set[str] = set()
    if isinstance(extra, str) and extra.strip():
        for part in extra.split(os.pathsep):
            cleaned = part.strip()
            if cleaned and "\x00" not in cleaned:
                try:
                    out.add(os.path.normcase(str(Path(cleaned).expanduser().resolve())))
                except OSError:
                    continue
    return out


def _is_safe_default_subdir(
    entry: Path,
    gemini_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Reject a symlinked built-in default subdir escaping ~/.gemini unless allowlisted."""
    try:
        st = os.lstat(str(entry))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if unified_rollup._is_reparse_or_symlink(st):
        try:
            resolved_entry = entry.resolve()
            resolved_gemini = gemini_dir.resolve()
            if resolved_entry.is_relative_to(resolved_gemini):
                return True
            if os.path.normcase(str(resolved_entry)) in _explicit_allowed_app_data_norms(env=env):
                return True
            return False
        except OSError:
            return False
    return stat.S_ISDIR(st.st_mode)


def get_skipped_default_subdir_warnings(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Return actionable warnings for built-in default surfaces skipped due to external symlinks."""
    environ = env if env is not None else os.environ
    if not preferences.is_default_agy_profile(env=environ):
        return []
    home = _resolve_home_dir(environ)
    gemini_dir = home / ".gemini"
    warnings: List[str] = []
    for sub in DEFAULT_APP_DATA_SUBDIRS:
        cand = gemini_dir / sub
        if os.path.lexists(str(cand)) and not _is_safe_default_subdir(cand, gemini_dir, env=environ):
            warnings.append(
                f"Skipped relocated symlink {cand} pointing outside {gemini_dir}; "
                "add its target to TOKEN_USAGE_ALLOWED_APP_DATA_DIRS to include it."
            )
    return warnings


def allowed_app_data_roots(env: Optional[Mapping[str, str]] = None) -> List[Path]:
    """Return resolved Antigravity app data roots permitted for MCP tool access."""
    environ = env if env is not None else os.environ
    raw_roots: List[Path] = []
    default_profile = preferences.is_default_agy_profile(env=environ)
    iso_root = None if default_profile else preferences.get_isolated_profile_root(env=environ)

    if not default_profile:
        # Alternate isolated profile: strictly scoped to this profile (+ explicit allowlist);
        # fail closed with no scan roots if iso_root could not be validated.
        if iso_root is not None:
            raw_roots.append(iso_root)
    else:
        for entry in _candidate_app_data_dirs(app_data_dir=None, env=environ):
            raw_roots.append(entry)
        home = _resolve_home_dir(environ)
        gemini_dir = home / ".gemini"
        for sub in DEFAULT_APP_DATA_SUBDIRS:
            cand = gemini_dir / sub
            if _is_safe_default_subdir(cand, gemini_dir, env=environ) and cand.is_dir():
                raw_roots.append(cand)
        for base in _os_app_data_bases(environ):
            for sub in DEFAULT_APP_DATA_SUBDIRS:
                cand = base / sub
                if _is_safe_default_subdir(cand, base, env=environ) and cand.is_dir():
                    raw_roots.append(cand)

    env_tx = environ.get("ANTIGRAVITY_TRANSCRIPT_PATH")
    if isinstance(env_tx, str) and env_tx.strip() and "\x00" not in env_tx:
        try:
            tx_resolved = Path(env_tx.strip()).expanduser().resolve()
            _, brain_dir = _derive_conversation_id_and_brain(tx_resolved)
            if brain_dir is not None and brain_dir.name == "brain":
                raw_roots.append(brain_dir.parent)
        except OSError:
            pass
    extra = environ.get("TOKEN_USAGE_ALLOWED_APP_DATA_DIRS")
    if isinstance(extra, str) and extra.strip():
        for part in extra.split(os.pathsep):
            cleaned = part.strip()
            if cleaned and "\x00" not in cleaned:
                raw_roots.append(Path(cleaned).expanduser())

    seen: Set[str] = set()
    resolved_roots: List[Path] = []
    for root in raw_roots:
        try:
            res = root.expanduser().resolve()
        except OSError:
            continue
        key = os.path.normcase(str(res))
        if key not in seen:
            seen.add(key)
            resolved_roots.append(res)
    return resolved_roots


def is_allowed_app_data_dir(
    path: Path,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True if path resolves to a recognized/allowed Antigravity app data root."""
    environ = env if env is not None else os.environ
    expanded = path.expanduser()
    # Reject symlinked built-in default subdirs escaping ~/.gemini (using resolved parent).
    home = _resolve_home_dir(environ)
    gemini_dir = home / ".gemini"
    try:
        if os.path.normcase(str(expanded.parent.resolve())) == os.path.normcase(
            str(gemini_dir.resolve())
        ) and expanded.name in DEFAULT_APP_DATA_SUBDIRS:
            if not _is_safe_default_subdir(expanded, gemini_dir, env=environ):
                return False
    except OSError:
        return False

    try:
        resolved = expanded.resolve()
    except OSError:
        return False
    norm = os.path.normcase(str(resolved))
    for root in allowed_app_data_roots(env=environ):
        if norm == os.path.normcase(str(root)):
            return True

    # Isolated alternate profiles never fall back to built-in default roots.
    if not preferences.is_default_agy_profile(env=environ):
        return False

    # Default profile strictly allows the 3 built-in DEFAULT_APP_DATA_SUBDIRS (never antigravity* wildcards).
    parent_bases: List[Path] = [gemini_dir] + _os_app_data_bases(environ)
    for base in parent_bases:
        try:
            base_resolved = base.expanduser().resolve()
        except OSError:
            continue
        if (
            os.path.normcase(str(resolved.parent)) == os.path.normcase(str(base_resolved))
            and resolved.name in DEFAULT_APP_DATA_SUBDIRS
        ):
            return True
    return False


def _candidate_app_data_dirs(
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    environ = env if env is not None else os.environ
    if app_data_dir:
        return [Path(app_data_dir).expanduser()]

    # Alternate isolated profile: scan strictly its own validated root, never DEFAULT_APP_DATA_SUBDIRS.
    if not preferences.is_default_agy_profile(env=environ):
        iso_root = preferences.get_isolated_profile_root(env=environ)
        return [iso_root] if iso_root is not None else []

    raw: List[Path] = []
    env_dir = environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if isinstance(env_dir, str) and env_dir.strip():
        expanded_env = preferences._expand_abs_path(env_dir, env=environ)
        if expanded_env is not None:
            raw.append(expanded_env)
    derived = preferences.derive_plugin_data_app_root(env=environ)
    if derived is not None:
        raw.append(derived)

    home = _resolve_home_dir(environ)
    gemini_dir = home / ".gemini"
    for subdir in DEFAULT_APP_DATA_SUBDIRS:
        cand = gemini_dir / subdir
        if _is_safe_default_subdir(cand, gemini_dir, env=environ):
            raw.append(cand)

    seen: Set[str] = set()
    out: List[Path] = []
    for expanded in raw:
        key = os.path.normcase(os.path.normpath(str(expanded)))
        if key not in seen:
            seen.add(key)
            out.append(expanded)
    return out


def _target_app_data_dirs(
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    """Return app data roots to scan; explicit app_data_dir scopes exclusively to it."""
    if app_data_dir:
        return [Path(app_data_dir).expanduser()]
    return _candidate_app_data_dirs(app_data_dir=None, env=env)


def _unescape_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string escapes (including octal UTF-8 bytes)."""
    buf = bytearray()
    i = 0
    length = len(raw)
    simple_escapes = {
        "n": ord("\n"),
        "r": ord("\r"),
        "t": ord("\t"),
        "a": ord("\a"),
        "b": ord("\b"),
        "f": ord("\f"),
        "v": ord("\v"),
        '"': ord('"'),
        "'": ord("'"),
        "\\": ord("\\"),
    }
    while i < length:
        ch = raw[i]
        if ch != "\\" or i + 1 >= length:
            buf.extend(ch.encode("utf-8"))
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in simple_escapes:
            buf.append(simple_escapes[nxt])
            i += 2
        elif nxt in "01234567":
            j = i + 1
            while j < length and j < i + 4 and raw[j] in "01234567":
                j += 1
            buf.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
        elif nxt in ("x", "X") and i + 2 < length:
            j = i + 2
            while j < length and j < i + 4 and raw[j] in "0123456789abcdefABCDEF":
                j += 1
            if j > i + 2:
                buf.append(int(raw[i + 2 : j], 16) & 0xFF)
                i = j
            else:
                buf.extend(nxt.encode("utf-8"))
                i += 2
        else:
            buf.extend(nxt.encode("utf-8"))
            i += 2
    return bytes(buf).decode("utf-8", errors="replace")


def _read_annotation_title(
    app_data_dir: Optional[Path],
    conversation_id: str,
) -> Optional[str]:
    if app_data_dir is None:
        return None
    try:
        cid = _validate_conversation_id(conversation_id)
    except ValueError:
        return None
    ann_dir = app_data_dir / "annotations"
    ann_path = _resolve_within(ann_dir / f"{cid}.pbtxt", ann_dir)
    if ann_path is None:
        return None
    try:
        if not ann_path.is_file() or ann_path.stat().st_size > 1 * 1024 * 1024:
            return None
        text = ann_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = PBTXT_TITLE_RE.search(text)
    if not match:
        return None
    title = _strip_control_chars(_unescape_pbtxt_string(match.group(1)))
    return title or None


def _load_db_conversation_metadata(
    app_data_dir: Path,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Read conversation titles and parent links from conversation_summaries.db."""
    db_path = _resolve_within(app_data_dir / "conversation_summaries.db", app_data_dir)
    if db_path is None:
        return {}, {}
    try:
        if not db_path.is_file():
            return {}, {}
        base_uri = db_path.as_uri()
    except OSError:
        return {}, {}

    def _query(uri: str) -> Tuple[Dict[str, str], Dict[str, str]]:
        titles: Dict[str, str] = {}
        parents: Dict[str, str] = {}
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            try:
                rows = con.execute(
                    "SELECT conversation_id, title, parent_conversation_id "
                    "FROM conversation_summaries"
                ).fetchall()
                for cid, title, parent_id in rows:
                    if not isinstance(cid, str) or not cid.strip():
                        continue
                    key = cid.strip().lower()
                    if isinstance(title, str) and title.strip():
                        clean_title = _strip_control_chars(title)
                        if clean_title:
                            titles[key] = clean_title
                    if isinstance(parent_id, str) and parent_id.strip():
                        parents[key] = parent_id.strip().lower()
            except sqlite3.Error:
                pass
            try:
                rows = con.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ).fetchall()
                for cid, parent_id in rows:
                    if (
                        isinstance(cid, str)
                        and cid.strip()
                        and isinstance(parent_id, str)
                        and parent_id.strip()
                    ):
                        parents.setdefault(cid.strip().lower(), parent_id.strip().lower())
            except sqlite3.Error:
                pass
        finally:
            con.close()
        return titles, parents

    try:
        return _query(f"{base_uri}?mode=ro")
    except sqlite3.OperationalError:
        try:
            return _query(f"{base_uri}?mode=ro&immutable=1")
        except (sqlite3.Error, OSError):
            return {}, {}
    except (sqlite3.Error, OSError):
        return {}, {}


def _resolve_conversation_name(
    app_data_dir: Optional[Path],
    conversation_id: str,
    db_titles: Mapping[str, str],
) -> str:
    ann_title = _read_annotation_title(app_data_dir, conversation_id)
    if ann_title:
        return ann_title
    db_title = db_titles.get(conversation_id.lower())
    if db_title:
        return db_title
    return "(untitled)"


def _derive_conversation_id_and_brain(path: Path) -> Tuple[Optional[str], Optional[Path]]:
    # Expected layout: <app_data>/brain/<id>/.system_generated/logs/transcript.jsonl
    parts = path.parts
    if (
        len(parts) >= 5
        and parts[-1] in ("transcript.jsonl", "transcript_full.jsonl")
        and parts[-2] == "logs"
        and parts[-3] == ".system_generated"
    ):
        conv_dir = path.parents[2]
        brain_dir = conv_dir.parent
        if brain_dir.name == "brain":
            return conv_dir.name, brain_dir
        return conv_dir.name, brain_dir
    return None, None


def resolve_transcript_path(
    transcript_path: Optional[str] = None,
    conversation_id: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, Optional[str], Optional[Path], str]:
    """Locate the target transcript.jsonl file.

    Returns (transcript_file, conversation_id, brain_dir, resolved_by).
    Raises FileNotFoundError when no matching transcript exists.
    """
    environ = env if env is not None else os.environ
    app_dirs = _candidate_app_data_dirs(app_data_dir=app_data_dir, env=environ)

    # 1. Explicit transcript_path
    if transcript_path:
        candidate = Path(transcript_path).expanduser().resolve()
        if not candidate.is_file():
            raise FileNotFoundError(f"Transcript file not found: {candidate}")
        cid, brain_dir = _derive_conversation_id_and_brain(candidate)
        return candidate, cid, brain_dir, "explicit_transcript_path"

    # 2. Explicit conversation_id
    if conversation_id:
        cid = _validate_conversation_id(conversation_id)
        for root in app_dirs:
            brain_dir = root / "brain"
            candidate = brain_dir / cid / TRANSCRIPT_SUBPATH
            resolved_tx = _resolve_within(candidate, brain_dir)
            if resolved_tx is not None and resolved_tx.is_file():
                return resolved_tx, cid, brain_dir.resolve(), "conversation_id"
        searched = ", ".join(str(r / "brain" / cid / TRANSCRIPT_SUBPATH) for r in app_dirs)
        raise FileNotFoundError(
            f"No transcript found for conversation '{cid}'. Searched: {searched}"
        )

    # 3. Environment variable ANTIGRAVITY_TRANSCRIPT_PATH
    env_tx = environ.get("ANTIGRAVITY_TRANSCRIPT_PATH")
    if env_tx:
        candidate = Path(env_tx).expanduser().resolve()
        if candidate.is_file():
            cid, brain_dir = _derive_conversation_id_and_brain(candidate)
            return candidate, cid, brain_dir, "env_transcript_path"

    # 4. Environment variable ANTIGRAVITY_CONVERSATION_ID
    env_cid = environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if env_cid:
        cid = _validate_conversation_id(env_cid)
        for root in app_dirs:
            brain_dir = root / "brain"
            candidate = brain_dir / cid / TRANSCRIPT_SUBPATH
            resolved_tx = _resolve_within(candidate, brain_dir)
            if resolved_tx is not None and resolved_tx.is_file():
                return resolved_tx, cid, brain_dir.resolve(), "env_conversation_id"

    # 5. Fallback: most recently modified transcript across known app data roots
    newest: Optional[Tuple[float, Path, str, Path]] = None
    for root in app_dirs:
        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            brain_resolved = brain_dir.resolve()
            entries = list(brain_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            candidate = entry / TRANSCRIPT_SUBPATH
            try:
                resolved_tx = _resolve_within(candidate, brain_resolved)
                if resolved_tx is not None and resolved_tx.is_file():
                    mtime = resolved_tx.stat().st_mtime
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, resolved_tx, entry.name, brain_resolved)
            except OSError:
                continue

    if newest is not None:
        _, tx_path, cid, brain_dir = newest
        return tx_path, cid, brain_dir, "most_recent"

    searched_roots = ", ".join(str(r / "brain") for r in app_dirs)
    raise FileNotFoundError(
        f"Could not locate any Antigravity transcript. Searched brain directories: {searched_roots}"
    )


def _read_jsonl_steps(
    path: Path,
    max_bytes: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Read JSONL records, deduplicating repeated integer step_index values.

    When step_index repeats, the latest record wins while keeping first-seen
    ordering. Blank lines are skipped and malformed/torn lines are counted.
    """
    cap = _max_transcript_bytes() if max_bytes is None else max_bytes
    size = path.stat().st_size
    if size > cap:
        raise ValueError(
            f"Transcript file exceeds maximum allowed size ({size:,} > {cap:,} bytes)"
        )

    records: List[Dict[str, Any]] = []
    index_to_pos: Dict[int, int] = {}
    malformed = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(obj, dict):
                malformed += 1
                continue

            step_idx = _safe_int(obj.get("step_index"))
            if step_idx is not None:
                existing = index_to_pos.get(step_idx)
                if existing is not None:
                    records[existing] = obj
                else:
                    index_to_pos[step_idx] = len(records)
                    records.append(obj)
            else:
                records.append(obj)

    return records, malformed


def _first_present_int(mapping: Mapping[str, Any], keys: Tuple[str, ...]) -> Optional[int]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            parsed = _safe_int(mapping[key])
            if parsed is not None:
                return parsed
    return None


def _extract_usage_record(step: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    nested = step.get("usage")
    if not isinstance(nested, Mapping):
        alt = step.get("token_usage")
        nested = alt if isinstance(alt, Mapping) else {}

    input_raw = _first_present_int(step, ("input_tokens",))
    if input_raw is None:
        input_raw = _first_present_int(nested, ("input_tokens", "prompt_tokens"))

    cache_read_raw = _first_present_int(step, ("cache_read_tokens", "cache_read_input_tokens"))
    if cache_read_raw is None:
        cache_read_raw = _first_present_int(
            nested, ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens")
        )

    cache_create_raw = _first_present_int(
        step,
        ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
    )
    if cache_create_raw is None:
        cache_create_raw = _first_present_int(
            nested,
            ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
        )

    output_raw = _first_present_int(step, ("output_tokens",))
    if output_raw is None:
        output_raw = _first_present_int(nested, ("output_tokens", "completion_tokens"))

    thinking_raw = _first_present_int(step, ("thinking_tokens", "reasoning_tokens"))
    if thinking_raw is None:
        thinking_raw = _first_present_int(nested, ("thinking_tokens", "reasoning_tokens"))

    has_any_token_field = any(
        val is not None
        for val in (input_raw, cache_read_raw, cache_create_raw, output_raw, thinking_raw)
    )

    model_raw = step.get("model")
    if not isinstance(model_raw, str) or not model_raw.strip():
        nested_model = nested.get("model")
        model_raw = nested_model if isinstance(nested_model, str) else ""
    model = model_raw.strip()

    is_planner_with_model = step.get("type") == "PLANNER_RESPONSE" and bool(model)
    if not has_any_token_field and not is_planner_with_model:
        return None

    if not model:
        model = "unknown"

    input_tokens = max(0, input_raw or 0)
    cache_read_tokens = max(0, cache_read_raw or 0)
    cache_creation_tokens = max(0, cache_create_raw or 0)
    output_tokens = max(0, output_raw or 0)
    thinking_tokens = max(0, thinking_raw or 0)

    # In Antigravity transcripts, input_tokens is uncached input (disjoint from
    # cache_read_tokens and cache_creation_tokens). thinking_tokens is tracked
    # for display only and not added again because output_tokens includes it.
    total_input_tokens = input_tokens + cache_read_tokens + cache_creation_tokens
    total_tokens = total_input_tokens + output_tokens
    created_at = step.get("created_at") if isinstance(step.get("created_at"), str) else None

    return {
        "step_index": step.get("step_index"),
        "model": model,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_input_tokens": total_input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "total_tokens": total_tokens,
        "created_at": created_at,
    }


def _cache_hit_rate(input_tokens: int, cache_read_tokens: int) -> float:
    denom = input_tokens + cache_read_tokens
    if denom <= 0:
        return 0.0
    return round((cache_read_tokens / denom) * 100.0, 1)


_COST_FIELDS: Tuple[str, ...] = (
    "input_cost_usd",
    "cache_read_cost_usd",
    "cache_write_cost_usd",
    "output_cost_usd",
    "cost_usd",
    "cache_savings_usd",
)


def _new_model_bucket(model: str, created_at: Optional[str]) -> Dict[str, Any]:
    return {
        "model": model,
        "calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "total_input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
        "cache_hit_rate": 0.0,
        "priced_calls": 0,
        "unpriced_calls": 0,
        "input_cost_usd": 0.0,
        "cache_read_cost_usd": 0.0,
        "cache_write_cost_usd": 0.0,
        "output_cost_usd": 0.0,
        "cost_usd": 0.0,
        "cache_savings_usd": 0.0,
        "pricing": None,
        "first_seen": created_at,
        "last_seen": created_at,
    }


def _merge_bucket_values(target: Dict[str, Any], rec: Mapping[str, Any]) -> None:
    calls = rec.get("calls", 1)
    target["calls"] += calls
    target["input_tokens"] += rec["input_tokens"]
    target["cache_read_tokens"] += rec["cache_read_tokens"]
    target["cache_creation_tokens"] += rec["cache_creation_tokens"]
    target["total_input_tokens"] += rec["total_input_tokens"]
    target["output_tokens"] += rec["output_tokens"]
    target["thinking_tokens"] += rec["thinking_tokens"]
    target["total_tokens"] += rec["total_tokens"]
    target["cache_hit_rate"] = _cache_hit_rate(
        target["input_tokens"], target["cache_read_tokens"]
    )
    rec_priced = rec.get("priced_calls")
    rec_unpriced = rec.get("unpriced_calls")
    if rec_priced is None and rec_unpriced is None:
        if rec.get("cost_usd") is not None:
            rec_priced, rec_unpriced = calls, 0
        else:
            rec_priced, rec_unpriced = 0, calls
    else:
        rec_priced = int(rec_priced or 0)
        rec_unpriced = int(rec_unpriced or 0)
    target["priced_calls"] += rec_priced
    target["unpriced_calls"] += rec_unpriced
    if rec_priced > 0:
        for field in _COST_FIELDS:
            val = rec.get(field)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                target[field] += float(val)
    if isinstance(rec.get("pricing"), Mapping):
        target["pricing"] = dict(rec["pricing"])
    ts_first = rec.get("first_seen") or rec.get("created_at")
    ts_last = rec.get("last_seen") or rec.get("created_at")
    if ts_first and not target["first_seen"]:
        target["first_seen"] = ts_first
    if ts_last:
        target["last_seen"] = ts_last


def _finalize_model_bucket(bucket: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(bucket)
    if out["priced_calls"] == 0 and out["unpriced_calls"] > 0:
        for field in _COST_FIELDS:
            out[field] = None
    else:
        for field in _COST_FIELDS:
            out[field] = _round_cost(float(out[field]))
    return out


def _aggregate_models(model_lists: Iterable[List[Dict[str, Any]]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for model_list in model_lists:
        for item in model_list:
            model = item["model"]
            if model not in buckets:
                buckets[model] = _new_model_bucket(model, item.get("first_seen"))
                order.append(model)
            _merge_bucket_values(buckets[model], item)

    models = [_finalize_model_bucket(buckets[m]) for m in order]
    totals = _totals_from_models(models)
    return models, totals


def _totals_from_models(models: List[Dict[str, Any]]) -> Dict[str, Any]:
    calls = sum(m["calls"] for m in models)
    input_tokens = sum(m["input_tokens"] for m in models)
    cache_read_tokens = sum(m["cache_read_tokens"] for m in models)
    cache_creation_tokens = sum(m["cache_creation_tokens"] for m in models)
    total_input_tokens = sum(m["total_input_tokens"] for m in models)
    output_tokens = sum(m["output_tokens"] for m in models)
    thinking_tokens = sum(m["thinking_tokens"] for m in models)
    total_tokens = sum(m["total_tokens"] for m in models)

    priced_calls = 0
    unpriced_calls = 0
    unpriced_models: List[str] = []
    seen_unpriced: Set[str] = set()
    cost_sums: Dict[str, float] = {f: 0.0 for f in _COST_FIELDS}

    for m in models:
        m_calls = int(m.get("calls") or 0)
        mp = m.get("priced_calls")
        mu = m.get("unpriced_calls")
        if mp is None and mu is None:
            if m.get("cost_usd") is not None:
                mp, mu = m_calls, 0
            else:
                mp, mu = 0, m_calls
        else:
            mp = int(mp or 0)
            mu = int(mu or 0)
        priced_calls += mp
        unpriced_calls += mu
        if mu > 0:
            mname = str(m.get("model") or "unknown")
            if mname not in seen_unpriced:
                seen_unpriced.add(mname)
                unpriced_models.append(mname)
        if mp > 0:
            for field in _COST_FIELDS:
                val = m.get(field)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                    cost_sums[field] += float(val)

    all_unpriced = calls > 0 and priced_calls == 0
    totals: Dict[str, Any] = {
        "calls": calls,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_input_tokens": total_input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "total_tokens": total_tokens,
        "cache_hit_rate": _cache_hit_rate(input_tokens, cache_read_tokens),
        "model_count": len(models),
        "priced_calls": priced_calls,
        "unpriced_calls": unpriced_calls,
        "unpriced_models": unpriced_models,
        "pricing_complete": unpriced_calls == 0,
    }
    for field in _COST_FIELDS:
        totals[field] = None if all_unpriced else _round_cost(cost_sums[field])
    return totals


def _extract_role_from_args(args: Any) -> Optional[str]:
    """Return the subagent's role if it is a short identifier.

    Reports reach the model, and a free-form role could carry instructions.
    """
    if not isinstance(args, Mapping):
        return None
    role = args.get("Role") or args.get("role")
    if isinstance(role, str):
        cleaned = role.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            try:
                unquoted = json.loads(cleaned)
                if isinstance(unquoted, str):
                    cleaned = unquoted.strip()
            except json.JSONDecodeError:
                pass
        return cost_attribution.safe_agent_label(cleaned)
    return None


def _read_full_steps(
    transcript_path: Path,
    needed_indices: Set[int],
    *,
    lengths_only: bool = False,
) -> Dict[int, Any]:
    """Read requested step contents or lengths from transcript_full.jsonl.

    Short-circuits when `needed_indices` is empty or when `transcript_path` is
    already `transcript_full.jsonl`. Never early-exits on first match because
    repeated `step_index` entries use latest-record-wins semantics.
    """
    if not needed_indices or transcript_path.name == "transcript_full.jsonl":
        return {}
    full_path = _resolve_within(
        transcript_path.with_name("transcript_full.jsonl"),
        transcript_path.parent,
    )
    if full_path is None or not full_path.is_file():
        return {}
    result: Dict[int, Any] = {}
    try:
        if full_path.stat().st_size > _max_transcript_bytes():
            return {}
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                idx = _safe_int(obj.get("step_index"))
                if idx is not None and idx in needed_indices:
                    content = obj.get("content")
                    if isinstance(content, str):
                        result[idx] = len(content) if lengths_only else content
    except OSError:
        return {}
    return result


def _load_full_step_lengths(transcript_path: Path, needed_indices: Set[int]) -> Dict[int, int]:
    """Read only content lengths from transcript_full.jsonl without retaining step bodies."""
    return _read_full_steps(transcript_path, needed_indices, lengths_only=True)


def _load_full_step_contents(transcript_path: Path, needed_indices: Set[int]) -> Dict[int, str]:
    """Read full step content bodies from transcript_full.jsonl for unresolved indices."""
    return _read_full_steps(transcript_path, needed_indices, lengths_only=False)


def discover_subagents(
    transcript_path: Path,
    steps: List[Dict[str, Any]],
    current_conversation_id: Optional[str] = None,
) -> List[Dict[str, Optional[str]]]:
    """Discover spawned subagent conversation IDs from transcript steps (compact-first)."""
    active_roles: List[Optional[str]] = []
    active_tools: List[str] = []
    in_subagent_window = False
    candidate_steps: List[Tuple[Dict[str, Any], List[Optional[str]], List[str]]] = []

    for step in steps:
        step_type = step.get("type")
        if step_type == "PLANNER_RESPONSE":
            active_roles = []
            active_tools = []
            tool_calls = step.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    name = tc.get("name")
                    if isinstance(name, str) and name in SUBAGENT_TOOL_NAMES:
                        active_tools.append(name)
                        active_roles.append(_extract_role_from_args(tc.get("args")))
            in_subagent_window = bool(active_tools)
            continue

        if step_type == "USER_INPUT":
            in_subagent_window = False
            active_roles = []
            active_tools = []
            continue

        if not in_subagent_window:
            continue

        tool_name = step.get("tool_name") or step.get("name")
        if isinstance(tool_name, str) and tool_name and tool_name not in SUBAGENT_TOOL_NAMES:
            continue

        candidate_steps.append((step, list(active_roles), list(active_tools)))

    self_id = current_conversation_id.lower() if current_conversation_id else None
    unresolved_indices: Set[int] = set()
    compact_seen: Set[str] = set()
    for step, _roles, tools in candidate_steps:
        truncated_fields = step.get("truncated_fields")
        step_idx = _safe_int(step.get("step_index"))
        is_truncated = (
            isinstance(truncated_fields, list)
            and "content" in truncated_fields
            and step_idx is not None
        )
        compact_content = step.get("content") if isinstance(step.get("content"), str) else ""
        compact_valid_ids = [
            m.group(1).lower()
            for m in SUBAGENT_ID_CONTEXT_RE.finditer(compact_content)
            if m.group(1).lower() != self_id
        ]
        # Skip full-transcript recovery ONLY when the window is a single
        # invoke_subagent call and compact text already yields a fresh valid non-self ID.
        if is_truncated:
            fresh_compact = [cid for cid in compact_valid_ids if cid not in compact_seen]
            if tools == ["invoke_subagent"] and len(fresh_compact) >= 1:
                compact_seen.update(fresh_compact)
            else:
                unresolved_indices.add(step_idx)
        else:
            compact_seen.update(compact_valid_ids)

    full_contents = (
        _load_full_step_contents(transcript_path, unresolved_indices) if unresolved_indices else {}
    )

    discovered: List[Dict[str, Optional[str]]] = []
    seen_ids: Set[str] = set()

    for step, roles, _tools in candidate_steps:
        step_idx = _safe_int(step.get("step_index"))
        content = ""
        if step_idx is not None and step_idx in full_contents:
            content = full_contents[step_idx]
        elif isinstance(step.get("content"), str):
            content = step["content"]

        if not content:
            continue

        role_hint = roles[0] if len(roles) == 1 else None
        matches = list(SUBAGENT_ID_CONTEXT_RE.finditer(content))
        if not matches:
            continue

        for match_idx, match in enumerate(matches):
            cid = match.group(1).lower()
            if cid == self_id or cid in seen_ids:
                continue
            seen_ids.add(cid)
            assigned_role = role_hint
            if assigned_role is None and roles:
                if match_idx < len(roles):
                    assigned_role = roles[match_idx]
                else:
                    assigned_role = roles[0]
            discovered.append({"conversation_id": cid, "role": assigned_role})

    return discovered


def _parse_steps_usage(
    path: Path,
    steps: List[Dict[str, Any]],
    malformed_lines: int,
    conversation_id: Optional[str] = None,
    include_subagents: bool = True,
    since: Optional[datetime] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    collect_events: bool = False,
    include_prompt_previews: bool = False,
    precomputed_subagent_refs: Optional[List[Dict[str, Optional[str]]]] = None,
) -> Dict[str, Any]:
    since_utc = _utc_now(since) if since is not None else None
    default_price_dt = _utc_now(now)
    catalog = (
        pricing_catalog
        if pricing_catalog is not None
        else load_pricing_catalog(env=env)
    )
    buckets: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    latest_context_tokens = 0
    latest_context_input_tokens = 0
    latest_model: Optional[str] = None
    last_activity_dt: Optional[datetime] = None
    fallback_mtime_dt: Optional[datetime] = None
    fallback_mtime_loaded = False
    usage_records: List[Dict[str, Any]] = []

    for step_pos, step in enumerate(steps):
        rec = _extract_usage_record(step)
        if rec is None:
            continue
        rec["step_pos"] = step_pos
        step_dt = _parse_iso_timestamp(rec["created_at"])
        if step_dt is None and not fallback_mtime_loaded:
            fallback_mtime_loaded = True
            try:
                fallback_mtime_dt = datetime.fromtimestamp(
                    path.stat().st_mtime, tz=timezone.utc
                )
            except OSError:
                fallback_mtime_dt = None
        effective_dt = step_dt if step_dt is not None else fallback_mtime_dt
        if since_utc is not None and effective_dt is not None and effective_dt < since_utc:
            continue
        if effective_dt is not None and (last_activity_dt is None or effective_dt > last_activity_dt):
            last_activity_dt = effective_dt
        usage_records.append(rec)
        model = rec["model"]
        price_dt = effective_dt if effective_dt is not None else default_price_dt
        rate, _ = resolve_model_pricing(
            model,
            at_dt=price_dt,
            pricing_catalog=catalog,
            env=env,
        )
        if rate is not None:
            step_costs = compute_token_cost(
                rec["input_tokens"],
                rec["cache_read_tokens"],
                rec["cache_creation_tokens"],
                rec["output_tokens"],
                rate,
            )
            rec["priced_calls"] = 1
            rec["unpriced_calls"] = 0
            rec["pricing"] = _pricing_meta_from_rate(rate)
            rec.update(step_costs)
        else:
            rec["priced_calls"] = 0
            rec["unpriced_calls"] = 1
            rec["pricing"] = None

        if model not in buckets:
            buckets[model] = _new_model_bucket(model, rec["created_at"])
            order.append(model)
        _merge_bucket_values(buckets[model], rec)
        latest_context_tokens = rec["total_tokens"]
        latest_context_input_tokens = rec["total_input_tokens"]
        latest_model = model

    models = [_finalize_model_bucket(buckets[m]) for m in order]
    totals = _totals_from_models(models)
    speed = speed_telemetry.compute_conversation_speed(
        steps=steps,
        usage_records=usage_records,
        conversation_id=conversation_id,
        env=env,
        now=now,
    )
    per_model_speed = speed.get("per_model") or {}
    for m in models:
        ms = per_model_speed.get(m["model"])
        if ms:
            m["avg_tps"] = ms.get("avg_tps")
            m["median_tps"] = ms.get("median_tps")
            m["peak_tps"] = ms.get("peak_tps")
            m["measured_speed_calls"] = ms.get("measured_calls", 0)
    if not include_subagents:
        subagent_refs = []
    elif precomputed_subagent_refs is not None:
        subagent_refs = precomputed_subagent_refs
    else:
        subagent_refs = discover_subagents(path, steps, current_conversation_id=conversation_id)

    events = (
        {
            "breakdown_rows": _breakdown_rows(
                path,
                steps,
                usage_records,
                conversation_id=conversation_id,
                pricing_catalog=pricing_catalog,
                env=env,
                include_prompt_previews=include_prompt_previews,
            )
        }
        if collect_events
        else {}
    )
    return {
        **events,
        "conversation_id": conversation_id,
        "transcript_path": str(path),
        "malformed_lines": malformed_lines,
        "latest_context_tokens": latest_context_tokens,
        "latest_context_input_tokens": latest_context_input_tokens,
        "latest_model": latest_model,
        "last_activity": _format_utc_iso(last_activity_dt) if last_activity_dt else None,
        "models": models,
        "totals": totals,
        "speed": speed,
        "subagent_refs": subagent_refs,
    }


_USER_REQUEST_TAG_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)
_USER_REQUEST_BLOCK_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.IGNORECASE | re.DOTALL)
_METADATA_BLOCK_RE = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*", re.IGNORECASE | re.DOTALL)
_TRUNCATED_BYTES_RE = re.compile(r"\n?<truncated (\d+) bytes>\n?")
_SYSTEM_STEP_TYPES = frozenset({"SYSTEM_MESSAGE", "CONVERSATION_HISTORY", "CHECKPOINT"})
_MCP_WRAPPER_TOOLS = frozenset({"call_mcp_tool", "list_resources", "read_resource"})
_MCP_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def _extract_prompt_preview(content: str) -> Optional[str]:
    """Extract a short preview of the user's request without injected metadata tags."""
    match = _USER_REQUEST_BLOCK_RE.search(content)
    if match:
        text = match.group(1)
    else:
        text = _USER_REQUEST_TAG_RE.sub(" ", _METADATA_BLOCK_RE.sub(" ", content))
    return cost_attribution.clean_text(text, 60) or None


def _normalize_tool_call(name: str, args: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    """Unpack Antigravity MCP wrapper calls to mcp__<server>__<tool> for per-server attribution."""
    norm = name
    if name in _MCP_WRAPPER_TOOLS:
        server = args.get("ServerName")
        if isinstance(server, str):
            server_s = server.strip()
            if server_s and _MCP_IDENT_RE.fullmatch(server_s):
                tool_clean = name
                if name == "call_mcp_tool":
                    tool = args.get("ToolName")
                    if isinstance(tool, str):
                        tool_s = tool.strip()
                        if tool_s and _MCP_IDENT_RE.fullmatch(tool_s):
                            tool_clean = tool_s
                norm = f"mcp__{server_s}__{tool_clean}"
    return norm, cost_attribution.tool_hint(norm, args)


def _unquote_tool_args(args: Any) -> Dict[str, Any]:
    """Antigravity stores each tool argument as JSON text; decode the strings."""
    if not isinstance(args, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key, val in args.items():
        if isinstance(val, str):
            text = val.strip()
            if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
                try:
                    val = json.loads(text)
                except json.JSONDecodeError:
                    pass
        out[str(key)] = val
    return out


_AGY_GUARANTEED_TTL_START = datetime(2027, 1, 12, 0, 0, 0, tzinfo=timezone.utc)
_AGY_GUARANTEED_TTL_SECONDS = 300.0


def _agy_row_cache_ttl_seconds(
    at_dt: Optional[datetime],
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    billing_channel: Optional[str] = None,
) -> Optional[float]:
    """Return 300s guaranteed cache TTL on/after 2027-01-12 for Antigravity flat-rate subscription."""
    if at_dt is None or at_dt < _AGY_GUARANTEED_TTL_START:
        return None
    environ = env if env is not None else os.environ
    if (environ.get("TOKEN_USAGE_MODEL_PRICING") or "").strip() or _parse_env_model_pricing(env):
        return None
    explicit_or_env = (
        billing_channel.strip().lower()
        if isinstance(billing_channel, str) and billing_channel.strip()
        else (environ.get("TOKEN_USAGE_BILLING_CHANNEL") or "").strip().lower() or None
    )
    catalog = pricing_catalog if pricing_catalog is not None else load_pricing_catalog(env=env)
    cat_channel = (
        catalog.get("channel").strip().lower()
        if isinstance(catalog, Mapping)
        and isinstance(catalog.get("channel"), str)
        and catalog.get("channel").strip()
        else None
    )
    eff_channel = explicit_or_env or cat_channel
    if eff_channel == "google_antigravity":
        return _AGY_GUARANTEED_TTL_SECONDS
    return None


def _ns_to_dt(ts_ns: Any) -> Optional[datetime]:
    if isinstance(ts_ns, int) and not isinstance(ts_ns, bool) and ts_ns > 0:
        return datetime.fromtimestamp(ts_ns / 1_000_000_000.0, tz=timezone.utc)
    return None


def _build_hook_timing_by_step(
    conversation_id: Optional[str],
    env: Optional[Mapping[str, str]] = None,
) -> Dict[int, Dict[str, Optional[datetime]]]:
    """Index Tier 2 PreInvocation/Stop hook timestamps by normalized integer step_index."""
    events = speed_telemetry.load_hook_telemetry(conversation_id, env=env)
    by_step: Dict[int, Dict[str, Optional[datetime]]] = {}
    for idx, ev in enumerate(events):
        if ev.get("event") != "start":
            continue
        step_idx = _safe_int(ev.get("step_index"))
        if step_idx is None:
            continue
        start_dt = _ns_to_dt(ev.get("ts_ns"))
        stop_dt: Optional[datetime] = None
        if idx + 1 < len(events) and events[idx + 1].get("event") == "stop":
            stop_dt = _ns_to_dt(events[idx + 1].get("ts_ns"))
        by_step[step_idx] = {"start": start_dt, "stop": stop_dt}
    return by_step


def _step_explicit_timing(step: Mapping[str, Any]) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Extract explicit started_at/completed_at (or started_at+duration_ms) if emitted."""
    start_dt = _parse_iso_timestamp(step.get("started_at"))
    end_dt = _parse_iso_timestamp(step.get("completed_at"))
    if start_dt is not None and end_dt is None:
        dur_ms = step.get("duration_ms")
        if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool) and math.isfinite(float(dur_ms)) and dur_ms >= 0:
            end_dt = start_dt + timedelta(milliseconds=float(dur_ms))
    return start_dt, end_dt


def _breakdown_rows(
    path: Path,
    steps: List[Dict[str, Any]],
    usage_records: List[Dict[str, Any]],
    *,
    conversation_id: Optional[str] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    include_prompt_previews: bool = False,
) -> List[Dict[str, Any]]:
    """Turn transcript steps into cost_attribution rows (see that module).

    A PLANNER_RESPONSE step is one model call; its tool_calls are what it
    emitted. MODEL steps after it, up to the next call, are the results of
    those tool calls in order, SYSTEM steps (including compaction CHECKPOINTs)
    do not consume the tool queue, and a USER_INPUT step is a new prompt. All
    of it is fed to the next call.
    """
    by_pos = {rec["step_pos"]: rec for rec in usage_records if "step_pos" in rec}
    hook_timing = _build_hook_timing_by_step(conversation_id, env=env)
    estimated_chars: Dict[int, int] = {}
    fallback_truncated: Set[int] = set()
    for pos, step in enumerate(steps):
        content = step.get("content") if isinstance(step.get("content"), str) else ""
        fields = step.get("truncated_fields")
        if isinstance(fields, list) and "content" in fields:
            marker = _TRUNCATED_BYTES_RE.search(content)
            if marker:
                estimated_chars[pos] = max(0, len(content) - len(marker.group(0)) + int(marker.group(1)))
            else:
                idx = _safe_int(step.get("step_index"))
                if idx is not None:
                    fallback_truncated.add(idx)
    full_lengths = _load_full_step_lengths(path, fallback_truncated) if fallback_truncated else {}

    rows: List[Dict[str, Any]] = []
    fed: List[Dict[str, Any]] = []
    queue: List[Dict[str, Any]] = []
    turn = 0
    prompt_preview: Optional[str] = None
    pending_reset = False
    last_user_dt: Optional[datetime] = None
    # Track previous PLANNER_RESPONSE timing metadata for Layer 1 / Layer 2 idle-gap calculation.
    prev_meta: Optional[Dict[str, Any]] = None
    for pos, step in enumerate(steps):
        step_type = step.get("type")
        rec = by_pos.get(pos)
        idx = _safe_int(step.get("step_index"))
        content = step.get("content") if isinstance(step.get("content"), str) else ""
        if pos in estimated_chars:
            chars = estimated_chars[pos]
        elif idx is not None and idx in full_lengths:
            chars = full_lengths[idx]
        else:
            chars = len(content)
        if step_type == "USER_INPUT":
            turn += 1
            prompt_preview = _extract_prompt_preview(content) if include_prompt_previews else None
            u_dt = _parse_iso_timestamp(step.get("created_at"))
            if u_dt is not None:
                last_user_dt = u_dt
            fed.append({"kind": "prompt", "chars": chars})
            queue = []
            continue
        if rec is not None:
            emitted: List[Dict[str, Any]] = []
            calls = step.get("tool_calls")
            for tc in calls if isinstance(calls, list) else []:
                if not isinstance(tc, Mapping) or not isinstance(tc.get("name"), str):
                    continue
                args = _unquote_tool_args(tc.get("args"))
                norm_name, hint = _normalize_tool_call(tc["name"], args)
                emitted.append({"name": norm_name, "hint": hint})
            cur_dt = _parse_iso_timestamp(rec.get("created_at"))
            cur_out = int(rec.get("output_tokens") or 0)
            row = dict(rec)
            row.update(
                {
                    "when": rec.get("created_at"),
                    "emitted": emitted,
                    "fed": fed,
                    "turn": turn or None,
                    "prompt_preview": prompt_preview if include_prompt_previews else None,
                    "cache_ttl_seconds": _agy_row_cache_ttl_seconds(
                        cur_dt, pricing_catalog=pricing_catalog, env=env
                    ),
                }
            )
            # Layer 1: explicit step timestamps, else verified Tier 2 hook timestamps.
            exp_start, exp_end = _step_explicit_timing(step)
            layer1_start: Optional[datetime] = exp_start
            layer1_end: Optional[datetime] = exp_end
            if layer1_start is None and idx is not None and idx in hook_timing:
                h = hook_timing[idx]
                layer1_start = h.get("start")
                # Attach hook stop_ts_ns ONLY to a terminal non-tool-calling PLANNER_RESPONSE.
                if not emitted and h.get("stop") is not None:
                    layer1_end = h.get("stop")
            if layer1_start is not None:
                row["turn_start"] = layer1_start.isoformat()
            if layer1_end is not None:
                row["turn_end"] = layer1_end.isoformat()

            # Check whether Layer 1 gives a verified monotonic measured idle gap from prev_meta.
            used_layer1 = False
            if prev_meta is not None:
                p_start = prev_meta.get("layer1_start")
                p_end = prev_meta.get("layer1_end")
                if (
                    p_end is not None
                    and layer1_start is not None
                    and (p_start is None or p_start <= p_end)
                    and p_end <= layer1_start
                    and (layer1_end is None or layer1_start <= layer1_end)
                ):
                    used_layer1 = True
                    row["gap_is_upper_bound"] = False
                else:
                    # Layer 2: stamping-invariant upper bound when hooks are absent/incomplete/inconsistent.
                    p_dt = prev_meta.get("created_dt")
                    p_out = prev_meta.get("output_tokens", 0)
                    p_had_tools = prev_meta.get("had_tools", False)
                    if p_dt is not None:
                        if not p_had_tools:
                            # After text-only PLANNER_RESPONSE: u2.created_at - p1.created_at (fallback p2 - p1).
                            if last_user_dt is not None:
                                diff = (last_user_dt - p_dt).total_seconds()
                                rel_out = p_out
                            elif cur_dt is not None:
                                diff = (cur_dt - p_dt).total_seconds()
                                rel_out = max(p_out, cur_out)
                            else:
                                diff = -1.0
                                rel_out = p_out
                        else:
                            # After tool-calling PLANNER_RESPONSE: p2.created_at - p1.created_at (never r.created_at).
                            diff = (cur_dt - p_dt).total_seconds() if cur_dt is not None else -1.0
                            rel_out = max(p_out, cur_out)
                        if diff >= 0:
                            row["gap_is_upper_bound"] = True
                            row["idle_gap_upper_bound_seconds"] = diff
                            row["allowance_output_tokens"] = rel_out

            if pending_reset:
                row["reset_context"] = True
                pending_reset = False
            rows.append(row)
            prev_meta = {
                "created_dt": cur_dt,
                "output_tokens": cur_out,
                "had_tools": bool(emitted),
                "layer1_start": layer1_start,
                "layer1_end": layer1_end,
            }
            last_user_dt = None
            fed = []
            queue = list(emitted)
            continue
        if step_type == "PLANNER_RESPONSE":
            continue
        if step.get("source") == "SYSTEM" or step_type in _SYSTEM_STEP_TYPES:
            if step_type == "CHECKPOINT" and content.lstrip().startswith("# Resuming from a compaction"):
                pending_reset = True
                queue = []
                fed = [{"kind": "other", "chars": chars}] if chars else []
            elif chars:
                fed.append({"kind": "other", "chars": chars})
            continue
        tool = queue.pop(0) if queue else None
        raw_name = step.get("tool_name") or step.get("name")
        if tool and (not isinstance(raw_name, str) or not raw_name or raw_name in _MCP_WRAPPER_TOOLS):
            name = tool["name"]
        elif isinstance(raw_name, str) and raw_name:
            name = raw_name
        else:
            name = "tool output"
        fed.append(
            {
                "kind": "tool_result",
                "name": name,
                "hint": tool.get("hint") if tool and tool.get("name") == name else None,
                "chars": chars,
            }
        )
    return rows


def parse_transcript_file(
    path: Path,
    conversation_id: Optional[str] = None,
    include_subagents: bool = True,
    since: Optional[datetime] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    collect_events: bool = False,
    include_prompt_previews: bool = False,
) -> Dict[str, Any]:
    """Parse a single transcript.jsonl file and aggregate model token and cost usage."""
    steps, malformed_lines = _read_jsonl_steps(path)
    return _parse_steps_usage(
        path=path,
        steps=steps,
        malformed_lines=malformed_lines,
        conversation_id=conversation_id,
        include_subagents=include_subagents,
        since=since,
        pricing_catalog=pricing_catalog,
        env=env,
        now=now,
        collect_events=collect_events,
        include_prompt_previews=include_prompt_previews,
    )


def _resolve_subagent_transcript(brain_dir: Optional[Path], sub_cid: str) -> Path:
    if brain_dir is None:
        raise FileNotFoundError("Cannot resolve subagent transcript without a brain directory")
    validated_cid = _validate_conversation_id(sub_cid)
    brain_root = brain_dir.resolve()
    candidate = (brain_root / validated_cid / TRANSCRIPT_SUBPATH).resolve()
    if not candidate.is_relative_to(brain_root):
        raise ValueError(f"Subagent path escapes brain directory: {sub_cid!r}")
    return candidate


def _analyze_recursive(
    tx_path: Path,
    conversation_id: Optional[str],
    brain_dir: Optional[Path],
    include_subagents: bool,
    visited: Set[str],
    depth: int = 0,
    since: Optional[datetime] = None,
    step_cache: Optional[Dict[Path, Tuple[List[Dict[str, Any]], int]]] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    collect_events: bool = False,
    include_prompt_previews: bool = False,
    subagent_refs_cache: Optional[Dict[Path, List[Dict[str, Optional[str]]]]] = None,
) -> Dict[str, Any]:
    cached_refs = subagent_refs_cache.get(tx_path) if subagent_refs_cache is not None else None
    if step_cache is not None and tx_path in step_cache:
        steps, malformed_lines = step_cache[tx_path]
        parsed = _parse_steps_usage(
            tx_path,
            steps,
            malformed_lines,
            conversation_id=conversation_id,
            include_subagents=include_subagents,
            since=since,
            pricing_catalog=pricing_catalog,
            env=env,
            now=now,
            collect_events=collect_events,
            include_prompt_previews=include_prompt_previews,
            precomputed_subagent_refs=cached_refs,
        )
    else:
        parsed = parse_transcript_file(
            tx_path,
            conversation_id=conversation_id,
            include_subagents=include_subagents,
            since=since,
            pricing_catalog=pricing_catalog,
            env=env,
            now=now,
            collect_events=collect_events,
            include_prompt_previews=include_prompt_previews,
        )

    subagents: List[Dict[str, Any]] = []
    unreadable_subagents: List[Dict[str, Any]] = []

    if include_subagents:
        for ref in parsed["subagent_refs"]:
            sub_cid = ref["conversation_id"]
            if not sub_cid:
                continue
            sub_key = sub_cid.lower()
            if sub_key in visited:
                continue
            visited.add(sub_key)
            role = ref.get("role")
            try:
                sub_tx = _resolve_subagent_transcript(brain_dir, sub_cid)
                if not sub_tx.is_file():
                    unreadable_subagents.append(
                        {
                            "conversation_id": sub_cid,
                            "role": role,
                            "error": "transcript not found",
                        }
                    )
                    continue
                sub_data = _analyze_recursive(
                    sub_tx,
                    conversation_id=sub_cid,
                    brain_dir=brain_dir,
                    include_subagents=True,
                    visited=visited,
                    depth=depth + 1,
                    since=since,
                    step_cache=step_cache,
                    pricing_catalog=pricing_catalog,
                    env=env,
                    now=now,
                    collect_events=collect_events,
                    include_prompt_previews=False,
                    subagent_refs_cache=subagent_refs_cache,
                )
            except (OSError, ValueError) as exc:
                unreadable_subagents.append(
                    {
                        "conversation_id": sub_cid,
                        "role": role,
                        "error": str(exc),
                    }
                )
                continue

            if since is None or sub_data["totals"]["calls"] > 0:
                subagents.append(
                    {
                        "conversation_id": sub_cid,
                        "role": role,
                        "depth": depth + 1,
                        "transcript_path": sub_data["transcript_path"],
                        "models": sub_data["models"],
                        "totals": sub_data["totals"],
                        "latest_context_tokens": sub_data["latest_context_tokens"],
                        "latest_context_input_tokens": sub_data.get(
                            "latest_context_input_tokens", 0
                        ),
                        "latest_model": sub_data["latest_model"],
                        "last_activity": sub_data.get("last_activity"),
                    }
                )
            subagents.extend(sub_data["subagents"])
            unreadable_subagents.extend(sub_data["unreadable_subagents"])
            if collect_events:
                # A subagent's calls carry its own id; its nested subagents'
                # rows arrive already tagged.
                safe_label = cost_attribution.safe_agent_label(role, sub_cid)
                for row in sub_data.get("breakdown_rows") or []:
                    if row.get("agent") is None:
                        row["agent"] = sub_cid
                        row["agent_label"] = safe_label
                        row["turn"] = None
                    parsed.setdefault("breakdown_rows", []).append(row)

    max_activity_dt = _parse_iso_timestamp(parsed.get("last_activity"))
    for sub in subagents:
        sub_dt = _parse_iso_timestamp(sub.get("last_activity"))
        if sub_dt is not None and (max_activity_dt is None or sub_dt > max_activity_dt):
            max_activity_dt = sub_dt

    parsed.pop("subagent_refs", None)
    parsed["subagents"] = subagents
    parsed["unreadable_subagents"] = unreadable_subagents
    parsed["last_activity"] = _format_utc_iso(max_activity_dt) if max_activity_dt else None
    return parsed


def analyze_conversation(
    transcript_path: Optional[str] = None,
    conversation_id: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = False,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    max_context_tokens: Optional[int] = None,
    runtime_max_context_tokens: Optional[int] = None,
    runtime_used_percent: Optional[float] = None,
    pricing_file: Optional[str] = None,
    now: Optional[datetime] = None,
    include_breakdown: bool = True,
    full_breakdown: bool = False,
    breakdown_top: Optional[int] = None,
    include_prompt_previews: bool = False,
) -> Dict[str, Any]:
    """Resolve and analyze an Antigravity conversation (and optional subagents/quota).

    With include_breakdown the report carries `breakdown_summary`, the top
    tools and cost spikes (see cost_attribution); full_breakdown adds the
    whole `breakdown`, with breakdown_top spikes and turns.
    """
    if max_context_tokens is not None and (
        isinstance(max_context_tokens, bool)
        or not isinstance(max_context_tokens, int)
        or max_context_tokens <= 0
    ):
        raise ValueError(
            f"max_context_tokens must be a positive integer, got {max_context_tokens!r}"
        )
    if breakdown_top is not None and (
        isinstance(breakdown_top, bool)
        or not isinstance(breakdown_top, int)
        or not 1 <= breakdown_top <= MAX_BREAKDOWN_TOP
    ):
        raise ValueError(
            f"top must be an integer from 1 to {MAX_BREAKDOWN_TOP}, got {breakdown_top!r}"
        )

    pricing_catalog = load_pricing_catalog(pricing_file=pricing_file, env=env)
    tx_path, resolved_cid, brain_dir, resolved_by = resolve_transcript_path(
        transcript_path=transcript_path,
        conversation_id=conversation_id,
        app_data_dir=app_data_dir,
        env=env,
    )
    visited: Set[str] = set()
    if resolved_cid:
        visited.add(resolved_cid.lower())

    want_previews = bool(include_prompt_previews and full_breakdown)
    main = _analyze_recursive(
        tx_path=tx_path,
        conversation_id=resolved_cid,
        brain_dir=brain_dir,
        include_subagents=include_subagents,
        visited=visited,
        depth=0,
        pricing_catalog=pricing_catalog,
        env=env,
        now=now,
        collect_events=include_breakdown or full_breakdown,
        include_prompt_previews=want_previews,
    )
    all_model_lists = [main["models"]] + [s["models"] for s in main["subagents"]]
    combined_models, combined_totals = _aggregate_models(all_model_lists)
    main_speed = main.get("speed") or {}
    per_model_speed = main_speed.get("per_model") or {}
    for cm in combined_models:
        ms = per_model_speed.get(cm["model"])
        if ms:
            cm["avg_tps"] = ms.get("avg_tps")
            cm["median_tps"] = ms.get("median_tps")
            cm["peak_tps"] = ms.get("peak_tps")
            cm["measured_speed_calls"] = ms.get("measured_calls", 0)
    subagent_totals = _totals_from_models(
        _aggregate_models([s["models"] for s in main["subagents"]])[0]
    )

    resolved_max_ctx, max_ctx_source = resolve_model_max_context(
        main["latest_model"],
        override_max_tokens=max_context_tokens,
        runtime_max_tokens=runtime_max_context_tokens,
        env=env,
        pricing_catalog=pricing_catalog,
    )
    compact_limit, compact_source = (
        resolve_auto_compact_limit(main["latest_model"], resolved_max_ctx, env=env)
        if runtime_used_percent is None
        else (None, None)
    )
    ctx_info = build_context_window_info(
        used_tokens=main["latest_context_tokens"],
        input_tokens=main.get("latest_context_input_tokens", 0),
        model=main["latest_model"],
        max_tokens=resolved_max_ctx,
        source=max_ctx_source,
        runtime_used_percent=runtime_used_percent,
        auto_compact_limit=compact_limit,
        auto_compact_source=compact_source,
    )

    breakdown_extra: Dict[str, Any] = {}
    if full_breakdown:
        rows = main.pop("breakdown_rows", None) or []
        _attach_row_context_limits(
            rows,
            {"latest_model": main["latest_model"], "max_context_tokens": ctx_info["max_tokens"]},
            override_max_tokens=max_context_tokens,
            env=env,
            pricing_catalog=pricing_catalog,
        )
        breakdown = _build_breakdown(
            rows,
            breakdown_top,
            include_prompt_previews=want_previews,
            summary_only=False,
        )
        breakdown_extra["breakdown_summary"] = cost_attribution.summary(breakdown)
        breakdown_extra["breakdown"] = breakdown
    elif include_breakdown:
        breakdown_extra["breakdown_summary"] = _build_breakdown(
            main.pop("breakdown_rows", None) or [],
            breakdown_top,
            summary_only=True,
        )

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota and not preferences.is_quota_disabled(env=env):
        resolved_quota = fetch_quota_usage(agy_bin=agy_bin, env=env)
    else:
        resolved_quota = None

    return {
        "conversation_id": resolved_cid,
        "transcript_path": str(tx_path),
        "resolved_by": resolved_by,
        "include_subagents": include_subagents,
        "malformed_lines": main["malformed_lines"],
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "estimated_cost_usd": combined_totals["cost_usd"],
        "cache_savings_usd": combined_totals["cache_savings_usd"],
        "latest_context_tokens": main["latest_context_tokens"],
        "latest_context_input_tokens": main.get("latest_context_input_tokens", 0),
        "latest_model": main["latest_model"],
        "max_context_tokens": ctx_info["max_tokens"],
        "max_context_source": ctx_info["source"],
        "context_window_used_percent": ctx_info["used_percent"],
        "context_window": ctx_info,
        "models": main["models"],
        "totals": main["totals"],
        "speed": main_speed,
        "subagents": main["subagents"],
        "subagent_totals": subagent_totals,
        "unreadable_subagents": main["unreadable_subagents"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "quota": resolved_quota,
        **breakdown_extra,
    }


DEFAULT_BREAKDOWN_SPIKES = 5
DEFAULT_BREAKDOWN_TURNS = 10
MAX_BREAKDOWN_TOP = 50


def _attach_row_context_limits(
    rows: List[Dict[str, Any]],
    report: Mapping[str, Any],
    *,
    override_max_tokens: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
    pricing_catalog: Optional[Mapping[str, Any]] = None,
) -> None:
    """Set each breakdown row's max_context_tokens from its own model.

    The session's resolved limit may come from the running harness, which
    knows better than the catalog, but it describes only the latest model.
    """
    limits: Dict[Any, Optional[int]] = {}
    if report.get("latest_model"):
        limits[report["latest_model"]] = report.get("max_context_tokens")
    for row in rows:
        model = row.get("model")
        if model not in limits:
            limits[model] = resolve_model_max_context(
                model,
                override_max_tokens=override_max_tokens,
                env=env,
                pricing_catalog=pricing_catalog,
            )[0]
        row["max_context_tokens"] = limits[model]


def _build_breakdown(
    rows: List[Dict[str, Any]],
    top: Optional[int],
    *,
    include_prompt_previews: bool = False,
    summary_only: bool = False,
) -> Dict[str, Any]:
    """Attribute a conversation's cost with the shared engine.

    Gemini's implicit prompt caching has no fixed lifetime to compare an
    idle gap with (except confirmed 2027-01-12+ flat-rate rows carrying an
    explicit `cache_ttl_seconds`), so cache misses are reported with the gap alone.
    """
    if top is not None and (isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= MAX_BREAKDOWN_TOP):
        raise ValueError(f"top must be an integer from 1 to {MAX_BREAKDOWN_TOP}, got {top!r}")
    if summary_only:
        return cost_attribution.build_summary(
            rows,
            cache_ttl_seconds=None,
            top_spikes=top or DEFAULT_BREAKDOWN_SPIKES,
        )
    return cost_attribution.build_breakdown(
        rows,
        cache_ttl_seconds=None,
        top_spikes=top or DEFAULT_BREAKDOWN_SPIKES,
        top_turns=top or DEFAULT_BREAKDOWN_TURNS,
        include_prompt_previews=include_prompt_previews,
    )


def analyze_leaderboard(
    window_spec: Optional[str] = "all",
    sort_by: str = "tokens",
    limit: int = history_index.DEFAULT_LEADERBOARD_LIMIT,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = False,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    pricing_file: Optional[str] = None,
    use_cache: bool = True,
    scope: str = "harness",
    allow_export: bool = False,
    peer_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    meta_cache: Optional[Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]]] = None,
    quota_bucket: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute a historical cross-session leaderboard (and optional Unified rollup)."""
    return history_index.analyze_leaderboard(
        token_usage_mod=sys.modules[__name__],
        window_spec=window_spec,
        sort_by=sort_by,
        limit=limit,
        app_data_dir=app_data_dir,
        include_subagents=include_subagents,
        include_quota=include_quota,
        quota_data=quota_data,
        agy_bin=agy_bin,
        env=env,
        now=now,
        pricing_file=pricing_file,
        use_cache=use_cache,
        scope=scope,
        allow_export=allow_export,
        peer_cache=peer_cache,
        meta_cache=meta_cache,
        quota_bucket=quota_bucket,
    )


def _is_ancestor(
    candidate_ancestor: str,
    node: str,
    parent_map: Mapping[str, str],
) -> bool:
    current = parent_map.get(node)
    seen: Set[str] = {node}
    while current and current not in seen:
        if current == candidate_ancestor:
            return True
        seen.add(current)
        current = parent_map.get(current)
    return False


def analyze_all_conversations(
    window_spec: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = True,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    max_context_tokens: Optional[int] = None,
    pricing_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Analyze all conversations with model calls inside the specified time window."""
    # Validate window specification and overrides before invoking external `agy usage --json`.
    parse_time_window_spec(window_spec)
    if max_context_tokens is not None and (
        isinstance(max_context_tokens, bool)
        or not isinstance(max_context_tokens, int)
        or max_context_tokens <= 0
    ):
        raise ValueError(
            f"max_context_tokens must be a positive integer, got {max_context_tokens!r}"
        )
    pricing_catalog = load_pricing_catalog(pricing_file=pricing_file, env=env)

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota and not preferences.is_quota_disabled(env=env):
        resolved_quota = fetch_quota_usage(agy_bin=agy_bin, env=env, now=now)
    else:
        resolved_quota = None

    window_info, since_dt, _ = resolve_time_window(
        window_spec,
        quota_data=resolved_quota,
        now=now,
        no_quota=(not include_quota and quota_data is None),
    )

    app_dirs = _target_app_data_dirs(app_data_dir=app_data_dir, env=env)
    discovered_by_key: Dict[str, Dict[str, Any]] = {}
    db_titles_by_root: Dict[Path, Dict[str, str]] = {}
    all_db_parents: Dict[str, str] = {}

    for root in app_dirs:
        if not root.is_dir():
            continue
        titles, parents = _load_db_conversation_metadata(root)
        db_titles_by_root[root] = titles
        for child_key, parent_key in parents.items():
            if child_key != parent_key:
                all_db_parents.setdefault(child_key, parent_key)

        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            brain_resolved = brain_dir.resolve()
            entries = list(brain_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            cid = entry.name
            cid_key = cid.lower()
            if cid_key in discovered_by_key:
                continue
            candidate = entry / TRANSCRIPT_SUBPATH
            try:
                resolved_tx = _resolve_within(candidate, brain_resolved)
                if resolved_tx is None or not resolved_tx.is_file():
                    continue
                stat_res = resolved_tx.stat()
            except OSError:
                continue
            discovered_by_key[cid_key] = {
                "key": cid_key,
                "cid": cid,
                "tx_path": resolved_tx,
                "brain_dir": brain_resolved,
                "app_dir": root,
                "mtime": stat_res.st_mtime,
            }

    use_mtime_prefilter = now is None
    mtime_cutoff = since_dt.timestamp() - 60.0

    recent_parents: Set[str] = set()
    if use_mtime_prefilter:
        for cid_key, meta in discovered_by_key.items():
            if meta["mtime"] >= mtime_cutoff:
                parent_key = all_db_parents.get(cid_key)
                seen_anc: Set[str] = {cid_key}
                while parent_key and parent_key not in seen_anc:
                    recent_parents.add(parent_key)
                    seen_anc.add(parent_key)
                    parent_key = all_db_parents.get(parent_key)

    active_candidates: List[Dict[str, Any]] = [
        meta
        for cid_key, meta in discovered_by_key.items()
        if (not use_mtime_prefilter) or meta["mtime"] >= mtime_cutoff or cid_key in recent_parents
    ]

    # Build cycle-safe parent map: DB parent pointers first (authoritative), then transcript edges.
    parent_of: Dict[str, str] = {}
    for child_key, parent_key in all_db_parents.items():
        if (
            child_key in discovered_by_key
            and parent_key in discovered_by_key
            and child_key != parent_key
            and not _is_ancestor(child_key, parent_key, parent_of)
        ):
            parent_of[child_key] = parent_key

    step_cache: Dict[Path, Tuple[List[Dict[str, Any]], int]] = {}
    subagent_refs_cache: Dict[Path, List[Dict[str, Optional[str]]]] = {}
    for meta in active_candidates:
        try:
            steps, malformed = _read_jsonl_steps(meta["tx_path"])
        except (OSError, ValueError):
            continue
        step_cache[meta["tx_path"]] = (steps, malformed)
        refs = discover_subagents(
            meta["tx_path"], steps, current_conversation_id=meta["cid"]
        )
        subagent_refs_cache[meta["tx_path"]] = refs
        parent_key = meta["key"]
        for ref in refs:
            sub_cid = ref.get("conversation_id")
            if not sub_cid:
                continue
            sub_key = sub_cid.lower()
            if (
                sub_key == parent_key
                or sub_key not in discovered_by_key
                or sub_key in parent_of
                or _is_ancestor(sub_key, parent_key, parent_of)
            ):
                continue
            parent_of[sub_key] = parent_key

    child_ids: Set[str] = set(parent_of.keys())
    top_level_candidates = [
        meta for meta in active_candidates if meta["key"] not in child_ids
    ]

    matched: List[Tuple[str, float, str, Dict[str, Any]]] = []
    for meta in top_level_candidates:
        cid = meta["cid"]
        cid_key = meta["key"]
        tx_path = meta["tx_path"]
        brain_dir = meta["brain_dir"]
        app_dir = meta["app_dir"]
        try:
            main = _analyze_recursive(
                tx_path=tx_path,
                conversation_id=cid,
                brain_dir=brain_dir,
                include_subagents=include_subagents,
                visited={cid_key},
                depth=0,
                since=since_dt,
                step_cache=step_cache,
                pricing_catalog=pricing_catalog,
                env=env,
                now=now,
                subagent_refs_cache=subagent_refs_cache,
            )
        except (OSError, ValueError):
            continue

        all_model_lists = [main["models"]] + [s["models"] for s in main["subagents"]]
        conv_combined_models, conv_combined_totals = _aggregate_models(all_model_lists)
        if conv_combined_totals["calls"] <= 0:
            continue

        conv_sub_totals = _totals_from_models(
            _aggregate_models([s["models"] for s in main["subagents"]])[0]
        )
        conv_name = _resolve_conversation_name(
            app_dir, cid, db_titles_by_root.get(app_dir, {})
        )
        last_activity = main.get("last_activity") or _format_utc_iso(
            datetime.fromtimestamp(meta["mtime"], tz=timezone.utc)
        )

        resolved_max_ctx, max_ctx_source = resolve_model_max_context(
            main["latest_model"],
            override_max_tokens=max_context_tokens,
            env=env,
            pricing_catalog=pricing_catalog,
        )
        compact_limit, compact_source = resolve_auto_compact_limit(
            main["latest_model"], resolved_max_ctx, env=env
        )
        ctx_info = build_context_window_info(
            used_tokens=main["latest_context_tokens"],
            input_tokens=main.get("latest_context_input_tokens", 0),
            model=main["latest_model"],
            max_tokens=resolved_max_ctx,
            source=max_ctx_source,
            auto_compact_limit=compact_limit,
            auto_compact_source=compact_source,
        )

        conv_report: Dict[str, Any] = {
            "conversation_id": cid,
            "conversation_name": conv_name,
            "last_activity": last_activity,
            "transcript_path": str(tx_path),
            "resolved_by": "all_scan",
            "include_subagents": include_subagents,
            "malformed_lines": main["malformed_lines"],
            "currency": "USD",
            "pricing_catalog_version": pricing_catalog.get("catalog_version"),
            "estimated_cost_usd": conv_combined_totals["cost_usd"],
            "cache_savings_usd": conv_combined_totals["cache_savings_usd"],
            "latest_context_tokens": main["latest_context_tokens"],
            "latest_context_input_tokens": main.get("latest_context_input_tokens", 0),
            "latest_model": main["latest_model"],
            "max_context_tokens": ctx_info["max_tokens"],
            "max_context_source": ctx_info["source"],
            "context_window_used_percent": ctx_info["used_percent"],
            "context_window": ctx_info,
            "models": main["models"],
            "totals": main["totals"],
            "subagents": main["subagents"],
            "subagent_totals": conv_sub_totals,
            "unreadable_subagents": main["unreadable_subagents"],
            "combined_models": conv_combined_models,
            "combined_totals": conv_combined_totals,
            "quota": None,
        }
        matched.append((last_activity, meta["mtime"], cid, conv_report))

    matched.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    conversations = [item[3] for item in matched]

    combined_models, combined_totals = _aggregate_models(
        [c["combined_models"] for c in conversations]
    )

    return {
        "mode": "all",
        "window": window_info,
        "app_data_dirs": [str(d) for d in app_dirs if d.is_dir()],
        "include_subagents": include_subagents,
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "estimated_cost_usd": combined_totals["cost_usd"],
        "cache_savings_usd": combined_totals["cache_savings_usd"],
        "conversation_count": len(conversations),
        "conversations": conversations,
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "quota": resolved_quota,
    }


def format_cost_usd(
    cost_usd: Optional[float],
    *,
    partial: bool = False,
    compact: bool = False,
    escape_dollar: bool = False,
    unknown: str = "-",
) -> str:
    """Format a USD cost value cleanly.

    When ``escape_dollar`` is true, wrap the formatted amount in a Markdown
    inline code span (e.g. `` `$0.085` ``) rather than backslash-escaping ``$``.
    Code spans suppress KaTeX/LaTeX inline math parsing in web and desktop
    renderers while avoiding literal ``\\$`` backslashes in TUI renderers that
    do not unescape CommonMark backslash escapes.
    """
    if cost_usd is None or isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
        return unknown
    val = float(cost_usd)
    if not math.isfinite(val):
        return unknown
    val = max(0.0, val)
    suffix = "+" if partial else ""
    if compact:
        if val == 0.0:
            formatted = f"$0.00{suffix}"
        elif val < 0.001:
            formatted = f"<$0.001{suffix}"
        elif val < 0.9995:
            formatted = f"${val:.3f}{suffix}"
        else:
            formatted = f"${val:,.2f}{suffix}"
    elif val == 0.0:
        formatted = f"$0.00{suffix}"
    elif val < 0.0001:
        formatted = f"<$0.0001{suffix}"
    elif val < 0.00995:
        formatted = f"${val:.4f}{suffix}"
    elif val < 0.9995:
        formatted = f"${val:.3f}{suffix}"
    else:
        formatted = f"${val:,.2f}{suffix}"
    return f"`{formatted}`" if escape_dollar else formatted


def _format_cost_summary(
    totals: Mapping[str, Any],
    *,
    markdown: bool = True,
) -> str:
    cost = totals.get("cost_usd")
    unpriced_calls = int(totals.get("unpriced_calls") or 0)
    unpriced_models = [str(m) for m in (totals.get("unpriced_models") or [])]
    if cost is None or isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(float(cost)):
        if unpriced_models:
            joined = (
                ", ".join(_md_code(m) for m in unpriced_models)
                if markdown
                else ", ".join(_strip_control_chars(m) for m in unpriced_models)
            )
            return f"N/A (unpriced: {joined})"
        return "N/A (unpriced)"

    partial = unpriced_calls > 0
    cost_str = format_cost_usd(cost, partial=partial, escape_dollar=markdown)
    notes: List[str] = []
    saved = totals.get("cache_savings_usd")
    if isinstance(saved, (int, float)) and not isinstance(saved, bool) and math.isfinite(float(saved)) and float(saved) > 0:
        notes.append(f"saved {format_cost_usd(saved, escape_dollar=markdown)} via cache")
    if unpriced_calls > 0:
        noun = "call" if unpriced_calls == 1 else "calls"
        notes.append(f"{unpriced_calls:,} unpriced {noun}")
    note_suffix = f" ({'; '.join(notes)})" if notes else ""
    return f"**{cost_str}**{note_suffix}" if markdown else f"{cost_str}{note_suffix}"


def _unpriced_models_list(
    models: List[Dict[str, Any]],
    totals: Mapping[str, Any],
) -> List[str]:
    from_totals = totals.get("unpriced_models")
    if isinstance(from_totals, list) and from_totals:
        return [str(m) for m in from_totals]
    out: List[str] = []
    seen: Set[str] = set()
    for m in models:
        if int(m.get("unpriced_calls") or 0) > 0 or m.get("cost_usd") is None:
            name = str(m.get("model") or "unknown")
            if name not in seen:
                seen.add(name)
                out.append(name)
    return out


def format_compact_tokens(n: int) -> str:
    """Format an integer token count compactly (e.g., 950, 12.4k, 1.3M)."""
    abs_n = abs(n)
    if abs_n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs_n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_compact_context_limit(n: int) -> str:
    """Format a maximum context window limit compactly (e.g., 1M, 2M, 200k)."""
    if n in (1_048_576, 1_047_576):
        return "1M"
    if n == 2_097_152:
        return "2M"
    if n >= 1_000_000:
        if n % 1_000_000 == 0:
            return f"{n // 1_000_000}M"
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000 and n % 1_000 == 0:
        return f"{n // 1_000}k"
    return format_compact_tokens(n)


def _extract_report_context(
    report: Mapping[str, Any],
) -> Tuple[int, Optional[int], Optional[float], Optional[str]]:
    ctx_obj = report.get("context_window")
    if not isinstance(ctx_obj, Mapping):
        ctx_obj = {}
    used = int(report.get("latest_context_tokens") or ctx_obj.get("used_tokens") or 0)
    raw_max = report.get("max_context_tokens")
    if raw_max is None:
        raw_max = ctx_obj.get("max_tokens")
    max_ctx: Optional[int] = (
        int(raw_max)
        if not isinstance(raw_max, bool) and isinstance(raw_max, (int, float)) and raw_max > 0
        else None
    )
    raw_pct = report.get("context_window_used_percent")
    if raw_pct is None:
        raw_pct = ctx_obj.get("used_percent")
    if not isinstance(raw_pct, bool) and isinstance(raw_pct, (int, float)) and math.isfinite(float(raw_pct)):
        used_pct: Optional[float] = float(raw_pct)
    elif max_ctx is not None:
        used_pct = round((used / max_ctx) * 100.0, 1)
    else:
        used_pct = None
    model = report.get("latest_model") or ctx_obj.get("model")
    model_str = str(model) if isinstance(model, str) and model else None
    return used, max_ctx, used_pct, model_str


def _extract_auto_compact(
    report: Mapping[str, Any],
) -> Tuple[Optional[int], Optional[float], Optional[str]]:
    """Return (limit, used percent, source) for the harness's auto-compact limit."""
    ctx_obj = report.get("context_window")
    if not isinstance(ctx_obj, Mapping):
        return None, None, None
    limit = ctx_obj.get("auto_compact_limit_tokens")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        limit = None
    pct = ctx_obj.get("auto_compact_used_percent")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(float(pct)):
        pct = None
    source = ctx_obj.get("auto_compact_limit_source")
    return limit, pct, source if isinstance(source, str) else None


def _strip_control_chars(value: Any, *, preserve_newlines: bool = False) -> str:
    """Strip C0/C1 control and bidi override chars; optionally collapse whitespace."""
    text = "" if value is None else str(value)
    if preserve_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return _CONTROL_CHARS_RE.sub("", text)
    text = _CONTROL_CHARS_ALL_RE.sub(" ", text)
    return " ".join(text.split())


def _md_escape(value: Any) -> str:
    """Escape untrusted text for safe inline interpolation in Markdown/GFM/KaTeX."""
    return _MD_ESCAPE_RE.sub(r"\\\1", _strip_control_chars(value))


def _md_code(value: Any, *, in_table: bool = True) -> str:
    """Wrap untrusted text in a CommonMark code span safe for Markdown tables."""
    clean = _strip_control_chars(value)
    if in_table:
        clean = clean.replace("|", "\\|")
    runs = re.findall(r"`+", clean)
    fence = "`" * (max((len(r) for r in runs), default=0) + 1)
    if clean.startswith("`") or clean.endswith("`") or (clean and clean.strip() != clean):
        return f"{fence} {clean} {fence}"
    return f"{fence}{clean}{fence}"


def _md_code_block(value: Any, lang: str = "text") -> List[str]:
    """Wrap untrusted multiline text in a fenced block immune to fence breakout."""
    clean = _strip_control_chars(value, preserve_newlines=True)
    runs = re.findall(r"`+", clean)
    fence = "`" * max(3, max((len(r) for r in runs), default=0) + 1)
    return [f"{fence}{lang}", clean, fence]


def _format_context_window_summary(
    report: Mapping[str, Any],
    markdown: bool = True,
    include_bar: bool = False,
) -> str:
    used, max_ctx, used_pct, model = _extract_report_context(report)
    if max_ctx is not None and max_ctx > 0:
        pct = used_pct if used_pct is not None else round((used / max_ctx) * 100.0, 1)
        limit, limit_pct, limit_source = _extract_auto_compact(report)
        if limit is not None and limit_pct is not None and limit < max_ctx:
            if markdown and include_bar:
                model_part = f", {_md_code(model)}" if model else ""
                return (
                    f"**{used:,} / {limit:,}** tokens (**{limit_pct:.1f}%** of auto-compact limit) "
                    f"`{_progress_bar(limit_pct)}` (model max {max_ctx:,}{model_part})"
                )
            shown = _md_code(model, in_table=False) if markdown else _strip_control_chars(model)
            model_part = f", {shown}" if model else ""
            return (
                f"{used:,} / {limit:,} tokens ({limit_pct:.1f}% of auto-compact limit; "
                f"model max {max_ctx:,}{model_part})"
            )
        unknown = "; auto-compact limit unknown" if limit_source == "unknown" else ""
        if markdown and include_bar:
            bar = f"`{_progress_bar(pct)}`"
            model_part = f" ({_md_code(model)})" if model else ""
            return f"**{used:,} / {max_ctx:,}** tokens (**{pct:.1f}%** used{unknown}) {bar}{model_part}"
        if markdown:
            model_part = f", {_md_code(model, in_table=False)}" if model else ""
            return f"{used:,} / {max_ctx:,} tokens ({pct:.1f}% used{model_part}{unknown})"
        model_part = f", {_strip_control_chars(model)}" if model else ""
        return f"{used:,} / {max_ctx:,} tokens ({pct:.1f}% used{model_part}{unknown})"
    if markdown:
        return f"{used:,} tokens" + (f" ({_md_code(model)})" if model else "")
    return f"{used:,} tokens" + (f" ({_strip_control_chars(model)})" if model else "")


def _format_context_warning(
    report: Mapping[str, Any],
    *,
    markdown: bool = True,
) -> Optional[str]:
    ctx_used, ctx_max, ctx_pct, _ = _extract_report_context(report)
    what = "used"
    limit, limit_pct, _ = _extract_auto_compact(report)
    if limit is not None and limit_pct is not None and (ctx_max is None or limit < ctx_max):
        ctx_max, ctx_pct, what = limit, limit_pct, "of auto-compact limit"
    if ctx_pct is None or not math.isfinite(ctx_pct) or ctx_pct < CONTEXT_WARNING_PERCENT:
        return None
    compact_cmd = "`/compact`" if markdown else "/compact"
    if ctx_max is not None and ctx_max > 0:
        return (
            f"High context window usage: {ctx_used:,} / {ctx_max:,} tokens "
            f"({ctx_pct:.1f}% {what}); consider running {compact_cmd}."
        )
    return f"High context window usage ({ctx_pct:.1f}% used); consider running {compact_cmd}."


def _progress_bar(percent: float, width: int = 12) -> str:
    """Render a fixed-width Unicode progress bar for a percentage in [0, 100]."""
    clamped = max(0.0, min(100.0, float(percent)))
    filled = int(round((clamped / 100.0) * width))
    return ("█" * filled) + ("░" * (width - filled))


def _format_speed_summary(
    speed: Optional[Mapping[str, Any]],
    *,
    markdown: bool = True,
) -> Optional[str]:
    if not isinstance(speed, Mapping):
        return None
    in_flight = speed.get("in_flight")
    if not speed.get("available"):
        if isinstance(in_flight, Mapping) and in_flight.get("active") and in_flight.get("elapsed_s") is not None:
            el = float(in_flight["elapsed_s"])
            return f"Generating… ({el:.1f}s elapsed)"
        return None

    avg_tps = speed.get("weighted_avg_tps")
    if avg_tps is None:
        return None
    latest = speed.get("latest_tps")
    peak = speed.get("peak_tps")
    measured = int(speed.get("measured_calls") or 0)
    total = int(speed.get("total_calls") or 0)
    src = speed.get("source")
    src_note = "hook" if src == "hook_telemetry" else ("mixed" if src == "mixed" else "est.")

    details: List[str] = []
    if latest is not None:
        details.append(f"latest {float(latest):.1f}")
    if peak is not None:
        details.append(f"peak {float(peak):.1f}")
    if measured > 0 and total > 0:
        details.append(f"{measured}/{total} steps, {src_note}")
    else:
        details.append(src_note)

    if isinstance(in_flight, Mapping) and in_flight.get("active") and in_flight.get("elapsed_s") is not None:
        details.append(f"in-flight {float(in_flight['elapsed_s']):.1f}s")

    detail_str = f" ({'; '.join(details)})" if details else ""
    val_str = f"{float(avg_tps):.1f} tok/s"
    return f"**{val_str}** avg{detail_str}" if markdown else f"{val_str} avg{detail_str}"


def _model_table_rows(
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    show_cache_write: bool,
    show_thinking: bool,
    *,
    escape_dollar: bool = False,
) -> Tuple[List[str], List[List[str]]]:
    show_speed = any(m.get("avg_tps") is not None for m in models)
    headers = ["Model", "Calls", "Input (Uncached)", "Cache Read"]
    if show_cache_write:
        headers.append("Cache Write")
    headers.extend(["Output"])
    if show_thinking:
        headers.append("Thinking*")
    headers.extend(["Total Tokens", "Cache Hit %"])
    if show_speed:
        headers.append("Avg tok/s")
    headers.append("Est. Cost")

    rows: List[List[str]] = []
    for m in models:
        row = [
            m["model"],
            f"{m['calls']:,}",
            f"{m['input_tokens']:,}",
            f"{m['cache_read_tokens']:,}",
        ]
        if show_cache_write:
            row.append(f"{m['cache_creation_tokens']:,}")
        row.append(f"{m['output_tokens']:,}")
        if show_thinking:
            row.append(f"{m['thinking_tokens']:,}")
        m_partial = int(m.get("unpriced_calls") or 0) > 0
        m_cost = format_cost_usd(
            m.get("cost_usd"),
            partial=m_partial,
            escape_dollar=escape_dollar,
            unknown="-",
        )
        row.extend([f"{m['total_tokens']:,}", f"{m['cache_hit_rate']:.1f}%"])
        if show_speed:
            avg_tps = m.get("avg_tps")
            row.append(f"{float(avg_tps):.1f}" if avg_tps is not None else "-")
        row.append(m_cost)
        rows.append(row)

    total_row = [
        "Total",
        f"{totals['calls']:,}",
        f"{totals['input_tokens']:,}",
        f"{totals['cache_read_tokens']:,}",
    ]
    if show_cache_write:
        total_row.append(f"{totals['cache_creation_tokens']:,}")
    total_row.append(f"{totals['output_tokens']:,}")
    if show_thinking:
        total_row.append(f"{totals['thinking_tokens']:,}")
    t_partial = int(totals.get("unpriced_calls") or 0) > 0
    t_cost = format_cost_usd(
        totals.get("cost_usd"),
        partial=t_partial,
        escape_dollar=escape_dollar,
        unknown="-",
    )
    total_row.extend([f"{totals['total_tokens']:,}", f"{totals['cache_hit_rate']:.1f}%"])
    if show_speed:
        total_row.append("-")
    total_row.append(t_cost)
    rows.append(total_row)
    return headers, rows


def _append_markdown_model_table(
    lines: List[str],
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    empty_message: str = "_No model usage steps recorded yet._",
) -> None:
    if not models:
        lines.append(empty_message)
        return
    show_cache_write = totals.get("cache_creation_tokens", 0) > 0
    show_thinking = totals.get("thinking_tokens", 0) > 0
    headers, rows = _model_table_rows(
        models, totals, show_cache_write, show_thinking, escape_dollar=True
    )
    aligns = ["---"] + ["---:"] * (len(headers) - 1)
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(aligns) + " |")
    for idx, row in enumerate(rows):
        is_total = idx == len(rows) - 1
        if is_total:
            formatted = [f"**{cell}**" for cell in row]
        else:
            formatted = [_md_code(row[0])] + row[1:]
        lines.append("| " + " | ".join(formatted) + " |")
    if show_thinking:
        lines.append("")
        lines.append(
            "_* Thinking tokens are shown for reference and are not double-counted in Total Tokens._"
        )
    unpriced_calls = int(totals.get("unpriced_calls") or 0)
    if unpriced_calls > 0:
        unpriced_models = _unpriced_models_list(models, totals)
        models_md = (
            ", ".join(_md_code(m, in_table=False) for m in unpriced_models)
            if unpriced_models
            else "unknown"
        )
        noun = "call" if unpriced_calls == 1 else "calls"
        lines.append("")
        lines.append(
            f"_Cost excludes {unpriced_calls:,} unpriced {noun} ({models_md}); "
            "unknown models are never assigned placeholder prices._"
        )


def _append_markdown_subagents(
    lines: List[str],
    main_totals: Mapping[str, Any],
    subagents: List[Dict[str, Any]],
    sub_totals: Mapping[str, Any],
    unreadable: List[Dict[str, Any]],
    heading_prefix: str = "####",
) -> None:
    if subagents:
        main_cost = main_totals.get("cost_usd")
        main_cost_part = (
            f" · {format_cost_usd(main_cost, partial=int(main_totals.get('unpriced_calls') or 0) > 0, escape_dollar=True)}"
            if main_cost is not None
            else ""
        )
        sub_cost = sub_totals.get("cost_usd")
        sub_cost_part = (
            f" · {format_cost_usd(sub_cost, partial=int(sub_totals.get('unpriced_calls') or 0) > 0, escape_dollar=True)}"
            if sub_cost is not None
            else ""
        )
        lines.extend(
            [
                "",
                f"{heading_prefix} Main vs. Subagents",
                "",
                f"- **Main conversation**: {main_totals['total_tokens']:,} tokens ({main_totals['calls']:,} calls){main_cost_part}",
                f"- **Subagents ({len(subagents)})**: {sub_totals['total_tokens']:,} tokens ({sub_totals['calls']:,} calls){sub_cost_part}",
                "",
                "| Subagent ID | Role | Models | Calls | Total Tokens | Est. Cost |",
                "| --- | --- | --- | ---: | ---: | ---: |",
            ]
        )
        for sub in subagents:
            sub_models = ", ".join(_md_code(m["model"]) for m in sub["models"]) or "none"
            role = _md_escape(sub.get("role") or "-")
            s_totals = sub["totals"]
            s_cost = format_cost_usd(
                s_totals.get("cost_usd"),
                partial=int(s_totals.get("unpriced_calls") or 0) > 0,
                escape_dollar=True,
                unknown="-",
            )
            lines.append(
                f"| {_md_code(sub['conversation_id'])} | {role} | {sub_models} | "
                f"{s_totals['calls']:,} | {s_totals['total_tokens']:,} | {s_cost} |"
            )

    if unreadable:
        lines.extend(["", f"{heading_prefix} Inaccessible Subagents", ""])
        for entry in unreadable:
            role_part = f" ({_md_escape(entry['role'])})" if entry.get("role") else ""
            lines.append(
                f"- {_md_code(entry['conversation_id'], in_table=False)}{role_part}: "
                f"{_md_escape(entry.get('error', 'unreadable'))}"
            )


def _append_markdown_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
    heading: str = "#### Rolling Quota Remaining",
) -> None:
    if quota is None:
        return
    lines.extend(["", heading, ""])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        lines.append("| Model Group | Window | Remaining | Resets In | Reset Time (UTC) |")
        lines.append("| --- | --- | ---: | ---: | --- |")
        has_bucket = False
        for group in groups:
            gname = _md_escape(group.get("name") or "Quota")
            for bucket in group.get("buckets") or []:
                has_bucket = True
                wlabel = _md_escape(bucket.get("window_label") or bucket.get("name") or "Quota")
                pct = f"{float(bucket.get('remaining_percent', 0.0)):.1f}%"
                resets_in = _md_escape(bucket.get("resets_in") or "-")
                reset_time = bucket.get("reset_time") or "-"
                reset_cell = _md_code(reset_time) if reset_time != "-" else "-"
                lines.append(
                    f"| {gname} | {wlabel} | {pct} | {resets_in} | {reset_cell} |"
                )
        if not has_bucket and quota.get("summary_text"):
            lines.extend(_md_code_block(quota["summary_text"]))
    elif quota.get("available") and quota.get("summary_text"):
        lines.extend(_md_code_block(quota["summary_text"]))
    else:
        err = _md_escape(quota.get("error") or "unavailable")
        lines.append(f"_Quota unavailable: {err}_")


def _append_artifact_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
) -> None:
    if quota is None:
        return
    lines.extend(["", "## Rolling Quota Remaining", ""])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        lines.append("| Model Group | Window | Remaining | Bar | Resets In | Reset Time (UTC) |")
        lines.append("| --- | --- | ---: | :---: | ---: | --- |")
        has_bucket = False
        for group in groups:
            gname = _md_escape(group.get("name") or "Quota")
            for bucket in group.get("buckets") or []:
                has_bucket = True
                wlabel = _md_escape(bucket.get("window_label") or bucket.get("name") or "Quota")
                pct_val = float(bucket.get("remaining_percent", 0.0))
                pct_str = f"{pct_val:.1f}%"
                bar = f"`{_progress_bar(pct_val)}`"
                resets_in = _md_escape(bucket.get("resets_in") or "-")
                reset_time = bucket.get("reset_time") or "-"
                reset_cell = _md_code(reset_time) if reset_time != "-" else "-"
                lines.append(
                    f"| {gname} | {wlabel} | {pct_str} | {bar} | {resets_in} | {reset_cell} |"
                )
        if not has_bucket and quota.get("summary_text"):
            lines.extend(_md_code_block(quota["summary_text"]))
    elif quota.get("available") and quota.get("summary_text"):
        lines.extend(_md_code_block(quota["summary_text"]))
    else:
        err = _md_escape(quota.get("error") or "unavailable")
        lines.append(f"_Quota unavailable: {err}_")


def _format_low_quota_warnings(quota: Optional[Mapping[str, Any]]) -> List[str]:
    low_buckets: List[str] = []
    if quota is None or not quota.get("available"):
        return low_buckets
    for group in quota.get("groups") or []:
        gname = _md_escape(group.get("name") or "Quota")
        for bucket in group.get("buckets") or []:
            pct = float(bucket.get("remaining_percent", 0.0))
            if pct < 20.0:
                wlabel = _md_escape(bucket.get("window_label") or bucket.get("name") or "Quota")
                resets_in = _md_escape(bucket.get("resets_in") or "unknown")
                low_buckets.append(f"{gname} ({wlabel}: {pct:.1f}%, resets in {resets_in})")
    return low_buckets


def _format_window_reset_suffix(window: Mapping[str, Any], markdown: bool = True) -> str:
    bucket_groups = window.get("bucket_groups") or []
    distinct_resets: List[Tuple[str, str]] = []
    seen_resets: Set[str] = set()
    for bg in bucket_groups:
        rt = bg.get("reset_time")
        if isinstance(rt, str) and rt and rt not in seen_resets:
            seen_resets.add(rt)
            distinct_resets.append((str(bg.get("group") or "Quota"), rt))
    if len(distinct_resets) > 1:
        if markdown:
            parts = [f"{_md_escape(g)}: {_md_code(rt)}" for g, rt in distinct_resets]
        else:
            parts = [f"{_strip_control_chars(g)}: {_strip_control_chars(rt)}" for g, rt in distinct_resets]
        return f" (resets: {', '.join(parts)})"
    reset_time = window.get("reset_time")
    if isinstance(reset_time, str) and reset_time:
        return f" (resets {_md_code(reset_time)})" if markdown else f" (resets {_strip_control_chars(reset_time)})"
    return ""


def _append_text_model_table(
    lines: List[str],
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    empty_message: str = "No model usage steps recorded yet.",
) -> None:
    if not models:
        lines.append(empty_message)
        return
    show_cache_write = totals.get("cache_creation_tokens", 0) > 0
    show_thinking = totals.get("thinking_tokens", 0) > 0
    headers, raw_rows = _model_table_rows(models, totals, show_cache_write, show_thinking)
    rows = [[_strip_control_chars(cell) for cell in r] for r in raw_rows]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]

    def _fmt_row(cells: List[str]) -> str:
        parts = [cells[0].ljust(widths[0])]
        for i in range(1, len(cells)):
            parts.append(cells[i].rjust(widths[i]))
        return "  ".join(parts)

    lines.append(_fmt_row(headers))
    lines.append("  ".join("-" * w for w in widths))
    for idx, row in enumerate(rows):
        if idx == len(rows) - 1:
            lines.append("  ".join("-" * w for w in widths))
        lines.append(_fmt_row(row))
    if show_thinking:
        lines.append("")
        lines.append("* Thinking tokens are shown for reference only (not added to Total Tokens).")
    unpriced_calls = int(totals.get("unpriced_calls") or 0)
    if unpriced_calls > 0:
        unpriced_models = _unpriced_models_list(models, totals)
        models_txt = ", ".join(_strip_control_chars(m) for m in unpriced_models) if unpriced_models else "unknown"
        noun = "call" if unpriced_calls == 1 else "calls"
        lines.append("")
        lines.append(
            f"Note: Cost excludes {unpriced_calls:,} unpriced {noun} ({models_txt}); "
            "unknown models are never assigned placeholder prices."
        )


def _append_text_subagents(
    lines: List[str],
    main_totals: Mapping[str, Any],
    subagents: List[Dict[str, Any]],
    sub_totals: Mapping[str, Any],
    unreadable: List[Dict[str, Any]],
) -> None:
    if subagents:
        main_cost = main_totals.get("cost_usd")
        main_cost_part = (
            f", {format_cost_usd(main_cost, partial=int(main_totals.get('unpriced_calls') or 0) > 0)}"
            if main_cost is not None
            else ""
        )
        sub_cost = sub_totals.get("cost_usd")
        sub_cost_part = (
            f", {format_cost_usd(sub_cost, partial=int(sub_totals.get('unpriced_calls') or 0) > 0)}"
            if sub_cost is not None
            else ""
        )
        lines.extend(
            [
                "",
                f"Main conversation : {main_totals['total_tokens']:,} tokens ({main_totals['calls']:,} calls){main_cost_part}",
                f"Subagents ({len(subagents)})     : {sub_totals['total_tokens']:,} tokens ({sub_totals['calls']:,} calls){sub_cost_part}",
            ]
        )
        for sub in subagents:
            sub_models = ", ".join(_strip_control_chars(m["model"]) for m in sub["models"]) or "none"
            role = f" [{_strip_control_chars(sub['role'])}]" if sub.get("role") else ""
            s_totals = sub["totals"]
            s_cost = s_totals.get("cost_usd")
            s_cost_part = (
                f", {format_cost_usd(s_cost, partial=int(s_totals.get('unpriced_calls') or 0) > 0)}"
                if s_cost is not None
                else ""
            )
            lines.append(
                f"  - {_strip_control_chars(sub['conversation_id'])}{role}: "
                f"{s_totals['total_tokens']:,} tokens{s_cost_part} ({sub_models})"
            )

    if unreadable:
        lines.append("")
        lines.append("Inaccessible subagents:")
        for entry in unreadable:
            role = f" [{_strip_control_chars(entry['role'])}]" if entry.get("role") else ""
            lines.append(
                f"  - {_strip_control_chars(entry['conversation_id'])}{role}: {_strip_control_chars(entry.get('error', 'unreadable'))}"
            )


def _append_text_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
) -> None:
    if quota is None:
        return
    lines.extend(["", "Rolling Quota Remaining"])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        q_headers = ["Model Group", "Window", "Remaining", "Resets In", "Reset Time (UTC)"]
        q_rows: List[List[str]] = []
        for group in groups:
            gname = _strip_control_chars(group.get("name") or "Quota")
            for bucket in group.get("buckets") or []:
                q_rows.append(
                    [
                        gname,
                        _strip_control_chars(bucket.get("window_label") or bucket.get("name") or "Quota"),
                        f"{float(bucket.get('remaining_percent', 0.0)):.1f}%",
                        _strip_control_chars(bucket.get("resets_in") or "-"),
                        _strip_control_chars(bucket.get("reset_time") or "-"),
                    ]
                )
        if q_rows:
            q_widths = [
                max(len(q_headers[i]), *(len(r[i]) for r in q_rows))
                for i in range(len(q_headers))
            ]

            def _fmt_q_row(cells: List[str]) -> str:
                parts = [
                    cells[0].ljust(q_widths[0]),
                    cells[1].ljust(q_widths[1]),
                    cells[2].rjust(q_widths[2]),
                    cells[3].rjust(q_widths[3]),
                    cells[4].ljust(q_widths[4]),
                ]
                return "  ".join(parts)

            lines.append(_fmt_q_row(q_headers))
            lines.append("  ".join("-" * w for w in q_widths))
            for row in q_rows:
                lines.append(_fmt_q_row(row))
        elif quota.get("summary_text"):
            lines.append(_strip_control_chars(quota["summary_text"], preserve_newlines=True))
    elif quota.get("available") and quota.get("summary_text"):
        lines.append(_strip_control_chars(quota["summary_text"], preserve_newlines=True))
    else:
        lines.append(f"Quota unavailable: {_strip_control_chars(quota.get('error') or 'unavailable')}")


BREAKDOWN_TOOL_HINT = (
    "Ask for the cost breakdown (`get_token_usage_breakdown`) to see every tool, "
    "cost spike and turn."
)


def _append_breakdown_summary(lines: List[str], report: Mapping[str, Any], *, markdown: bool, heading: str = "####") -> None:
    """Add the short "Where the cost went" section to a session report."""
    summary = report.get("breakdown_summary")
    if not isinstance(summary, Mapping) or not summary.get("buckets"):
        return
    if markdown:
        lines.append("")
        lines.extend(cost_attribution.format_markdown(summary, title="Where the cost went", heading=heading, full=False))
        lines.extend(["", f"_{BREAKDOWN_TOOL_HINT}_"])
    else:
        lines.append("")
        lines.extend(cost_attribution.format_text(summary, title="Where the cost went", full=False))
        lines.append(BREAKDOWN_TOOL_HINT.replace("`", ""))


def _breakdown_header(report: Mapping[str, Any], *, markdown: bool) -> List[str]:
    name = report.get("conversation_name")
    conv_id = report.get("conversation_id") or "unknown"
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    if markdown:
        lines = ["### Token Cost Breakdown", ""]
        if name:
            lines.append(f"- **Conversation**: {_md_escape(name)}")
        lines += [
            f"- **Conversation ID**: {_md_code(conv_id, in_table=False)}",
            f"- **Estimated Cost (API-equiv.)**: {_format_cost_summary(totals, markdown=True)}",
            "",
        ]
        return lines
    lines = ["Token Cost Breakdown"]
    if name:
        lines.append(f"Conversation    : {_strip_control_chars(name)}")
    lines += [
        f"Conversation ID : {_strip_control_chars(conv_id)}",
        f"Estimated Cost  : {_format_cost_summary(totals, markdown=False)}",
        "",
    ]
    return lines


def format_breakdown_markdown(report: Mapping[str, Any]) -> str:
    """Render the full cost breakdown (tools, spikes, turns) as Markdown."""
    lines = _breakdown_header(report, markdown=True)
    breakdown = report.get("breakdown")
    if isinstance(breakdown, Mapping):
        lines.extend(cost_attribution.format_markdown(breakdown, heading="###"))
    else:
        lines.append("_No breakdown available._")
    return "\n".join(lines)


def format_breakdown_text(report: Mapping[str, Any]) -> str:
    """Render the full cost breakdown (tools, spikes, turns) as plain text."""
    lines = _breakdown_header(report, markdown=False)
    breakdown = report.get("breakdown")
    if isinstance(breakdown, Mapping):
        lines.extend(cost_attribution.format_text(breakdown))
    else:
        lines.append("No breakdown available.")
    return "\n".join(lines)


def format_markdown(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as Markdown."""
    conv_id = report.get("conversation_id") or "unknown"
    resolved_by = report.get("resolved_by")
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []

    model_names = [m["model"] for m in models]
    models_label = ", ".join(_md_code(name, in_table=False) for name in model_names) if model_names else "none recorded"

    lines: List[str] = [
        "### Conversation Token Usage",
        "",
        f"- **Conversation ID**: {_md_code(conv_id, in_table=False)}",
    ]
    if resolved_by == "most_recent":
        lines.append(
            "- **Resolution note**: Fell back to the most recently modified transcript."
        )
    lines.extend(
        [
            f"- **Grand Total Tokens**: **{totals['total_tokens']:,}**",
            f"- **Estimated Cost (API-equiv.)**: {_format_cost_summary(totals, markdown=True)}",
            f"- **Models Consumed**: {models_label}",
            f"- **Total Model Calls**: {totals['calls']:,}",
            f"- **Context Window (Main)**: {_format_context_window_summary(report, markdown=True)}",
        ]
    )
    speed_md = _format_speed_summary(report.get("speed"), markdown=True)
    if speed_md:
        lines.append(f"- **Generation Speed**: {speed_md}")
    ctx_warning = _format_context_warning(report, markdown=True)
    if ctx_warning:
        lines.extend(["", f"> **Warning:** {ctx_warning}"])
    lines.append("")

    _append_markdown_model_table(lines, models, totals)
    _append_markdown_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
        heading_prefix="####",
    )
    _append_breakdown_summary(lines, report, markdown=True)
    _append_markdown_quota(lines, report.get("quota"))

    lines.extend(
        [
            "",
            "_Note: Counts reflect completed steps recorded in `transcript.jsonl`; "
            "the currently in-flight assistant response is recorded after the turn completes._",
        ]
    )
    return "\n".join(lines)


def format_all_markdown(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation windowed token usage report as Markdown."""
    window = report.get("window") or {}
    label = window.get("label") or "Selected Window"
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    model_names = [m["model"] for m in combined_models]
    models_label = ", ".join(_md_code(name, in_table=False) for name in model_names) if model_names else "none recorded"

    reset_suffix = _format_window_reset_suffix(window, markdown=True)
    lines: List[str] = [
        f"## Token Usage Summary ({_md_escape(label)})",
        "",
        f"- **Window**: {_md_code(window.get('since', '-'), in_table=False)} to {_md_code(window.get('until', '-'), in_table=False)}{reset_suffix}",
    ]
    if window.get("fallback_reason"):
        lines.append(f"- **Window Note**: {_md_escape(window['fallback_reason'])}")
    lines.extend(
        [
            f"- **Conversations Matched**: {report.get('conversation_count', len(conversations))}",
            f"- **Grand Total Tokens**: **{combined_totals['total_tokens']:,}**",
            f"- **Estimated Cost (API-equiv.)**: {_format_cost_summary(combined_totals, markdown=True)}",
            f"- **Models Consumed**: {models_label}",
            f"- **Total Model Calls**: {combined_totals['calls']:,}",
            "",
        ]
    )

    _append_markdown_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="_No conversations with model usage found in this time window._",
    )

    for conv in conversations:
        conv_id = conv.get("conversation_id") or "unknown"
        conv_name = _md_escape(conv.get("conversation_name") or "(untitled)")
        conv_models = conv.get("combined_models") or conv.get("models") or []
        conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
        conv_main_totals = conv.get("totals") or _totals_from_models([])
        conv_model_names = [m["model"] for m in conv_models]
        conv_models_label = (
            ", ".join(_md_code(name, in_table=False) for name in conv_model_names)
            if conv_model_names
            else "none recorded"
        )
        lines.extend(
            [
                "",
                "---",
                "",
                f"### {conv_name} ({_md_code(conv_id, in_table=False)})",
                "",
                f"- **Conversation Name**: {conv_name}",
                f"- **Conversation ID**: {_md_code(conv_id, in_table=False)}",
                f"- **Last Activity**: {_md_code(conv.get('last_activity') or '-', in_table=False)}",
                f"- **Grand Total Tokens**: **{conv_totals['total_tokens']:,}**",
                f"- **Estimated Cost (API-equiv.)**: {_format_cost_summary(conv_totals, markdown=True)}",
                f"- **Models Consumed**: {conv_models_label}",
                f"- **Total Model Calls**: {conv_totals['calls']:,}",
                f"- **Context Window (Main)**: {_format_context_window_summary(conv, markdown=True)}",
                "",
            ]
        )
        _append_markdown_model_table(lines, conv_models, conv_totals)
        _append_markdown_subagents(
            lines,
            main_totals=conv_main_totals,
            subagents=conv.get("subagents") or [],
            sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
            unreadable=conv.get("unreadable_subagents") or [],
            heading_prefix="####",
        )

    _append_markdown_quota(lines, report.get("quota"))
    lines.extend(
        [
            "",
            "_Note: Counts reflect completed steps recorded in `transcript.jsonl` "
            "within the selected time window; any currently in-flight assistant response "
            "is recorded after the turn completes._",
        ]
    )
    return "\n".join(lines)


def format_artifact(report: Mapping[str, Any]) -> str:
    """Render a rich GitHub Flavored Markdown dashboard for the Artifacts side pane."""
    conv_id = report.get("conversation_id") or "unknown"
    resolved_by = report.get("resolved_by")
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []
    quota = report.get("quota")

    model_names = [m["model"] for m in models]
    models_label = ", ".join(_md_code(name) for name in model_names) if model_names else "none recorded"
    ctx_summary = _format_context_window_summary(report, markdown=True, include_bar=True)

    compact_breakdown = (
        f"in {format_compact_tokens(totals['input_tokens'])}"
        f" · cache {format_compact_tokens(totals['cache_read_tokens'])}"
        f" · out {format_compact_tokens(totals['output_tokens'])}"
    )

    lines: List[str] = [
        "# Token Usage & Quota",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Conversation ID** | {_md_code(conv_id)} |",
        f"| **Grand Total Tokens** | **{totals['total_tokens']:,}** ({compact_breakdown}) |",
        f"| **Estimated Cost** | {_format_cost_summary(totals, markdown=True)} |",
        f"| **Models Consumed** | {models_label} |",
        f"| **Total Model Calls** | {totals['calls']:,} |",
        f"| **Context Window** | {ctx_summary} |",
    ]
    speed_md = _format_speed_summary(report.get("speed"), markdown=True)
    if speed_md:
        lines.append(f"| **Generation Speed** | {speed_md} |")
    if quota and quota.get("fetched_at"):
        lines.append(f"| **Quota Checked** | {_md_code(quota['fetched_at'])} |")
    if resolved_by == "most_recent":
        lines.append(
            "| **Resolution Note** | Fell back to the most recently modified transcript |"
        )

    warnings: List[str] = []
    low_buckets = _format_low_quota_warnings(quota)
    if low_buckets:
        warnings.append(f"Low rolling quota remaining: {'; '.join(low_buckets)}.")
    ctx_warning = _format_context_warning(report, markdown=True)
    if ctx_warning:
        warnings.append(ctx_warning)
    if warnings:
        lines.append("")
        lines.append("> [!WARNING]")
        for msg in warnings:
            lines.append(f"> {msg}")

    lines.extend(["", "## Models Consumed", ""])
    _append_markdown_model_table(lines, models, totals)
    _append_artifact_quota(lines, quota)
    _append_markdown_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
        heading_prefix="##",
    )
    if isinstance(report.get("breakdown"), Mapping):
        lines.append("")
        lines.extend(cost_attribution.format_markdown(report["breakdown"], title="Where the Cost Went", heading="##"))
    else:
        _append_breakdown_summary(lines, report, markdown=True, heading="##")

    lines.extend(
        [
            "",
            "> [!NOTE]",
            "> Counts reflect completed steps recorded in `transcript.jsonl`; "
            "the currently in-flight assistant response is recorded after the turn completes. "
            "Run `/token-usage` again to refresh this artifact.",
        ]
    )
    return "\n".join(lines)


def format_all_artifact(report: Mapping[str, Any]) -> str:
    """Render a rich GitHub Flavored Markdown dashboard for multi-conversation usage."""
    window = report.get("window") or {}
    label = window.get("label") or "Selected Window"
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    quota = report.get("quota")

    model_names = [m["model"] for m in combined_models]
    models_label = ", ".join(_md_code(name) for name in model_names) if model_names else "none recorded"
    compact_breakdown = (
        f"in {format_compact_tokens(combined_totals['input_tokens'])}"
        f" · cache {format_compact_tokens(combined_totals['cache_read_tokens'])}"
        f" · out {format_compact_tokens(combined_totals['output_tokens'])}"
    )
    reset_suffix = _format_window_reset_suffix(window, markdown=True)

    lines: List[str] = [
        f"# Token Usage & Quota ({_md_escape(label)})",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Window** | {_md_code(window.get('since', '-'))} to {_md_code(window.get('until', '-'))}{reset_suffix} |",
    ]
    if window.get("fallback_reason"):
        lines.append(f"| **Window Note** | {_md_escape(window['fallback_reason'])} |")
    lines.extend(
        [
            f"| **Conversations Matched** | {report.get('conversation_count', len(conversations))} |",
            f"| **Grand Total Tokens** | **{combined_totals['total_tokens']:,}** ({compact_breakdown}) |",
            f"| **Estimated Cost** | {_format_cost_summary(combined_totals, markdown=True)} |",
            f"| **Models Consumed** | {models_label} |",
            f"| **Total Model Calls** | {combined_totals['calls']:,} |",
        ]
    )
    if quota and quota.get("fetched_at"):
        lines.append(f"| **Quota Checked** | {_md_code(quota['fetched_at'])} |")

    low_buckets = _format_low_quota_warnings(quota)
    if low_buckets:
        lines.extend(
            [
                "",
                "> [!WARNING]",
                f"> Low rolling quota remaining: {'; '.join(low_buckets)}.",
            ]
        )

    lines.extend(["", "## Combined Models Consumed", ""])
    _append_markdown_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="_No conversations with model usage found in this time window._",
    )
    _append_artifact_quota(lines, quota)

    lines.extend(["", "## Conversations", ""])
    if not conversations:
        lines.append("_No conversations with model usage found in this time window._")
    else:
        for conv in conversations:
            conv_id = conv.get("conversation_id") or "unknown"
            conv_name = _md_escape(conv.get("conversation_name") or "(untitled)")
            conv_models = conv.get("combined_models") or conv.get("models") or []
            conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
            conv_main_totals = conv.get("totals") or _totals_from_models([])
            conv_model_names = [m["model"] for m in conv_models]
            conv_models_label = (
                ", ".join(_md_code(name, in_table=False) for name in conv_model_names)
                if conv_model_names
                else "none recorded"
            )
            lines.extend(
                [
                    f"### {conv_name} ({_md_code(conv_id, in_table=False)})",
                    "",
                    f"- **Conversation Name**: {conv_name}",
                    f"- **Conversation ID**: {_md_code(conv_id, in_table=False)}",
                    f"- **Last Activity**: {_md_code(conv.get('last_activity') or '-', in_table=False)}",
                    f"- **Grand Total Tokens**: **{conv_totals['total_tokens']:,}**",
                    f"- **Estimated Cost**: {_format_cost_summary(conv_totals, markdown=True)}",
                    f"- **Models Consumed**: {conv_models_label}",
                    f"- **Total Model Calls**: {conv_totals['calls']:,}",
                    f"- **Context Window (Main)**: {_format_context_window_summary(conv, markdown=True, include_bar=True)}",
                    "",
                ]
            )
            _append_markdown_model_table(lines, conv_models, conv_totals)
            _append_markdown_subagents(
                lines,
                main_totals=conv_main_totals,
                subagents=conv.get("subagents") or [],
                sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
                unreadable=conv.get("unreadable_subagents") or [],
                heading_prefix="####",
            )
            lines.append("")

    lines.extend(
        [
            "> [!NOTE]",
            "> Counts reflect completed steps recorded in `transcript.jsonl` "
            "within the selected time window; any currently in-flight assistant response "
            "is recorded after the turn completes.",
        ]
    )
    return "\n".join(lines)


def format_text(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as aligned plain text."""
    conv_id = _strip_control_chars(report.get("conversation_id") or "unknown")
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []

    model_names = [_strip_control_chars(m["model"]) for m in models]
    lines: List[str] = [
        "Conversation Token Usage",
        f"Conversation ID : {conv_id}",
    ]
    if report.get("resolved_by") == "most_recent":
        lines.append("Resolution Note : Fell back to most recently modified transcript")
    lines.extend(
        [
            f"Grand Total     : {totals['total_tokens']:,} tokens ({totals['calls']:,} calls)",
            f"Estimated Cost  : {_format_cost_summary(totals, markdown=False)}",
            f"Models Consumed : {', '.join(model_names) if model_names else 'none recorded'}",
            f"Context Window  : {_format_context_window_summary(report, markdown=False)}",
        ]
    )
    speed_txt = _format_speed_summary(report.get("speed"), markdown=False)
    if speed_txt:
        lines.append(f"Gen Speed       : {speed_txt}")
    ctx_warning = _format_context_warning(report, markdown=False)
    if ctx_warning:
        lines.append(f"Warning         : {ctx_warning}")
    lines.append("")

    _append_text_model_table(lines, models, totals)
    _append_text_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
    )
    _append_breakdown_summary(lines, report, markdown=False)
    _append_text_quota(lines, report.get("quota"))

    lines.append("")
    lines.append("Note: In-flight assistant response is recorded once the turn completes.")
    return "\n".join(lines)


def format_all_text(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation windowed token usage report as plain text."""
    window = report.get("window") or {}
    label = _strip_control_chars(window.get("label") or "Selected Window")
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    model_names = [_strip_control_chars(m["model"]) for m in combined_models]
    reset_suffix = _format_window_reset_suffix(window, markdown=False)

    lines: List[str] = [
        f"Token Usage Summary ({label})",
        f"Window          : {_strip_control_chars(window.get('since', '-'))} to {_strip_control_chars(window.get('until', '-'))}{reset_suffix}",
    ]
    if window.get("fallback_reason"):
        lines.append(f"Window Note     : {_strip_control_chars(window['fallback_reason'])}")
    lines.extend(
        [
            f"Conversations   : {report.get('conversation_count', len(conversations))}",
            f"Grand Total     : {combined_totals['total_tokens']:,} tokens ({combined_totals['calls']:,} calls)",
            f"Estimated Cost  : {_format_cost_summary(combined_totals, markdown=False)}",
            f"Models Consumed : {', '.join(model_names) if model_names else 'none recorded'}",
            "",
        ]
    )

    _append_text_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="No conversations with model usage found in this time window.",
    )

    for conv in conversations:
        conv_id = _strip_control_chars(conv.get("conversation_id") or "unknown")
        conv_name = _strip_control_chars(conv.get("conversation_name") or "(untitled)")
        conv_models = conv.get("combined_models") or conv.get("models") or []
        conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
        conv_main_totals = conv.get("totals") or _totals_from_models([])
        conv_model_names = [_strip_control_chars(m["model"]) for m in conv_models]
        lines.extend(
            [
                "",
                "=" * 80,
                f"Conversation    : {conv_name}",
                f"Conversation ID : {conv_id}",
                f"Last Activity   : {_strip_control_chars(conv.get('last_activity') or '-')}",
                f"Grand Total     : {conv_totals['total_tokens']:,} tokens ({conv_totals['calls']:,} calls)",
                f"Estimated Cost  : {_format_cost_summary(conv_totals, markdown=False)}",
                f"Models Consumed : {', '.join(conv_model_names) if conv_model_names else 'none recorded'}",
                f"Context Window  : {_format_context_window_summary(conv, markdown=False)}",
                "",
            ]
        )
        _append_text_model_table(lines, conv_models, conv_totals)
        _append_text_subagents(
            lines,
            main_totals=conv_main_totals,
            subagents=conv.get("subagents") or [],
            sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
            unreadable=conv.get("unreadable_subagents") or [],
        )

    _append_text_quota(lines, report.get("quota"))
    lines.append("")
    lines.append("Note: In-flight assistant response is recorded once the turn completes.")
    return "\n".join(lines)


def format_json(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_all_json(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation token usage report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def _truncate_title(title: str, max_len: int = 44) -> str:
    clean = _strip_control_chars(title or "(untitled)") or "(untitled)"
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _format_activity_line(activity: Mapping[str, Any], *, markdown: bool = True) -> Optional[str]:
    active_days = int(activity.get("active_days") or 0)
    if active_days <= 0:
        return None
    cur_streak = int(activity.get("current_streak_days") or 0)
    long_streak = int(activity.get("longest_streak_days") or 0)
    peak = activity.get("peak_day")
    parts = [f"{active_days:,} active {'day' if active_days == 1 else 'days'}"]
    if cur_streak > 0 or long_streak > 0:
        parts.append(f"streak {cur_streak}d (best {long_streak}d)")
    if isinstance(peak, Mapping) and peak.get("date"):
        p_tok = format_compact_tokens(int(peak.get("tokens") or 0))
        p_cost = peak.get("cost_usd")
        p_cost_part = (
            f" / {format_cost_usd(p_cost, compact=True, escape_dollar=markdown)}"
            if p_cost is not None
            else ""
        )
        d_str = _md_code(peak["date"]) if markdown else _strip_control_chars(peak["date"])
        parts.append(f"peak {d_str} ({p_tok}{p_cost_part})")
    return " · ".join(parts)


def _append_leaderboard_markdown_table(
    lines: List[str],
    entries: List[Dict[str, Any]],
) -> None:
    if not entries:
        lines.append("_No conversations with model usage found in this window._")
        return
    lines.append("| # | Session | Last Active | Primary Model | Calls | Total Tokens | Cache % | Est. Cost |")
    lines.append("| ---: | --- | --- | --- | ---: | ---: | ---: | ---: |")
    for item in entries:
        rank = item.get("rank", "-")
        name = _md_escape(_truncate_title(str(item.get("conversation_name") or "(untitled)"), 42))
        cid = str(item.get("conversation_id") or "")
        short_cid = cid[:8] if cid else "-"
        sub_cnt = int(item.get("subagent_count") or 0)
        sub_tag = f" (+{sub_cnt} sub)" if sub_cnt > 0 else ""
        session_cell = f"{name} ({_md_code(short_cid)}){sub_tag}"
        last_act = str(item.get("last_activity") or "-")
        date_short = last_act[:10] if len(last_act) >= 10 else last_act
        p_model = _md_code(item.get("primary_model") or "unknown")
        tot = item.get("combined_totals") or {}
        cost_str = format_cost_usd(
            tot.get("cost_usd"),
            partial=int(tot.get("unpriced_calls") or 0) > 0,
            escape_dollar=True,
            unknown="-",
        )
        lines.append(
            f"| {rank} | {session_cell} | {_md_code(date_short)} | {p_model} | "
            f"{int(tot.get('calls') or 0):,} | {int(tot.get('total_tokens') or 0):,} | "
            f"{float(tot.get('cache_hit_rate') or 0.0):.1f}% | {cost_str} |"
        )


def _format_age_compact(age_seconds: Optional[int]) -> str:
    if age_seconds is None or age_seconds < 0:
        return "now"
    if age_seconds < 60:
        return f"{age_seconds}s ago"
    if age_seconds < 3600:
        return f"{age_seconds // 60}m ago"
    if age_seconds < 86400:
        return f"{age_seconds // 3600}h ago"
    return f"{age_seconds // 86400}d ago"


def _unified_source_status_text(src: Mapping[str, Any]) -> str:
    if src.get("available"):
        if src.get("is_own"):
            return "live"
        ver = str(src.get("verified_at") or "")
        hhmm = ver[11:16] + " UTC" if len(ver) >= 16 else ""
        age = _format_age_compact(src.get("age_seconds"))
        parts = f"as of {hhmm}, {age}" if hhmm else age
        if src.get("stale"):
            parts += " (stale)"
        return parts
    reason = str(src.get("reason") or "unreadable")
    if reason == "missing":
        return "not enabled / no data"
    if reason == "incompatible":
        skew = src.get("version_skew")
        return "newer format — update plugin" if skew == "newer" else "older format — update peer"
    if reason == "too_large":
        return "skipped (too large)"
    if reason == "timeout":
        return "skipped (timed out)"
    return "skipped (unreadable)"


def _own_display_label(unified: Mapping[str, Any], default: str = "Antigravity") -> str:
    for s in unified.get("sources") or []:
        if s.get("is_own") and s.get("display_label"):
            return str(s["display_label"])
    return default


def _unified_coverage_notes(report: Mapping[str, Any], unified: Mapping[str, Any]) -> List[str]:
    cov = unified.get("coverage") or {}
    notes: List[str] = []
    active = int(cov.get("active_sources") or 0)
    notes.append(f"{active} source{'s' if active != 1 else ''} active")
    if cov.get("clipped_at_archived_before") and cov.get("archived_before_min"):
        notes.append(f"window clipped at archived_before {cov['archived_before_min']}")
    elif cov.get("has_archived_history") and cov.get("archived_before_min"):
        notes.append(f"includes archived history before {cov['archived_before_min']}")
    if report.get("index_refresh_pending"):
        notes.append("local index refresh in progress")
    exp = unified.get("export") or {}
    if exp.get("error"):
        notes.append(f"export error: {_strip_control_chars(exp['error'])}")
    if exp.get("warning"):
        notes.append(_strip_control_chars(exp["warning"]))
    return notes


def _show_weekly_section(report: Mapping[str, Any], unified: Mapping[str, Any]) -> bool:
    weeks = unified.get("weekly_series") or []
    if len(weeks) < 2:
        return False
    win = report.get("window") or {}
    if str(win.get("mode") or "all").lower() != "all":
        hrs = win.get("hours")
        if isinstance(hrs, (int, float)) and hrs <= 168.0:
            return False
    return True


def _format_unified_cost(totals: Mapping[str, Any], *, markdown: bool) -> str:
    partial = int(totals.get("unpriced_calls") or 0) > 0
    return format_cost_usd(
        totals.get("cost_usd"),
        partial=partial,
        escape_dollar=markdown,
        unknown="-",
    )


def format_leaderboard_markdown(report: Mapping[str, Any]) -> str:
    """Render a historical cross-session (or Unified) leaderboard as Markdown."""
    window = report.get("window") or {}
    label = window.get("label") or "All Time"
    sort_by = report.get("sort_by") or "tokens"
    totals = report.get("combined_totals") or _totals_from_models([])
    models = report.get("combined_models") or []
    entries = report.get("leaderboard") or []
    activity = report.get("activity") or {}
    unified = report.get("unified") if report.get("scope") == "unified" else None

    if isinstance(unified, Mapping):
        u_totals = unified.get("combined_totals") or {}
        u_act = unified.get("activity") or {}
        eff_win = unified.get("effective_window") or {}
        own_label = _own_display_label(unified)
        is_bounded = str(window.get("mode") or "all").lower() != "all"

        lines: List[str] = [
            f"## Unified Token Usage ({_md_escape(label)})",
            "",
            f"- **Combined Total Tokens**: **{int(u_totals.get('total_tokens') or 0):,}**",
            f"- **Combined Estimated Cost (API-equiv.)**: {_format_unified_cost(u_totals, markdown=True)}",
            f"- **Combined Sessions**: {int(u_totals.get('sessions') or 0):,} ({int(u_totals.get('calls') or 0):,} calls)",
            f"- **Coverage**: {_md_escape('; '.join(_unified_coverage_notes(report, unified)))}",
        ]
        if is_bounded and eff_win.get("start_utc") and eff_win.get("end_utc_exclusive"):
            lines.append(
                f"- **Effective Window (15m UTC)**: {_md_code(eff_win['start_utc'], in_table=False)} to "
                f"{_md_code(eff_win['end_utc_exclusive'], in_table=False)}"
            )
        u_act_line = _format_activity_line(u_act, markdown=True)
        if u_act_line:
            lines.append(f"- **Activity (UTC)**: {u_act_line}")

        lines.extend(["", "### Breakdown by Source", "", "| Source | Tokens | Est. Cost | Sessions | Status |", "| --- | ---: | ---: | ---: | --- |"])
        for src in unified.get("sources") or []:
            dl = _md_escape(src.get("display_label") or src.get("harness_label") or src.get("harness") or "")
            st_txt = _md_escape(_unified_source_status_text(src))
            st_tot = src.get("totals")
            if src.get("available") and isinstance(st_tot, Mapping):
                lines.append(
                    f"| {dl} | {int(st_tot.get('total_tokens') or 0):,} | "
                    f"{_format_unified_cost(st_tot, markdown=True)} | "
                    f"{int(st_tot.get('sessions') or 0):,} | {st_txt} |"
                )
            else:
                lines.append(f"| {dl} | - | - | - | {st_txt} |")

        if _show_weekly_section(report, unified):
            lines.extend(["", "### Last 8 ISO Weeks (UTC)", "", "| Week | Range (UTC) | Tokens | Est. Cost | Active Days |", "| --- | --- | ---: | ---: | ---: |"])
            for w in unified.get("weekly_series") or []:
                wk = _md_escape(w.get("week") or "") + (" *" if w.get("partial") else "")
                rng = _md_escape(f"{w.get('start_date', '')}..{w.get('end_date', '')}")
                w_cost = _format_unified_cost(w, markdown=True)
                lines.append(
                    f"| {wk} | {rng} | {int(w.get('tokens') or 0):,} | {w_cost} | {int(w.get('active_days') or 0)} |"
                )

        sess_heading = f"### {_md_escape(own_label)} Top Sessions" + (" (exact window)" if is_bounded else "")
        lines.extend(["", sess_heading, ""])
        _append_leaderboard_markdown_table(lines, entries)
        if models:
            lines.extend(["", f"### {_md_escape(own_label)} Models Consumed", ""])
            _append_markdown_model_table(lines, models, totals)
        _append_markdown_quota(lines, report.get("quota"), heading="### Rolling Quota Remaining")
        return "\n".join(lines)

    lines = [
        f"## Token Usage Leaderboard ({_md_escape(label)})",
        "",
        f"- **Ranked By**: {_md_code(sort_by, in_table=False)} (Top {len(entries)} of {int(report.get('total_sessions') or 0):,} sessions)",
        f"- **Grand Total Tokens**: **{totals['total_tokens']:,}**",
        f"- **Estimated Cost (API-equiv.)**: {_format_cost_summary(totals, markdown=True)}",
        f"- **Total Model Calls**: {totals['calls']:,} ({totals['cache_hit_rate']:.1f}% cache hit)",
    ]
    if report.get("index_refresh_pending"):
        lines.append("- **Index Status**: local index refresh in progress (serving cached snapshot)")
    act_line = _format_activity_line(activity, markdown=True)
    if act_line:
        lines.append(f"- **Activity**: {act_line}")
    lines.append("")

    _append_leaderboard_markdown_table(lines, entries)
    if models:
        lines.extend(["", "### Combined Models Consumed", ""])
        _append_markdown_model_table(lines, models, totals)
    _append_markdown_quota(lines, report.get("quota"), heading="### Rolling Quota Remaining")
    return "\n".join(lines)


def format_leaderboard_artifact(report: Mapping[str, Any]) -> str:
    """Render a rich GitHub Flavored Markdown leaderboard (or Unified) dashboard for the Artifacts pane."""
    window = report.get("window") or {}
    label = window.get("label") or "All Time"
    sort_by = report.get("sort_by") or "tokens"
    totals = report.get("combined_totals") or _totals_from_models([])
    models = report.get("combined_models") or []
    entries = report.get("leaderboard") or []
    activity = report.get("activity") or {}
    unified = report.get("unified") if report.get("scope") == "unified" else None

    if isinstance(unified, Mapping):
        u_totals = unified.get("combined_totals") or {}
        u_act = unified.get("activity") or {}
        eff_win = unified.get("effective_window") or {}
        own_label = _own_display_label(unified)
        is_bounded = str(window.get("mode") or "all").lower() != "all"

        lines: List[str] = [
            f"# Unified Token Usage ({_md_escape(label)})",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| **Window** | {_md_escape(label)} |",
            f"| **Combined Total Tokens** | **{int(u_totals.get('total_tokens') or 0):,}** |",
            f"| **Combined Estimated Cost** | {_format_unified_cost(u_totals, markdown=True)} |",
            f"| **Combined Sessions** | {int(u_totals.get('sessions') or 0):,} ({int(u_totals.get('calls') or 0):,} calls) |",
            f"| **Coverage** | {_md_escape('; '.join(_unified_coverage_notes(report, unified)))} |",
        ]
        if is_bounded and eff_win.get("start_utc") and eff_win.get("end_utc_exclusive"):
            lines.append(
                f"| **Effective Window (15m UTC)** | {_md_code(eff_win['start_utc'])} to {_md_code(eff_win['end_utc_exclusive'])} |"
            )
        u_act_line = _format_activity_line(u_act, markdown=True)
        if u_act_line:
            lines.append(f"| **Activity (UTC)** | {u_act_line} |")

        lines.extend(["", "## Breakdown by Source", "", "| Source | Tokens | Est. Cost | Sessions | Status |", "| --- | ---: | ---: | ---: | --- |"])
        for src in unified.get("sources") or []:
            dl = _md_escape(src.get("display_label") or src.get("harness_label") or src.get("harness") or "")
            st_txt = _md_escape(_unified_source_status_text(src))
            st_tot = src.get("totals")
            if src.get("available") and isinstance(st_tot, Mapping):
                lines.append(
                    f"| {dl} | {int(st_tot.get('total_tokens') or 0):,} | "
                    f"{_format_unified_cost(st_tot, markdown=True)} | "
                    f"{int(st_tot.get('sessions') or 0):,} | {st_txt} |"
                )
            else:
                lines.append(f"| {dl} | - | - | - | {st_txt} |")

        if _show_weekly_section(report, unified):
            lines.extend(["", "## Last 8 ISO Weeks (UTC)", "", "| Week | Range (UTC) | Tokens | Est. Cost | Active Days |", "| --- | --- | ---: | ---: | ---: |"])
            for w in unified.get("weekly_series") or []:
                wk = _md_escape(w.get("week") or "") + (" *" if w.get("partial") else "")
                rng = _md_escape(f"{w.get('start_date', '')}..{w.get('end_date', '')}")
                lines.append(
                    f"| {wk} | {rng} | {int(w.get('tokens') or 0):,} | {_format_unified_cost(w, markdown=True)} | {int(w.get('active_days') or 0)} |"
                )

        sess_heading = f"## {_md_escape(own_label)} Top Sessions" + (" (exact window)" if is_bounded else "")
        lines.extend(["", sess_heading, ""])
        _append_leaderboard_markdown_table(lines, entries)
        if models:
            lines.extend(["", f"## {_md_escape(own_label)} Models Consumed", ""])
            _append_markdown_model_table(lines, models, totals)
        _append_artifact_quota(lines, report.get("quota"))
        return "\n".join(lines)

    compact_breakdown = (
        f"in {format_compact_tokens(totals['input_tokens'])}"
        f" · cache {format_compact_tokens(totals['cache_read_tokens'])}"
        f" · out {format_compact_tokens(totals['output_tokens'])}"
    )

    lines = [
        f"# Token Usage Leaderboard ({_md_escape(label)})",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Window** | {_md_escape(label)} |",
        f"| **Ranked By** | {_md_code(sort_by)} (Top {len(entries)} of {int(report.get('total_sessions') or 0):,} sessions) |",
        f"| **Grand Total Tokens** | **{totals['total_tokens']:,}** ({compact_breakdown}) |",
        f"| **Estimated Cost** | {_format_cost_summary(totals, markdown=True)} |",
        f"| **Total Model Calls** | {totals['calls']:,} ({totals['cache_hit_rate']:.1f}% cache hit) |",
    ]
    act_line = _format_activity_line(activity, markdown=True)
    if act_line:
        lines.append(f"| **Activity** | {act_line} |")
    if report.get("index_refresh_pending"):
        lines.append("| **Status** | Local history index refresh in progress; totals may update shortly |")

    lines.extend(["", "## Top Sessions", ""])
    _append_leaderboard_markdown_table(lines, entries)

    if models:
        lines.extend(["", "## Combined Models Consumed", ""])
        _append_markdown_model_table(lines, models, totals)

    _append_artifact_quota(lines, report.get("quota"))
    return "\n".join(lines)


def format_leaderboard_text(report: Mapping[str, Any]) -> str:
    """Render a historical cross-session (or Unified) leaderboard as aligned plain text."""
    window = report.get("window") or {}
    label = _strip_control_chars(window.get("label") or "All Time")
    sort_by = _strip_control_chars(report.get("sort_by") or "tokens")
    totals = report.get("combined_totals") or _totals_from_models([])
    models = report.get("combined_models") or []
    entries = report.get("leaderboard") or []
    activity = report.get("activity") or {}
    unified = report.get("unified") if report.get("scope") == "unified" else None

    lines: List[str] = []
    own_label = _own_display_label(unified) if isinstance(unified, Mapping) else "Antigravity"
    is_bounded = str(window.get("mode") or "all").lower() != "all"

    if isinstance(unified, Mapping):
        u_totals = unified.get("combined_totals") or {}
        u_act = unified.get("activity") or {}
        eff_win = unified.get("effective_window") or {}
        lines.extend([
            f"Unified Token Usage ({label})",
            f"Combined Total  : {int(u_totals.get('total_tokens') or 0):,} tokens ({int(u_totals.get('calls') or 0):,} calls, {int(u_totals.get('sessions') or 0):,} sessions)",
            f"Estimated Cost  : {_format_unified_cost(u_totals, markdown=False)}",
            f"Coverage        : {'; '.join(_unified_coverage_notes(report, unified))}",
        ])
        if is_bounded and eff_win.get("start_utc") and eff_win.get("end_utc_exclusive"):
            lines.append(f"Effective (15m) : {eff_win['start_utc']} to {eff_win['end_utc_exclusive']}")
        u_act_line = _format_activity_line(u_act, markdown=False)
        if u_act_line:
            lines.append(f"Activity (UTC)  : {u_act_line}")
        lines.extend(["", "Breakdown by Source"])
        s_headers = ["Source", "Tokens", "Est. Cost", "Sessions", "Status"]
        s_rows: List[List[str]] = []
        for src in unified.get("sources") or []:
            dl = _strip_control_chars(src.get("display_label") or src.get("harness_label") or src.get("harness") or "")
            st_txt = _strip_control_chars(_unified_source_status_text(src))
            st_tot = src.get("totals")
            if src.get("available") and isinstance(st_tot, Mapping):
                s_rows.append([
                    dl,
                    f"{int(st_tot.get('total_tokens') or 0):,}",
                    _format_unified_cost(st_tot, markdown=False),
                    f"{int(st_tot.get('sessions') or 0):,}",
                    st_txt,
                ])
            else:
                s_rows.append([dl, "-", "-", "-", st_txt])
        if s_rows:
            sw = [max(len(s_headers[i]), *(len(r[i]) for r in s_rows)) for i in range(len(s_headers))]
            lines.append("  ".join([s_headers[0].ljust(sw[0]), s_headers[1].rjust(sw[1]), s_headers[2].rjust(sw[2]), s_headers[3].rjust(sw[3]), s_headers[4].ljust(sw[4])]))
            lines.append("  ".join("-" * w for w in sw))
            for r in s_rows:
                lines.append("  ".join([r[0].ljust(sw[0]), r[1].rjust(sw[1]), r[2].rjust(sw[2]), r[3].rjust(sw[3]), r[4].ljust(sw[4])]))

        if _show_weekly_section(report, unified):
            lines.extend(["", "Last 8 ISO Weeks (UTC)"])
            for w in unified.get("weekly_series") or []:
                wk = _strip_control_chars(w.get("week") or "") + ("*" if w.get("partial") else " ")
                lines.append(
                    f"  {wk} ({w.get('start_date', '')}..{w.get('end_date', '')}): "
                    f"{int(w.get('tokens') or 0):>12,} tokens  {_format_unified_cost(w, markdown=False):>9}  "
                    f"{int(w.get('active_days') or 0)}d"
                )
        lines.extend(["", f"{_strip_control_chars(own_label)} Top Sessions" + (" (exact window)" if is_bounded else "")])
    else:
        lines.extend([
            f"Token Usage Leaderboard ({label})",
            f"Ranked By       : {sort_by} (Top {len(entries)} of {int(report.get('total_sessions') or 0):,} sessions)",
            f"Grand Total     : {totals['total_tokens']:,} tokens ({totals['calls']:,} calls)",
            f"Estimated Cost  : {_format_cost_summary(totals, markdown=False)}",
        ])
        act_line = _format_activity_line(activity, markdown=False)
        if act_line:
            lines.append(f"Activity        : {act_line}")
        if report.get("index_refresh_pending"):
            lines.append("Status          : Local history index refresh in progress; totals may update shortly.")
        lines.append("")

    if not entries:
        lines.append("No conversations with model usage found in this window.")
    else:
        headers = ["#", "Session", "Last Active", "Model", "Calls", "Total Tokens", "Cache %", "Est. Cost"]
        rows: List[List[str]] = []
        for item in entries:
            tot = item.get("combined_totals") or {}
            name = _truncate_title(str(item.get("conversation_name") or "(untitled)"), 34)
            sub_cnt = int(item.get("subagent_count") or 0)
            if sub_cnt > 0:
                name += f" (+{sub_cnt}s)"
            last_act = _strip_control_chars(str(item.get("last_activity") or "-")[:10])
            cost_str = format_cost_usd(
                tot.get("cost_usd"),
                partial=int(tot.get("unpriced_calls") or 0) > 0,
                unknown="-",
            )
            rows.append([
                str(item.get("rank", "-")),
                name,
                last_act,
                _strip_control_chars(item.get("primary_model") or "unknown"),
                f"{int(tot.get('calls') or 0):,}",
                f"{int(tot.get('total_tokens') or 0):,}",
                f"{float(tot.get('cache_hit_rate') or 0.0):.1f}%",
                cost_str,
            ])
        widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]

        def _fmt_lb_row(cells: List[str]) -> str:
            parts = [
                cells[0].rjust(widths[0]),
                cells[1].ljust(widths[1]),
                cells[2].ljust(widths[2]),
                cells[3].ljust(widths[3]),
                cells[4].rjust(widths[4]),
                cells[5].rjust(widths[5]),
                cells[6].rjust(widths[6]),
                cells[7].rjust(widths[7]),
            ]
            return "  ".join(parts)

        lines.append(_fmt_lb_row(headers))
        lines.append("  ".join("-" * w for w in widths))
        for r in rows:
            lines.append(_fmt_lb_row(r))

    if models:
        mod_hdr = f"{_strip_control_chars(own_label)} Models Consumed" if isinstance(unified, Mapping) else "Combined Models Consumed"
        lines.extend(["", mod_hdr])
        _append_text_model_table(lines, models, totals)
    _append_text_quota(lines, report.get("quota"))
    return "\n".join(lines)


def format_leaderboard_json(report: Mapping[str, Any]) -> str:
    """Render a leaderboard report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_leaderboard_statusline(report: Mapping[str, Any]) -> str:
    """Render a compact single-line summary for leaderboard mode."""
    total_sessions = int(report.get("total_sessions") or 0)
    totals = report.get("combined_totals") or _totals_from_models([])
    entries = report.get("leaderboard") or []
    total_str = format_compact_tokens(totals["total_tokens"])
    cost_val = totals.get("cost_usd")
    cost_part = (
        f" | Cost: {format_cost_usd(cost_val, partial=int(totals.get('unpriced_calls') or 0) > 0, compact=True)}"
        if cost_val is not None
        else ""
    )
    top_part = ""
    if entries:
        top = entries[0]
        top_tok = format_compact_tokens(int((top.get("combined_totals") or {}).get("total_tokens") or 0))
        top_part = f" | #1: {_truncate_title(str(top.get('conversation_name') or '(untitled)'), 24)} ({top_tok})"
    return f"Sessions: {total_sessions} | Tokens: {total_str}{cost_part}{top_part}"


def format_all_statusline(report: Mapping[str, Any]) -> str:
    """Render a compact single-line summary for multi-conversation usage."""
    count = int(report.get("conversation_count", len(report.get("conversations") or [])))
    totals = report.get("combined_totals") or _totals_from_models([])
    models = report.get("combined_models") or []
    if count == 0 or (totals.get("calls", 0) == 0 and totals.get("total_tokens", 0) == 0):
        return f"Conversations: {count} | Tokens: 0"
    total_str = format_compact_tokens(totals["total_tokens"])
    in_str = format_compact_tokens(totals["input_tokens"])
    cache_str = format_compact_tokens(totals["cache_read_tokens"])
    out_str = format_compact_tokens(totals["output_tokens"])
    model_names = [_strip_control_chars(m["model"]) for m in models]
    models_part = ", ".join(model_names) if model_names else "unknown"
    cost_val = totals.get("cost_usd")
    cost_part = (
        f" | Cost: {format_cost_usd(cost_val, partial=int(totals.get('unpriced_calls') or 0) > 0, compact=True)}"
        if cost_val is not None
        else ""
    )
    return (
        f"Conversations: {count} | Tokens: {total_str} "
        f"(in {in_str} | cache {cache_str} | out {out_str}){cost_part} | Models: {models_part}"
    )


def _format_statusline_ctx(
    used_tokens: Optional[int],
    max_tokens: Optional[int],
    used_pct: Optional[float],
) -> Optional[str]:
    # The harness's percentage is a share of its auto-compact limit, so it can
    # be well above used_tokens / max_tokens. Say so when the two differ.
    # Keep the >=80% marker pure ASCII so ambiguous-width glyphs cannot shift TUI footers.
    if used_tokens is not None and used_tokens > 0:
        if max_tokens is not None and max_tokens > 0:
            pct = (
                used_pct
                if used_pct is not None
                else round((used_tokens / max_tokens) * 100.0, 1)
            )
            basis = " of auto-compact" if pct - (used_tokens / max_tokens) * 100.0 > 1.0 else ""
            warn = " [!]" if math.isfinite(pct) and pct >= CONTEXT_WARNING_PERCENT else ""
            return f"{format_compact_tokens(used_tokens)}/{format_compact_context_limit(max_tokens)} ({pct:.1f}%{basis}){warn}"
        return format_compact_tokens(used_tokens)
    if used_pct is not None:
        warn = " [!]" if math.isfinite(used_pct) and used_pct >= CONTEXT_WARNING_PERCENT else ""
        return f"{used_pct:.1f}%{warn}"
    return None


def _extract_context_from_statusline_payload(
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    cw = payload.get("context_window")
    if not isinstance(cw, Mapping):
        return {"max_tokens": None, "used_percent": None, "used_tokens": None}

    raw_max = cw.get("context_window_size")
    max_tokens: Optional[int] = None
    if not isinstance(raw_max, bool) and isinstance(raw_max, (int, float)) and raw_max > 0:
        max_tokens = int(raw_max)

    raw_pct = cw.get("used_percentage")
    used_percent: Optional[float] = None
    if (
        not isinstance(raw_pct, bool)
        and isinstance(raw_pct, (int, float))
        and math.isfinite(float(raw_pct))
    ):
        used_percent = float(raw_pct)

    used_tokens: Optional[int] = None
    cur_usage = cw.get("current_usage")
    if isinstance(cur_usage, Mapping):
        inp = _first_present_int(cur_usage, ("input_tokens", "prompt_tokens"))
        cr = _first_present_int(
            cur_usage, ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens")
        )
        cc = _first_present_int(
            cur_usage,
            ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
        )
        out = _first_present_int(cur_usage, ("output_tokens", "completion_tokens"))
        if any(v is not None for v in (inp, cr, cc, out)):
            used_tokens = max(0, inp or 0) + max(0, cr or 0) + max(0, cc or 0) + max(0, out or 0)

    return {
        "max_tokens": max_tokens,
        "used_percent": used_percent,
        "used_tokens": used_tokens,
    }


def format_statusline(
    report: Optional[Mapping[str, Any]],
    fallback_model: Optional[str] = None,
    runtime_context: Optional[Mapping[str, Any]] = None,
    runtime_speed: Optional[Mapping[str, Any]] = None,
) -> str:
    """Render a compact single-line summary for the agy CLI status line."""
    rt = runtime_context if isinstance(runtime_context, Mapping) else {}
    rt_used = rt.get("used_tokens")
    rt_max = rt.get("max_tokens")
    rt_pct = rt.get("used_percent")
    rt_ctx_str = _format_statusline_ctx(rt_used, rt_max, rt_pct)
    rt_spd = runtime_speed if isinstance(runtime_speed, Mapping) else {}
    rt_tps = rt_spd.get("tps")

    if not report:
        parts = ["Tokens: 0"]
        if rt_ctx_str:
            parts.append(f"Ctx: {rt_ctx_str}")
        if rt_tps is not None:
            parts.append(f"Speed: {float(rt_tps):.0f} tok/s")
        if fallback_model:
            parts.append(f"Model: {_strip_control_chars(fallback_model)}")
        return " | ".join(parts)

    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    models = report.get("combined_models") or report.get("models") or []
    sub_totals = report.get("subagent_totals") or _totals_from_models([])

    if totals.get("calls", 0) == 0 and totals.get("total_tokens", 0) == 0:
        parts = ["Tokens: 0"]
        if rt_ctx_str:
            parts.append(f"Ctx: {rt_ctx_str}")
        if rt_tps is not None:
            parts.append(f"Speed: {float(rt_tps):.0f} tok/s")
        if fallback_model:
            parts.append(f"Model: {_strip_control_chars(fallback_model)}")
        return " | ".join(parts)

    total_str = format_compact_tokens(totals["total_tokens"])
    in_str = format_compact_tokens(totals["input_tokens"])
    cache_str = format_compact_tokens(totals["cache_read_tokens"])
    out_str = format_compact_tokens(totals["output_tokens"])
    sub_suffix = ""
    if sub_totals.get("total_tokens", 0) > 0:
        sub_suffix = f" (+sub {format_compact_tokens(sub_totals['total_tokens'])})"

    cost_val = totals.get("cost_usd")
    cost_part = (
        f" | Cost: {format_cost_usd(cost_val, partial=int(totals.get('unpriced_calls') or 0) > 0, compact=True)}"
        if cost_val is not None
        else ""
    )

    rep_used, rep_max, rep_pct, _ = _extract_report_context(report)
    _, compact_pct, _ = _extract_auto_compact(report)
    if compact_pct is not None:
        rep_pct = compact_pct
    if rep_used > 0:
        ctx_str = _format_statusline_ctx(
            rep_used,
            rep_max if rep_max is not None else rt_max,
            rep_pct if rep_pct is not None else rt_pct,
        )
    else:
        ctx_str = rt_ctx_str
    ctx_part = f" | Ctx: {ctx_str}" if ctx_str else ""

    speed_part = ""
    speed_obj = report.get("speed") if isinstance(report.get("speed"), Mapping) else {}
    in_flight = speed_obj.get("in_flight") if isinstance(speed_obj.get("in_flight"), Mapping) else {}
    if rt_tps is not None:
        speed_part = f" | Speed: {float(rt_tps):.0f} tok/s"
    elif in_flight.get("active") and in_flight.get("elapsed_s") is not None:
        speed_part = f" | Gen: {float(in_flight['elapsed_s']):.1f}s…"
    elif speed_obj.get("available") and speed_obj.get("weighted_avg_tps") is not None:
        speed_part = f" | Speed: {float(speed_obj['weighted_avg_tps']):.0f} tok/s"

    model_names = [_strip_control_chars(m["model"]) for m in models]
    if not model_names and fallback_model:
        model_names = [_strip_control_chars(fallback_model)]
    models_part = ", ".join(model_names) if model_names else "unknown"
    return (
        f"Tokens: {total_str} (in {in_str} | cache {cache_str} | out {out_str})"
        f"{sub_suffix}{cost_part}{ctx_part}{speed_part} | Models: {models_part}"
    )


def _extract_model_from_statusline_payload(payload: Mapping[str, Any]) -> Optional[str]:
    model = payload.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    if isinstance(model, Mapping):
        for key in ("id", "name", "display_name", "displayName"):
            val = model.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


SESSION_ID_ENV_VARS = ("ANTIGRAVITY_CONVERSATION_ID",)


def pinned_session_id(env: Optional[Mapping[str, str]] = None) -> str:
    """Return the current session's ID as the host reports it, or an empty string."""
    environ = env if env is not None else os.environ
    for key in SESSION_ID_ENV_VARS:
        value = (environ.get(key) or "").strip()
        if value:
            return value
    return ""


def validate_app_data_dir(raw_dir: str, env: Optional[Mapping[str, str]] = None) -> str:
    """Return the resolved directory, or raise ValueError if it is not an allowed root."""
    if not raw_dir or "\x00" in raw_dir:
        raise ValueError("app_data_dir must be a non-empty path without NUL bytes.")
    candidate = Path(raw_dir).expanduser()
    if not is_allowed_app_data_dir(candidate, env=env):
        raise ValueError(
            "app_data_dir is not a recognized Antigravity app data directory. "
            "Set ANTIGRAVITY_APP_DATA_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
            "in the environment to allow a custom directory."
        )
    return str(candidate.resolve())


def validate_transcript_path(
    raw_path: str,
    validated_app_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Return the resolved transcript path, or raise ValueError if it is not allowed."""
    if not raw_path or "\x00" in raw_path:
        raise ValueError("transcript_path must be a non-empty path without NUL bytes.")
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError:
        raise ValueError("transcript_path is not a permitted Antigravity transcript path.")

    if resolved.name not in ("transcript.jsonl", "transcript_full.jsonl"):
        raise ValueError(
            "transcript_path must point to a transcript.jsonl or transcript_full.jsonl file "
            "inside an allowed Antigravity brain directory."
        )

    cid, brain_dir = _derive_conversation_id_and_brain(resolved)
    if cid is None or brain_dir is None or brain_dir.name != "brain":
        raise ValueError(
            "transcript_path must follow the Antigravity layout "
            "<app_data_dir>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl."
        )

    _validate_conversation_id(cid)
    brain_resolved = brain_dir.resolve()
    if not resolved.is_relative_to(brain_resolved):
        raise ValueError("transcript_path escapes its brain directory.")

    app_root = brain_resolved.parent
    if not is_allowed_app_data_dir(app_root, env=env):
        raise ValueError(
            "transcript_path must be located under a recognized Antigravity app data directory. "
            "Set ANTIGRAVITY_APP_DATA_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
            "in the environment to allow a custom directory."
        )
    if validated_app_dir is not None:
        if os.path.normcase(str(app_root)) != os.path.normcase(str(Path(validated_app_dir).resolve())):
            raise ValueError("transcript_path does not reside inside the specified app_data_dir.")
    return str(resolved)


def check_excerpt_policy_root(policy: Any, env: Optional[Mapping[str, str]] = None) -> None:
    """Raise ValueError if a policy to be saved names a transcript root that is not allowed.

    Check only when saving: a stored policy that fails validation while being
    loaded is treated as disabled, which would silently undo the user's choice.
    The root is compared with a transcript's own directory, so accept any
    directory inside an allowed root.
    """
    root = preferences.validate_prompt_excerpt_policy(policy)["transcript_root"]
    if root is None:
        return
    path = Path(root)
    if not any(is_allowed_app_data_dir(candidate, env=env) for candidate in (path, *path.parents)):
        raise ValueError(
            "prompt_excerpt_policy.transcript_root must be inside a recognized data directory. "
            "Set TOKEN_USAGE_ALLOWED_APP_DATA_DIRS to allow a custom one."
        )


def check_restricted_settings(updates: Mapping[str, Any], env: Optional[Mapping[str, str]] = None) -> None:
    """Raise ValueError if a restricted session may not save these security settings.

    These settings outlive the session, so allowing them would let it widen
    what later, unrestricted sessions share. Withdrawing consent
    (unified_rollup false, excerpts disabled) is always allowed, even though
    opting out deletes this profile's rollup files.
    """
    if updates.get("unified_rollup") is True or "profile_label" in updates:
        check_leaderboard_allowed(env)
    policy = updates.get("prompt_excerpt_policy")
    if policy is None or not session_only(env):
        return
    checked = preferences.validate_prompt_excerpt_policy(policy)
    if checked["enabled"] and (
        checked["scope"] != "conversation" or checked["conversation_id"] != pinned_session_id(env)
    ):
        raise ValueError(
            "TOKEN_USAGE_CURRENT_SESSION_ONLY allows prompt excerpts only for the current conversation."
        )


def session_only(env: Optional[Mapping[str, str]] = None) -> bool:
    return preferences.env_flag("TOKEN_USAGE_CURRENT_SESSION_ONLY", env=env)


def check_leaderboard_allowed(env: Optional[Mapping[str, str]] = None) -> None:
    """Raise ValueError when the environment turns the leaderboard off."""
    if preferences.env_flag("TOKEN_USAGE_DISABLE_LEADERBOARD", env=env):
        raise ValueError("The leaderboard is disabled by TOKEN_USAGE_DISABLE_LEADERBOARD.")
    if session_only(env):
        raise ValueError("Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY.")


def pin_conversation(
    conversation_id: Optional[str],
    transcript_path: Optional[str],
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the conversation to report on, or raise ValueError if policy forbids it.

    Under TOKEN_USAGE_CURRENT_SESSION_ONLY that is always the current session.
    The MCP server and both command-line scripts call this.
    """
    if not session_only(env):
        return conversation_id
    pinned = pinned_session_id(env)
    if not pinned:
        raise ValueError(
            "Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY "
            f"and {SESSION_ID_ENV_VARS[0]} is not set."
        )
    if transcript_path is not None:
        raise ValueError("Explicit transcript_path is disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY.")
    if conversation_id and conversation_id.strip().lower() != pinned.lower():
        raise ValueError(
            "Cross-session conversation_id queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY."
        )
    return pinned


def apply_cli_session_policy(
    args: argparse.Namespace,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Limit a single-conversation command to the current session if policy says so."""
    args.conversation_id = pin_conversation(args.conversation_id, args.transcript_path, env=env)
    if session_only(env) and args.app_data_dir is not None:
        args.app_data_dir = validate_app_data_dir(args.app_data_dir, env=env)


def _pin_statusline_session(
    args: argparse.Namespace,
    conversation_id: Optional[str],
    transcript_path: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Apply the session policy to a status line request read from stdin.

    The payload names the session, so it needs the same check as the
    command-line options. A host may run the status line without the session
    ID variable; that is accepted only when the command line names no
    conversation, as pre-approved report commands always do.
    """
    if not session_only():
        return conversation_id, transcript_path
    if args.transcript_path is not None:
        raise ValueError("Explicit transcript_path is disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY.")
    if args.app_data_dir is not None:
        args.app_data_dir = validate_app_data_dir(args.app_data_dir)
    if pinned_session_id():
        # Look the transcript up by ID: the payload's path could name another one.
        return pin_conversation(conversation_id, None), None
    if args.conversation_id is not None or not (conversation_id or transcript_path):
        raise ValueError("Cannot establish the current session.")
    if transcript_path:
        transcript_path = validate_transcript_path(transcript_path, validated_app_dir=args.app_data_dir)
    return conversation_id, transcript_path


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Display total tokens and models consumed by an Antigravity conversation.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--conversation-id",
        help="Conversation ID to inspect (defaults to ANTIGRAVITY_CONVERSATION_ID or most recent).",
    )
    parser.add_argument(
        "--transcript-path",
        help="Explicit path to a transcript.jsonl file.",
    )
    parser.add_argument(
        "--app-data-dir",
        help="Override Antigravity app data directory (e.g. ~/.gemini/antigravity-cli).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "artifact", "text", "json", "statusline"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--breakdown",
        nargs="?",
        type=int,
        const=_BREAKDOWN_DEFAULT_SENTINEL,
        default=None,
        metavar="N",
        help=(
            "Show where one conversation's cost went: per-tool costs, cost spikes "
            f"and the costliest turns (N spikes and turns, 1-{MAX_BREAKDOWN_TOP})."
        ),
    )
    parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Exclude spawned subagent conversations from totals.",
    )
    parser.add_argument(
        "--no-quota",
        action="store_true",
        help="Skip fetching rolling quota from `agy usage --json`.",
    )
    # There is deliberately no option naming the `agy` executable. Agents
    # are often allowed to run this script without asking, so such an option
    # would let a prompt-injected command run any program. Set $AGY_BIN to
    # override it.
    parser.add_argument(
        "--max-context-tokens",
        type=int,
        default=None,
        help="Override the current model's maximum context window size (positive integer tokens).",
    )
    parser.add_argument(
        "--pricing-file",
        "--model-catalog",
        dest="pricing_file",
        help="Optional path to a JSON model/pricing catalog overriding the bundled rates and context limits.",
    )
    parser.add_argument(
        "--all",
        nargs="?",
        const=_ALL_DEFAULT_SENTINEL,
        default=None,
        metavar="HOURS|Nd|5h|weekly|bucket:DUR|all",
        help=(
            "Display usage across all conversations active in the last N hours "
            "(default: 24), '<N>d' days, a rolling quota bucket ('5h', 'weekly', "
            "'bucket:<dur>', or '<N>-hour'), or 'all' (all-time)."
        ),
    )
    parser.add_argument(
        "--hours",
        metavar="HOURS|Nd|5h|weekly|bucket:DUR|all",
        help=(
            "Window for --all / --leaderboard: positive hours, '<N>h', '<N>d', "
            "'5h', 'weekly', 'bucket:<dur>', '<N>-hour', or 'all'."
        ),
    )
    parser.add_argument(
        "--leaderboard",
        action="store_true",
        help="Show a ranked historical cross-session leaderboard (defaults to window 'all').",
    )
    parser.add_argument(
        "--unified",
        action="store_true",
        help="Combine opted-in profiles and harnesses in --leaderboard mode (read-only).",
    )
    parser.add_argument(
        "--quota-bucket",
        metavar="BUCKET_ID",
        default=None,
        help="Filter --leaderboard to usage consuming a specific harness quota bucket (incompatible with --unified).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        metavar="N",
        help="Number of top sessions to show in leaderboard mode (1-100; implies --leaderboard).",
    )
    parser.add_argument(
        "--sort",
        choices=sorted(history_index.VALID_SORT_BY),
        default=None,
        help="Leaderboard ranking metric (default: tokens).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the incremental SQLite history index cache in leaderboard mode.",
    )
    parser.add_argument(
        "--show-prefs",
        action="store_true",
        help="Display current token-usage plugin preferences and hooks.json status.",
    )
    parser.add_argument(
        "--set-pref",
        action="append",
        metavar="KEY=VALUE",
        help=(
            "Set a plugin preference (e.g., show_sidebar_entrypoint=false, "
            "precision_speed_hooks=true, or agy_statusline=true). May be repeated."
        ),
    )
    parser.add_argument(
        "--enable-statusline",
        action="store_true",
        help=(
            "Enable the token-usage live status line in ~/.gemini/antigravity-cli/settings.json "
            "(shorthand for --set-pref agy_statusline=true)."
        ),
    )
    parser.add_argument(
        "--disable-statusline",
        action="store_true",
        help=(
            "Disable the token-usage live status line in ~/.gemini/antigravity-cli/settings.json "
            "and restore any previously saved statusLine (shorthand for --set-pref agy_statusline=false)."
        ),
    )
    parser.add_argument(
        "--statusline-stdin",
        action="store_true",
        help="Read agy CLI statusLine JSON payload from stdin and emit a single status line.",
    )
    return parser


# File types --output may create.
OUTPUT_SUFFIXES = (".html", ".md", ".txt", ".json")


def _is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _is_plugin_state(path: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True for preferences, host.json, history index, or update status files."""
    import self_update

    hc_env = preferences.host_config_env(env=env)
    idx_path = history_index.get_index_db_path([], env=env)
    state_dir = preferences.get_state_dir(env=env)
    protected = (
        preferences.get_preferences_path(env=env),
        preferences.get_host_config_path(env=env),
        idx_path,
        Path(f"{idx_path}-wal"),
        Path(f"{idx_path}-shm"),
        state_dir / "history_index.sqlite3",
        self_update.status_path("agy", hc_env),
        self_update.trust_state_path("agy", hc_env),
    )
    for state in protected:
        if os.path.realpath(state).casefold() == path.casefold():
            return True
        try:
            if os.path.samefile(state, path):
                return True
        except OSError:
            pass
    return False


def _write_output(rendered: str, output: str, env: Optional[Mapping[str, str]] = None) -> Path:
    """Write a report for --output, refusing paths outside the reports directory.

    Agents are often allowed to run this script without asking, so --output
    must not be a way to overwrite files such as ~/.bashrc or this plugin's
    own preferences. A report may only be a regular file with a report suffix
    under the reports directory, reached without leaving it through a symlink.
    Raises ValueError if the path is refused, and OSError if writing fails.
    """
    path = Path(os.path.abspath(os.path.expanduser(output)))
    if path.suffix.lower() not in OUTPUT_SUFFIXES:
        raise ValueError(f"--output must end in one of: {', '.join(OUTPUT_SUFFIXES)}")
    root = os.path.realpath(preferences.get_reports_dir(env=env))
    # abspath has already removed "..", and realpath resolves every symlink
    # in the part of the path that exists, including the file itself.
    if not _is_within(os.path.realpath(path), root):
        raise ValueError(f"--output must be inside the reports directory {root}")
    if _is_plugin_state(os.path.realpath(path), env):
        raise ValueError(f"--output must not overwrite plugin state: {path}")
    if not os.path.isdir(root):
        os.makedirs(os.path.dirname(root), exist_ok=True)
        os.makedirs(root, mode=0o700, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Check again in case a directory was swapped for a symlink meanwhile.
    if not _is_within(os.path.realpath(path.parent), root):
        raise ValueError(f"--output must be inside the reports directory {root}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        st = os.fstat(fh.fileno())
        # A hard link would let the write reach a file outside the directory.
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise ValueError(f"--output must be a regular file with one link: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fh.fileno(), 0o600)  # The file may predate this mode.
        fh.truncate(0)
        fh.write(rendered.rstrip("\n") + "\n")
    return path


PREF_MUTATING_FLAGS = ("set_pref", "enable_statusline", "disable_statusline", "show_prefs")
PREF_ALLOWED_FLAGS = frozenset(PREF_MUTATING_FLAGS) | frozenset({"format", "app_data_dir"})


def _has_pref_flags(args: argparse.Namespace) -> bool:
    for flag in PREF_MUTATING_FLAGS:
        val = getattr(args, flag, None)
        if isinstance(val, bool):
            if val:
                return True
        elif val is not None:
            return True
    return False


def _has_non_pref_args(args: argparse.Namespace) -> bool:
    """Return True if any CLI option outside PREF_ALLOWED_FLAGS was explicitly passed."""
    for key, val in vars(args).items():
        if key in PREF_ALLOWED_FLAGS:
            continue
        if isinstance(val, bool):
            if val:
                return True
        elif val is not None:
            return True
    return False


def _preferences_env(args: argparse.Namespace) -> Dict[str, str]:
    """Return the environment of the profile whose preferences these options concern."""
    if args.app_data_dir is None:
        return dict(os.environ)
    return preferences.env_for_config_dir(args.app_data_dir)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    # A preference change or inspection must be a command of its own: a
    # permission rule that allows a report command such as `token_usage.py
    # --all *` must not also allow a settings change or preference dump.
    if _has_pref_flags(args) and _has_non_pref_args(args):
        print(
            "Error: --set-pref, --show-prefs, --enable-statusline and --disable-statusline "
            "cannot be combined with other options (except --format and --app-data-dir).",
            file=sys.stderr,
        )
        return 2

    if args.enable_statusline and args.disable_statusline:
        print(
            "Error: --enable-statusline and --disable-statusline cannot be used together.",
            file=sys.stderr,
        )
        return 2

    if args.set_pref is not None or args.enable_statusline or args.disable_statusline:
        updates: Dict[str, Any] = {}
        for item in args.set_pref or []:
            if "=" not in item:
                print(
                    f"Error: Invalid --set-pref {item!r}; expected KEY=VALUE.",
                    file=sys.stderr,
                )
                return 2
            k, v = item.split("=", 1)
            updates[k.strip()] = v.strip()
        if args.enable_statusline:
            updates["agy_statusline"] = True
        elif args.disable_statusline:
            updates["agy_statusline"] = False
        try:
            prefs = preferences.save_preferences(updates, env=_preferences_env(args))
        except (ValueError, PermissionError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        sls = prefs.get("statusline_sync")
        if args.format == "json":
            print(json.dumps(prefs, indent=2))
            if isinstance(sls, Mapping) and sls.get("error"):
                return 1
            return 0
        print(f"Preferences saved to {prefs['prefs_path']}")
        print(f"  show_sidebar_entrypoint : {prefs['show_sidebar_entrypoint']}")
        print(f"  precision_speed_hooks   : {prefs['precision_speed_hooks']}")
        print(f"  agy_statusline          : {prefs['agy_statusline']}")
        hs = prefs.get("hooks_sync")
        if isinstance(hs, Mapping):
            if hs.get("synced"):
                print(f"  hooks.json synced       : {hs['hooks_path']} (enabled={hs['enabled']})")
            elif hs.get("error"):
                print(f"  hooks.json note         : {hs['error']}")
        if isinstance(sls, Mapping):
            if sls.get("synced"):
                if sls.get("enabled"):
                    print(f"  agy settings.json       : {sls['settings_path']} (enabled=True)")
                    print(f"  statusLine command      : {sls['command']}")
                    print("  Note: If an agy TUI session is already open, run `/statusline on` or restart `agy`.")
                elif sls.get("restored_previous"):
                    print(f"  agy settings.json       : {sls['settings_path']} (restored previous statusLine)")
                else:
                    print(f"  agy settings.json       : {sls['settings_path']} (disabled)")
            elif sls.get("error"):
                print(f"  agy settings.json error : {sls['error']}", file=sys.stderr)
                return 1
        return 0

    if args.show_prefs:
        try:
            prefs = preferences.load_preferences(env=_preferences_env(args))
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.format == "json":
            print(json.dumps(prefs, indent=2))
        else:
            print(f"Preferences file        : {prefs['prefs_path']}")
            print(f"State directory         : {prefs['state_dir']} (default_profile={prefs['is_default_profile']})")
            print(f"show_sidebar_entrypoint : {prefs['show_sidebar_entrypoint']}")
            print(f"precision_speed_hooks   : {prefs['precision_speed_hooks']}")
            print(f"agy_statusline          : {prefs['agy_statusline']}")
            print(f"unified_rollup          : {prefs['unified_rollup']}")
            if prefs.get("profile_label"):
                print(f"profile_label           : {_strip_control_chars(prefs['profile_label'])}")
            print(f"rollup_dir              : {prefs.get('rollup_dir') or '(unavailable)'}")
            if prefs.get("unified_rollup_disabled_by_env"):
                print("unified_rollup env      : disabled by TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP")
            print(f"prompt_excerpt_policy   : {json.dumps(prefs['prompt_excerpt_policy'])}")
            if prefs.get("prefs_warning"):
                print(f"prefs warning           : {_strip_control_chars(prefs['prefs_warning'])}")
            hc = prefs.get("host_config") or {}
            print(f"host.json               : {hc.get('path')} (exists={hc.get('exists')})")
            if hc.get("overrides"):
                print(f"host.json overrides     : {json.dumps(hc['overrides'])}")
            if hc.get("warning"):
                print(f"host.json warning       : {_strip_control_chars(hc['warning'])}")
            print(f"hooks.json              : {prefs['hooks_path']} (enabled={prefs['hooks_enabled_on_disk']}, writable={prefs['hooks_writable']})")
            print(
                f"agy settings.json       : {prefs['statusline_settings_path'] or '(unknown)'} "
                f"(enabled={prefs['statusline_enabled_on_disk']}, writable={prefs['statusline_writable']})"
            )
            admin_cmds = prefs.get("admin_commands") or {}
            if admin_cmds.get("wizard"):
                print(f"Admin wizard            : {admin_cmds['wizard']}")
            if prefs.get("env_overrides"):
                print(f"env overrides           : {prefs['env_overrides']}")
        return 0

    if args.max_context_tokens is not None and args.max_context_tokens <= 0:
        print(
            f"Error: --max-context-tokens must be a positive integer, got {args.max_context_tokens}.",
            file=sys.stderr,
        )
        return 2

    leaderboard_mode = bool(args.leaderboard or args.top is not None)
    if args.unified and not leaderboard_mode:
        print("Error: --unified can only be used with --leaderboard.", file=sys.stderr)
        return 2
    if args.quota_bucket is not None and not leaderboard_mode:
        print("Error: --quota-bucket can only be used with --leaderboard.", file=sys.stderr)
        return 2
    if args.unified and args.format == "statusline":
        print("Error: --unified cannot be combined with --format statusline.", file=sys.stderr)
        return 2
    if args.unified and (args.app_data_dir is not None or args.pricing_file is not None or args.no_subagents):
        print(
            "Error: --unified cannot be combined with --app-data-dir, --pricing-file, or --no-subagents.",
            file=sys.stderr,
        )
        return 2
    try:
        if leaderboard_mode:
            check_leaderboard_allowed()
        if (args.all is not None or args.hours is not None) and session_only():
            raise ValueError("Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY.")
        if not args.statusline_stdin:  # That mode is checked once its payload is read.
            preferences.require_valid_profile()
            apply_cli_session_policy(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.breakdown is not None:
        if (
            leaderboard_mode
            or args.all is not None
            or args.hours is not None
            or args.statusline_stdin
            or args.format == "statusline"
        ):
            print(
                "Error: --breakdown covers one conversation; it cannot be combined with "
                "--leaderboard, --top, --all, --hours, --statusline-stdin or --format statusline.",
                file=sys.stderr,
            )
            return 2
        try:
            report = analyze_conversation(
                transcript_path=args.transcript_path,
                conversation_id=args.conversation_id,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=False,
                max_context_tokens=args.max_context_tokens,
                pricing_file=args.pricing_file,
                full_breakdown=True,
                breakdown_top=None if args.breakdown is _BREAKDOWN_DEFAULT_SENTINEL else args.breakdown,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except (FileNotFoundError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if args.format == "markdown":
            print(format_breakdown_markdown(report))
        elif args.format == "artifact":
            print(format_artifact(report))
        elif args.format == "json":
            print(format_json(report))
        else:
            print(format_breakdown_text(report))
        return 0
    if leaderboard_mode:
        if args.all is not None and args.all != _ALL_DEFAULT_SENTINEL and args.hours is not None:
            print(
                "Error: Specify a window with either --all VALUE or --hours VALUE, not both.",
                file=sys.stderr,
            )
            return 2
        if (
            args.conversation_id is not None
            or args.transcript_path is not None
            or args.statusline_stdin
        ):
            print(
                "Error: --leaderboard / --top cannot be combined with "
                "--conversation-id, --transcript-path, or --statusline-stdin.",
                file=sys.stderr,
            )
            return 2
        if args.quota_bucket is not None and args.unified:
            print("Error: --quota-bucket cannot be combined with --unified.", file=sys.stderr)
            return 2
        if args.quota_bucket is not None and args.no_quota:
            print("Error: --quota-bucket cannot be combined with --no-quota.", file=sys.stderr)
            return 2
        if args.hours is not None:
            lb_window: Optional[str] = args.hours
        elif args.all is not None and args.all != _ALL_DEFAULT_SENTINEL:
            lb_window = args.all
        else:
            lb_window = "all"
        lb_limit = args.top if args.top is not None else history_index.DEFAULT_LEADERBOARD_LIMIT
        include_quota = args.format != "statusline" and not args.no_quota
        try:
            report = analyze_leaderboard(
                window_spec=lb_window,
                sort_by=args.sort or "tokens",
                limit=lb_limit,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=include_quota,
                pricing_file=args.pricing_file,
                use_cache=not args.no_cache,
                scope="unified" if args.unified else "harness",
                allow_export=False,
                quota_bucket=args.quota_bucket,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except (OSError, sqlite3.Error) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.format == "markdown":
            print(format_leaderboard_markdown(report))
        elif args.format == "artifact":
            print(format_leaderboard_artifact(report))
        elif args.format == "text":
            print(format_leaderboard_text(report))
        elif args.format == "json":
            print(format_leaderboard_json(report))
        elif args.format == "statusline":
            print(format_leaderboard_statusline(report))
        return 0

    all_mode = args.all is not None or args.hours is not None
    if all_mode:
        if args.all is not None and args.all != _ALL_DEFAULT_SENTINEL and args.hours is not None:
            print(
                "Error: Specify a window with either --all VALUE or --hours VALUE, not both.",
                file=sys.stderr,
            )
            return 2
        if (
            args.conversation_id is not None
            or args.transcript_path is not None
            or args.statusline_stdin
        ):
            print(
                "Error: --all / --hours cannot be combined with "
                "--conversation-id, --transcript-path, or --statusline-stdin.",
                file=sys.stderr,
            )
            return 2

        window_spec = args.hours if args.hours is not None else args.all
        include_quota = args.format != "statusline" and not args.no_quota
        try:
            report = analyze_all_conversations(
                window_spec=window_spec,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=include_quota,
                max_context_tokens=args.max_context_tokens,
                pricing_file=args.pricing_file,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except (OSError, sqlite3.Error) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.format == "markdown":
            print(format_all_markdown(report))
        elif args.format == "artifact":
            print(format_all_artifact(report))
        elif args.format == "text":
            print(format_all_text(report))
        elif args.format == "json":
            print(format_all_json(report))
        elif args.format == "statusline":
            print(format_all_statusline(report))
        return 0

    transcript_path = args.transcript_path
    conversation_id = args.conversation_id
    fallback_model: Optional[str] = None
    runtime_ctx: Dict[str, Any] = {"max_tokens": None, "used_percent": None, "used_tokens": None}
    runtime_spd: Dict[str, Optional[float]] = {"tps": None, "ttft_ms": None}

    if args.statusline_stdin:
        raw_stdin = sys.stdin.read().strip()
        if raw_stdin:
            try:
                payload = json.loads(raw_stdin)
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, Mapping):
                fallback_model = _extract_model_from_statusline_payload(payload)
                runtime_ctx = _extract_context_from_statusline_payload(payload)
                runtime_spd = speed_telemetry.extract_speed_from_statusline_payload(payload)
                if not transcript_path and isinstance(payload.get("transcript_path"), str):
                    tx = payload["transcript_path"].strip()
                    if tx:
                        transcript_path = tx
                if not conversation_id:
                    cid = payload.get("conversation_id") or payload.get("session_id")
                    if isinstance(cid, str) and cid.strip():
                        conversation_id = cid.strip()
        try:
            preferences.require_valid_profile()
            conversation_id, transcript_path = _pin_statusline_session(
                args, conversation_id, transcript_path
            )
            report = analyze_conversation(
                transcript_path=transcript_path,
                conversation_id=conversation_id,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=False,
                max_context_tokens=args.max_context_tokens,
                runtime_max_context_tokens=runtime_ctx["max_tokens"],
                runtime_used_percent=runtime_ctx["used_percent"],
                pricing_file=args.pricing_file,
                include_breakdown=False,
            )
        except (FileNotFoundError, ValueError, OSError):
            print(
                format_statusline(
                    None,
                    fallback_model=fallback_model,
                    runtime_context=runtime_ctx,
                    runtime_speed=runtime_spd,
                )
            )
            return 0
        print(
            format_statusline(
                report,
                fallback_model=fallback_model,
                runtime_context=runtime_ctx,
                runtime_speed=runtime_spd,
            )
        )
        return 0

    include_quota = args.format != "statusline" and not args.no_quota
    try:
        report = analyze_conversation(
            transcript_path=transcript_path,
            conversation_id=conversation_id,
            app_data_dir=args.app_data_dir,
            include_subagents=not args.no_subagents,
            include_quota=include_quota,
            max_context_tokens=args.max_context_tokens,
            pricing_file=args.pricing_file,
            include_breakdown=args.format != "statusline",
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (FileNotFoundError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "markdown":
        print(format_markdown(report))
    elif args.format == "artifact":
        print(format_artifact(report))
    elif args.format == "text":
        print(format_text(report))
    elif args.format == "json":
        print(format_json(report))
    elif args.format == "statusline":
        print(format_statusline(report, fallback_model=fallback_model))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

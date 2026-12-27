#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Incremental SQLite history index and cross-session leaderboard analytics.

Zero-dependency Python 3.9+ module (uses stdlib sqlite3) that caches parsed
conversation summaries keyed by (transcript_path, file_size, mtime_ns,
pricing_version) so full-history leaderboard scans complete in milliseconds on
warm cache while staying 100% exact for both unbounded ('all') and bounded
time windows.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import preferences  # noqa: E402

SCHEMA_VERSION = "2"
VALID_SORT_BY = frozenset({"tokens", "cost", "output", "calls", "cache_savings", "recent"})
DEFAULT_LEADERBOARD_LIMIT = 10
MAX_LEADERBOARD_LIMIT = 100
MAX_HEATMAP_DAYS = 366
HEATMAP_15M_MAX_HOURS = 24.0
HEATMAP_1H_MAX_HOURS = 168.0   # 7 days
HEATMAP_6H_MAX_HOURS = 840.0   # 35 days


def _select_heatmap_granularity(
    window_info: Mapping[str, Any],
    since_dt: Optional[datetime] = None,
    until_dt: Optional[datetime] = None,
) -> str:
    """Choose heatmap bucket granularity based on the resolved time window."""
    mode = str(window_info.get("mode") or "all").strip().lower()
    if mode == "all":
        return "1d"
    span_hours: Optional[float] = None
    raw_hours = window_info.get("hours")
    if isinstance(raw_hours, (int, float)) and not isinstance(raw_hours, bool) and raw_hours > 0:
        span_hours = float(raw_hours)
    elif since_dt is not None and until_dt is not None:
        diff = (until_dt - since_dt).total_seconds() / 3600.0
        if diff > 0:
            span_hours = diff
    elif mode == "5h":
        span_hours = 5.0
    elif mode == "weekly":
        span_hours = 168.0

    if span_hours is None:
        return "1d"
    if span_hours <= HEATMAP_15M_MAX_HOURS:
        return "15m"
    if span_hours <= HEATMAP_1H_MAX_HOURS:
        return "1h"
    if span_hours <= HEATMAP_6H_MAX_HOURS:
        return "6h"
    return "1d"


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def get_index_db_path(
    app_dirs: List[Path],
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the SQLite history index database path."""
    del app_dirs  # Never write cache files inside app_data_dir.
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_INDEX_DB")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    plugin_data = preferences.get_plugin_data_dir(env=environ)
    if plugin_data is not None:
        return plugin_data / "history_index.sqlite3"
    home = preferences._resolve_home_dir(env=environ)
    return home / ".gemini" / "config" / "token-usage-index.sqlite3"


def _open_index_db(db_path: Path) -> Optional[sqlite3.Connection]:
    try:
        if db_path.is_symlink():
            return None
        db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(db_path.parent, 0o700)
        except OSError:
            pass
        con = sqlite3.connect(str(db_path), timeout=2.0)
        for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            try:
                if p.exists() and not p.is_symlink():
                    os.chmod(p, 0o600)
            except OSError:
                pass
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute(
            "CREATE TABLE IF NOT EXISTS meta ("
            "key TEXT PRIMARY KEY, "
            "value TEXT NOT NULL)"
        )
        row = con.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            con.execute("DROP TABLE IF EXISTS transcript_cache")
            con.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS transcript_cache (
                transcript_path TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                app_data_dir TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                pricing_version TEXT NOT NULL,
                first_activity TEXT,
                last_activity TEXT,
                calls INTEGER NOT NULL,
                input_tokens INTEGER NOT NULL,
                cache_read_tokens INTEGER NOT NULL,
                cache_creation_tokens INTEGER NOT NULL,
                total_input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                thinking_tokens INTEGER NOT NULL,
                total_tokens INTEGER NOT NULL,
                priced_calls INTEGER NOT NULL,
                unpriced_calls INTEGER NOT NULL,
                cost_usd REAL,
                cache_savings_usd REAL,
                primary_model TEXT,
                subagent_ids_json TEXT NOT NULL,
                models_json TEXT NOT NULL,
                daily_json TEXT NOT NULL,
                hourly_json TEXT NOT NULL,
                quarter_hourly_json TEXT NOT NULL
            )
            """
        )
        con.commit()
        return con
    except (sqlite3.Error, OSError):
        return None


def _pricing_fingerprint(
    pricing_catalog: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
) -> str:
    ver = str(pricing_catalog.get("catalog_version") or "unknown")
    environ = env if env is not None else os.environ
    env_override = environ.get("TOKEN_USAGE_MODEL_PRICING") or ""
    env_channel = environ.get("TOKEN_USAGE_BILLING_CHANNEL") or ""
    env_files = [
        f
        for f in (
            environ.get("TOKEN_USAGE_MODEL_CATALOG") or "",
            environ.get("TOKEN_USAGE_PRICING_FILE") or "",
        )
        if f
    ]
    if env_override or env_channel or env_files:
        h = hashlib.sha256()
        h.update(env_override.encode("utf-8"))
        h.update(b"\x00")
        h.update(env_channel.encode("utf-8"))
        for env_file in env_files:
            h.update(b"\x00")
            h.update(env_file.encode("utf-8"))
            try:
                st = Path(env_file).expanduser().stat()
                h.update(f"\x00{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
            except OSError:
                pass
        return f"{ver}|sha256:{h.hexdigest()[:16]}"
    return ver


def _summarize_steps_for_cache(
    token_usage_mod: Any,
    tx_path: Path,
    cid: str,
    pricing_catalog: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    since: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Parse a transcript and return compact summary + per-model + daily rollups."""
    steps, malformed = token_usage_mod._read_jsonl_steps(tx_path)
    parsed = token_usage_mod._parse_steps_usage(
        path=tx_path,
        steps=steps,
        malformed_lines=malformed,
        conversation_id=cid,
        include_subagents=True,
        since=since,
        pricing_catalog=pricing_catalog,
        env=env,
        now=now,
    )

    since_utc = token_usage_mod._utc_now(since) if since is not None else None
    default_price_dt = token_usage_mod._utc_now(now)
    first_dt: Optional[datetime] = None
    last_dt: Optional[datetime] = None
    fallback_mtime_dt: Optional[datetime] = None
    daily: Dict[str, Dict[str, Any]] = {}
    hourly: Dict[str, Dict[str, Any]] = {}
    quarter_hourly: Dict[str, Dict[str, Any]] = {}

    for step in steps:
        rec = token_usage_mod._extract_usage_record(step)
        if rec is None:
            continue
        step_dt = token_usage_mod._parse_iso_timestamp(rec["created_at"])
        if step_dt is None:
            if fallback_mtime_dt is None:
                try:
                    fallback_mtime_dt = datetime.fromtimestamp(
                        tx_path.stat().st_mtime, tz=timezone.utc
                    )
                except OSError:
                    fallback_mtime_dt = None
            step_dt = fallback_mtime_dt
        if since_utc is not None and step_dt is not None and step_dt < since_utc:
            continue
        if step_dt is not None:
            if first_dt is None or step_dt < first_dt:
                first_dt = step_dt
            if last_dt is None or step_dt > last_dt:
                last_dt = step_dt
            day_key = step_dt.strftime("%Y-%m-%d")
            hour_key = step_dt.strftime("%Y-%m-%dT%H")
            qh_minute = (step_dt.minute // 15) * 15
            qh_key = f"{hour_key}:{qh_minute:02d}"

            rate, _ = token_usage_mod.resolve_model_pricing(
                rec["model"],
                at_dt=step_dt if step_dt is not None else default_price_dt,
                pricing_catalog=pricing_catalog,
                env=env,
            )
            step_cost: Optional[float] = None
            if rate is not None:
                c = token_usage_mod.compute_token_cost(
                    rec["input_tokens"],
                    rec["cache_read_tokens"],
                    rec["cache_creation_tokens"],
                    rec["output_tokens"],
                    rate,
                )
                step_cost = c["cost_usd"]

            for rollup_map, bkey in (
                (daily, day_key),
                (hourly, hour_key),
                (quarter_hourly, qh_key),
            ):
                bucket = rollup_map.setdefault(
                    bkey,
                    {"tokens": 0, "output_tokens": 0, "calls": 0, "cost_usd": 0.0, "has_priced": False},
                )
                bucket["tokens"] += rec["total_tokens"]
                bucket["output_tokens"] += rec["output_tokens"]
                bucket["calls"] += 1
                if step_cost is not None:
                    bucket["cost_usd"] += step_cost
                    bucket["has_priced"] = True

    def _clean_rollup(raw_map: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for k, v in raw_map.items():
            out[k] = {
                "tokens": v["tokens"],
                "output_tokens": v["output_tokens"],
                "calls": v["calls"],
                "cost_usd": round(v["cost_usd"], 6) if v["has_priced"] else None,
            }
        return out

    daily_clean = _clean_rollup(daily)
    hourly_clean = _clean_rollup(hourly)
    quarter_hourly_clean = _clean_rollup(quarter_hourly)

    models = parsed["models"]
    totals = parsed["totals"]
    primary_model: Optional[str] = None
    if models:
        best = max(models, key=lambda m: (m.get("total_tokens", 0), m.get("calls", 0)))
        primary_model = best.get("model")

    subagent_ids = [
        ref["conversation_id"].lower()
        for ref in parsed.get("subagent_refs") or []
        if ref.get("conversation_id")
    ]

    return {
        "conversation_id": cid,
        "first_activity": token_usage_mod._format_utc_iso(first_dt) if first_dt else None,
        "last_activity": token_usage_mod._format_utc_iso(last_dt) if last_dt else parsed.get("last_activity"),
        "models": models,
        "totals": totals,
        "primary_model": primary_model,
        "subagent_ids": subagent_ids,
        "daily": daily_clean,
        "hourly": hourly_clean,
        "quarter_hourly": quarter_hourly_clean,
    }


def _load_cached_row(
    con: sqlite3.Connection,
    tx_path_str: str,
    file_size: int,
    mtime_ns: int,
    pricing_fp: str,
    include_hourly: bool = False,
    include_quarter_hourly: bool = False,
) -> Optional[Dict[str, Any]]:
    hourly_expr = "hourly_json" if include_hourly else "'{}'"
    qh_expr = "quarter_hourly_json" if include_quarter_hourly else "'{}'"
    try:
        row = con.execute(
            f"""
            SELECT conversation_id, first_activity, last_activity,
                   calls, input_tokens, cache_read_tokens, cache_creation_tokens,
                   total_input_tokens, output_tokens, thinking_tokens, total_tokens,
                   priced_calls, unpriced_calls, cost_usd, cache_savings_usd,
                   primary_model, subagent_ids_json, models_json, daily_json,
                   {hourly_expr}, {qh_expr}
            FROM transcript_cache
            WHERE transcript_path = ?
              AND file_size = ?
              AND mtime_ns = ?
              AND pricing_version = ?
            """,
            (tx_path_str, file_size, mtime_ns, pricing_fp),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        subagent_ids = json.loads(row[16])
        models = json.loads(row[17])
        daily = json.loads(row[18])
        hourly = json.loads(row[19]) if include_hourly else {}
        quarter_hourly = json.loads(row[20]) if include_quarter_hourly else {}
    except json.JSONDecodeError:
        return None

    totals = {
        "calls": row[3],
        "input_tokens": row[4],
        "cache_read_tokens": row[5],
        "cache_creation_tokens": row[6],
        "total_input_tokens": row[7],
        "output_tokens": row[8],
        "thinking_tokens": row[9],
        "total_tokens": row[10],
        "cache_hit_rate": round((row[5] / (row[4] + row[5])) * 100.0, 1) if (row[4] + row[5]) > 0 else 0.0,
        "model_count": len(models),
        "priced_calls": row[11],
        "unpriced_calls": row[12],
        "unpriced_models": [
            m["model"] for m in models if int(m.get("unpriced_calls") or 0) > 0 or m.get("cost_usd") is None
        ],
        "pricing_complete": row[12] == 0,
        "cost_usd": row[13],
        "cache_savings_usd": row[14],
    }
    return {
        "conversation_id": row[0],
        "first_activity": row[1],
        "last_activity": row[2],
        "models": models,
        "totals": totals,
        "primary_model": row[15],
        "subagent_ids": subagent_ids,
        "daily": daily,
        "hourly": hourly,
        "quarter_hourly": quarter_hourly,
    }


def _store_cached_row(
    con: sqlite3.Connection,
    tx_path_str: str,
    app_dir_str: str,
    file_size: int,
    mtime_ns: int,
    pricing_fp: str,
    summary: Mapping[str, Any],
) -> None:
    totals = summary["totals"]
    try:
        con.execute(
            """
            INSERT OR REPLACE INTO transcript_cache (
                transcript_path, conversation_id, app_data_dir,
                file_size, mtime_ns, pricing_version,
                first_activity, last_activity,
                calls, input_tokens, cache_read_tokens, cache_creation_tokens,
                total_input_tokens, output_tokens, thinking_tokens, total_tokens,
                priced_calls, unpriced_calls, cost_usd, cache_savings_usd,
                primary_model, subagent_ids_json, models_json, daily_json,
                hourly_json, quarter_hourly_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tx_path_str,
                summary["conversation_id"],
                app_dir_str,
                file_size,
                mtime_ns,
                pricing_fp,
                summary.get("first_activity"),
                summary.get("last_activity"),
                totals["calls"],
                totals["input_tokens"],
                totals["cache_read_tokens"],
                totals["cache_creation_tokens"],
                totals["total_input_tokens"],
                totals["output_tokens"],
                totals["thinking_tokens"],
                totals["total_tokens"],
                totals["priced_calls"],
                totals["unpriced_calls"],
                totals.get("cost_usd"),
                totals.get("cache_savings_usd"),
                summary.get("primary_model"),
                json.dumps(summary.get("subagent_ids") or [], separators=(",", ":")),
                json.dumps(summary.get("models") or [], separators=(",", ":")),
                json.dumps(summary.get("daily") or {}, separators=(",", ":")),
                json.dumps(summary.get("hourly") or {}, separators=(",", ":")),
                json.dumps(summary.get("quarter_hourly") or {}, separators=(",", ":")),
            ),
        )
    except sqlite3.Error:
        pass


def _format_bucket_iso(bkey: str, granularity: str) -> Optional[str]:
    """Validate a UTC bucket key ('YYYY-MM-DDTHH' or 'YYYY-MM-DDTHH:MM') and return UTC ISO."""
    if granularity == "15m":
        try:
            dt = datetime.strptime(bkey, "%Y-%m-%dT%H:%M")
        except ValueError:
            return None
        return dt.strftime("%Y-%m-%dT%H:%M:00Z")
    if granularity in ("1h", "6h"):
        try:
            dt = datetime.strptime(bkey, "%Y-%m-%dT%H")
        except ValueError:
            return None
        return dt.strftime("%Y-%m-%dT%H:00:00Z")
    return None


def _compute_activity_metrics(
    daily_totals: Mapping[str, Mapping[str, Any]],
    today_utc: date,
    granularity: str = "1d",
    bucket_totals: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    bucket_series: List[Dict[str, Any]] = []
    if bucket_totals and granularity in ("15m", "1h", "6h"):
        for bkey in sorted(bucket_totals.keys()):
            iso_start = _format_bucket_iso(bkey, granularity)
            if iso_start is None:
                continue
            bval = bucket_totals[bkey]
            bucket_series.append(
                {
                    "start": iso_start,
                    "tokens": int(bval["tokens"]),
                    "output_tokens": int(bval["output_tokens"]),
                    "calls": int(bval["calls"]),
                    "sessions": int(bval["sessions"]),
                    "cost_usd": round(bval["cost_usd"], 6) if bval.get("has_priced") else None,
                }
            )

    if not daily_totals:
        return {
            "active_days": 0,
            "current_streak_days": 0,
            "longest_streak_days": 0,
            "peak_day": None,
            "daily_series": [],
            "granularity": granularity,
            "bucket_series": bucket_series,
        }

    sorted_days = sorted(daily_totals.keys())
    parsed_dates: List[date] = []
    series: List[Dict[str, Any]] = []
    peak_entry: Optional[Dict[str, Any]] = None

    for dstr in sorted_days:
        val = daily_totals[dstr]
        try:
            d_obj = date.fromisoformat(dstr)
            parsed_dates.append(d_obj)
        except ValueError:
            continue
        entry = {
            "date": dstr,
            "tokens": int(val["tokens"]),
            "output_tokens": int(val["output_tokens"]),
            "calls": int(val["calls"]),
            "sessions": int(val["sessions"]),
            "cost_usd": round(val["cost_usd"], 6) if val.get("has_priced") else None,
        }
        series.append(entry)
        if peak_entry is None or (entry["tokens"], entry["date"]) > (peak_entry["tokens"], peak_entry["date"]):
            peak_entry = entry

    longest_streak = 0
    run = 0
    prev: Optional[date] = None
    for d_obj in parsed_dates:
        if prev is not None and (d_obj - prev).days == 1:
            run += 1
        else:
            run = 1
        if run > longest_streak:
            longest_streak = run
        prev = d_obj

    date_set = set(parsed_dates)
    current_streak = 0
    cursor = today_utc if today_utc in date_set else (today_utc - timedelta(days=1))
    while cursor in date_set:
        current_streak += 1
        cursor = cursor - timedelta(days=1)

    return {
        "active_days": len(series),
        "current_streak_days": current_streak,
        "longest_streak_days": longest_streak,
        "peak_day": peak_entry,
        "daily_series": series[-MAX_HEATMAP_DAYS:],
        "granularity": granularity,
        "bucket_series": bucket_series,
    }


def _leaderboard_sort_key(entry: Mapping[str, Any], sort_by: str) -> Tuple[Any, ...]:
    totals = entry["combined_totals"]
    last_act = entry.get("last_activity") or ""
    cid = entry.get("conversation_id") or ""
    if sort_by == "cost":
        raw_cost = totals.get("cost_usd")
        cost_val = float(raw_cost) if isinstance(raw_cost, (int, float)) and math.isfinite(float(raw_cost)) else -1.0
        return (cost_val, totals["total_tokens"], last_act, cid)
    if sort_by == "output":
        return (totals["output_tokens"], totals["total_tokens"], last_act, cid)
    if sort_by == "calls":
        return (totals["calls"], totals["total_tokens"], last_act, cid)
    if sort_by == "cache_savings":
        raw_sav = totals.get("cache_savings_usd")
        sav_val = float(raw_sav) if isinstance(raw_sav, (int, float)) and math.isfinite(float(raw_sav)) else -1.0
        return (sav_val, totals["cache_read_tokens"], last_act, cid)
    if sort_by == "recent":
        return (last_act, totals["total_tokens"], cid)
    # default: "tokens"
    return (totals["total_tokens"], totals["calls"], last_act, cid)


def analyze_leaderboard(
    token_usage_mod: Any,
    window_spec: Optional[str] = "all",
    sort_by: str = "tokens",
    limit: int = DEFAULT_LEADERBOARD_LIMIT,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = False,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    pricing_file: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Compute a historical cross-session leaderboard using the incremental SQLite index."""
    norm_sort = (sort_by or "tokens").strip().lower()
    if norm_sort not in VALID_SORT_BY:
        raise ValueError(
            f"Invalid sort_by {sort_by!r}: expected one of {', '.join(sorted(VALID_SORT_BY))}."
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_LEADERBOARD_LIMIT:
        raise ValueError(
            f"Invalid limit {limit!r}: expected an integer between 1 and {MAX_LEADERBOARD_LIMIT}."
        )

    effective_spec = window_spec if window_spec is not None else "all"
    token_usage_mod.parse_time_window_spec(effective_spec)
    pricing_catalog = token_usage_mod.load_pricing_catalog(pricing_file=pricing_file, env=env)
    pricing_fp = _pricing_fingerprint(pricing_catalog, env=env)

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota:
        resolved_quota = token_usage_mod.fetch_quota_usage(agy_bin=agy_bin, env=env, now=now)
    else:
        resolved_quota = None

    window_info, since_dt, until_dt = token_usage_mod.resolve_time_window(
        effective_spec,
        quota_data=resolved_quota,
        now=now,
        no_quota=(not include_quota and quota_data is None),
    )
    is_unbounded = window_info.get("mode") == "all"
    since_iso = None if is_unbounded else token_usage_mod._format_utc_iso(since_dt)
    granularity = _select_heatmap_granularity(window_info, since_dt=since_dt, until_dt=until_dt)
    need_qh = granularity == "15m"
    need_hourly = granularity in ("1h", "6h")

    app_dirs = token_usage_mod._target_app_data_dirs(app_data_dir=app_data_dir, env=env)
    discovered: Dict[str, Dict[str, Any]] = {}
    db_titles_by_root: Dict[Path, Dict[str, str]] = {}
    all_db_parents: Dict[str, str] = {}

    for root in app_dirs:
        if not _safe_is_dir(root):
            continue
        titles, parents = token_usage_mod._load_db_conversation_metadata(root)
        db_titles_by_root[root] = titles
        for child_k, parent_k in parents.items():
            if child_k != parent_k:
                all_db_parents.setdefault(child_k, parent_k)

        brain_dir = root / "brain"
        if not _safe_is_dir(brain_dir):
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
            if cid_key in discovered:
                continue
            candidate = entry / token_usage_mod.TRANSCRIPT_SUBPATH
            try:
                resolved_tx = candidate.resolve()
                if not resolved_tx.is_relative_to(brain_resolved) or not resolved_tx.is_file():
                    continue
                st = resolved_tx.stat()
            except OSError:
                continue
            discovered[cid_key] = {
                "key": cid_key,
                "cid": cid,
                "tx_path": resolved_tx,
                "app_dir": root,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "mtime": st.st_mtime,
            }

    db_path = get_index_db_path(app_dirs, env=env)
    con: Optional[sqlite3.Connection] = _open_index_db(db_path) if use_cache else None
    cache_hits = 0
    cache_misses = 0
    dirty_writes = 0

    full_summaries: Dict[str, Dict[str, Any]] = {}
    window_summaries: Dict[str, Dict[str, Any]] = {}

    try:
        for cid_key, meta in discovered.items():
            tx_str = str(meta["tx_path"])
            cached: Optional[Dict[str, Any]] = None
            if con is not None:
                cached = _load_cached_row(
                    con,
                    tx_str,
                    meta["size"],
                    meta["mtime_ns"],
                    pricing_fp,
                    include_hourly=need_hourly,
                    include_quarter_hourly=need_qh,
                )

            if cached is not None:
                cache_hits += 1
                full_summary = cached
            else:
                cache_misses += 1
                try:
                    full_summary = _summarize_steps_for_cache(
                        token_usage_mod=token_usage_mod,
                        tx_path=meta["tx_path"],
                        cid=meta["cid"],
                        pricing_catalog=pricing_catalog,
                        env=env,
                        now=now,
                        since=None,
                    )
                except (OSError, ValueError):
                    continue
                if con is not None:
                    _store_cached_row(
                        con, tx_str, str(meta["app_dir"]),
                        meta["size"], meta["mtime_ns"], pricing_fp, full_summary,
                    )
                    dirty_writes += 1

            full_summaries[cid_key] = full_summary

            # Apply window filter using exact cached bounds when possible.
            if is_unbounded:
                window_summaries[cid_key] = full_summary
            else:
                last_act = full_summary.get("last_activity")
                first_act = full_summary.get("first_activity")
                if last_act is not None and since_iso is not None and last_act < since_iso:
                    continue
                if first_act is not None and since_iso is not None and first_act >= since_iso:
                    window_summaries[cid_key] = full_summary
                else:
                    # Straddles window boundary -> exact step-level window parse.
                    try:
                        win_summary = _summarize_steps_for_cache(
                            token_usage_mod=token_usage_mod,
                            tx_path=meta["tx_path"],
                            cid=meta["cid"],
                            pricing_catalog=pricing_catalog,
                            env=env,
                            now=now,
                            since=since_dt,
                        )
                    except (OSError, ValueError):
                        continue
                    if win_summary["totals"]["calls"] > 0:
                        window_summaries[cid_key] = win_summary

        if con is not None and dirty_writes > 0:
            try:
                con.commit()
            except sqlite3.Error:
                pass
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass

    # Build cycle-safe parent map across all discovered conversations.
    parent_of: Dict[str, str] = {}
    for child_k, parent_k in all_db_parents.items():
        if (
            child_k in discovered
            and parent_k in discovered
            and child_k != parent_k
            and not token_usage_mod._is_ancestor(child_k, parent_k, parent_of)
        ):
            parent_of[child_k] = parent_k

    for cid_key, summary in full_summaries.items():
        for sub_k in summary.get("subagent_ids") or []:
            if (
                sub_k == cid_key
                or sub_k not in discovered
                or sub_k in parent_of
                or token_usage_mod._is_ancestor(sub_k, cid_key, parent_of)
            ):
                continue
            parent_of[sub_k] = cid_key

    # Map every conversation to its top-level root ancestor.
    def _root_of(node: str) -> str:
        cur = node
        seen: Set[str] = {cur}
        while cur in parent_of and parent_of[cur] not in seen:
            cur = parent_of[cur]
            seen.add(cur)
        return cur

    # Group windowed summaries by top-level conversation.
    grouped_children: Dict[str, List[str]] = {}
    for cid_key in window_summaries:
        root_key = _root_of(cid_key) if include_subagents else cid_key
        if root_key not in discovered:
            root_key = cid_key
        grouped_children.setdefault(root_key, [])
        if cid_key != root_key:
            grouped_children[root_key].append(cid_key)

    ranked_entries: List[Dict[str, Any]] = []
    all_model_lists: List[List[Dict[str, Any]]] = []
    global_daily: Dict[str, Dict[str, Any]] = {}
    global_buckets: Dict[str, Dict[str, Any]] = {}
    bucket_field = "quarter_hourly" if need_qh else ("hourly" if need_hourly else None)

    for root_key, child_keys in grouped_children.items():
        meta = discovered[root_key]
        cid = meta["cid"]
        app_dir = meta["app_dir"]
        root_win = window_summaries.get(root_key)

        member_summaries: List[Dict[str, Any]] = []
        if root_win is not None and root_win["totals"]["calls"] > 0:
            member_summaries.append(root_win)
        sub_count = 0
        if include_subagents:
            for ck in child_keys:
                cs = window_summaries.get(ck)
                if cs is not None and cs["totals"]["calls"] > 0:
                    member_summaries.append(cs)
                    sub_count += 1

        if not member_summaries:
            continue

        conv_models, conv_totals = token_usage_mod._aggregate_models(
            [m["models"] for m in member_summaries]
        )
        if conv_totals["calls"] <= 0:
            continue

        all_model_lists.append(conv_models)

        first_acts = [m["first_activity"] for m in member_summaries if m.get("first_activity")]
        last_acts = [m["last_activity"] for m in member_summaries if m.get("last_activity")]
        first_activity = min(first_acts) if first_acts else None
        last_activity = max(last_acts) if last_acts else token_usage_mod._format_utc_iso(
            datetime.fromtimestamp(meta["mtime"], tz=timezone.utc)
        )

        # Merge per-session daily rollups into global daily rollups.
        session_days: Set[str] = set()
        for m in member_summaries:
            for dkey, dval in (m.get("daily") or {}).items():
                gd = global_daily.setdefault(
                    dkey,
                    {"tokens": 0, "output_tokens": 0, "calls": 0, "sessions": 0, "cost_usd": 0.0, "has_priced": False},
                )
                gd["tokens"] += int(dval.get("tokens") or 0)
                gd["output_tokens"] += int(dval.get("output_tokens") or 0)
                gd["calls"] += int(dval.get("calls") or 0)
                if dval.get("cost_usd") is not None:
                    gd["cost_usd"] += float(dval["cost_usd"])
                    gd["has_priced"] = True
                session_days.add(dkey)
        for dkey in session_days:
            global_daily[dkey]["sessions"] += 1

        if bucket_field is not None:
            session_buckets: Set[str] = set()
            for m in member_summaries:
                for bkey, bval in (m.get(bucket_field) or {}).items():
                    gb = global_buckets.setdefault(
                        bkey,
                        {"tokens": 0, "output_tokens": 0, "calls": 0, "sessions": 0, "cost_usd": 0.0, "has_priced": False},
                    )
                    gb["tokens"] += int(bval.get("tokens") or 0)
                    gb["output_tokens"] += int(bval.get("output_tokens") or 0)
                    gb["calls"] += int(bval.get("calls") or 0)
                    if bval.get("cost_usd") is not None:
                        gb["cost_usd"] += float(bval["cost_usd"])
                        gb["has_priced"] = True
                    session_buckets.add(bkey)
            for bkey in session_buckets:
                global_buckets[bkey]["sessions"] += 1

        primary_model = (
            max(conv_models, key=lambda x: (x.get("total_tokens", 0), x.get("calls", 0)))["model"]
            if conv_models
            else "unknown"
        )
        conv_name = token_usage_mod._resolve_conversation_name(
            app_dir, cid, db_titles_by_root.get(app_dir, {})
        )

        ranked_entries.append(
            {
                "conversation_id": cid,
                "conversation_name": conv_name,
                "first_activity": first_activity,
                "last_activity": last_activity,
                "primary_model": primary_model,
                "models": [m["model"] for m in conv_models],
                "subagent_count": sub_count,
                "combined_totals": conv_totals,
                "estimated_cost_usd": conv_totals["cost_usd"],
                "cache_savings_usd": conv_totals["cache_savings_usd"],
            }
        )

    ranked_entries.sort(
        key=lambda e: _leaderboard_sort_key(e, norm_sort),
        reverse=True,
    )

    top_entries: List[Dict[str, Any]] = []
    for idx, entry in enumerate(ranked_entries[:limit], start=1):
        with_rank = dict(entry)
        with_rank["rank"] = idx
        top_entries.append(with_rank)

    combined_models, combined_totals = token_usage_mod._aggregate_models(all_model_lists)
    activity = _compute_activity_metrics(
        global_daily,
        until_dt.date(),
        granularity=granularity,
        bucket_totals=global_buckets if bucket_field is not None else None,
    )

    return {
        "mode": "leaderboard",
        "window": window_info,
        "sort_by": norm_sort,
        "limit": limit,
        "app_data_dirs": [str(d) for d in app_dirs if _safe_is_dir(d)],
        "include_subagents": include_subagents,
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "cache_stats": {
            "enabled": bool(use_cache and con is not None or (use_cache and (cache_hits > 0 or dirty_writes > 0))),
            "hits": cache_hits,
            "misses": cache_misses,
            "db_path": str(db_path) if use_cache else None,
        },
        "total_sessions": len(ranked_entries),
        "returned_sessions": len(top_entries),
        "estimated_cost_usd": combined_totals["cost_usd"],
        "cache_savings_usd": combined_totals["cache_savings_usd"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "activity": activity,
        "leaderboard": top_entries,
        "quota": resolved_quota,
    }

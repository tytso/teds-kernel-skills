#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Incremental SQLite history index, leaderboard analytics, and unified rollup export for Antigravity.

Zero-dependency Python 3.9+ module (uses stdlib sqlite3) that caches parsed
conversation summaries keyed by (transcript_path, file_size, mtime_ns,
pricing_version) in history_index_v3.sqlite3 so full-history leaderboard scans
and unified rollup exports complete quickly while staying exact for both
unbounded ('all') and bounded time windows.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Set, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import preferences  # noqa: E402
import unified_rollup  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

SCHEMA_VERSION = "3"
VALID_SORT_BY = frozenset({"tokens", "cost", "output", "calls", "cache_savings", "recent"})
VALID_SCOPES = frozenset({"harness", "unified"})
DEFAULT_LEADERBOARD_LIMIT = 10
MAX_LEADERBOARD_LIMIT = 100
MAX_HEATMAP_DAYS = 366
HEATMAP_15M_MAX_HOURS = 24.0
HEATMAP_1H_MAX_HOURS = 168.0   # 7 days
HEATMAP_6H_MAX_HOURS = 840.0   # 35 days
COMMIT_BATCH_SIZE = 50
REFRESH_LOCK_FILENAME = ".index_refresh.lock"


_WINDOW_MODE_DUR_RE = re.compile(r"^(?:bucket:)?(\d+(?:\.\d+)?)(m|h|d)$", re.IGNORECASE)


def _window_mode_fallback_hours(mode: str) -> Optional[float]:
    key = (mode or "").strip().lower()
    if key.startswith("bucket:"):
        key = key[len("bucket:") :].strip()
    if key in ("weekly", "week"):
        return 168.0
    if key in ("daily", "day"):
        return 24.0
    m = _WINDOW_MODE_DUR_RE.match(key)
    if not m:
        return None
    val = float(m.group(1))
    if not math.isfinite(val) or val <= 0:
        return None
    unit = m.group(2).lower()
    if unit == "m":
        return val / 60.0
    if unit == "h":
        return val
    return val * 24.0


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
    raw_max_hours = window_info.get("max_hours")
    raw_hours = window_info.get("hours")
    if isinstance(raw_max_hours, (int, float)) and not isinstance(raw_max_hours, bool) and raw_max_hours > 0:
        span_hours = float(raw_max_hours)
    elif isinstance(raw_hours, (int, float)) and not isinstance(raw_hours, bool) and raw_hours > 0:
        span_hours = float(raw_hours)
    elif since_dt is not None and until_dt is not None:
        diff = (until_dt - since_dt).total_seconds() / 3600.0
        if diff > 0:
            span_hours = diff
    else:
        span_hours = _window_mode_fallback_hours(mode)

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
    """Resolve the schema-v3 SQLite history index database path.

    Stored under a new filename (history_index_v3.sqlite3) so any still-running
    1.5.0 server keeps using history_index.sqlite3 without schema ping-pong.
    """
    del app_dirs  # Never write cache files inside app_data_dir.
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_INDEX_DB")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    return preferences.get_state_dir(env=environ) / "history_index_v3.sqlite3"


def _maybe_chmod_private_dir(target_dir: Path, *, existed_before: bool, env: Optional[Mapping[str, str]] = None) -> None:
    """Restrict permissions to 0700 only for newly created dirs or the plugin's own state_dir."""
    try:
        is_state_dir = os.path.abspath(str(target_dir)) == os.path.abspath(
            str(preferences.get_state_dir(env=env))
        )
    except Exception:
        is_state_dir = False
    if not existed_before or is_state_dir:
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass


@contextlib.contextmanager
def _try_index_refresh_lock(
    db_path: Path,
    *,
    blocking: bool = False,
    timeout: float = 10.0,
    env: Optional[Mapping[str, str]] = None,
) -> Iterator[unified_rollup.LockResult]:
    """Acquire the per-state-dir .index_refresh.lock (non-blocking by default)."""
    if fcntl is None and msvcrt is None:
        yield unified_rollup.LockResult.ACQUIRED
        return
    lock_path = db_path.parent / REFRESH_LOCK_FILENAME
    try:
        parent_existed = lock_path.parent.exists()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        _maybe_chmod_private_dir(lock_path.parent, existed_before=parent_existed, env=env)
        if os.path.lexists(str(lock_path)):
            lst = os.lstat(str(lock_path))
            if unified_rollup._is_reparse_or_symlink(lst):
                yield unified_rollup.LockResult.UNAVAILABLE
                return
        fd = unified_rollup.open_lock_file(lock_path)
    except OSError:
        yield unified_rollup.LockResult.UNAVAILABLE
        return

    acquired = False
    try:
        deadline = time.monotonic() + (max(0.1, timeout) if blocking else 0.0)
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
                break
            except OSError:
                if not blocking or time.monotonic() >= deadline:
                    acquired = False
                    break
                time.sleep(0.05)
        yield unified_rollup.LockResult.ACQUIRED if acquired else unified_rollup.LockResult.BUSY
    finally:
        if acquired:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _ensure_transcript_cache_schema(con: sqlite3.Connection) -> None:
    """Create or migrate transcript_cache to composite PK (transcript_path, pricing_version)."""
    cols = con.execute("PRAGMA table_info(transcript_cache)").fetchall()
    needs_migrate = False
    if cols:
        pk_cols = {str(r[1]): int(r[5]) for r in cols}
        if pk_cols.get("pricing_version", 0) == 0:
            needs_migrate = True
    if needs_migrate:
        con.execute("ALTER TABLE transcript_cache RENAME TO _transcript_cache_old")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS transcript_cache (
            transcript_path TEXT NOT NULL,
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
            quarter_hourly_json TEXT NOT NULL,
            PRIMARY KEY (transcript_path, pricing_version)
        )
        """
    )
    if needs_migrate:
        con.execute("INSERT OR REPLACE INTO transcript_cache SELECT * FROM _transcript_cache_old")
        con.execute("DROP TABLE _transcript_cache_old")
    con.execute(
        "CREATE INDEX IF NOT EXISTS transcript_cache_pricing ON transcript_cache (pricing_version)"
    )


def _open_index_db(
    db_path: Path,
    *,
    read_only: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[sqlite3.Connection]:
    con: Optional[sqlite3.Connection] = None
    try:
        if os.path.lexists(str(db_path)):
            lst = os.lstat(str(db_path))
            if unified_rollup._is_reparse_or_symlink(lst):
                return None
        if read_only:
            if not db_path.is_file():
                return None
            uri = Path(os.path.abspath(str(db_path))).as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            con.execute("PRAGMA query_only = ON")
            con.execute("PRAGMA busy_timeout = 2000")
            row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None or row[0] != SCHEMA_VERSION:
                con.close()
                return None
            return con

        parent_existed = db_path.parent.exists()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        _maybe_chmod_private_dir(db_path.parent, existed_before=parent_existed, env=env)
        con = sqlite3.connect(str(db_path), timeout=5.0)
        con.execute("PRAGMA busy_timeout = 5000")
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
        _ensure_transcript_cache_schema(con)
        con.commit()
        return con
    except (sqlite3.Error, OSError):
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        return None


def _pricing_fingerprint(
    pricing_catalog: Mapping[str, Any],
    pricing_file: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    ver = str(pricing_catalog.get("catalog_version") or "unknown")
    environ = env if env is not None else os.environ
    env_override = environ.get("TOKEN_USAGE_MODEL_PRICING") or ""
    env_channel = environ.get("TOKEN_USAGE_BILLING_CHANNEL") or ""
    host_cat = preferences.get_host_model_catalog_path(env=environ) or ""
    extra_files = [
        f
        for f in (
            host_cat,
            environ.get("TOKEN_USAGE_MODEL_CATALOG") or "",
            environ.get("TOKEN_USAGE_PRICING_FILE") or "",
            pricing_file or "",
        )
        if f
    ]
    is_custom_cat = bool(
        pricing_catalog.get("is_custom_catalog")
        or pricing_catalog.get("is_custom_host_catalog")
        or extra_files
    )
    if not env_override and not env_channel and not is_custom_cat:
        return ver
    h = hashlib.sha256()
    if is_custom_cat or env_override:
        h.update(ver.encode("utf-8", "replace"))
        h.update(b"\x00")
    h.update(env_override.encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(env_channel.encode("utf-8", "replace"))
    for fpath in extra_files:
        h.update(b"\x00")
        h.update(fpath.encode("utf-8", "replace"))
        try:
            st = Path(fpath).expanduser().stat()
            h.update(f"\x00{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
        except OSError:
            pass
    prefix = "custom" if (is_custom_cat or env_override) else ver
    return f"{prefix}|sha256:{h.hexdigest()[:16]}"


def _summarize_steps_for_cache(
    token_usage_mod: Any,
    tx_path: Path,
    cid: str,
    pricing_catalog: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    model_filter: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """Single-pass parse of a transcript into model, daily, hourly, and 15-min rollups.

    Skips speed_telemetry and cost-breakdown event collection (neither is used in
    leaderboards or unified rollups) and preserves full float precision plus
    priced_calls per bucket to avoid rounding drift.
    """
    steps, _malformed = token_usage_mod._read_jsonl_steps(tx_path)
    since_utc = token_usage_mod._utc_now(since) if since is not None else None
    until_utc = token_usage_mod._utc_now(until) if until is not None else None
    default_price_dt = token_usage_mod._utc_now(now)

    model_buckets: Dict[str, Dict[str, Any]] = {}
    model_order: List[str] = []
    first_dt: Optional[datetime] = None
    last_dt: Optional[datetime] = None
    fallback_mtime_dt: Optional[datetime] = None
    fallback_mtime_loaded = False

    daily: Dict[str, Dict[str, Any]] = {}
    hourly: Dict[str, Dict[str, Any]] = {}
    quarter_hourly: Dict[str, Dict[str, Any]] = {}

    for step in steps:
        rec = token_usage_mod._extract_usage_record(step)
        if rec is None:
            continue
        if model_filter is not None and not model_filter(rec["model"]):
            continue
        step_dt = token_usage_mod._parse_iso_timestamp(rec["created_at"])
        if step_dt is None and not fallback_mtime_loaded:
            fallback_mtime_loaded = True
            try:
                fallback_mtime_dt = datetime.fromtimestamp(
                    tx_path.stat().st_mtime, tz=timezone.utc
                )
            except OSError:
                fallback_mtime_dt = None
        effective_dt = step_dt if step_dt is not None else fallback_mtime_dt
        if since_utc is not None and effective_dt is not None and effective_dt < since_utc:
            continue
        if until_utc is not None and effective_dt is not None and effective_dt > until_utc:
            continue

        price_dt = effective_dt if effective_dt is not None else default_price_dt
        rate, _ = token_usage_mod.resolve_model_pricing(
            rec["model"],
            at_dt=price_dt,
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
            step_cost = float(c["cost_usd"])
            rec["priced_calls"] = 1
            rec["unpriced_calls"] = 0
            rec["pricing"] = token_usage_mod._pricing_meta_from_rate(rate)
            rec.update(c)
        else:
            rec["priced_calls"] = 0
            rec["unpriced_calls"] = 1
            rec["pricing"] = None

        model = rec["model"]
        if model not in model_buckets:
            model_buckets[model] = token_usage_mod._new_model_bucket(model, rec["created_at"])
            model_order.append(model)
        token_usage_mod._merge_bucket_values(model_buckets[model], rec)

        if effective_dt is not None:
            if first_dt is None or effective_dt < first_dt:
                first_dt = effective_dt
            if last_dt is None or effective_dt > last_dt:
                last_dt = effective_dt
            day_key = effective_dt.strftime("%Y-%m-%d")
            hour_key = effective_dt.strftime("%Y-%m-%dT%H")
            qh_minute = (effective_dt.minute // 15) * 15
            qh_key = f"{hour_key}:{qh_minute:02d}"

            for rollup_map, bkey in (
                (daily, day_key),
                (hourly, hour_key),
                (quarter_hourly, qh_key),
            ):
                bucket = rollup_map.get(bkey)
                if bucket is None:
                    bucket = {
                        "tokens": 0,
                        "output_tokens": 0,
                        "calls": 0,
                        "priced_calls": 0,
                        "cost_usd": 0.0,
                    }
                    rollup_map[bkey] = bucket
                bucket["tokens"] += rec["total_tokens"]
                bucket["output_tokens"] += rec["output_tokens"]
                bucket["calls"] += 1
                if step_cost is not None:
                    bucket["priced_calls"] += 1
                    bucket["cost_usd"] += step_cost

    def _clean_rollup(raw_map: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for k, v in raw_map.items():
            pc = int(v["priced_calls"])
            out[k] = {
                "tokens": int(v["tokens"]),
                "output_tokens": int(v["output_tokens"]),
                "calls": int(v["calls"]),
                "priced_calls": pc,
                "cost_usd": float(v["cost_usd"]) if pc > 0 else None,
            }
        return out

    models = [token_usage_mod._finalize_model_bucket(model_buckets[m]) for m in model_order]
    totals = token_usage_mod._totals_from_models(models)
    primary_model: Optional[str] = None
    if models:
        best = max(models, key=lambda m: (m.get("total_tokens", 0), m.get("calls", 0)))
        primary_model = best.get("model")

    subagent_refs = token_usage_mod.discover_subagents(tx_path, steps, current_conversation_id=cid)
    subagent_ids = [
        ref["conversation_id"].lower()
        for ref in subagent_refs
        if ref.get("conversation_id")
    ]

    return {
        "conversation_id": cid,
        "first_activity": token_usage_mod._format_utc_iso(first_dt) if first_dt else None,
        "last_activity": token_usage_mod._format_utc_iso(last_dt) if last_dt else None,
        "models": models,
        "totals": totals,
        "primary_model": primary_model,
        "subagent_ids": subagent_ids,
        "daily": _clean_rollup(daily),
        "hourly": _clean_rollup(hourly),
        "quarter_hourly": _clean_rollup(quarter_hourly),
        "qh_loaded": True,
    }


def _load_all_cached_rows(
    con: sqlite3.Connection,
    pricing_fp: str,
    *,
    include_hourly: bool = False,
    include_quarter_hourly: bool = False,
    qh_since_iso: Optional[str] = None,
    qh_until_iso: Optional[str] = None,
) -> Dict[Tuple[str, int, int], Dict[str, Any]]:
    """Load all cached rows for pricing_fp in a single scan (avoiding N+1 queries and 999-param limits)."""
    hourly_expr = "hourly_json" if include_hourly else "'{}'"
    qh_bounded = bool(include_quarter_hourly and qh_since_iso is not None and qh_until_iso is not None)
    if qh_bounded:
        qh_expr = (
            "CASE WHEN (last_activity IS NULL OR last_activity >= ?) "
            "AND (first_activity IS NULL OR first_activity <= ?) "
            "THEN quarter_hourly_json ELSE '{}' END"
        )
        query_params: Tuple[Any, ...] = (qh_since_iso, qh_until_iso, pricing_fp)
    else:
        qh_expr = "quarter_hourly_json" if include_quarter_hourly else "'{}'"
        query_params = (pricing_fp,)
    result: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
    try:
        cur = con.execute(
            f"""
            SELECT transcript_path, file_size, mtime_ns,
                   conversation_id, first_activity, last_activity,
                   calls, input_tokens, cache_read_tokens, cache_creation_tokens,
                   total_input_tokens, output_tokens, thinking_tokens, total_tokens,
                   priced_calls, unpriced_calls, cost_usd, cache_savings_usd,
                   primary_model, subagent_ids_json, models_json, daily_json,
                   {hourly_expr}, {qh_expr}
            FROM transcript_cache
            WHERE pricing_version = ?
            """,
            query_params,
        )
        for row in cur:
            try:
                subagent_ids = json.loads(row[19])
                models = json.loads(row[20])
                daily = json.loads(row[21])
                hourly = json.loads(row[22]) if include_hourly else {}
                quarter_hourly = json.loads(row[23]) if include_quarter_hourly else {}
            except json.JSONDecodeError:
                continue
            totals = {
                "calls": row[6],
                "input_tokens": row[7],
                "cache_read_tokens": row[8],
                "cache_creation_tokens": row[9],
                "total_input_tokens": row[10],
                "output_tokens": row[11],
                "thinking_tokens": row[12],
                "total_tokens": row[13],
                "cache_hit_rate": round((row[8] / (row[7] + row[8])) * 100.0, 1) if (row[7] + row[8]) > 0 else 0.0,
                "model_count": len(models),
                "priced_calls": row[14],
                "unpriced_calls": row[15],
                "unpriced_models": [
                    m["model"] for m in models if int(m.get("unpriced_calls") or 0) > 0 or m.get("cost_usd") is None
                ],
                "pricing_complete": row[15] == 0,
                "cost_usd": row[16],
                "cache_savings_usd": row[17],
            }
            result[(row[0], int(row[1]), int(row[2]))] = {
                "conversation_id": row[3],
                "first_activity": row[4],
                "last_activity": row[5],
                "models": models,
                "totals": totals,
                "primary_model": row[18],
                "subagent_ids": subagent_ids,
                "daily": daily,
                "hourly": hourly,
                "quarter_hourly": quarter_hourly,
                "qh_loaded": include_quarter_hourly,
            }
    except sqlite3.Error:
        return {}
    return result


def _load_cached_watermark_meta(
    con: sqlite3.Connection,
    pricing_fp: str,
) -> Dict[Tuple[str, int, int], Dict[str, Any]]:
    """Lightweight scan for idle export watermark computation (skips models/daily/quarter_hourly JSON)."""
    result: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
    try:
        cur = con.execute(
            """
            SELECT transcript_path, file_size, mtime_ns, conversation_id, subagent_ids_json
            FROM transcript_cache
            WHERE pricing_version = ?
            """,
            (pricing_fp,),
        )
        for row in cur:
            try:
                subagent_ids = json.loads(row[4])
            except json.JSONDecodeError:
                continue
            result[(row[0], int(row[1]), int(row[2]))] = {
                "conversation_id": row[3],
                "subagent_ids": subagent_ids if isinstance(subagent_ids, list) else [],
            }
    except sqlite3.Error:
        return {}
    return result


def _load_cached_qh_only(
    con: sqlite3.Connection,
    pricing_fp: str,
) -> Dict[Tuple[str, int, int], Dict[str, Any]]:
    """Load only quarter_hourly_json for full rollup export when watermark changed."""
    result: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
    try:
        cur = con.execute(
            """
            SELECT transcript_path, file_size, mtime_ns, quarter_hourly_json
            FROM transcript_cache
            WHERE pricing_version = ?
            """,
            (pricing_fp,),
        )
        for row in cur:
            try:
                qh = json.loads(row[3])
            except json.JSONDecodeError:
                continue
            if isinstance(qh, dict):
                result[(row[0], int(row[1]), int(row[2]))] = qh
    except sqlite3.Error:
        return {}
    return result


def _prune_stale_cached_rows(
    con: sqlite3.Connection,
    pricing_fp: str,
    live_paths: Set[str],
) -> int:
    """Remove transcript_cache entries for vanished transcripts (when discovery was clean)."""
    try:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS _live_tx_paths (transcript_path TEXT PRIMARY KEY)")
        con.execute("DELETE FROM _live_tx_paths")
        if live_paths:
            con.executemany(
                "INSERT OR IGNORE INTO _live_tx_paths (transcript_path) VALUES (?)",
                [(p,) for p in live_paths],
            )
            cur = con.execute(
                "DELETE FROM transcript_cache WHERE pricing_version = ? "
                "AND transcript_path NOT IN (SELECT transcript_path FROM _live_tx_paths)",
                (pricing_fp,),
            )
        else:
            cur = con.execute(
                "DELETE FROM transcript_cache WHERE pricing_version = ?",
                (pricing_fp,),
            )
        return max(0, int(cur.rowcount or 0))
    except sqlite3.Error:
        return 0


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
    return (totals["total_tokens"], totals["calls"], last_act, cid)


def _discover_conversations_checked(
    token_usage_mod: Any,
    app_dirs: List[Path],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Path, Dict[str, str]], Dict[str, str], bool, int]:
    """Scan app_dirs for transcripts and metadata.

    Returns (discovered, titles_by_root, db_parents, any_root_accessible, discovery_errors).
    A root is counted accessible only after brain_dir.iterdir() succeeds (or brain_dir does not exist).
    """
    discovered: Dict[str, Dict[str, Any]] = {}
    db_titles_by_root: Dict[Path, Dict[str, str]] = {}
    all_db_parents: Dict[str, str] = {}
    any_root_accessible = False
    discovery_errors = 0

    for root in app_dirs:
        if not _safe_is_dir(root):
            try:
                if os.path.lexists(str(root)):
                    discovery_errors += 1
            except OSError:
                discovery_errors += 1
            continue
        titles, parents = token_usage_mod._load_db_conversation_metadata(root)
        db_titles_by_root[root] = titles
        for child_k, parent_k in parents.items():
            if child_k != parent_k:
                all_db_parents.setdefault(child_k, parent_k)

        brain_dir = root / "brain"
        try:
            brain_lexists = os.path.lexists(str(brain_dir))
        except OSError:
            discovery_errors += 1
            continue
        if not brain_lexists:
            any_root_accessible = True
            continue
        if not _safe_is_dir(brain_dir):
            discovery_errors += 1
            continue
        try:
            brain_resolved = brain_dir.resolve()
            entries = list(brain_dir.iterdir())
        except OSError:
            discovery_errors += 1
            continue
        any_root_accessible = True
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                discovery_errors += 1
                continue
            cid = entry.name
            cid_key = cid.lower()
            if cid_key in discovered:
                continue
            candidate = entry / token_usage_mod.TRANSCRIPT_SUBPATH
            try:
                cand_exists = os.path.lexists(str(candidate))
            except OSError:
                discovery_errors += 1
                continue
            if not cand_exists:
                continue
            try:
                resolved_tx = candidate.resolve()
                if not resolved_tx.is_relative_to(brain_resolved) or not resolved_tx.is_file():
                    continue
                st = resolved_tx.stat()
            except OSError:
                discovery_errors += 1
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
    return discovered, db_titles_by_root, all_db_parents, any_root_accessible, discovery_errors


def _discover_conversations(
    token_usage_mod: Any,
    app_dirs: List[Path],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Path, Dict[str, str]], Dict[str, str], bool]:
    """Scan app_dirs for transcripts and metadata. Returns (discovered, titles_by_root, db_parents, any_root_accessible)."""
    discovered, titles, parents, any_acc, _errs = _discover_conversations_checked(token_usage_mod, app_dirs)
    return discovered, titles, parents, any_acc


def _build_parent_map(
    token_usage_mod: Any,
    discovered: Mapping[str, Any],
    all_db_parents: Mapping[str, str],
    full_summaries: Mapping[str, Mapping[str, Any]],
) -> Dict[str, str]:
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
    return parent_of


def _root_of_factory(parent_of: Mapping[str, str]):
    def _root_of(node: str) -> str:
        cur = node
        seen: Set[str] = {cur}
        while cur in parent_of and parent_of[cur] not in seen:
            cur = parent_of[cur]
            seen.add(cur)
        return cur
    return _root_of


def collect_rollup_rows(
    discovered: Mapping[str, Mapping[str, Any]],
    full_summaries: Mapping[str, Mapping[str, Any]],
    parent_of: Mapping[str, str],
    *,
    since_bucket: Optional[str] = None,
    until_bucket: Optional[str] = None,
) -> List[Tuple[str, str, int, int, int, int, float]]:
    """Roll every discovered conversation's 15-min buckets onto its top-level root conversation."""
    _root_of = _root_of_factory(parent_of)
    agg: Dict[Tuple[str, str], List[Any]] = {}
    for cid_key, summary in full_summaries.items():
        root_key = _root_of(cid_key)
        if root_key not in discovered:
            root_key = cid_key
        qh = summary.get("quarter_hourly") or {}
        for bkey, bval in qh.items():
            if since_bucket is not None and bkey < since_bucket:
                continue
            if until_bucket is not None and bkey > until_bucket:
                continue
            calls = int(bval.get("calls") or 0)
            if calls <= 0:
                continue
            tokens = int(bval.get("tokens") or 0)
            out_tok = int(bval.get("output_tokens") or 0)
            if "priced_calls" in bval:
                priced = int(bval.get("priced_calls") or 0)
            else:
                priced = calls if bval.get("cost_usd") is not None else 0
            cost = float(bval["cost_usd"]) if priced > 0 and bval.get("cost_usd") is not None else 0.0
            k = (bkey, root_key)
            cur = agg.get(k)
            if cur is None:
                agg[k] = [tokens, out_tok, calls, priced, cost]
            else:
                cur[0] += tokens
                cur[1] += out_tok
                cur[2] += calls
                cur[3] += priced
                cur[4] += cost

    rows: List[Tuple[str, str, int, int, int, int, float]] = [
        (bkey, root_key, v[0], v[1], v[2], v[3], v[4])
        for (bkey, root_key), v in agg.items()
    ]
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def _compute_source_watermark(
    discovered: Mapping[str, Mapping[str, Any]],
    parent_of: Mapping[str, str],
    pricing_fp: str,
    plugin_version: str,
    profile_label: str,
    *,
    skipped_cids: Optional[Mapping[str, Tuple[str, int, int]]] = None,
) -> str:
    """Compute a 64-char SHA-256 watermark detecting transcript edits, deletions, relinks, and label/catalog changes."""
    _root_of = _root_of_factory(parent_of)
    h = hashlib.sha256()
    h.update(f"agy\0{plugin_version}\0{pricing_fp}\0{profile_label}\n".encode("utf-8", "replace"))
    skipped = skipped_cids or {}
    for cid_key in sorted(discovered.keys()):
        if cid_key in skipped:
            tx_str, sz, mt = skipped[cid_key]
            h.update(f"skipped\0{cid_key}\0{tx_str}\0{sz}\0{mt}\n".encode("utf-8", "replace"))
            continue
        meta = discovered[cid_key]
        root_key = _root_of(cid_key)
        line = f"{meta['tx_path']}\0{meta['size']}\0{meta['mtime_ns']}\0{root_key}\n"
        h.update(line.encode("utf-8", "replace"))
    return h.hexdigest()


def export_rollup(
    token_usage_mod: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    blocking_lock: bool = True,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Refresh this profile's index cache and atomically publish its Format 1 unified rollup."""
    environ = env if env is not None else os.environ
    now_dt = token_usage_mod._utc_now(now)
    info = unified_rollup.resolve_rollup_dir_info(env=environ)
    base_res: Dict[str, Any] = {
        "status": "skipped",
        "error": None,
        "warning": None,
        "rollup_dir": str(info["path"]) if info["path"] is not None else None,
        "own_source_id": "",
        "xdg_data_home_active": info["xdg_data_home_active"],
        "rollup_dir_env_active": info["rollup_dir_env_active"],
    }

    if unified_rollup.is_unified_disabled_by_env(env=environ):
        base_res["status"] = "disabled"
        return base_res
    if preferences.env_flag("TOKEN_USAGE_CURRENT_SESSION_ONLY", env=environ) or preferences.env_flag(
        "TOKEN_USAGE_DISABLE_LEADERBOARD", env=environ
    ):
        base_res["status"] = "disabled"
        return base_res
    if unified_rollup.export_blocked_by_isolation_env(env=environ):
        base_res["status"] = "skipped_env_isolation"
        return base_res

    prefs = preferences.load_preferences(env=environ)
    if prefs.get("prefs_warning") or not prefs.get("unified_rollup"):
        base_res["status"] = "disabled"
        return base_res

    canonical_root = preferences.get_profile_canonical_root(env=environ)
    if not canonical_root:
        base_res["status"] = "error"
        base_res["error"] = "missing_canonical_root"
        return base_res

    app_dirs = token_usage_mod._target_app_data_dirs(app_data_dir=None, env=environ)
    db_path = get_index_db_path(app_dirs, env=environ)

    # Capture snapshot_seq at scan start (preventing stale scans from overwriting newer ones).
    existing_meta = unified_rollup.read_own_rollup_meta("agy", canonical_root, env=environ)
    prev_seq = int(existing_meta["source_seq"]) if existing_meta else 0
    snapshot_seq = max(time.time_ns(), prev_seq + 1)
    profile_label = str(prefs.get("profile_label") or "")

    rows_eager: Optional[List[Tuple[str, str, int, int, int, int, float]]] = None
    with _try_index_refresh_lock(db_path, blocking=blocking_lock, env=environ) as got_lock:
        if got_lock is unified_rollup.LockResult.UNAVAILABLE:
            base_res["status"] = "error"
            base_res["error"] = "state_dir_not_writable"
            return base_res
        if not got_lock:
            base_res["status"] = "busy"
            return base_res

        pricing_catalog = token_usage_mod.load_pricing_catalog(pricing_file=None, env=environ)
        pricing_fp = _pricing_fingerprint(pricing_catalog, pricing_file=None, env=environ)
        discovered, _titles, all_db_parents, any_root_accessible, discovery_errors = (
            _discover_conversations_checked(token_usage_mod, app_dirs)
        )
        # Never overwrite a valid rollup with partial/zero data if discovery hit an OSError
        # (e.g. unreadable brain/ dir) or roots are absent when an existing rollup had history.
        if discovery_errors > 0 or (
            not any_root_accessible and existing_meta and existing_meta.get("first_activity")
        ):
            base_res["status"] = "skipped_inaccessible_roots"
            return base_res

        con = _open_index_db(db_path, read_only=False, env=environ)
        if con is None:
            base_res["status"] = "error"
            base_res["error"] = "index_db_unavailable"
            return base_res

        lightweight_summaries: Dict[str, Dict[str, Any]] = {}
        newly_parsed_qh: Dict[str, Dict[str, Any]] = {}
        skipped_cids: Dict[str, Tuple[str, int, int]] = {}
        dirty_writes = 0
        try:
            # Lightweight scan skips decoding models/daily/quarter_hourly JSON on idle refreshes.
            cached_meta = _load_cached_watermark_meta(con, pricing_fp)
            for cid_key, meta in discovered.items():
                if deadline is not None and time.monotonic() >= deadline:
                    if dirty_writes > 0:
                        con.commit()
                    base_res["status"] = "budget_exceeded"
                    return base_res
                tx_str = str(meta["tx_path"])
                cached = cached_meta.get((tx_str, meta["size"], meta["mtime_ns"]))
                if cached is not None:
                    lightweight_summaries[cid_key] = cached
                else:
                    try:
                        summary = _summarize_steps_for_cache(
                            token_usage_mod=token_usage_mod,
                            tx_path=meta["tx_path"],
                            cid=meta["cid"],
                            pricing_catalog=pricing_catalog,
                            env=environ,
                            now=now_dt,
                            since=None,
                        )
                    except OSError:
                        if dirty_writes > 0:
                            con.commit()
                        base_res["status"] = "error"
                        base_res["error"] = "transcript_read_failed"
                        return base_res
                    except ValueError:
                        skipped_cids[cid_key] = (tx_str, meta["size"], meta["mtime_ns"])
                        continue
                    _store_cached_row(
                        con, tx_str, str(meta["app_dir"]),
                        meta["size"], meta["mtime_ns"], pricing_fp, summary,
                    )
                    dirty_writes += 1
                    if dirty_writes % COMMIT_BATCH_SIZE == 0:
                        con.commit()
                    lightweight_summaries[cid_key] = {
                        "conversation_id": summary["conversation_id"],
                        "subagent_ids": summary.get("subagent_ids") or [],
                    }
                    newly_parsed_qh[cid_key] = summary.get("quarter_hourly") or {}
            if any_root_accessible and discovery_errors == 0:
                live_paths = {str(m["tx_path"]) for m in discovered.values()}
                if _prune_stale_cached_rows(con, pricing_fp, live_paths) > 0:
                    dirty_writes += 1
            if dirty_writes > 0:
                con.commit()

            parent_of = _build_parent_map(token_usage_mod, discovered, all_db_parents, lightweight_summaries)
            watermark = _compute_source_watermark(
                discovered,
                parent_of,
                pricing_fp,
                preferences.PLUGIN_VERSION,
                profile_label,
                skipped_cids=skipped_cids,
            )

            watermark_matches_existing = bool(
                existing_meta is not None
                and existing_meta.get("source_watermark") == watermark
                and existing_meta.get("profile_label", "") == profile_label
                and existing_meta.get("host_label", "") == ""
            )
            if not watermark_matches_existing:
                qh_map = _load_cached_qh_only(con, pricing_fp)
                full_qh_summaries: Dict[str, Dict[str, Any]] = {}
                for cid_key in lightweight_summaries:
                    if cid_key in newly_parsed_qh:
                        qh = newly_parsed_qh[cid_key]
                    else:
                        meta = discovered[cid_key]
                        qh = qh_map.get((str(meta["tx_path"]), meta["size"], meta["mtime_ns"]), {})
                    full_qh_summaries[cid_key] = {"quarter_hourly": qh}
                rows_eager = collect_rollup_rows(discovered, full_qh_summaries, parent_of)
        except sqlite3.Error:
            base_res["status"] = "error"
            base_res["error"] = "index_commit_failed"
            return base_res
        finally:
            try:
                con.close()
            except sqlite3.Error:
                pass

    def _lazy_rows() -> List[Tuple[str, str, int, int, int, int, float]]:
        if rows_eager is not None:
            return rows_eager
        ro_con = _open_index_db(db_path, read_only=True, env=environ)
        if ro_con is None:
            # An empty list would publish an empty rollup over a good one.
            raise sqlite3.OperationalError("history index is unavailable")
        try:
            qh_map = _load_cached_qh_only(ro_con, pricing_fp)
        finally:
            try:
                ro_con.close()
            except sqlite3.Error:
                pass
        full_qh_summaries: Dict[str, Dict[str, Any]] = {}
        for cid_key in lightweight_summaries:
            if cid_key in newly_parsed_qh:
                qh = newly_parsed_qh[cid_key]
            else:
                meta = discovered[cid_key]
                qh = qh_map.get((str(meta["tx_path"]), meta["size"], meta["mtime_ns"]), {})
            full_qh_summaries[cid_key] = {"quarter_hourly": qh}
        return collect_rollup_rows(discovered, full_qh_summaries, parent_of)

    is_custom_cat = bool(
        pricing_catalog.get("is_custom_catalog")
        or pricing_catalog.get("is_custom_host_catalog")
    )
    pub_catalog_ver = (
        "custom"
        if is_custom_cat
        else str(pricing_catalog.get("catalog_version") or "unknown")
    )

    def _still_enabled() -> bool:
        p = preferences.load_preferences(env=environ)
        return not p.get("prefs_warning") and bool(p.get("unified_rollup"))

    state_dir = preferences.get_state_dir(env=environ)
    result = unified_rollup.write_rollup(
        harness="agy",
        canonical_root=canonical_root,
        plugin_version=preferences.PLUGIN_VERSION,
        pricing_catalog_version=pub_catalog_ver,
        pricing_fingerprint=pricing_fp,
        source_watermark=watermark,
        rows=rows_eager if rows_eager is not None else _lazy_rows,
        profile_label=profile_label,
        env=environ,
        now=now_dt,
        snapshot_seq=snapshot_seq,
        check_enabled=_still_enabled,
        state_dir=state_dir,
    )
    return unified_rollup.retire_old_rollups(result, "agy", canonical_root, state_dir, env=environ)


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
    scope: str = "harness",
    allow_export: bool = False,
    peer_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    meta_cache: Optional[Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]]] = None,
    quota_bucket: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute a historical cross-session leaderboard (and optional Unified rollup) using the SQLite index."""
    del allow_export  # export_rollup() is the sole rollup publication path.
    environ = env if env is not None else os.environ
    now_dt = token_usage_mod._utc_now(now) if now is not None else None
    norm_scope = (scope or "harness").strip().lower()
    if norm_scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope {scope!r}: expected 'harness' or 'unified'.")

    norm_sort = (sort_by or "tokens").strip().lower()
    if norm_sort not in VALID_SORT_BY:
        raise ValueError(
            f"Invalid sort_by {sort_by!r}: expected one of {', '.join(sorted(VALID_SORT_BY))}."
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_LEADERBOARD_LIMIT:
        raise ValueError(
            f"Invalid limit {limit!r}: expected an integer between 1 and {MAX_LEADERBOARD_LIMIT}."
        )

    prefs = preferences.load_preferences(env=environ)
    unified_enabled = bool(prefs.get("unified_rollup"))
    unified_disabled_by_env = bool(prefs.get("unified_rollup_disabled_by_env"))

    norm_quota_bucket: Optional[str] = None
    if quota_bucket is not None:
        if not isinstance(quota_bucket, str) or not quota_bucket.strip():
            raise ValueError("quota_bucket must be a non-empty string.")
        norm_quota_bucket = quota_bucket.strip()

    if norm_scope == "unified":
        if norm_quota_bucket is not None:
            raise ValueError(
                "quota_bucket cannot be used with scope='unified' because each coding harness has its own quota buckets."
            )
        if unified_disabled_by_env:
            raise ValueError("Unified rollup is disabled by TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP.")
        if not unified_enabled:
            cmd = (prefs.get("admin_commands") or {}).get("enable_unified") or "token_usage_admin.py enable-unified"
            raise ValueError(
                "Unified rollup is not enabled for this profile. "
                f"Enable it in Preferences or run: {cmd}"
            )
        if app_data_dir is not None:
            raise ValueError("Unified scope cannot be combined with explicit app_data_dir.")
        if pricing_file is not None:
            raise ValueError("Unified scope cannot be combined with explicit pricing_file.")
        if not include_subagents:
            raise ValueError("Unified scope requires include_subagents=true.")

    effective_spec = window_spec if window_spec is not None else "all"
    if norm_quota_bucket is None:
        token_usage_mod.parse_time_window_spec(effective_spec)
    pricing_catalog = token_usage_mod.load_pricing_catalog(pricing_file=pricing_file, env=environ)
    pricing_fp = _pricing_fingerprint(pricing_catalog, pricing_file=pricing_file, env=environ)

    need_quota = bool(include_quota or norm_quota_bucket is not None)
    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif need_quota and not preferences.is_quota_disabled(env=environ):
        resolved_quota = token_usage_mod.fetch_quota_usage(agy_bin=agy_bin, env=environ, now=now_dt)
    else:
        resolved_quota = None

    model_filter: Optional[Callable[[str], bool]] = None
    if norm_quota_bucket is not None:
        window_info, since_dt, until_dt, chosen_bucket = token_usage_mod.resolve_quota_bucket_window(
            norm_quota_bucket,
            quota_data=resolved_quota,
            now=now_dt,
        )
        model_filter = token_usage_mod.build_quota_bucket_model_filter(
            chosen_bucket, pricing_catalog=pricing_catalog
        )
    else:
        window_info, since_dt, until_dt = token_usage_mod.resolve_time_window(
            effective_spec,
            quota_data=resolved_quota,
            now=now_dt,
            no_quota=(not include_quota and quota_data is None),
        )
    quota_buckets_public: Optional[List[Dict[str, Any]]]
    if norm_scope != "harness":
        quota_buckets_public = []
    elif resolved_quota is None:
        # Distinguish "quota not requested" (None) from "quota requested but disabled" ([]).
        quota_buckets_public = [] if need_quota else None
    else:
        quota_buckets_public = [
            {k: v for k, v in b.items() if k != "group_description"}
            for b in token_usage_mod.extract_quota_buckets(resolved_quota)
        ]
    is_unbounded = window_info.get("mode") == "all"
    since_iso = None if is_unbounded else token_usage_mod._format_utc_iso(since_dt)
    until_iso = token_usage_mod._format_utc_iso(until_dt)
    granularity = _select_heatmap_granularity(window_info, since_dt=since_dt, until_dt=until_dt)
    need_qh = granularity == "15m" or norm_scope == "unified"
    need_hourly = granularity in ("1h", "6h")
    since_bucket = None if is_unbounded else unified_rollup.floor_bucket_15m(since_dt)
    until_bucket = None if is_unbounded else unified_rollup.floor_bucket_15m(until_dt)
    qh_since_iso = f"{since_bucket}:00Z" if (not is_unbounded and since_bucket) else None
    qh_until_iso = (
        f"{until_bucket[:14]}{int(until_bucket[14:16]) + 14:02d}:59Z"
        if (not is_unbounded and until_bucket and len(until_bucket) == 16)
        else None
    )

    app_dirs = token_usage_mod._target_app_data_dirs(app_data_dir=app_data_dir, env=environ)
    discovered, db_titles_by_root, all_db_parents, any_root_accessible, discovery_errors = (
        _discover_conversations_checked(token_usage_mod, app_dirs)
    )

    # Explicit app_data_dir or pricing_file never writes to the profile's persistent index DB.
    allow_persistent_cache = bool(use_cache and app_data_dir is None and pricing_file is None)
    db_path = get_index_db_path(app_dirs, env=environ)

    cache_hits = 0
    cache_misses = 0
    dirty_writes = 0
    index_refresh_pending = False
    cache_used = False

    full_summaries: Dict[str, Dict[str, Any]] = {}
    window_summaries: Dict[str, Dict[str, Any]] = {}

    con: Optional[sqlite3.Connection] = None
    lock_ctx = (
        _try_index_refresh_lock(db_path, blocking=False, env=environ)
        if allow_persistent_cache
        else contextlib.nullcontext(False)
    )
    with lock_ctx as got_lock:
        if allow_persistent_cache:
            if got_lock:
                con = _open_index_db(db_path, read_only=False, env=environ)
                if con is None and db_path.is_file():
                    con = _open_index_db(db_path, read_only=True, env=environ)
                    index_refresh_pending = True
            else:
                # Without a usable lock file there is no refresh to wait for: every
                # transcript missing from the cache is parsed again below.
                index_refresh_pending = got_lock is unified_rollup.LockResult.BUSY
                if db_path.is_file():
                    con = _open_index_db(db_path, read_only=True, env=environ)

        can_write_cache = bool(con is not None and got_lock and not index_refresh_pending)
        cache_used = con is not None

        try:
            cached_map = (
                _load_all_cached_rows(
                    con,
                    pricing_fp,
                    include_hourly=need_hourly,
                    include_quarter_hourly=need_qh,
                    qh_since_iso=qh_since_iso,
                    qh_until_iso=qh_until_iso,
                )
                if con is not None
                else {}
            )

            for cid_key, meta in discovered.items():
                tx_str = str(meta["tx_path"])
                cached = cached_map.get((tx_str, meta["size"], meta["mtime_ns"]))
                if cached is not None and (not need_qh or cached.get("qh_loaded")):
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
                            env=environ,
                            now=now_dt,
                            since=None,
                            until=None,
                        )
                    except (OSError, ValueError):
                        continue
                    if can_write_cache and con is not None:
                        _store_cached_row(
                            con, tx_str, str(meta["app_dir"]),
                            meta["size"], meta["mtime_ns"], pricing_fp, full_summary,
                        )
                        dirty_writes += 1
                        if dirty_writes % COMMIT_BATCH_SIZE == 0:
                            try:
                                con.commit()
                            except sqlite3.Error:
                                pass
                    # Drop unused bucket dicts from RAM after storing in SQLite.
                    if not need_hourly:
                        full_summary["hourly"] = {}
                    if not need_qh:
                        full_summary["quarter_hourly"] = {}

                full_summaries[cid_key] = full_summary

                # Apply window and optional quota-bucket model filter.
                if is_unbounded and model_filter is None:
                    window_summaries[cid_key] = full_summary
                else:
                    last_act = full_summary.get("last_activity")
                    first_act = full_summary.get("first_activity")
                    if not is_unbounded:
                        if last_act is not None and since_iso is not None and last_act < since_iso:
                            continue
                        if first_act is not None and first_act > until_iso:
                            continue
                    all_models_match = True
                    if model_filter is not None:
                        cached_models = [str(m.get("model") or "") for m in (full_summary.get("models") or [])]
                        if not cached_models:
                            continue
                        matched_flags = [model_filter(m) for m in cached_models]
                        if not any(matched_flags):
                            continue
                        all_models_match = all(matched_flags)
                    within_time = is_unbounded or (
                        first_act is not None
                        and last_act is not None
                        and since_iso is not None
                        and first_act >= since_iso
                        and last_act <= until_iso
                    )
                    if within_time and all_models_match:
                        window_summaries[cid_key] = full_summary
                    else:
                        try:
                            win_summary = _summarize_steps_for_cache(
                                token_usage_mod=token_usage_mod,
                                tx_path=meta["tx_path"],
                                cid=meta["cid"],
                                pricing_catalog=pricing_catalog,
                                env=environ,
                                now=now_dt,
                                since=None if is_unbounded else since_dt,
                                until=None if is_unbounded else until_dt,
                                model_filter=model_filter,
                            )
                        except (OSError, ValueError):
                            continue
                        if win_summary["totals"]["calls"] > 0:
                            window_summaries[cid_key] = win_summary

            if can_write_cache and con is not None:
                if any_root_accessible and discovery_errors == 0:
                    live_paths = {str(m["tx_path"]) for m in discovered.values()}
                    if _prune_stale_cached_rows(con, pricing_fp, live_paths) > 0:
                        dirty_writes += 1
                if dirty_writes > 0:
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

    parent_of = _build_parent_map(token_usage_mod, discovered, all_db_parents, full_summaries)
    _root_of = _root_of_factory(parent_of)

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
    bucket_field = "quarter_hourly" if granularity == "15m" else ("hourly" if granularity in ("1h", "6h") else None)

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

    # Lightweight multi-profile hint so UI toggle labels accurately on first render without flicker.
    profile_label = str(prefs.get("profile_label") or "")
    multi_profile_hint = bool(profile_label)
    if not multi_profile_hint and unified_enabled and not unified_disabled_by_env:
        if unified_rollup.count_harness_profiles("agy", env=environ) >= 2:
            multi_profile_hint = True

    report: Dict[str, Any] = {
        "mode": "leaderboard",
        "scope": norm_scope,
        "window": window_info,
        "sort_by": norm_sort,
        "limit": limit,
        "app_data_dirs": [str(d) for d in app_dirs if _safe_is_dir(d)],
        "include_subagents": include_subagents,
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "cache_stats": {
            "enabled": bool(allow_persistent_cache and cache_used),
            "hits": cache_hits,
            "misses": cache_misses,
            "db_path": str(db_path) if allow_persistent_cache else None,
        },
        "index_refresh_pending": index_refresh_pending,
        "unified_rollup_enabled": unified_enabled,
        "unified_rollup_disabled_by_env": unified_disabled_by_env,
        "multi_profile_hint": multi_profile_hint,
        "total_sessions": len(ranked_entries),
        "returned_sessions": len(top_entries),
        "estimated_cost_usd": combined_totals["cost_usd"],
        "cache_savings_usd": combined_totals["cache_savings_usd"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "activity": activity,
        "leaderboard": top_entries,
        "quota": resolved_quota,
        "quota_buckets": quota_buckets_public,
    }

    if norm_scope == "unified":
        canonical_root = preferences.get_profile_canonical_root(env=environ)
        rollup_info = unified_rollup.resolve_rollup_dir_info(env=environ)
        own_meta = (
            unified_rollup.read_own_rollup_meta("agy", canonical_root, env=environ, meta_cache=meta_cache)
            if canonical_root
            else None
        )
        own_source_id = str(own_meta.get("source_id") or "") if own_meta else ""
        if not own_source_id and canonical_root:
            own_source_id = unified_rollup.compute_source_id(
                rollup_info["path"], canonical_root, env=environ, create=False
            )
        own_rows = collect_rollup_rows(
            discovered,
            full_summaries,
            parent_of,
            since_bucket=since_bucket,
            until_bucket=until_bucket,
        )
        own_archive = own_meta.get("archive") if own_meta else None
        all_firsts = [m["first_activity"] for m in full_summaries.values() if m.get("first_activity")]
        all_lasts = [m["last_activity"] for m in full_summaries.values() if m.get("last_activity")]
        if own_meta and own_meta.get("first_activity"):
            all_firsts.append(str(own_meta["first_activity"]))
        if own_meta and own_meta.get("last_activity"):
            all_lasts.append(str(own_meta["last_activity"]))
        live_own = unified_rollup.build_live_source(
            harness="agy",
            source_id=own_source_id,
            plugin_version=preferences.PLUGIN_VERSION,
            rows=own_rows,
            profile_label=profile_label,
            since_bucket=since_bucket,
            until_bucket=until_bucket,
            granularity=granularity,
            now=until_dt,
            archive=own_archive,
            first_activity_override=min(all_firsts) if all_firsts else None,
            last_activity_override=max(all_lasts) if all_lasts else None,
        )
        peers_res = unified_rollup.read_rollups(
            env=environ,
            since_bucket=since_bucket,
            until_bucket=until_bucket,
            exclude_source_ids=unified_rollup.own_source_pairs(
                "agy", canonical_root, preferences.get_state_dir(env=environ), own_source_id, env=environ
            ),
            peer_cache=peer_cache,
            granularity=granularity,
            now=until_dt,
        )
        export_status = {
            "status": "read_only",
            "error": peers_res.get("dir_error"),
            "warning": peers_res.get("warning")
            or unified_rollup.own_rollup_warning(
                "agy", canonical_root, preferences.get_state_dir(env=environ), own_source_id, env=environ
            ),
            "rollup_dir": peers_res.get("rollup_dir"),
            "own_source_id": own_source_id,
            "xdg_data_home_active": peers_res.get("xdg_data_home_active", False),
            "rollup_dir_env_active": peers_res.get("rollup_dir_env_active", False),
        }
        unified_block = unified_rollup.combine(
            [live_own] + list(peers_res.get("sources") or []),
            since_dt=None if is_unbounded else since_dt,
            until_dt=until_dt,
            granularity=granularity,
            now=until_dt,
            window_mode=str(window_info.get("mode") or "all"),
            export_status=export_status,
            read_warning=peers_res.get("warning"),
        )
        report["unified"] = unified_block
        if unified_block["coverage"]["multi_profile"]:
            report["multi_profile_hint"] = True

    return report

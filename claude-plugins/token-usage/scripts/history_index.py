#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Incremental SQLite history index and cross-session leaderboard for Claude Code.

The index stores every counted response of every local session as a priced
row, keyed by the session's transcript signature (size and mtime of the
transcript and of its subagent and background-call files) and a pricing
fingerprint. A warm scan therefore only re-reads sessions that changed.

Keeping rows rather than per-session totals makes two things exact:

* Time windows: rows are filtered by their own timestamps, so a session that
  straddles the window start is counted only for its responses inside it.
* Forked sessions: a fork's transcript repeats the history it inherited. Each
  response (by message ID) is counted once, for the oldest session holding it,
  the same rule `token_usage.analyze_all_conversations` uses.

Rows of sessions whose transcripts Claude Code has since deleted (see
`cleanupPeriodDays`) are kept and flagged `transcript_missing`, so the
all-time leaderboard keeps covering them.
"""

from __future__ import annotations

import hashlib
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
import speed_telemetry  # noqa: E402

SCHEMA_VERSION = "2"
VALID_SORT_BY = frozenset({"tokens", "cost", "output", "calls", "cache_savings", "recent", "speed"})
DEFAULT_LEADERBOARD_LIMIT = 10
MAX_LEADERBOARD_LIMIT = 100
MAX_HEATMAP_DAYS = 366
HEATMAP_15M_MAX_HOURS = 24.0
HEATMAP_1H_MAX_HOURS = 168.0  # 7 days
HEATMAP_6H_MAX_HOURS = 840.0  # 35 days
DB_FILENAME = "history_index.sqlite3"

_SUM_FIELDS: Tuple[str, ...] = (
    "input_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_1h_tokens",
    "total_input_tokens",
    "output_tokens",
    "thinking_tokens",
    "total_tokens",
)
_COST_FIELDS: Tuple[str, ...] = (
    "input_cost_usd",
    "cache_read_cost_usd",
    "cache_write_cost_usd",
    "output_cost_usd",
    "web_search_cost_usd",
    "cost_usd",
    "cache_savings_usd",
)


def get_index_db_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the SQLite index path; never inside a caller-chosen config dir."""
    environ = env if env is not None else os.environ
    explicit = (environ.get("TOKEN_USAGE_INDEX_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    # $CLAUDE_PLUGIN_DATA, else the directory Claude Code uses for this
    # plugin, so CLI runs share the MCP server's index.
    return preferences.get_plugin_data_dir(env=environ) / DB_FILENAME


def _create_schema(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None or row[0] != SCHEMA_VERSION:
        con.execute("DROP TABLE IF EXISTS records")
        con.execute("DROP TABLE IF EXISTS sessions")
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            transcript_path TEXT NOT NULL,
            config_root TEXT NOT NULL,
            signature TEXT NOT NULL,
            pricing_version TEXT NOT NULL,
            created REAL NOT NULL,
            conversation_name TEXT,
            title_source TEXT,
            source TEXT,
            missing INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cols = ", ".join(f"{f} INTEGER NOT NULL" for f in _SUM_FIELDS)
    costs = ", ".join(f"{f} REAL NOT NULL" for f in _COST_FIELDS)
    con.execute(
        f"""
        CREATE TABLE IF NOT EXISTS records (
            session_id TEXT NOT NULL,
            subagent_id TEXT,
            msg_key TEXT NOT NULL,
            model TEXT NOT NULL,
            ts TEXT NOT NULL,
            day TEXT NOT NULL,
            {cols},
            priced INTEGER NOT NULL,
            {costs},
            duration_s REAL,
            dup INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    con.execute("CREATE INDEX IF NOT EXISTS records_session ON records (session_id)")
    con.execute("CREATE INDEX IF NOT EXISTS records_msg ON records (msg_key)")
    con.commit()


def _open_index_db(db_path: Optional[Path]) -> Tuple[sqlite3.Connection, bool]:
    """Open (or create) the on-disk index; fall back to an in-memory one.

    Returns the connection and whether it is persistent.
    """
    if db_path is not None:
        try:
            if not db_path.is_symlink() and not db_path.parent.is_symlink():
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
                _create_schema(con)
                return con, True
        except (sqlite3.Error, OSError):
            pass
    con = sqlite3.connect(":memory:")
    _create_schema(con)
    return con, False


def _pricing_fingerprint(
    pricing_catalog: Mapping[str, Any],
    pricing_file: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Deterministic fingerprint of the pricing inputs (stable across processes)."""
    ver = str(pricing_catalog.get("catalog_version") or "unknown")
    environ = env if env is not None else os.environ
    env_override = environ.get("TOKEN_USAGE_MODEL_PRICING") or ""
    env_channel = environ.get("TOKEN_USAGE_BILLING_CHANNEL") or ""
    files = [
        f
        for f in (
            pricing_file or "",
            environ.get("TOKEN_USAGE_MODEL_CATALOG") or "",
            environ.get("TOKEN_USAGE_PRICING_FILE") or "",
        )
        if f
    ]
    if not env_override and not env_channel and not files:
        return ver
    h = hashlib.sha256()
    h.update(env_override.encode("utf-8"))
    h.update(b"\x00" + env_channel.encode("utf-8"))
    for f in files:
        h.update(b"\x00" + f.encode("utf-8"))
        try:
            st = Path(f).expanduser().stat()
            h.update(f"\x00{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
        except OSError:
            pass
    return f"{ver}|sha256:{h.hexdigest()[:16]}"


def _session_signature(tu: Any, tx_path: Path) -> str:
    """Signature of a session's transcript plus its subagent / background files."""
    h = hashlib.sha256()
    sub_dir = tu._session_dir(tx_path)
    files = [tx_path] + sorted(tu._glob_files(sub_dir, "**/*.jsonl*")) + sorted(
        tu._glob_files(sub_dir, "**/*.meta.json")
    )
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        h.update(f"{p}\x00{st.st_size}\x00{st.st_mtime_ns}\x01".encode("utf-8", "replace"))
    return h.hexdigest()


def _created_time(path: Path) -> float:
    try:
        st = path.stat()
    except OSError:
        return 0.0
    return float(getattr(st, "st_birthtime", st.st_mtime))


def _discover_sessions(tu: Any, config_dirs: List[Path]) -> Dict[str, Dict[str, Any]]:
    """Find session transcripts; a session that moved keeps its freshest copy."""
    found: Dict[str, Dict[str, Any]] = {}
    for root in config_dirs:
        projects_root = root / "projects"
        for path in tu._glob_files(projects_root, "*/*.jsonl"):
            if not tu._is_session_file(path):
                continue
            resolved = tu._resolve_within(path, projects_root)
            if resolved is None or not resolved.is_file():
                continue
            mtime = tu._mtime(resolved)
            sid = resolved.stem
            known = found.get(sid)
            if known is None or mtime > known["mtime"]:
                found[sid] = {"path": resolved, "root": root, "mtime": mtime}
    return found


def _iso_second(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _index_session(
    con: sqlite3.Connection,
    tu: Any,
    session_id: str,
    meta: Mapping[str, Any],
    signature: str,
    pricing_fp: str,
    pricing_catalog: Mapping[str, Any],
    created: float,
    env: Optional[Mapping[str, str]],
    now: Optional[datetime],
) -> bool:
    """(Re)parse one session and replace its rows. Returns False if unreadable."""
    try:
        report = tu._analyze_session(
            Path(meta["path"]),
            session_id,
            include_subagents=True,
            seen=set(),
            pricing_catalog=pricing_catalog,
            env=env,
            now=now,
            keep_records=True,
        )
    except (OSError, ValueError):
        return False

    rows = []
    for rec in report.get("records") or []:
        when = rec.get("when")
        if not isinstance(when, datetime):
            continue
        priced = 1 if int(rec.get("priced_calls") or 0) > 0 else 0
        costs = []
        for f in _COST_FIELDS:
            val = rec.get(f)
            ok = priced and isinstance(val, (int, float)) and not isinstance(val, bool)
            costs.append(float(val) if ok and math.isfinite(float(val)) else 0.0)
        rows.append(
            (
                session_id,
                rec.get("subagent_id"),
                str(rec["keys"][0]) if rec.get("keys") else f"{session_id}:{len(rows)}",
                str(rec.get("model") or "unknown"),
                _iso_second(when),
                when.astimezone(timezone.utc).strftime("%Y-%m-%d"),
                *(int(rec.get(f) or 0) for f in _SUM_FIELDS),
                priced,
                *costs,
                speed_telemetry.record_duration_seconds(rec),
            )
        )

    placeholders = ", ".join("?" for _ in range(6 + len(_SUM_FIELDS) + 1 + len(_COST_FIELDS) + 1))
    columns = ", ".join(
        ["session_id", "subagent_id", "msg_key", "model", "ts", "day", *_SUM_FIELDS, "priced", *_COST_FIELDS, "duration_s"]
    )
    con.execute("DELETE FROM records WHERE session_id = ?", (session_id,))
    con.executemany(f"INSERT INTO records ({columns}) VALUES ({placeholders})", rows)
    raw_name = report.get("conversation_name_raw") if "conversation_name_raw" in report else report.get("conversation_name")
    con.execute(
        """
        INSERT INTO sessions (session_id, transcript_path, config_root, signature,
                              pricing_version, created, conversation_name, title_source, source, missing)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        ON CONFLICT(session_id) DO UPDATE SET
            transcript_path = excluded.transcript_path,
            config_root = excluded.config_root,
            signature = excluded.signature,
            pricing_version = excluded.pricing_version,
            conversation_name = excluded.conversation_name,
            title_source = excluded.title_source,
            source = excluded.source,
            missing = 0
        """,
        (
            session_id,
            str(meta["path"]),
            str(meta["root"]),
            signature,
            pricing_fp,
            created,
            raw_name,
            report.get("conversation_name_source"),
            report.get("source"),
        ),
    )
    return True


def _mark_duplicates(con: sqlite3.Connection) -> None:
    """Flag every response already held by an older session (fork history)."""
    con.execute("UPDATE records SET dup = 0")
    con.execute(
        """
        UPDATE records SET dup = 1
        WHERE EXISTS (
            SELECT 1 FROM records r2
            JOIN sessions s2 ON s2.session_id = r2.session_id
            JOIN sessions s1 ON s1.session_id = records.session_id
            WHERE r2.msg_key = records.msg_key
              AND (s2.created < s1.created
                   OR (s2.created = s1.created AND s2.session_id < s1.session_id))
        )
        """
    )


def refresh_index(
    con: sqlite3.Connection,
    tu: Any,
    config_dirs: List[Path],
    pricing_catalog: Mapping[str, Any],
    pricing_fp: str,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """Bring the index up to date with the transcripts on disk."""
    discovered = _discover_sessions(tu, config_dirs)
    known = {
        row[0]: {"signature": row[1], "pricing": row[2], "created": row[3], "missing": row[4]}
        for row in con.execute(
            "SELECT session_id, signature, pricing_version, created, missing FROM sessions"
        )
    }
    hits = misses = 0
    changed = False
    for session_id, meta in discovered.items():
        signature = _session_signature(tu, meta["path"])
        prior = known.get(session_id)
        if (
            prior is not None
            and prior["signature"] == signature
            and prior["pricing"] == pricing_fp
            and not prior["missing"]
        ):
            hits += 1
            continue
        misses += 1
        created = prior["created"] if prior is not None else _created_time(meta["path"])
        if _index_session(
            con, tu, session_id, meta, signature, pricing_fp, pricing_catalog, created, env, now
        ):
            changed = True

    # Keep rows of sessions whose transcript is gone, flagged as missing.
    scanned_roots = [str(d) for d in config_dirs if d.is_dir()]
    if scanned_roots:
        in_roots = ", ".join("?" for _ in scanned_roots)
        for session_id in set(known) - set(discovered):
            con.execute(
                "UPDATE sessions SET missing = 1 "
                f"WHERE session_id = ? AND missing = 0 AND config_root IN ({in_roots})",
                (session_id, *scanned_roots),
            )
    if changed:
        _mark_duplicates(con)
    con.commit()
    return {"hits": hits, "misses": misses}


def _select_heatmap_granularity(
    window_info: Mapping[str, Any],
    since_dt: Optional[datetime] = None,
    until_dt: Optional[datetime] = None,
) -> str:
    """Choose the heatmap bucket size ('15m', '1h', '6h' or '1d') for a window."""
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
    if span_hours is None:
        span_hours = {"5h": 5.0, "weekly": 168.0}.get(mode)
    if span_hours is None:
        return "1d"
    if span_hours <= HEATMAP_15M_MAX_HOURS:
        return "15m"
    if span_hours <= HEATMAP_1H_MAX_HOURS:
        return "1h"
    if span_hours <= HEATMAP_6H_MAX_HOURS:
        return "6h"
    return "1d"


def _format_bucket_iso(bkey: str, granularity: str) -> Optional[str]:
    """Turn a UTC bucket key ('YYYY-MM-DDTHH' or 'YYYY-MM-DDTHH:MM') into UTC ISO."""
    fmt = "%Y-%m-%dT%H:%M" if granularity == "15m" else "%Y-%m-%dT%H"
    if granularity not in ("15m", "1h", "6h"):
        return None
    try:
        dt = datetime.strptime(bkey, fmt)
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:00Z")


def _compute_activity_metrics(
    daily_totals: Mapping[str, Mapping[str, Any]],
    today_utc: date,
    granularity: str = "1d",
    bucket_totals: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    bucket_series: List[Dict[str, Any]] = []
    if bucket_totals and granularity in ("15m", "1h", "6h"):
        for bkey in sorted(bucket_totals):
            start = _format_bucket_iso(bkey, granularity)
            if start is None:
                continue
            bval = bucket_totals[bkey]
            bucket_series.append(
                {
                    "start": start,
                    "tokens": int(bval["tokens"]),
                    "output_tokens": int(bval["output_tokens"]),
                    "calls": int(bval["calls"]),
                    "sessions": int(bval["sessions"]),
                    "cost_usd": round(float(bval["cost_usd"]), 6) if bval.get("has_priced") else None,
                }
            )

    series: List[Dict[str, Any]] = []
    peak_entry: Optional[Dict[str, Any]] = None
    parsed_dates: List[date] = []
    for dstr in sorted(daily_totals):
        val = daily_totals[dstr]
        try:
            parsed_dates.append(date.fromisoformat(dstr))
        except ValueError:
            continue
        entry = {
            "date": dstr,
            "tokens": int(val["tokens"]),
            "output_tokens": int(val["output_tokens"]),
            "calls": int(val["calls"]),
            "sessions": int(val["sessions"]),
            "cost_usd": round(float(val["cost_usd"]), 6) if val.get("has_priced") else None,
        }
        series.append(entry)
        if peak_entry is None or (entry["tokens"], entry["date"]) > (peak_entry["tokens"], peak_entry["date"]):
            peak_entry = entry

    longest = run = 0
    prev: Optional[date] = None
    for d in parsed_dates:
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        longest = max(longest, run)
        prev = d
    date_set = set(parsed_dates)
    current = 0
    cursor = today_utc if today_utc in date_set else today_utc - timedelta(days=1)
    while cursor in date_set:
        current += 1
        cursor -= timedelta(days=1)

    return {
        "active_days": len(series),
        "current_streak_days": current,
        "longest_streak_days": longest,
        "peak_day": peak_entry,
        "daily_series": series[-MAX_HEATMAP_DAYS:],
        "granularity": granularity,
        "bucket_series": bucket_series,
    }


def _leaderboard_sort_key(entry: Mapping[str, Any], sort_by: str) -> Tuple[Any, ...]:
    totals = entry["combined_totals"]
    last_act = entry.get("last_activity") or ""
    cid = entry.get("conversation_id") or ""

    def _num(val: Any) -> float:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return float(val)
        return -1.0

    if sort_by == "cost":
        return (_num(totals.get("cost_usd")), totals["total_tokens"], last_act, cid)
    if sort_by == "output":
        return (totals["output_tokens"], totals["total_tokens"], last_act, cid)
    if sort_by == "calls":
        return (totals["calls"], totals["total_tokens"], last_act, cid)
    if sort_by == "cache_savings":
        return (_num(totals.get("cache_savings_usd")), totals["cache_read_tokens"], last_act, cid)
    if sort_by == "recent":
        return (last_act, totals["total_tokens"], cid)
    if sort_by == "speed":
        return (_num(entry.get("avg_tps")), totals["output_tokens"], last_act, cid)
    return (totals["total_tokens"], totals["calls"], last_act, cid)


def _model_rows_to_models(tu: Any, rows: List[Tuple[Any, ...]]) -> List[Dict[str, Any]]:
    """Turn (model, calls, sums..., priced, costs..., first, last) rows into model buckets."""
    models: List[Dict[str, Any]] = []
    for row in rows:
        model, calls = row[0], int(row[1])
        idx = 2
        bucket = tu._new_model_bucket(model, None)
        bucket["calls"] = calls
        for f in _SUM_FIELDS:
            bucket[f] = int(row[idx] or 0)
            idx += 1
        priced = int(row[idx] or 0)
        idx += 1
        bucket["priced_calls"] = priced
        bucket["unpriced_calls"] = calls - priced
        for f in _COST_FIELDS:
            bucket[f] = float(row[idx] or 0.0)
            idx += 1
        bucket["first_seen"], bucket["last_seen"] = row[idx], row[idx + 1]
        bucket["cache_hit_rate"] = tu._cache_hit_rate(bucket["input_tokens"], bucket["cache_read_tokens"])
        models.append(tu._finalize_model_bucket(bucket))
    models.sort(key=lambda m: (-m["total_tokens"], m["model"]))
    return models


def analyze_leaderboard(
    tu: Any,
    window_spec: Optional[str] = "all",
    sort_by: str = "tokens",
    limit: int = DEFAULT_LEADERBOARD_LIMIT,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = False,
    quota_data: Optional[Dict[str, Any]] = None,
    claude_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    pricing_file: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Rank local sessions in a time window using the incremental index."""
    norm_sort = (sort_by or "tokens").strip().lower()
    if norm_sort not in VALID_SORT_BY:
        raise ValueError(
            f"Invalid sort_by {sort_by!r}: expected one of {', '.join(sorted(VALID_SORT_BY))}."
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LEADERBOARD_LIMIT:
        raise ValueError(
            f"Invalid limit {limit!r}: expected an integer between 1 and {MAX_LEADERBOARD_LIMIT}."
        )
    effective_spec = window_spec if window_spec is not None else "all"
    tu.parse_time_window_spec(effective_spec)
    pricing_catalog = tu.load_pricing_catalog(pricing_file=pricing_file, env=env)
    pricing_fp = _pricing_fingerprint(pricing_catalog, pricing_file=pricing_file, env=env)

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota:
        resolved_quota = tu.fetch_quota_usage(claude_bin=claude_bin, env=env, now=now)
    else:
        resolved_quota = None
    window_info, since_dt, until_dt = tu.resolve_time_window(
        effective_spec,
        quota_data=resolved_quota,
        now=now,
        no_quota=(not include_quota and quota_data is None),
    )
    since_iso = "" if window_info.get("mode") == "all" else _iso_second(since_dt)
    granularity = _select_heatmap_granularity(window_info, since_dt=since_dt, until_dt=until_dt)

    config_dirs = tu._config_dirs(app_data_dir=app_data_dir, env=env)
    db_path = get_index_db_path(env=env) if use_cache else None
    con, persistent = _open_index_db(db_path)
    try:
        stats = refresh_index(con, tu, config_dirs, pricing_catalog, pricing_fp, env=env, now=now)
        roots = [str(d) for d in config_dirs]
        root_clause = "s.config_root IN (%s)" % ", ".join("?" for _ in roots) if roots else "0"
        sub_clause = "" if include_subagents else " AND r.subagent_id IS NULL"
        where = f"r.dup = 0 AND r.ts >= ? AND {root_clause}{sub_clause}"
        params: Tuple[Any, ...] = (since_iso, *roots)
        sums = ", ".join(f"SUM(r.{f})" for f in _SUM_FIELDS)
        cost_sums = ", ".join(f"SUM(r.{f})" for f in _COST_FIELDS)
        frm = "FROM records r JOIN sessions s ON s.session_id = r.session_id"

        per_session: Dict[str, List[Tuple[Any, ...]]] = {}
        for row in con.execute(
            f"SELECT r.session_id, r.model, COUNT(*), {sums}, SUM(r.priced), {cost_sums}, "
            f"MIN(r.ts), MAX(r.ts) {frm} WHERE {where} GROUP BY r.session_id, r.model",
            params,
        ):
            per_session.setdefault(row[0], []).append(row[1:])

        prompt_titles_enabled = bool(preferences.load_preferences(env=env).get("prompt_titles", True))
        session_meta: Dict[str, Dict[str, Any]] = {}
        for row in con.execute(
            f"SELECT r.session_id, s.conversation_name, s.title_source, s.source, s.missing, "
            f"COUNT(DISTINCT r.subagent_id), "
            f"SUM(CASE WHEN r.duration_s IS NOT NULL THEN r.output_tokens ELSE 0 END), "
            f"SUM(r.duration_s) {frm} WHERE {where} GROUP BY r.session_id",
            params,
        ):
            timed_out, timed_dur = int(row[6] or 0), float(row[7] or 0.0)
            conv_name = row[1]
            if not prompt_titles_enabled and row[2] == "prompt":
                conv_name = ""
            session_meta[row[0]] = {
                "conversation_name": conv_name,
                "source": row[3],
                "transcript_missing": bool(row[4]),
                "subagent_count": int(row[5] or 0),
                "avg_tps": round(timed_out / timed_dur, 1) if timed_dur > 0 else None,
            }

        daily: Dict[str, Dict[str, Any]] = {}
        for row in con.execute(
            f"SELECT r.day, SUM(r.total_tokens), SUM(r.output_tokens), COUNT(*), "
            f"SUM(CASE WHEN r.priced = 1 THEN r.cost_usd ELSE 0 END), SUM(r.priced), "
            f"COUNT(DISTINCT r.session_id) {frm} WHERE {where} GROUP BY r.day",
            params,
        ):
            daily[row[0]] = {
                "tokens": int(row[1] or 0),
                "output_tokens": int(row[2] or 0),
                "calls": int(row[3] or 0),
                "cost_usd": float(row[4] or 0.0),
                "has_priced": int(row[5] or 0) > 0,
                "sessions": int(row[6] or 0),
            }

        buckets: Dict[str, Dict[str, Any]] = {}
        if granularity != "1d":
            if granularity == "15m":
                key_expr = (
                    "substr(r.ts, 1, 14) || "
                    "printf('%02d', (CAST(substr(r.ts, 15, 2) AS INTEGER) / 15) * 15)"
                )
            else:
                key_expr = "substr(r.ts, 1, 13)"
            for row in con.execute(
                f"SELECT {key_expr} AS bkey, SUM(r.total_tokens), SUM(r.output_tokens), COUNT(*), "
                f"SUM(CASE WHEN r.priced = 1 THEN r.cost_usd ELSE 0 END), SUM(r.priced), "
                f"COUNT(DISTINCT r.session_id) {frm} WHERE {where} GROUP BY bkey",
                params,
            ):
                buckets[row[0]] = {
                    "tokens": int(row[1] or 0),
                    "output_tokens": int(row[2] or 0),
                    "calls": int(row[3] or 0),
                    "cost_usd": float(row[4] or 0.0),
                    "has_priced": int(row[5] or 0) > 0,
                    "sessions": int(row[6] or 0),
                }
    finally:
        con.close()

    entries: List[Dict[str, Any]] = []
    all_models: List[List[Dict[str, Any]]] = []
    for session_id, rows in per_session.items():
        models = _model_rows_to_models(tu, rows)
        totals = tu._totals_from_models(models)
        if totals["calls"] <= 0:
            continue
        all_models.append(models)
        meta = session_meta.get(session_id, {})
        primary = max(models, key=lambda m: (m["total_tokens"], m["calls"]))["model"]
        firsts = [m["first_seen"] for m in models if m.get("first_seen")]
        lasts = [m["last_seen"] for m in models if m.get("last_seen")]
        entries.append(
            {
                "conversation_id": session_id,
                "conversation_name": meta.get("conversation_name") or "",
                "source": meta.get("source") or "unknown",
                "first_activity": min(firsts) if firsts else None,
                "last_activity": max(lasts) if lasts else None,
                "primary_model": primary,
                "models": [m["model"] for m in models],
                "subagent_count": meta.get("subagent_count", 0),
                "avg_tps": meta.get("avg_tps"),
                "transcript_missing": meta.get("transcript_missing", False),
                "combined_models": models,
                "combined_totals": totals,
                "estimated_cost_usd": totals["cost_usd"],
                "cache_savings_usd": totals["cache_savings_usd"],
            }
        )

    entries.sort(key=lambda e: _leaderboard_sort_key(e, norm_sort), reverse=True)
    top = [dict(e, rank=i) for i, e in enumerate(entries[:limit], start=1)]
    combined_models, combined_totals = tu._aggregate_models(all_models)
    return {
        "mode": "leaderboard",
        "window": window_info,
        "sort_by": norm_sort,
        "limit": limit,
        "app_data_dirs": [str(d) for d in config_dirs if d.is_dir()],
        "include_subagents": include_subagents,
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "cache_stats": {
            "enabled": persistent,
            "hits": stats["hits"],
            "misses": stats["misses"],
            "db_path": str(db_path) if persistent else None,
        },
        "total_sessions": len(entries),
        "returned_sessions": len(top),
        "estimated_cost_usd": combined_totals["cost_usd"],
        "cache_savings_usd": combined_totals["cache_savings_usd"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "activity": _compute_activity_metrics(
            daily, until_dt.date(), granularity=granularity, bucket_totals=buckets
        ),
        "leaderboard": top,
        "quota": resolved_quota,
    }

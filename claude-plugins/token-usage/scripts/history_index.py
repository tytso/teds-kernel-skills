#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Incremental SQLite history index, cross-session leaderboard, and unified rollup for Claude Code.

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
import json
import math
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import preferences  # noqa: E402
import speed_telemetry  # noqa: E402
import unified_rollup  # noqa: E402

SCHEMA_VERSION = "2"
VALID_SORT_BY = frozenset({"tokens", "cost", "output", "calls", "cache_savings", "recent", "speed"})
VALID_SCOPES = frozenset({"harness", "unified"})
DEFAULT_LEADERBOARD_LIMIT = 10
MAX_LEADERBOARD_LIMIT = 100
MAX_HEATMAP_DAYS = 366
HEATMAP_15M_MAX_HOURS = 24.0
HEATMAP_1H_MAX_HOURS = 168.0  # 7 days
HEATMAP_6H_MAX_HOURS = 840.0  # 35 days
DB_FILENAME = "history_index.sqlite3"
INDEX_LOCK_FILENAME = ".index_refresh.lock"
COMMIT_BATCH_SESSIONS = 50
COMMIT_BATCH_RECORDS = 10_000
SQLITE_BUSY_TIMEOUT_MS = 5000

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

_BUCKET_15M_EXPR = (
    "substr(r.ts, 1, 14) || "
    "printf('%02d', (CAST(substr(r.ts, 15, 2) AS INTEGER) / 15) * 15)"
)


def get_index_db_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the SQLite index path; never inside a caller-chosen config dir."""
    environ = env if env is not None else os.environ
    explicit = (environ.get("TOKEN_USAGE_INDEX_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return preferences.get_plugin_data_dir(env=environ) / DB_FILENAME


def _maybe_chmod_private_dir(
    target_dir: Path,
    *,
    existed_before: bool,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Restrict permissions to 0700 only for newly created dirs or the plugin's own data dir."""
    try:
        is_state_dir = os.path.abspath(str(target_dir)) == os.path.abspath(
            str(preferences.get_plugin_data_dir(env=env))
        )
    except Exception:
        is_state_dir = False
    if not existed_before or is_state_dir:
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass


def _is_sqlite_busy_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_sqlite_corrupt_error(exc: BaseException) -> bool:
    """Return whether SQLite reported a damaged database file, as opposed to an I/O or space error."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    if isinstance(code, int):
        return (code & 0xFF) in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    msg = str(exc).lower()
    return (
        "database disk image is malformed" in msg
        or "file is not a database" in msg
        or "malformed database schema" in msg
    )


def _index_may_hold_history(db_path: Path) -> bool:
    """Return whether an index file exists that may hold rows, even if it can't be opened.

    A symlink doesn't count: the plugin refuses to open one, so it never wrote there.
    """
    try:
        st = os.lstat(str(db_path))
        return st.st_size > 0 and not unified_rollup._is_reparse_or_symlink(st)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def _quarantine_corrupt_index_db(db_path: Path) -> bool:
    """Move aside a corrupt on-disk SQLite index so it can be cleanly rebuilt.

    Call this only for _is_sqlite_corrupt_error(). The index is the only record
    of sessions whose transcripts have been deleted, so a full disk, an I/O
    error or a read-only file system must never cost the user the file. For the
    same reason, a file that can't be renamed is left alone, never deleted.
    """
    try:
        if not os.path.lexists(str(db_path)):
            return False
        lst = os.lstat(str(db_path))
        if unified_rollup._is_reparse_or_symlink(lst):
            return False
    except OSError:
        return False
    stamp = int(time.time())
    moved = False
    for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        try:
            if not os.path.lexists(str(p)):
                continue
            st = os.lstat(str(p))
            if unified_rollup._is_reparse_or_symlink(st):
                continue
            corrupt_dst = p.with_name(f"{p.name}.corrupt.{stamp}")
            os.replace(str(p), str(corrupt_dst))
            if p == db_path:
                moved = True
        except OSError:
            if p == db_path:
                return False
            continue
    return moved


@contextmanager
def _try_index_refresh_lock(
    db_path: Optional[Path],
    *,
    blocking: bool = False,
    wait_seconds: float = 0.0,
    timeout: float = 10.0,
    env: Optional[Mapping[str, str]] = None,
) -> Iterator[unified_rollup.LockResult]:
    """Acquire `.index_refresh.lock` alongside db_path; yields the unified_rollup.LockResult."""
    if db_path is None:
        yield unified_rollup.LockResult.ACQUIRED
        return
    lock_path = db_path.parent / INDEX_LOCK_FILENAME
    try:
        parent_existed = db_path.parent.exists()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        _maybe_chmod_private_dir(db_path.parent, existed_before=parent_existed, env=env)
        if os.path.lexists(str(lock_path)):
            lst = os.lstat(str(lock_path))
            if unified_rollup._is_reparse_or_symlink(lst):
                yield unified_rollup.LockResult.UNAVAILABLE
                return
    except OSError:
        yield unified_rollup.LockResult.UNAVAILABLE
        return

    fd: Optional[int] = None
    try:
        fd = unified_rollup.open_lock_file(lock_path)
    except OSError:
        yield unified_rollup.LockResult.UNAVAILABLE
        return

    locked = False
    try:
        max_wait = max(wait_seconds, timeout) if blocking else max(0.0, wait_seconds)
        deadline = time.monotonic() + max_wait
        while True:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            elif msvcrt is not None:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            else:
                locked = True
                break
        yield unified_rollup.LockResult.ACQUIRED if locked else unified_rollup.LockResult.BUSY
    finally:
        if locked:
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


def _ensure_meta_counters(con: sqlite3.Connection) -> Tuple[str, int]:
    """Ensure index_incarnation and index_generation exist in meta and return them."""
    row_inc = con.execute("SELECT value FROM meta WHERE key = 'index_incarnation'").fetchone()
    if row_inc and isinstance(row_inc[0], str) and row_inc[0].strip():
        inc = row_inc[0].strip()
    else:
        inc = uuid.uuid4().hex
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('index_incarnation', ?)", (inc,))
    row_gen = con.execute("SELECT value FROM meta WHERE key = 'index_generation'").fetchone()
    try:
        gen = int(row_gen[0]) if row_gen else 0
    except (TypeError, ValueError):
        gen = 0
    if row_gen is None:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('index_generation', ?)", (str(gen),))
    return inc, gen


def _bump_index_generation(con: sqlite3.Connection) -> int:
    """Increment index_generation inside the caller's active SQLite transaction."""
    _inc, gen = _ensure_meta_counters(con)
    new_gen = gen + 1
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('index_generation', ?)", (str(new_gen),))
    return new_gen


def _read_meta_counters_ro(con: sqlite3.Connection) -> Tuple[str, int]:
    try:
        row_inc = con.execute("SELECT value FROM meta WHERE key = 'index_incarnation'").fetchone()
        row_gen = con.execute("SELECT value FROM meta WHERE key = 'index_generation'").fetchone()
        inc = str(row_inc[0]) if row_inc else "0"
        gen = int(row_gen[0]) if row_gen else 0
        return inc, gen
    except (sqlite3.Error, TypeError, ValueError):
        return "0", 0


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
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('index_incarnation', ?)",
            (uuid.uuid4().hex,),
        )
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('index_generation', '0')"
        )
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('scoped_dup_repaired', '1')"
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
    _ensure_meta_counters(con)
    con.commit()


def _open_index_db_readonly(db_path: Path) -> Optional[sqlite3.Connection]:
    """Open an existing on-disk SQLite index strictly read-only (zero WAL/DDL writes)."""
    con: Optional[sqlite3.Connection] = None
    try:
        if not os.path.lexists(str(db_path)):
            return None
        lst = os.lstat(str(db_path))
        if unified_rollup._is_reparse_or_symlink(lst) or not db_path.is_file():
            return None
        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        con.execute("PRAGMA query_only = ON")
        con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        # Verify expected schema exists before serving snapshot.
        row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            con.close()
            return None
        return con
    except (sqlite3.Error, OSError):
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        return None


def _db_has_populated_sessions(db_path: Path) -> bool:
    """Return True if an existing on-disk index has at least one indexed session row."""
    ro = _open_index_db_readonly(db_path)
    if ro is None:
        return False
    try:
        return ro.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        try:
            ro.close()
        except sqlite3.Error:
            pass


def _open_index_db_rw(
    db_path: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    allow_quarantine: bool = False,
) -> Tuple[Optional[sqlite3.Connection], Optional[Exception]]:
    """Open or create the persistent on-disk index RW. Returns (con, error); one of them is None."""
    symlink_error = PermissionError("the index file or its directory is a symbolic link")
    last_error: Optional[Exception] = None
    for attempt in range(2 if allow_quarantine else 1):
        con: Optional[sqlite3.Connection] = None
        try:
            if os.path.lexists(str(db_path)):
                if unified_rollup._is_reparse_or_symlink(os.lstat(str(db_path))):
                    return None, symlink_error
            if os.path.lexists(str(db_path.parent)):
                if unified_rollup._is_reparse_or_symlink(os.lstat(str(db_path.parent))):
                    return None, symlink_error
            parent_existed = db_path.parent.exists()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _maybe_chmod_private_dir(db_path.parent, existed_before=parent_existed, env=env)
            con = sqlite3.connect(str(db_path), timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
            con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                try:
                    if p.exists() and not p.is_symlink():
                        os.chmod(p, 0o600)
                except OSError:
                    pass
            _create_schema(con)
            return con, None
        except sqlite3.Error as exc:
            last_error = exc
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            if allow_quarantine and attempt == 0 and _is_sqlite_corrupt_error(exc):
                if _quarantine_corrupt_index_db(db_path):
                    continue
            return None, exc
        except OSError as exc:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            return None, exc
    return None, last_error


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
    host_cat = preferences.get_host_model_catalog_path(env=environ) or ""
    files = [
        f
        for f in (
            host_cat,
            pricing_file or "",
            environ.get("TOKEN_USAGE_MODEL_CATALOG") or "",
            environ.get("TOKEN_USAGE_PRICING_FILE") or "",
        )
        if f
    ]
    is_custom_cat = bool(
        pricing_catalog.get("is_custom_catalog")
        or pricing_catalog.get("is_custom_host_catalog")
        or files
    )
    if not env_override and not env_channel and not is_custom_cat:
        return ver
    h = hashlib.sha256()
    if is_custom_cat or env_override:
        h.update(ver.encode("utf-8", "replace"))
        h.update(b"\x00")
    h.update(env_override.encode("utf-8", "replace"))
    h.update(b"\x00" + env_channel.encode("utf-8", "replace"))
    for f in files:
        h.update(b"\x00" + f.encode("utf-8", "replace"))
        try:
            st = Path(f).expanduser().stat()
            h.update(f"\x00{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
        except OSError:
            pass
    prefix = "custom" if (is_custom_cat or env_override) else ver
    return f"{prefix}|sha256:{h.hexdigest()[:16]}"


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


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_second(dt: datetime) -> str:
    return _as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    *,
    allow_prompt_titles: bool = True,
) -> Tuple[bool, Set[str], int]:
    """(Re)parse one session and replace its rows. Returns (ok, touched_msg_keys, inserted_count)."""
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
            allow_prompt_titles=allow_prompt_titles,
        )
    except (OSError, ValueError):
        return False, set(), 0

    touched_keys: Set[str] = {
        row[0]
        for row in con.execute("SELECT DISTINCT msg_key FROM records WHERE session_id = ?", (session_id,))
    }
    rows = []
    for rec in report.get("records") or []:
        when = rec.get("when")
        if not isinstance(when, datetime):
            continue
        when_utc = _as_utc(when)
        priced = 1 if int(rec.get("priced_calls") or 0) > 0 else 0
        costs = []
        for f in _COST_FIELDS:
            val = rec.get(f)
            ok = priced and isinstance(val, (int, float)) and not isinstance(val, bool)
            costs.append(float(val) if ok and math.isfinite(float(val)) else 0.0)
        msg_key = str(rec["keys"][0]) if rec.get("keys") else f"{session_id}:{len(rows)}"
        touched_keys.add(msg_key)
        rows.append(
            (
                session_id,
                rec.get("subagent_id"),
                msg_key,
                str(rec.get("model") or "unknown"),
                when_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                when_utc.strftime("%Y-%m-%d"),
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
    return True, touched_keys, len(rows)


def _mark_duplicates(
    con: sqlite3.Connection,
    roots: Optional[Sequence[str]] = None,
    changed_keys: Optional[Set[str]] = None,
) -> None:
    """Flag responses already held by an older session, permanently scoped to `roots`."""
    if roots is None:
        # Backward-compat fallback when invoked directly with 1 arg: infer distinct roots in DB.
        distinct_roots = [r[0] for r in con.execute("SELECT DISTINCT config_root FROM sessions") if r[0]]
        if not distinct_roots:
            return
        roots = distinct_roots
    root_list = sorted({str(r) for r in roots if r})
    if not root_list:
        return

    # Use a TEMP table so arbitrarily many dynamic roots never hit SQLITE_MAX_VARIABLE_NUMBER.
    con.execute("CREATE TEMP TABLE IF NOT EXISTS _scope_roots (config_root TEXT PRIMARY KEY)")
    con.execute("DELETE FROM _scope_roots")
    con.executemany(
        "INSERT OR IGNORE INTO _scope_roots (config_root) VALUES (?)",
        [(r,) for r in root_list],
    )

    if changed_keys is not None:
        key_list = sorted(changed_keys)
        if not key_list:
            return
        chunk_size = 400
        for i in range(0, len(key_list), chunk_size):
            chunk = key_list[i : i + chunk_size]
            in_keys = ", ".join("?" for _ in chunk)
            con.execute(
                f"UPDATE records SET dup = 0 "
                f"WHERE dup != 0 AND msg_key IN ({in_keys}) "
                f"AND session_id IN (SELECT session_id FROM sessions WHERE config_root IN (SELECT config_root FROM _scope_roots))",
                tuple(chunk),
            )
            con.execute(
                f"""
                UPDATE records SET dup = 1
                WHERE msg_key IN ({in_keys})
                  AND session_id IN (SELECT session_id FROM sessions WHERE config_root IN (SELECT config_root FROM _scope_roots))
                  AND EXISTS (
                      SELECT 1 FROM records r2
                      JOIN sessions s2 ON s2.session_id = r2.session_id
                      JOIN sessions s1 ON s1.session_id = records.session_id
                      WHERE r2.msg_key = records.msg_key
                        AND s1.config_root IN (SELECT config_root FROM _scope_roots)
                        AND s2.config_root IN (SELECT config_root FROM _scope_roots)
                        AND (s2.created < s1.created
                             OR (s2.created = s1.created AND s2.session_id < s1.session_id))
                  )
                """,
                tuple(chunk),
            )
        return

    # Full scoped pass for `roots` (only touches rows whose dup flag changes).
    con.execute(
        "UPDATE records SET dup = 0 "
        "WHERE dup != 0 "
        "AND session_id IN (SELECT session_id FROM sessions WHERE config_root IN (SELECT config_root FROM _scope_roots))"
    )
    con.execute(
        """
        UPDATE records SET dup = 1
        WHERE session_id IN (SELECT session_id FROM sessions WHERE config_root IN (SELECT config_root FROM _scope_roots))
          AND EXISTS (
              SELECT 1 FROM records r2
              JOIN sessions s2 ON s2.session_id = r2.session_id
              JOIN sessions s1 ON s1.session_id = records.session_id
              WHERE r2.msg_key = records.msg_key
                AND s1.config_root IN (SELECT config_root FROM _scope_roots)
                AND s2.config_root IN (SELECT config_root FROM _scope_roots)
                AND (s2.created < s1.created
                     OR (s2.created = s1.created AND s2.session_id < s1.session_id))
          )
        """
    )


def _maybe_run_one_time_scoped_dup_repair(con: sqlite3.Connection, roots: Sequence[str]) -> bool:
    """Repair legacy unscoped dup flags once on upgraded v2 DBs without dropping missing=1 rows."""
    row = con.execute("SELECT value FROM meta WHERE key = 'scoped_dup_repaired'").fetchone()
    if row and row[0] == "1":
        return False
    if roots:
        _mark_duplicates(con, roots=roots, changed_keys=None)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('scoped_dup_repaired', '1')")
    return True


def _collect_churned_root_keys(
    con: sqlite3.Connection,
    roots_all: Sequence[str],
) -> Tuple[bool, Optional[Set[str]], str]:
    """Detect added/removed config roots (e.g. dynamic Cowork roots) and return affected msg_keys."""
    cur_roots = sorted({str(r) for r in roots_all if r})
    cur_json = json.dumps(cur_roots, separators=(",", ":"))
    row = con.execute("SELECT value FROM meta WHERE key = 'last_dedup_roots'").fetchone()
    if row is None:
        return True, None, cur_json
    try:
        prev_raw = json.loads(row[0])
        if not isinstance(prev_raw, list) or not all(isinstance(x, str) for x in prev_raw):
            return True, None, cur_json
    except json.JSONDecodeError:
        return True, None, cur_json
    prev_set = set(prev_raw)
    cur_set = set(cur_roots)
    if prev_set == cur_set:
        return False, set(), cur_json
    churned = sorted(prev_set ^ cur_set)
    keys: Set[str] = set()
    if churned:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS _churn_roots (config_root TEXT PRIMARY KEY)")
        con.execute("DELETE FROM _churn_roots")
        con.executemany(
            "INSERT OR IGNORE INTO _churn_roots (config_root) VALUES (?)",
            [(r,) for r in churned],
        )
        for krow in con.execute(
            "SELECT DISTINCT r.msg_key FROM records r "
            "JOIN sessions s ON s.session_id = r.session_id "
            "WHERE s.config_root IN (SELECT config_root FROM _churn_roots)"
        ):
            keys.add(str(krow[0]))
    return True, keys, cur_json


def refresh_index(
    con: sqlite3.Connection,
    tu: Any,
    config_dirs: List[Path],
    pricing_catalog: Mapping[str, Any],
    pricing_fp: str,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    *,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Bring the index up to date with the transcripts on disk using batched commits."""
    discovered = _discover_sessions(tu, config_dirs)
    known = {
        row[0]: {"signature": row[1], "pricing": row[2], "created": row[3], "missing": row[4]}
        for row in con.execute(
            "SELECT session_id, signature, pricing_version, created, missing FROM sessions"
        )
    }
    roots_all = [str(d) for d in config_dirs]
    hits = misses = 0
    changed = False
    touched_keys: Set[str] = set()
    pending_sessions = 0
    pending_records = 0

    repaired = _maybe_run_one_time_scoped_dup_repair(con, roots_all)
    if repaired:
        changed = True

    roots_changed, churned_keys, cur_roots_json = _collect_churned_root_keys(con, roots_all)
    full_dup_needed = False
    if roots_changed:
        changed = True
        if churned_keys is None:
            full_dup_needed = True
        else:
            touched_keys.update(churned_keys)

    budget_exceeded = False
    for session_id, meta in discovered.items():
        if deadline is not None and time.monotonic() >= deadline:
            budget_exceeded = True
            break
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
        ok, keys, n_rows = _index_session(
            con,
            tu,
            session_id,
            meta,
            signature,
            pricing_fp,
            pricing_catalog,
            created,
            env,
            now,
            allow_prompt_titles=True,
        )
        if ok:
            changed = True
            touched_keys.update(keys)
            pending_sessions += 1
            pending_records += n_rows
            if pending_sessions >= COMMIT_BATCH_SESSIONS or pending_records >= COMMIT_BATCH_RECORDS:
                if full_dup_needed:
                    _mark_duplicates(con, roots=roots_all, changed_keys=None)
                    full_dup_needed = False
                else:
                    _mark_duplicates(con, roots=roots_all, changed_keys=touched_keys)
                _bump_index_generation(con)
                con.commit()
                touched_keys.clear()
                pending_sessions = 0
                pending_records = 0

    # Keep rows of sessions whose transcript is gone, flagged as missing.
    marked_missing = False
    if not budget_exceeded:
        scanned_roots = [str(d) for d in config_dirs if d.is_dir()]
        if scanned_roots:
            con.execute("CREATE TEMP TABLE IF NOT EXISTS _scanned_roots (config_root TEXT PRIMARY KEY)")
            con.execute("DELETE FROM _scanned_roots")
            con.executemany(
                "INSERT OR IGNORE INTO _scanned_roots (config_root) VALUES (?)",
                [(r,) for r in set(scanned_roots)],
            )
            for session_id in set(known) - set(discovered):
                cur = con.execute(
                    "UPDATE sessions SET missing = 1 "
                    "WHERE session_id = ? AND missing = 0 "
                    "AND config_root IN (SELECT config_root FROM _scanned_roots)",
                    (session_id,),
                )
                if cur.rowcount > 0:
                    marked_missing = True
    if full_dup_needed:
        _mark_duplicates(con, roots=roots_all, changed_keys=None)
    elif touched_keys:
        _mark_duplicates(con, roots=roots_all, changed_keys=touched_keys)
    if roots_changed and not budget_exceeded:
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_dedup_roots', ?)",
            (cur_roots_json,),
        )
    if changed or marked_missing:
        _bump_index_generation(con)
    con.commit()
    return {"hits": hits, "misses": misses, "budget_exceeded": budget_exceeded}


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
    """Choose the heatmap bucket size ('15m', '1h', '6h' or '1d') for a window."""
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
    if span_hours is None:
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


def _rollup_effective_priced_sql() -> str:
    """SQLite expression for unified rollup export: retain missing=1 costs across bundled catalog bumps
    by comparing only the post-'|sha256:' override digest, while dropping stale custom-override costs."""
    return (
        "CASE WHEN s.missing = 1 AND instr(s.pricing_version, '|sha256:') > 0 "
        "AND substr(s.pricing_version, instr(s.pricing_version, '|sha256:') + 8) != ? "
        "THEN 0 ELSE r.priced END"
    )


def _pricing_fp_digest(pricing_fp: str) -> str:
    if "|sha256:" in pricing_fp:
        return pricing_fp.split("|sha256:", 1)[1]
    return ""


def _bucket_end_iso(bucket_15m: str) -> str:
    """Convert a 15-min bucket key 'YYYY-MM-DDTHH:MM' to its inclusive UTC end second."""
    if len(bucket_15m) == 16:
        try:
            end_min = int(bucket_15m[14:16]) + 14
            return f"{bucket_15m[:14]}{end_min:02d}:59Z"
        except ValueError:
            pass
    return f"{bucket_15m}:59Z"


def _query_all_history_bounds(
    con: sqlite3.Connection,
    roots: Sequence[str],
) -> Tuple[Optional[str], Optional[str]]:
    root_list = [str(r) for r in roots if r]
    if not root_list:
        return None, None
    in_roots = ", ".join("?" for _ in root_list)
    row = con.execute(
        f"SELECT MIN(r.ts), MAX(r.ts) "
        f"FROM records r JOIN sessions s ON s.session_id = r.session_id "
        f"WHERE r.dup = 0 AND s.config_root IN ({in_roots})",
        tuple(root_list),
    ).fetchone()
    if not row:
        return None, None
    return (str(row[0]) if row[0] else None), (str(row[1]) if row[1] else None)


def collect_rollup_rows(
    con: sqlite3.Connection,
    roots: Sequence[str],
    pricing_fp: str,
    *,
    since_bucket: Optional[str] = None,
    until_bucket: Optional[str] = None,
) -> List[Tuple[str, str, int, int, int, int, float]]:
    """Collect (bucket_15m, session_id, total_tokens, output_tokens, calls, priced_calls, cost_usd) rows."""
    root_list = [str(r) for r in roots if r]
    if not root_list:
        return []
    in_roots = ", ".join("?" for _ in root_list)
    eff_p = _rollup_effective_priced_sql()
    cur_digest = _pricing_fp_digest(pricing_fp)
    where_parts = ["r.dup = 0", f"s.config_root IN ({in_roots})"]
    params: List[Any] = [cur_digest, cur_digest, *root_list]
    if since_bucket is not None:
        where_parts.append("r.ts >= ?")
        params.append(f"{since_bucket}:00Z")
    if until_bucket is not None:
        where_parts.append("r.ts <= ?")
        params.append(_bucket_end_iso(until_bucket))
    where_sql = " AND ".join(where_parts)
    query = (
        f"SELECT {_BUCKET_15M_EXPR} AS bkey, r.session_id, "
        f"SUM(r.total_tokens), SUM(r.output_tokens), COUNT(*), "
        f"SUM({eff_p}), SUM(CASE WHEN ({eff_p}) = 1 THEN r.cost_usd ELSE 0.0 END) "
        f"FROM records r JOIN sessions s ON s.session_id = r.session_id "
        f"WHERE {where_sql} "
        f"GROUP BY bkey, r.session_id ORDER BY bkey, r.session_id"
    )
    rows: List[Tuple[str, str, int, int, int, int, float]] = []
    for row in con.execute(query, tuple(params)):
        bkey = row[0]
        if not isinstance(bkey, str) or len(bkey) != 16:
            continue
        calls = int(row[4] or 0)
        if calls <= 0:
            continue
        priced = int(row[5] or 0)
        cost = float(row[6] or 0.0) if priced > 0 else 0.0
        rows.append((bkey, str(row[1]), int(row[2] or 0), int(row[3] or 0), calls, priced, cost))
    return rows


def _compute_source_watermark(
    con: sqlite3.Connection,
    roots: Sequence[str],
    pricing_fp: str,
    plugin_version: str,
    profile_label: str,
) -> str:
    """Compute a 64-char SHA-256 watermark from index incarnation/generation and scoped aggregates."""
    inc, gen = _read_meta_counters_ro(con)
    sorted_roots = sorted(str(r) for r in roots if r)
    cnt = total_tok = 0
    max_ts = ""
    if sorted_roots:
        in_roots = ", ".join("?" for _ in sorted_roots)
        row = con.execute(
            f"SELECT COUNT(*), COALESCE(SUM(r.total_tokens), 0), COALESCE(MAX(r.ts), '') "
            f"FROM records r JOIN sessions s ON s.session_id = r.session_id "
            f"WHERE r.dup = 0 AND s.config_root IN ({in_roots})",
            tuple(sorted_roots),
        ).fetchone()
        if row:
            cnt = int(row[0] or 0)
            total_tok = int(row[1] or 0)
            max_ts = str(row[2] or "")
    h = hashlib.sha256()
    h.update(
        f"claude\0{inc}\0{gen}\0{cnt}\0{total_tok}\0{max_ts}\0"
        f"{pricing_fp}\0{plugin_version}\0{profile_label}\n".encode("utf-8", "replace")
    )
    for r in sorted_roots:
        h.update(f"{r}\n".encode("utf-8", "replace"))
    return h.hexdigest()


def _refresh_persistent_index(
    db_path: Path,
    refresh: Callable[[sqlite3.Connection], Dict[str, Any]],
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[sqlite3.Connection], Dict[str, Any], Optional[Exception]]:
    """Open the on-disk index and refresh it, rebuilding it once if it is corrupt.

    Returns (con, stats, None), or (None, {}, error) with the index left in place.
    The caller holds the refresh lock.
    """
    error: Optional[Exception] = None
    for may_rebuild in (True, False):
        con, error = _open_index_db_rw(db_path, env=env, allow_quarantine=may_rebuild)
        if con is None:
            break
        try:
            return con, refresh(con), None
        except sqlite3.Error as exc:
            error = exc
            try:
                con.close()
            except sqlite3.Error:
                pass
            if not (may_rebuild and _is_sqlite_corrupt_error(exc) and _quarantine_corrupt_index_db(db_path)):
                break
    return None, {}, error


def export_rollup(
    tu: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    blocking_lock: bool = True,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Refresh this profile's SQLite index and atomically publish its Format 1 unified rollup."""
    environ = env if env is not None else os.environ
    now_dt = tu._utc_now(now)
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
    if preferences.explicit_plugin_data_blocks_rollup(env=environ):
        base_res["status"] = "skipped_env_isolation"
        base_res["warning"] = preferences.EXPLICIT_PLUGIN_DATA_ROLLUP_NOTE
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

    config_dirs = tu._config_dirs(app_data_dir=None, env=environ)
    db_path = get_index_db_path(env=environ)

    existing_meta = unified_rollup.read_own_rollup_meta("claude", canonical_root, env=environ)
    prev_seq = int(existing_meta["source_seq"]) if existing_meta else 0
    snapshot_seq = max(time.time_ns(), prev_seq + 1)
    profile_label = str(prefs.get("profile_label") or "")

    rows_eager: Optional[List[Tuple[str, str, int, int, int, int, float]]] = None
    roots: List[str] = []
    with _try_index_refresh_lock(db_path, blocking=blocking_lock, env=environ) as got_lock:
        if got_lock is unified_rollup.LockResult.UNAVAILABLE:
            base_res["status"] = "error"
            base_res["error"] = "state_dir_not_writable"
            return base_res
        if not got_lock:
            base_res["status"] = "busy"
            return base_res

        any_root_accessible = any(d.is_dir() for d in config_dirs)
        if not any_root_accessible and existing_meta and existing_meta.get("first_activity"):
            base_res["status"] = "skipped_inaccessible_roots"
            return base_res

        pricing_catalog = tu.load_pricing_catalog(pricing_file=None, env=environ)
        pricing_fp = _pricing_fingerprint(pricing_catalog, pricing_file=None, env=environ)
        con, open_error = _open_index_db_rw(db_path, env=environ, allow_quarantine=True)
        if con is None:
            busy = open_error is not None and _is_sqlite_busy_error(open_error)
            base_res["status"] = "busy" if busy else "error"
            if not busy:
                base_res["error"] = "index_db_unavailable"
            return base_res

        try:
            ref_stats = refresh_index(
                con,
                tu,
                config_dirs,
                pricing_catalog,
                pricing_fp,
                env=environ,
                now=now_dt,
                deadline=deadline,
            )
            if ref_stats.get("budget_exceeded"):
                base_res["status"] = "budget_exceeded"
                return base_res
            roots = [str(d) for d in config_dirs]
            watermark = _compute_source_watermark(
                con, roots, pricing_fp, preferences.PLUGIN_VERSION, profile_label
            )
            watermark_matches_existing = bool(
                existing_meta is not None
                and existing_meta.get("source_watermark") == watermark
                and existing_meta.get("profile_label", "") == profile_label
                and existing_meta.get("host_label", "") == ""
            )
            if not watermark_matches_existing:
                rows_eager = collect_rollup_rows(con, roots, pricing_fp)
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
        ro_con = _open_index_db_readonly(db_path)
        if ro_con is None:
            # An empty list would publish an empty rollup over a good one.
            raise sqlite3.OperationalError("history index is unavailable")
        try:
            return collect_rollup_rows(ro_con, roots, pricing_fp)
        finally:
            try:
                ro_con.close()
            except sqlite3.Error:
                pass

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
        harness="claude",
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
    return unified_rollup.retire_old_rollups(result, "claude", canonical_root, state_dir, env=environ)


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
    scope: str = "harness",
    allow_export: bool = False,
    peer_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    meta_cache: Optional[Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]]] = None,
    quota_bucket: Optional[str] = None,
) -> Dict[str, Any]:
    """Rank local sessions (and optional Unified rollup) in a time window using the incremental index."""
    del allow_export  # export_rollup() is the sole rollup publication path.
    environ = env if env is not None else os.environ
    now_dt = tu._utc_now(now) if now is not None else None
    norm_scope = (scope or "harness").strip().lower()
    if norm_scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope {scope!r}: expected 'harness' or 'unified'.")

    norm_sort = (sort_by or "tokens").strip().lower()
    if norm_sort not in VALID_SORT_BY:
        raise ValueError(
            f"Invalid sort_by {sort_by!r}: expected one of {', '.join(sorted(VALID_SORT_BY))}."
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LEADERBOARD_LIMIT:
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
            raise ValueError("scope='unified' cannot be combined with an explicit app_data_dir override.")
        if pricing_file is not None:
            raise ValueError("scope='unified' cannot be combined with an explicit pricing_file override.")
        if not include_subagents:
            raise ValueError("scope='unified' cannot be combined with include_subagents=false.")

    effective_spec = window_spec if window_spec is not None else "all"
    if norm_quota_bucket is None:
        tu.parse_time_window_spec(effective_spec)
    pricing_catalog = tu.load_pricing_catalog(pricing_file=pricing_file, env=environ)
    pricing_fp = _pricing_fingerprint(pricing_catalog, pricing_file=pricing_file, env=environ)

    need_quota = bool(include_quota or norm_quota_bucket is not None)
    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif need_quota:
        resolved_quota = tu.fetch_quota_usage(claude_bin=claude_bin, env=environ, now=now_dt)
    else:
        resolved_quota = None
    model_filter = None
    if norm_quota_bucket is not None:
        window_info, since_dt, until_dt, chosen_bucket = tu.resolve_quota_bucket_window(
            norm_quota_bucket,
            quota_data=resolved_quota,
            now=now_dt,
        )
        model_filter = tu.build_quota_bucket_model_filter(
            chosen_bucket, pricing_catalog=pricing_catalog
        )
    else:
        window_info, since_dt, until_dt = tu.resolve_time_window(
            effective_spec,
            quota_data=resolved_quota,
            now=now_dt,
            no_quota=(not include_quota and quota_data is None),
        )
    quota_buckets_public: Optional[List[Dict[str, Any]]]
    if norm_scope != "harness":
        quota_buckets_public = []
    elif resolved_quota is None:
        quota_buckets_public = None
    else:
        quota_buckets_public = tu.extract_quota_buckets(resolved_quota)
    window_mode = str(window_info.get("mode") or "all").strip().lower()
    is_bounded = window_mode != "all"
    since_iso = _iso_second(since_dt) if is_bounded and since_dt is not None else ""
    until_iso = _iso_second(until_dt) if is_bounded and until_dt is not None else ""
    granularity = _select_heatmap_granularity(window_info, since_dt=since_dt, until_dt=until_dt)
    since_bucket = (
        unified_rollup.floor_bucket_15m(since_dt) if is_bounded and since_dt is not None else None
    )
    until_bucket = (
        unified_rollup.floor_bucket_15m(until_dt) if is_bounded and until_dt is not None else None
    )

    config_dirs = tu._config_dirs(app_data_dir=app_data_dir, env=environ)
    # Route explicit app_data_dir or pricing_file to :memory: so the profile index is never polluted.
    use_persistent = bool(use_cache and app_data_dir is None and pricing_file is None)
    db_path = get_index_db_path(env=environ) if use_persistent else None

    index_refresh_pending = False
    index_refresh_error: Optional[str] = None
    stats: Dict[str, Any] = {"hits": 0, "misses": 0}
    persistent = False
    con: Optional[sqlite3.Connection] = None

    def _refresh(target: sqlite3.Connection) -> Dict[str, Any]:
        return refresh_index(target, tu, config_dirs, pricing_catalog, pricing_fp, env=environ, now=now_dt)

    if db_path is not None:
        refresh_exc: Optional[Exception] = None
        wait_s = 0.0 if _db_has_populated_sessions(db_path) else 2.5
        with _try_index_refresh_lock(db_path, blocking=False, wait_seconds=wait_s, env=environ) as got_lock:
            if got_lock:
                con, fresh_stats, refresh_exc = _refresh_persistent_index(db_path, _refresh, env=environ)
                if con is not None:
                    stats = fresh_stats
                    persistent = True
        busy = got_lock is unified_rollup.LockResult.BUSY or (
            refresh_exc is not None and _is_sqlite_busy_error(refresh_exc)
        )
        if con is None and (busy or _index_may_hold_history(db_path)):
            # Serve the last committed snapshot. Never rebuild in memory here: that
            # would silently leave out sessions whose transcripts have been deleted.
            if not busy:
                index_refresh_error = str(refresh_exc) if refresh_exc else "its directory is not writable"
            con = _open_index_db_readonly(db_path)
            if con is None:
                if busy:
                    raise sqlite3.OperationalError("History index is temporarily locked; retry shortly.")
                raise sqlite3.OperationalError(
                    f"History index {db_path} can't be opened or updated: {index_refresh_error}"
                )
            persistent = True
            index_refresh_pending = True

    if con is None:
        # No index on disk to be inconsistent with (or caching was not requested).
        con = sqlite3.connect(":memory:")
        _create_schema(con)
        stats = _refresh(con)

    own_rollup_rows: List[Tuple[str, str, int, int, int, int, float]] = []
    all_hist_first: Optional[str] = None
    all_hist_last: Optional[str] = None
    in_read_tx = False
    try:
        # Hold a single WAL read snapshot across all local SELECTs and collect_rollup_rows().
        try:
            con.execute("BEGIN")
            in_read_tx = True
        except sqlite3.Error:
            in_read_tx = False

        roots = [str(d) for d in config_dirs]
        root_clause = "s.config_root IN (%s)" % ", ".join("?" for _ in roots) if roots else "0"
        sub_clause = "" if include_subagents else " AND r.subagent_id IS NULL"
        time_clause = "r.ts >= ? AND r.ts <= ?" if is_bounded else "r.ts >= ?"
        where = f"r.dup = 0 AND {time_clause} AND {root_clause}{sub_clause}"
        base_params: Tuple[Any, ...] = (since_iso, until_iso, *roots) if is_bounded else (since_iso, *roots)
        sums = ", ".join(f"SUM(r.{f})" for f in _SUM_FIELDS)
        cost_sums = ", ".join(
            f"SUM(CASE WHEN r.priced = 1 THEN r.{f} ELSE 0.0 END)" for f in _COST_FIELDS
        )
        frm = "FROM records r JOIN sessions s ON s.session_id = r.session_id"

        if model_filter is not None:
            matched_models = [
                row[0]
                for row in con.execute(f"SELECT DISTINCT r.model {frm} WHERE {where}", base_params)
                if model_filter(str(row[0] or ""))
            ]
            if matched_models:
                where = f"{where} AND r.model IN ({', '.join('?' for _ in matched_models)})"
                base_params = (*base_params, *matched_models)
            else:
                where = "0"
                base_params = ()

        per_session: Dict[str, List[Tuple[Any, ...]]] = {}
        for row in con.execute(
            f"SELECT r.session_id, r.model, COUNT(*), {sums}, SUM(r.priced), {cost_sums}, "
            f"MIN(r.ts), MAX(r.ts) {frm} WHERE {where} GROUP BY r.session_id, r.model",
            base_params,
        ):
            per_session.setdefault(row[0], []).append(row[1:])

        prompt_titles_enabled = bool(prefs.get("prompt_titles", True))
        session_meta: Dict[str, Dict[str, Any]] = {}
        for row in con.execute(
            f"SELECT r.session_id, s.conversation_name, s.title_source, s.source, s.missing, "
            f"COUNT(DISTINCT r.subagent_id), "
            f"SUM(CASE WHEN r.duration_s IS NOT NULL THEN r.output_tokens ELSE 0 END), "
            f"SUM(r.duration_s) {frm} WHERE {where} GROUP BY r.session_id",
            base_params,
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
            base_params,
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
            key_expr = _BUCKET_15M_EXPR if granularity == "15m" else "substr(r.ts, 1, 13)"
            for row in con.execute(
                f"SELECT {key_expr} AS bkey, SUM(r.total_tokens), SUM(r.output_tokens), COUNT(*), "
                f"SUM(CASE WHEN r.priced = 1 THEN r.cost_usd ELSE 0 END), SUM(r.priced), "
                f"COUNT(DISTINCT r.session_id) {frm} WHERE {where} GROUP BY bkey",
                base_params,
            ):
                buckets[row[0]] = {
                    "tokens": int(row[1] or 0),
                    "output_tokens": int(row[2] or 0),
                    "calls": int(row[3] or 0),
                    "cost_usd": float(row[4] or 0.0),
                    "has_priced": int(row[5] or 0) > 0,
                    "sessions": int(row[6] or 0),
                }

        if norm_scope == "unified":
            own_rollup_rows = collect_rollup_rows(
                con,
                roots,
                pricing_fp,
                since_bucket=since_bucket,
                until_bucket=until_bucket,
            )
            all_hist_first, all_hist_last = _query_all_history_bounds(con, roots)
    finally:
        if in_read_tx:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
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

    profile_label = str(prefs.get("profile_label") or "")
    multi_profile_hint = bool(profile_label)
    if not multi_profile_hint and unified_enabled and not unified_disabled_by_env:
        if unified_rollup.count_harness_profiles("claude", env=environ) >= 2:
            multi_profile_hint = True

    unified_block: Optional[Dict[str, Any]] = None
    if norm_scope == "unified":
        eff_now = tu._utc_now(now_dt)
        canonical_root = preferences.get_profile_canonical_root(env=environ)
        rinfo = unified_rollup.resolve_rollup_dir_info(env=environ)
        own_meta = (
            unified_rollup.read_own_rollup_meta("claude", canonical_root, env=environ, meta_cache=meta_cache)
            if canonical_root
            else None
        )
        own_source_id = str(own_meta.get("source_id") or "") if own_meta else ""
        if not own_source_id and canonical_root:
            own_source_id = unified_rollup.compute_source_id(
                rinfo["path"], canonical_root, env=environ, create=False
            )
        own_archive = own_meta.get("archive") if own_meta else None
        first_cands = [x for x in (all_hist_first, own_meta.get("first_activity") if own_meta else None) if x]
        last_cands = [x for x in (all_hist_last, own_meta.get("last_activity") if own_meta else None) if x]
        own_live = unified_rollup.build_live_source(
            harness="claude",
            source_id=own_source_id,
            plugin_version=preferences.PLUGIN_VERSION,
            rows=own_rollup_rows,
            profile_label=profile_label,
            since_bucket=since_bucket,
            until_bucket=until_bucket,
            granularity=granularity,
            now=eff_now,
            archive=own_archive,
            first_activity_override=min(first_cands) if first_cands else None,
            last_activity_override=max(last_cands) if last_cands else None,
        )
        peer_res = unified_rollup.read_rollups(
            env=environ,
            since_bucket=since_bucket,
            until_bucket=until_bucket,
            exclude_source_ids=unified_rollup.own_source_pairs(
                "claude", canonical_root, preferences.get_state_dir(env=environ), own_source_id, env=environ
            ),
            peer_cache=peer_cache,
            granularity=granularity,
            now=eff_now,
        )
        export_info: Dict[str, Any] = {
            "status": "read_only",
            "error": peer_res.get("dir_error"),
            "warning": peer_res.get("warning")
            or unified_rollup.own_rollup_warning(
                "claude", canonical_root, preferences.get_state_dir(env=environ), own_source_id, env=environ
            ),
            "rollup_dir": peer_res.get("rollup_dir"),
            "own_source_id": own_source_id,
            "xdg_data_home_active": bool(peer_res.get("xdg_data_home_active", rinfo["xdg_data_home_active"])),
            "rollup_dir_env_active": bool(peer_res.get("rollup_dir_env_active", rinfo["rollup_dir_env_active"])),
        }
        unified_block = unified_rollup.combine(
            [own_live] + list(peer_res.get("sources") or []),
            since_dt=since_dt if is_bounded else None,
            until_dt=until_dt,
            granularity=granularity,
            now=eff_now,
            window_mode=window_mode,
            export_status=export_info,
            read_warning=peer_res.get("warning"),
        )
        if unified_block.get("coverage", {}).get("multi_profile"):
            multi_profile_hint = True

    return {
        "mode": "leaderboard",
        "scope": norm_scope,
        "window": window_info,
        "sort_by": norm_sort,
        "limit": limit,
        "app_data_dirs": [str(d) for d in config_dirs if d.is_dir()],
        "include_subagents": include_subagents,
        "currency": "USD",
        "pricing_catalog_version": pricing_catalog.get("catalog_version"),
        "unified_rollup_enabled": unified_enabled,
        "unified_rollup_disabled_by_env": unified_disabled_by_env,
        "multi_profile_hint": multi_profile_hint,
        "index_refresh_pending": index_refresh_pending,
        "index_refresh_error": index_refresh_error,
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
        "unified": unified_block,
        "quota": resolved_quota,
        "quota_buckets": quota_buckets_public,
    }

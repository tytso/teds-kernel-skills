#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for shared scripts/unified_rollup.py."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import unified_rollup as ur  # noqa: E402


def _wm(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_raw_db(path: Path, setup_sql: List[str], meta: Dict[str, str], rows: List[Tuple[Any, ...]]) -> None:
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode = OFF")
    con.execute("PRAGMA synchronous = OFF")
    for stmt in setup_sql:
        con.execute(stmt)
    if meta:
        con.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", list(meta.items()))
    if rows:
        con.executemany(
            "INSERT INTO buckets(bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    con.commit()
    con.close()
    os.chmod(path, 0o600)


def _valid_meta(harness: str, sid: str, now_iso: str = "2026-12-20T12:00:00Z", **overrides: str) -> Dict[str, str]:
    base = {
        "format_version": "1",
        "harness": harness,
        "source_id": sid,
        "plugin_version": "1.6.0",
        "generated_at": now_iso,
        "verified_at": now_iso,
        "source_watermark": _wm("base"),
        "source_seq": "100",
        "first_activity": "2026-12-20T10:00:00Z",
        "last_activity": "2026-12-20T10:00:00Z",
        "pricing_catalog_version": "2026-12-01",
        "pricing_fingerprint": _wm("fp")[:32],
    }
    base.update(overrides)
    return base


class TestRollupDirAndIdentity(unittest.TestCase):
    def test_get_rollup_dir_env_rules(self) -> None:
        # Explicit env without HOME/USERPROFILE returns None (no Path.home() fallback).
        self.assertIsNone(ur.get_rollup_dir(env={}))

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            env = {"HOME": str(home)}

            # Default Linux path (when XDG_DATA_HOME unset) vs absolute XDG_DATA_HOME.
            if sys.platform != "darwin" and os.name != "nt":
                default_info = ur.resolve_rollup_dir_info(env=env)
                self.assertEqual(default_info["path"], home / ".local" / "share" / "token-usage" / "rollups")
                self.assertFalse(default_info["xdg_data_home_active"])

                # Relative XDG_DATA_HOME must be ignored per XDG spec.
                rel_xdg = ur.resolve_rollup_dir_info(env={**env, "XDG_DATA_HOME": "relative/share"})
                self.assertEqual(rel_xdg["path"], home / ".local" / "share" / "token-usage" / "rollups")
                self.assertFalse(rel_xdg["xdg_data_home_active"])

                # Absolute XDG_DATA_HOME honored.
                xdg_dir = Path(tmp) / "xdg"
                abs_xdg = ur.resolve_rollup_dir_info(env={**env, "XDG_DATA_HOME": str(xdg_dir)})
                self.assertEqual(abs_xdg["path"], xdg_dir / "token-usage" / "rollups")
                self.assertTrue(abs_xdg["xdg_data_home_active"])

            # Explicit TOKEN_USAGE_ROLLUP_DIR rejections.
            for bad in (
                "relative/path",
                "./rollups",
                "/",
                "/tmp",
                str(home),
                "~otheruser/rollups",
                "\\\\server\\share\\rollups",
                "//server/share",
                str(Path(tmp) / "ads:stream"),
                str(Path(tmp) / "bad\x00dir"),
                str(Path(tmp) / "bad\ndir"),
            ):
                self.assertIsNone(ur.get_rollup_dir(env={**env, "TOKEN_USAGE_ROLLUP_DIR": bad}), bad)

            # Tilde expansion uses env HOME, not os.environ HOME.
            tilde_dir = ur.get_rollup_dir(env={**env, "TOKEN_USAGE_ROLLUP_DIR": "~/my rollups"})
            self.assertEqual(tilde_dir, home / "my rollups")

            # Read-only calls never create rollup_dir or .host_id.
            missing_dir = Path(tmp) / "never_created"
            ro_env = {**env, "TOKEN_USAGE_ROLLUP_DIR": str(missing_dir)}
            self.assertEqual(ur.compute_source_id(missing_dir, "/x", env=ro_env, create=False), "")
            res = ur.read_rollups(env=ro_env)
            self.assertEqual(res["sources"], [])
            self.assertIsNone(res["dir_error"])
            self.assertFalse(missing_dir.exists())

    def test_concurrent_host_id_and_identity_stability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rollup_dir = base / "rollups"
            real_home = base / "real_home"
            real_home.mkdir()
            link_home = base / "link_home"
            link_home.symlink_to(real_home)
            env = {"HOME": str(real_home), "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}

            # Concurrent first-time source_id creation converges on one .host_id.
            results: List[str] = []
            errors: List[BaseException] = []
            barrier = threading.Barrier(8)

            def worker() -> None:
                try:
                    barrier.wait()
                    sid = ur.compute_source_id(rollup_dir, ur.canonicalize_root(real_home / ".claude", env=env), env=env, create=True)
                    results.append(sid)
                except Exception as exc:  # reported by the main thread below
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 8)
            self.assertEqual(len(set(results)), 1)
            self.assertRegex(results[0], r"^[0-9a-f]{16}$")

            # Symlinked $HOME resolves to identical canonical root & source_id.
            c1 = ur.default_agy_canonical_root({"HOME": str(real_home)})
            c2 = ur.default_agy_canonical_root({"HOME": str(link_home)})
            self.assertEqual(c1, c2)

            # Distinct hosts with identical root path produce distinct source_ids.
            rollup_dir2 = base / "rollups_host2"
            env2 = {"HOME": str(real_home), "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir2)}
            sid_host2 = ur.compute_source_id(rollup_dir2, ur.canonicalize_root(real_home / ".claude", env=env2), env=env2, create=True)
            self.assertNotEqual(results[0], sid_host2)


class TestLockFileOpen(unittest.TestCase):
    def test_concurrent_creation_never_fails(self) -> None:
        # A bare O_CREAT fails about a third of these opens on APFS.
        with tempfile.TemporaryDirectory() as tmp:
            errors: List[BaseException] = []
            opened: List[int] = []
            for i in range(50):
                path = Path(tmp) / f"{i}.lock"
                barrier = threading.Barrier(8)

                def worker() -> None:
                    try:
                        barrier.wait()
                        fd = ur.open_lock_file(path)
                        opened.append(os.fstat(fd).st_ino)
                        os.close(fd)
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker) for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(opened), 400)
            self.assertEqual(len(set(opened)), 50)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "POSIX only")
    def test_rejects_symlink_and_reports_missing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            link = Path(tmp) / "link.lock"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                ur.open_lock_file(link)
            self.assertFalse(target.exists())
            with self.assertRaises(FileNotFoundError):
                ur.open_lock_file(Path(tmp) / "missing" / "x.lock")


class TestWriteReadRoundTripAndHardening(unittest.TestCase):
    def test_roundtrip_special_chars_schema_pin_and_random_session_num(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "dir with # ? % chars"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            rows = [
                ("2026-12-20T10:00", f"sess-{i}", 1000 + i, 200, 2, 2, 0.0123456789)
                for i in range(40)
            ]
            res = ur.write_rollup(
                harness="agy",
                canonical_root="/fake/root",
                plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp123",
                source_watermark=_wm("v1"),
                rows=rows,
                profile_label="Work Profile",
                env=env,
                now=now,
            )
            self.assertEqual(res["status"], "exported", res)
            sid = res["own_source_id"]
            db_file = rollup_dir / f"agy.{sid}.sqlite3"
            self.assertTrue(db_file.is_file())
            if hasattr(os, "getuid"):
                self.assertEqual(stat.S_IMODE(os.lstat(rollup_dir).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(db_file).st_mode), 0o600)
            # Zero SQLite sidecars.
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(Path(str(db_file) + suffix).exists())

            # Verify exact 2-row sqlite_master pin on real writer output.
            con = sqlite3.connect(str(db_file))
            try:
                master = con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
                self.assertEqual(len(master), 2)
                self.assertTrue(ur._verify_exact_schema(con))
                perm1 = [r[0] for r in con.execute("SELECT session_num FROM buckets ORDER BY total_tokens").fetchall()]
            finally:
                con.close()

            # Second write with new watermark produces a fresh random permutation.
            res2 = ur.write_rollup(
                harness="agy",
                canonical_root="/fake/root",
                plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp123",
                source_watermark=_wm("v2"),
                rows=rows,
                profile_label="Work Profile",
                env=env,
                now=now + timedelta(seconds=5),
            )
            self.assertEqual(res2["status"], "exported")
            con = sqlite3.connect(str(db_file))
            try:
                perm2 = [r[0] for r in con.execute("SELECT session_num FROM buckets ORDER BY total_tokens").fetchall()]
            finally:
                con.close()
            self.assertEqual(set(perm1), set(range(1, 41)))
            self.assertEqual(set(perm2), set(range(1, 41)))
            self.assertNotEqual(perm1, perm2)

            # Read back and check totals & full float precision.
            read_res = ur.read_rollups(env=env, now=now + timedelta(minutes=1))
            self.assertEqual(len(read_res["sources"]), 1)
            src = read_res["sources"][0]
            self.assertTrue(src["available"])
            self.assertEqual(src["profile_label"], "Work Profile")
            self.assertEqual(src["active_totals"]["sessions"], 40)
            self.assertEqual(src["active_totals"]["total_tokens"], sum(1000 + i for i in range(40)))
            self.assertAlmostEqual(src["active_totals"]["cost_usd"], 40 * 0.0123456789, places=8)

    def test_empty_profile_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            res = ur.write_rollup(
                harness="codex",
                canonical_root="/empty/root",
                plugin_version="1.2.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("empty"),
                rows=[],
                env=env,
                now=now,
            )
            self.assertEqual(res["status"], "exported")
            read_res = ur.read_rollups(env=env, now=now)
            src = read_res["sources"][0]
            self.assertTrue(src["available"])
            self.assertEqual(src["first_activity"], "")
            self.assertEqual(src["last_activity"], "")
            self.assertEqual(src["active_totals"]["sessions"], 0)
            combined = ur.combine([src], since_dt=None, until_dt=now, granularity="1d", now=now, window_mode="all")
            self.assertEqual(combined["combined_totals"]["sessions"], 0)
            self.assertIsNone(combined["combined_totals"]["cost_usd"])
            self.assertEqual(combined["weekly_series"], [])

    def test_malformed_and_crafted_peer_databases_rejected_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            rollup_dir.mkdir(mode=0o700)
            os.chmod(rollup_dir, 0o700)
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            cases: List[Tuple[str, str, Any]] = []

            def add_case(idx: int, expected_reason: str, builder, harness: str = "claude") -> None:
                sid = f"{idx:016x}"
                p = rollup_dir / f"{harness}.{sid}.sqlite3"
                builder(p, sid)
                cases.append((sid, expected_reason, None))

            # 1. Extra VIEW
            add_case(1, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL, "CREATE VIEW v AS SELECT 1"],
                _valid_meta("claude", sid), [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 2. Extra table / trigger
            add_case(2, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL, "CREATE TABLE extra(x INT)"],
                _valid_meta("claude", sid), [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 3. Generated column table instead of exact BUCKETS_DDL (populated with valid meta + row)
            add_case(3, "unreadable", lambda p, sid: _make_raw_db(
                p, [
                    ur.META_DDL,
                    "CREATE TABLE buckets(bucket TEXT NOT NULL, session_num INTEGER NOT NULL, "
                    "total_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, calls INTEGER NOT NULL, "
                    "priced_calls INTEGER NOT NULL, cost_usd REAL NOT NULL, "
                    "g INT GENERATED ALWAYS AS (total_tokens + 1) VIRTUAL, PRIMARY KEY (bucket, session_num)) WITHOUT ROWID",
                ],
                _valid_meta("claude", sid), [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 4. Virtual table (populated with valid meta + row)
            def build_vtab(p: Path, sid: str) -> None:
                con = sqlite3.connect(str(p))
                con.execute("PRAGMA journal_mode = OFF")
                con.execute(ur.META_DDL)
                con.execute(ur.BUCKETS_DDL)
                con.executemany("INSERT INTO meta VALUES (?, ?)", list(_valid_meta("claude", sid).items()))
                con.execute("INSERT INTO buckets VALUES ('2026-12-20T10:00', 1, 100, 10, 1, 1, 0.01)")
                con.execute("CREATE VIRTUAL TABLE vt USING fts5(content)")
                con.commit()
                con.close()
                os.chmod(p, 0o600)
            add_case(4, "unreadable", build_vtab)
            # 5. WAL mode DB (populated with valid meta + row; header bytes 18/19 stay 2,2)
            def build_wal(p: Path, sid: str) -> None:
                con = sqlite3.connect(str(p))
                con.execute("PRAGMA journal_mode = WAL")
                con.execute(ur.META_DDL)
                con.execute(ur.BUCKETS_DDL)
                con.executemany("INSERT INTO meta VALUES (?, ?)", list(_valid_meta("claude", sid).items()))
                con.execute("INSERT INTO buckets VALUES ('2026-12-20T10:00', 1, 100, 10, 1, 1, 0.01)")
                con.commit()
                con.close()
                os.chmod(p, 0o600)
            add_case(5, "unreadable", build_wal)
            # 6. Invalid date 2026-02-30
            add_case(6, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid),
                [("2026-02-30T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 7. cost_usd = 1e308
            add_case(7, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 1e308)],
            ))
            # 8. > 2^53 total tokens
            add_case(8, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid),
                [("2026-12-20T10:00", 1, (1 << 54), 10, 1, 1, 0.01)],
            ))
            # 9. Control / Bidi chars in meta
            add_case(9, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid, profile_label="bad\u202elabel"),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 10. Final-row corruption (bad bucket on last row)
            add_case(10, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid),
                [
                    ("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01),
                    ("2026-12-20T10:07", 2, 100, 10, 1, 1, 0.01),
                ],
            ))
            # 11. Format version skew (newer & older)
            add_case(11, "incompatible", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid, format_version="2"),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            add_case(12, "incompatible", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid, format_version="0"),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 13. Unpriced row with non-zero cost
            add_case(13, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("claude", sid),
                [("2026-12-20T10:00", 1, 100, 10, 1, 0, 0.5)],
            ))
            # 14. Partial archive meta group (missing 1 of 7 keys)
            add_case(14, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta(
                    "claude", sid,
                    archived_before="2026-01-01",
                    archived_total_tokens="100",
                    archived_output_tokens="10",
                    archived_calls="1",
                    archived_priced_calls="1",
                    archived_sessions="1",
                ),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ))
            # 15. CREATE TRIGGER (valid meta + row; use codex harness to stay under 16/harness cap)
            add_case(15, "unreadable", lambda p, sid: _make_raw_db(
                p, [
                    ur.META_DDL, ur.BUCKETS_DDL,
                    "CREATE TRIGGER t_bad AFTER INSERT ON buckets BEGIN SELECT 1; END",
                ],
                _valid_meta("codex", sid), [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ), harness="codex")
            # 16. > 10 sqlite_master rows (valid meta + row)
            add_case(16, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL] + [f"CREATE TABLE t_extra_{i}(x INT)" for i in range(10)],
                _valid_meta("codex", sid), [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ), harness="codex")
            # 17. Non-ASCII Unicode digits in bucket (V-H8)
            add_case(17, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("codex", sid),
                [("\u0662\u0660\u0662\u0666-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ), harness="codex")
            # 18. Leading-zero format_version="01" (V-H8)
            add_case(18, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("codex", sid, format_version="01"),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ), harness="codex")
            # 19. Whitespace-only profile_label (V-L5)
            add_case(19, "unreadable", lambda p, sid: _make_raw_db(
                p, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("codex", sid, profile_label="   "),
                [("2026-12-20T10:00", 1, 100, 10, 1, 1, 0.01)],
            ), harness="codex")

            # Clean up any leftover -wal/-shm from case 5 before reading.
            for extra in rollup_dir.glob("*-*"):
                extra.unlink()

            read_res = ur.read_rollups(env=env, now=now)
            by_sid = {s["source_id"]: s for s in read_res["sources"]}
            for sid, expected, _ in cases:
                src = by_sid[sid]
                self.assertFalse(src["available"], sid)
                self.assertEqual(src["reason"], expected, sid)
            self.assertEqual(by_sid[f"{11:016x}"]["version_skew"], "newer")
            self.assertEqual(by_sid[f"{12:016x}"]["version_skew"], "older")

    def test_filesystem_permissions_symlinks_reparse_and_scan_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            # 0755 dir rejected on POSIX.
            if hasattr(os, "getuid"):
                open_dir = base / "open_dir"
                open_dir.mkdir(mode=0o755)
                os.chmod(open_dir, 0o755)
                res = ur.read_rollups(env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(open_dir)}, now=now)
                self.assertEqual(res["dir_error"], "unreadable")

            # Symlink dir rejected.
            real_dir = base / "real_dir"
            real_dir.mkdir(mode=0o700)
            os.chmod(real_dir, 0o700)
            link_dir = base / "link_dir"
            link_dir.symlink_to(real_dir)
            res = ur.read_rollups(env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(link_dir)}, now=now)
            self.assertEqual(res["dir_error"], "unreadable")

            # 0644 file, symlink file, hardlink file rejected.
            sid1 = "a" * 16
            sid2 = "b" * 16
            sid3 = "c" * 16
            f1 = real_dir / f"agy.{sid1}.sqlite3"
            _make_raw_db(f1, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("agy", sid1), [("2026-12-20T10:00", 1, 10, 2, 1, 1, 0.01)])
            if hasattr(os, "getuid"):
                os.chmod(f1, 0o644)
            f2 = real_dir / f"agy.{sid2}.sqlite3"
            f2.symlink_to(f1)
            f3_orig = base / "orig.sqlite3"
            _make_raw_db(f3_orig, [ur.META_DDL, ur.BUCKETS_DDL], _valid_meta("agy", sid3), [("2026-12-20T10:00", 1, 10, 2, 1, 1, 0.01)])
            os.link(f3_orig, real_dir / f"agy.{sid3}.sqlite3")

            read_res = ur.read_rollups(env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(real_dir)}, now=now)
            by_sid = {s["source_id"]: s for s in read_res["sources"]}
            for sid in (sid1, sid2, sid3):
                self.assertFalse(by_sid[sid]["available"], sid)
                self.assertEqual(by_sid[sid]["reason"], "unreadable", sid)

            # Windows reparse point / junction detection check:
            # symlink (0xA000000C) and NTFS mount/junction (0xA0000003) are rejected,
            # while OneDrive Cloud Files placeholders (0x9000301A) are allowed.
            fake_st = mock.MagicMock()
            fake_st.st_mode = stat.S_IFDIR | 0o700
            fake_st.st_file_attributes = 0x0400
            fake_st.st_reparse_tag = 0x9000301A
            self.assertFalse(ur._is_reparse_or_symlink(fake_st))
            fake_st.st_reparse_tag = 0
            self.assertFalse(ur._is_reparse_or_symlink(fake_st))
            fake_st.st_reparse_tag = 0xA000000C
            self.assertTrue(ur._is_reparse_or_symlink(fake_st))
            fake_st.st_file_attributes = 0
            fake_st.st_reparse_tag = 0xA0000003
            self.assertTrue(ur._is_reparse_or_symlink(fake_st))

            # > 16 per-harness scan cap emits warning.
            cap_dir = base / "cap_dir"
            cap_dir.mkdir(mode=0o700)
            os.chmod(cap_dir, 0o700)
            for i in range(20):
                sid = f"{i:016x}"
                (cap_dir / f"agy.{sid}.sqlite3").write_bytes(b"short")
                os.chmod(cap_dir / f"agy.{sid}.sqlite3", 0o600)
            cap_res = ur.read_rollups(env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(cap_dir)}, now=now)
            self.assertEqual(len(cap_res["sources"]), ur.MAX_FILES_PER_HARNESS)
            self.assertIsNotNone(cap_res["warning"])


class TestFreshnessArchivalConcurrencyAndBenchmark(unittest.TestCase):
    def test_verified_at_refresh_and_meta_only_peer_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            rows = [("2026-12-20T10:00", "s1", 500, 100, 1, 1, 0.05)]
            r1 = ur.write_rollup(
                harness="claude",
                canonical_root="/r1",
                plugin_version="1.5.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("same"),
                rows=rows,
                env=env,
                now=t0,
            )
            self.assertEqual(r1["status"], "exported")

            # Unchanged within 15 min -> unchanged.
            r2 = ur.write_rollup(
                harness="claude",
                canonical_root="/r1",
                plugin_version="1.5.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("same"),
                rows=rows,
                env=env,
                now=t0 + timedelta(minutes=5),
            )
            self.assertEqual(r2["status"], "unchanged")

            # Populate peer_cache.
            peer_cache: Dict[str, Dict[str, Any]] = {}
            p1 = ur.read_rollups(env=env, peer_cache=peer_cache, now=t0 + timedelta(minutes=5))
            self.assertEqual(len(p1["sources"]), 1)
            self.assertEqual(p1["sources"][0]["verified_at"], "2026-12-20T12:00:00Z")

            # After 15 min -> atomic verified_at refresh (generated_at stays t0).
            t1 = t0 + timedelta(minutes=20)
            r3 = ur.write_rollup(
                harness="claude",
                canonical_root="/r1",
                plugin_version="1.5.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("same"),
                rows=rows,
                env=env,
                now=t1,
            )
            self.assertEqual(r3["status"], "verified")

            # Peer cache revalidates via meta ONLY without scanning buckets.
            with mock.patch.object(ur, "_validate_bucket_15m", side_effect=AssertionError("buckets should not be scanned")):
                p2 = ur.read_rollups(env=env, peer_cache=peer_cache, now=t1)
            self.assertEqual(len(p2["sources"]), 1)
            self.assertEqual(p2["sources"][0]["generated_at"], "2026-12-20T12:00:00Z")
            self.assertEqual(p2["sources"][0]["verified_at"], "2026-12-20T12:20:00Z")
            self.assertEqual(p2["sources"][0]["active_totals"]["total_tokens"], 500)

            # Disappeared file evicted from peer_cache; newly added file appears immediately (no negative cache).
            del_res = ur.delete_rollup("claude", r1["own_source_id"], env=env)
            self.assertTrue(del_res["deleted"])
            p3 = ur.read_rollups(env=env, peer_cache=peer_cache, now=t1)
            self.assertEqual(p3["sources"], [])
            self.assertEqual(peer_cache, {})

    def test_revocation_and_source_seq_ordering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            rows = [("2026-12-20T10:00", "s1", 100, 20, 1, 1, 0.01)]

            # (a) Disabled right before publish -> file remains absent.
            res = ur.write_rollup(
                harness="agy",
                canonical_root="/rev",
                plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("rev"),
                rows=rows,
                env=env,
                now=now,
                check_enabled=lambda: False,
            )
            self.assertEqual(res["status"], "disabled")
            self.assertEqual(ur.read_rollups(env=env, now=now)["sources"], [])

            # (b) Newer snapshot_seq wins over late older snapshot_seq.
            r_new = ur.write_rollup(
                harness="agy",
                canonical_root="/rev",
                plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("new"),
                rows=[("2026-12-20T10:00", "s1", 999, 99, 1, 1, 0.09)],
                env=env,
                now=now,
                snapshot_seq=2000,
            )
            self.assertEqual(r_new["status"], "exported")
            r_old = ur.write_rollup(
                harness="agy",
                canonical_root="/rev",
                plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01",
                pricing_fingerprint="fp",
                source_watermark=_wm("old"),
                rows=[("2026-12-20T10:00", "s1", 111, 11, 1, 1, 0.01)],
                env=env,
                now=now,
                snapshot_seq=1500,
            )
            self.assertEqual(r_old["status"], "superseded")
            got = ur.read_rollups(env=env, now=now)["sources"][0]
            self.assertEqual(got["active_totals"]["total_tokens"], 999)

    def test_unreadable_active_file_blocks_export_and_keeps_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            rows = [
                ((now - timedelta(days=d)).strftime("%Y-%m-%dT10:00"), f"s{d}", 1000, 100, 1, 1, 0.01)
                for d in list(range(300, 280, -1)) + list(range(20, 0, -1))
            ]

            def export(watermark: str) -> Dict[str, Any]:
                return ur.write_rollup(
                    harness="codex", canonical_root="/arch", plugin_version="1.2.0",
                    pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                    source_watermark=_wm(watermark), rows=rows, env=env, now=now,
                )

            with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 25), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20):
                first = export("a")
                self.assertIsNotNone(first["archived_file"])
                sid = first["own_source_id"]
                active = rollup_dir / f"codex.{sid}.sqlite3"
                archives = sorted((rollup_dir / "archive").glob("*.sqlite3"))
                self.assertEqual(len(archives), 1)
                good = active.read_bytes()
                self.assertIsNone(ur.own_rollup_blocked_warning("codex", sid, env=env))

                # Damaged (all platforms), then merely readable by others (POSIX).
                damage = [lambda: active.write_bytes(b"x" * 4096)]
                if os.name != "nt":
                    damage.append(lambda: (active.write_bytes(good), os.chmod(active, 0o644)))
                for spoil in damage:
                    spoil()
                    before = active.read_bytes()
                    res = export("b")
                    self.assertEqual(res["status"], "blocked_unreadable_rollup")
                    self.assertIn("chmod 600", res["warning"])
                    self.assertIn(f"delete-rollup --harness codex {sid}", res["warning"])
                    self.assertEqual(ur.own_rollup_blocked_warning("codex", sid, env=env), res["warning"])
                    self.assertEqual(active.read_bytes(), before)
                    self.assertEqual(sorted((rollup_dir / "archive").glob("*.sqlite3")), archives)
                    self.assertEqual([p.name for p in rollup_dir.glob(".*.tmp*")], [])

                # Following the advice restores publishing with the archived totals intact.
                active.write_bytes(good)
                os.chmod(active, 0o600)
                self.assertEqual(export("b")["status"], "exported")
                meta = ur.read_own_rollup_meta("codex", "/arch", env=env)
                self.assertGreater(meta["archive"]["archived_total_tokens"], 0)

                # Archives whose active file is gone are orphans; one without archives is just rebuilt.
                active.unlink()
                self.assertEqual(export("c")["status"], "exported")
                for p in (rollup_dir / "archive").glob("*.sqlite3"):
                    p.unlink()
                active.write_bytes(b"x" * 4096)
                self.assertEqual(export("d")["status"], "exported")

    def test_sticky_cold_archive_rollover_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            # Build 40 rows spanning 400 days: old (archived) + recent (active).
            rows: List[Tuple[str, str, int, int, int, int, float]] = []
            for d_off in range(300, 280, -1):
                day = (now.date() - timedelta(days=d_off)).isoformat()
                rows.append((f"{day}T10:00", f"old-{d_off}", 1000, 100, 2, 2, 0.02))
            for d_off in range(20, 0, -1):
                day = (now.date() - timedelta(days=d_off)).isoformat()
                rows.append((f"{day}T10:00", f"new-{d_off}", 500, 50, 1, 1, 0.01))

            with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 25), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20), mock.patch.object(ur, "ARCHIVE_WARN_ROWS", 15):
                r1 = ur.write_rollup(
                    harness="codex",
                    canonical_root="/arch",
                    plugin_version="1.2.0",
                    pricing_catalog_version="2026-12-01",
                    pricing_fingerprint="fp",
                    source_watermark=_wm("arch1"),
                    rows=rows,
                    env=env,
                    now=now,
                )
                self.assertEqual(r1["status"], "exported")
                self.assertIsNotNone(r1["archived_file"])
                arch_files = list((rollup_dir / "archive").glob("*.sqlite3"))
                self.assertEqual(len(arch_files), 1)

                # Subsequent export with full history skips pre-cutoff rows -> zero duplicate archives.
                rows2 = rows + [("2026-12-20T11:00", "newest", 250, 25, 1, 1, 0.005)]
                r2 = ur.write_rollup(
                    harness="codex",
                    canonical_root="/arch",
                    plugin_version="1.2.0",
                    pricing_catalog_version="2026-12-01",
                    pricing_fingerprint="fp",
                    source_watermark=_wm("arch2"),
                    rows=rows2,
                    env=env,
                    now=now + timedelta(minutes=1),
                )
                self.assertEqual(r2["status"], "exported")
                self.assertIsNone(r2["archived_file"])
                self.assertEqual(len(list((rollup_dir / "archive").glob("*.sqlite3"))), 1)

                # All-time read preserves archived totals + active totals.
                all_read = ur.read_rollups(env=env, now=now + timedelta(minutes=2))
                src = all_read["sources"][0]
                self.assertTrue(src["available"])
                self.assertIsNotNone(src["archive"])
                comb_all = ur.combine([src], since_dt=None, until_dt=now, granularity="1d", now=now, window_mode="all")
                self.assertEqual(comb_all["combined_totals"]["total_tokens"], 20 * 1000 + 20 * 500 + 250)
                self.assertEqual(comb_all["combined_totals"]["sessions"], 41)
                self.assertTrue(comb_all["coverage"]["has_archived_history"])
                self.assertTrue(comb_all["activity"]["clipped_at_archived_before"])

                # Bounded 365d window crossing archived_before sets clipped_at_archived_before.
                since_365 = now - timedelta(days=365)
                b_read = ur.read_rollups(
                    env=env,
                    since_bucket=ur.floor_bucket_15m(since_365),
                    until_bucket=ur.floor_bucket_15m(now),
                    now=now,
                )
                comb_365 = ur.combine(
                    b_read["sources"], since_dt=since_365, until_dt=now, granularity="1d", now=now, window_mode="hours"
                )
                self.assertTrue(comb_365["coverage"]["clipped_at_archived_before"])

                # 0 active rows with archived_total_tokens > 0 remains valid!
                r3 = ur.write_rollup(
                    harness="codex",
                    canonical_root="/arch",
                    plugin_version="1.2.0",
                    pricing_catalog_version="2026-12-01",
                    pricing_fingerprint="fp",
                    source_watermark=_wm("arch3"),
                    rows=[],
                    env=env,
                    now=now + timedelta(minutes=3),
                )
                self.assertEqual(r3["status"], "exported")
                zero_active = ur.read_rollups(env=env, now=now + timedelta(minutes=4))["sources"][0]
                self.assertTrue(zero_active["available"])
                self.assertEqual(zero_active["active_totals"]["total_tokens"], 0)
                self.assertEqual(zero_active["archive"]["archived_total_tokens"], 20_000)

            # delete_rollup removes both active and archive files.
            del_res = ur.delete_rollup("codex", r1["own_source_id"], env=env)
            self.assertTrue(del_res["removed_active"])
            self.assertEqual(del_res["removed_archives"], 1)
            self.assertEqual(list((rollup_dir / "archive").glob("*.sqlite3")), [])

    def test_500k_row_benchmark_and_500001_too_large_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            rollup_dir.mkdir(mode=0o700)
            os.chmod(rollup_dir, 0o700)
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            sid = "f" * 16
            db_path = rollup_dir / f"agy.{sid}.sqlite3"
            con = sqlite3.connect(str(db_path))
            con.execute("PRAGMA journal_mode = OFF")
            con.execute("PRAGMA synchronous = OFF")
            con.execute(ur.META_DDL)
            con.execute(ur.BUCKETS_DDL)
            con.executemany("INSERT INTO meta VALUES (?, ?)", list(_valid_meta("agy", sid).items()))
            # 500,000 rows: 1,000 buckets x 500 sessions.
            base_dt = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
            buckets = [(base_dt + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M") for i in range(1000)]

            def gen_rows(n_buckets: int, n_sess: int):
                for b in buckets[:n_buckets]:
                    for s in range(1, n_sess + 1):
                        yield (b, s, 100, 20, 1, 1, 0.001)

            con.executemany("INSERT INTO buckets VALUES (?, ?, ?, ?, ?, ?, ?)", gen_rows(1000, 500))
            con.commit()
            con.close()
            os.chmod(db_path, 0o600)

            t_start = time.monotonic()
            res = ur.read_rollups(env=env, now=now)
            elapsed = time.monotonic() - t_start
            self.assertEqual(len(res["sources"]), 1)
            src = res["sources"][0]
            self.assertTrue(src["available"], src)
            self.assertEqual(src["active_totals"]["total_tokens"], 500_000 * 100)
            self.assertEqual(src["active_totals"]["sessions"], 500)
            self.assertLess(elapsed, 2.0, f"500k read took {elapsed:.2f}s (gate < 2.0s)")

            # 500,001 rows -> too_large.
            con = sqlite3.connect(str(db_path))
            con.execute("PRAGMA journal_mode = OFF")
            con.execute("PRAGMA synchronous = OFF")
            con.execute("INSERT INTO buckets VALUES ('2026-12-20T10:00', 999, 100, 20, 1, 1, 0.001)")
            con.commit()
            con.close()
            os.chmod(db_path, 0o600)
            res2 = ur.read_rollups(env=env, now=now)
            self.assertFalse(res2["sources"][0]["available"])
            self.assertEqual(res2["sources"][0]["reason"], "too_large")

            # Global budget expiration -> timeout.
            with mock.patch.object(ur, "TOTAL_READ_BUDGET_SECONDS", -1.0):
                res3 = ur.read_rollups(env=env, now=now)
            self.assertFalse(res3["sources"][0]["available"])
            self.assertEqual(res3["sources"][0]["reason"], "timeout")


class TestPublishedRecord(unittest.TestCase):
    """A profile must find its own rollups after .host_id is lost, and never another profile's."""

    NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rollups = Path(tmp.name) / "rollups"
        self.state = Path(tmp.name) / "state"
        self.host_id = self.rollups / ".host_id"
        self.env = {"HOME": tmp.name, "TOKEN_USAGE_ROLLUP_DIR": str(self.rollups)}

    def _export(self, watermark: str = "a", root: str = "/work", rows: Any = None) -> Dict[str, Any]:
        res = ur.write_rollup(
            harness="claude", canonical_root=root, plugin_version="1.5.0",
            pricing_catalog_version="2026-12-01", pricing_fingerprint="fp", source_watermark=_wm(watermark),
            rows=rows or [("2026-12-20T10:00", "s", 1000, 100, 1, 1, 0.01)],
            env=self.env, now=self.NOW, state_dir=self.state,
        )
        return ur.retire_old_rollups(res, "claude", root, self.state, env=self.env)

    def _delete(self, root: str = "/work") -> Dict[str, Any]:
        return ur.delete_own_rollups("claude", root, self.state, env=self.env)

    def _recorded(self, root: str = "/work") -> List[str]:
        return ur.published_source_ids(self.state, "claude", root, self.rollups)

    def _files(self) -> List[str]:
        return sorted(p.name.split(".")[1] for p in self.rollups.glob("claude.*.sqlite3"))

    def test_rotation_excludes_then_retires_the_old_rollup(self) -> None:
        old = self._export()["own_source_id"]
        self.assertEqual(self._recorded(), [old])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.state / ur.PUBLISHED_RECORD_NAME).stat().st_mode), 0o600)
        self.host_id.unlink()
        # Before the next export, a unified report must not add the old file to the live totals.
        pairs = ur.own_source_pairs("claude", "/work", self.state, "", env=self.env)
        self.assertEqual(pairs, (("claude", old),))
        self.assertEqual(ur.read_rollups(env=self.env, now=self.NOW, exclude_source_ids=pairs)["sources"], [])
        res = self._export()
        self.assertEqual((res["status"], res["warning"]), ("exported", None))
        self.assertNotEqual(res["own_source_id"], old)
        self.assertEqual(self._files(), [res["own_source_id"]])
        self.assertEqual(self._recorded(), [res["own_source_id"]])

    def test_interrupted_exports_leave_nothing_unrecorded(self) -> None:
        ids = [self._export()["own_source_id"]]
        real = ur._replace_in_dir
        for n in range(2):
            self.host_id.unlink()

            def crash_after_publishing(dir_fd: Any, path: Path, src: str, dst: str) -> None:
                real(dir_fd, path, src, dst)
                if dst.startswith("claude."):
                    raise KeyboardInterrupt

            with mock.patch.object(ur, "_replace_in_dir", side_effect=crash_after_publishing):
                with self.assertRaises(KeyboardInterrupt):
                    self._export(f"crash{n}")
        self.assertEqual(len(self._files()), 3)
        self.assertEqual(sorted(self._recorded()), self._files())
        self.assertIn(ids[0], self._recorded())
        self.host_id.unlink()
        res = self._delete()
        self.assertEqual((res["action"], res["deleted"], res["error"]), ("deleted", True, None))
        self.assertEqual((self._files(), self._recorded()), ([], []))

    def test_unwritable_record_blocks_publishing(self) -> None:
        self.state.write_text("a file")
        res = self._export()
        self.assertEqual((res["status"], res["error"]), ("error", "state_dir_not_writable"))
        self.assertEqual(self._files(), [])

    def test_profiles_sharing_a_state_dir_keep_their_own_rollups(self) -> None:
        self._export()
        other = self._export(root="/personal")["own_source_id"]
        self.host_id.unlink()
        self._export("b")
        self.assertIn(other, self._files())
        self._delete()
        self.assertEqual(self._files(), [other])
        self.assertEqual(self._recorded("/personal"), [other])

    def test_old_rollup_with_archives_is_kept_and_reported(self) -> None:
        rows = [
            ((self.NOW - timedelta(days=d)).strftime("%Y-%m-%dT10:00"), f"s{d}", 1000, 100, 1, 1, 0.01)
            for d in list(range(300, 280, -1)) + list(range(20, 0, -1))
        ]
        with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 25), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20):
            old = self._export(rows=rows)["own_source_id"]
        self.host_id.unlink()
        res = self._export("b")
        self.assertIn(f"delete-rollup --harness claude {old}", res["warning"])
        self.assertIn(old, self._files())
        self.assertEqual(len(list((self.rollups / "archive").glob(f"claude.{old}.*"))), 1)
        warning = ur.own_rollup_warning("claude", "/work", self.state, res["own_source_id"], env=self.env)
        self.assertEqual(warning, res["warning"])
        # The active file alone holds the archived totals, so it counts too.
        for path in (self.rollups / "archive").glob("*"):
            path.unlink()
        self.assertIn(old, self._export("c")["warning"])
        ur.delete_rollup("claude", old, env=self.env)
        self.assertIsNone(self._export("d")["warning"])
        self.assertEqual(self._recorded(), [res["own_source_id"]])

    def test_opt_out_without_a_known_id_is_an_error(self) -> None:
        self._export()
        self.host_id.unlink()
        (self.state / ur.PUBLISHED_RECORD_NAME).unlink()
        res = self._delete()
        self.assertEqual((res["action"], res["deleted"]), ("delete_error", False))
        self.assertIn("could not confirm", res["error"])
        self.assertEqual(len(self._files()), 1)
        # Another harness's files say nothing about this one.
        res = ur.delete_own_rollups("codex", "/work", self.state, env=self.env)
        self.assertEqual((res["action"], res["error"]), ("deleted", None))

    @unittest.skipIf(os.name == "nt", "needs POSIX permissions")
    def test_unreadable_host_id_is_explained_and_does_not_stop_opt_out(self) -> None:
        self._export()
        os.chmod(self.host_id, 0o644)
        res = self._export("b")
        self.assertEqual((res["status"], res["error"]), ("error", "host_id_unavailable"))
        self.assertIn(f"chmod 600 {self.host_id}", res["warning"])
        self.assertEqual(ur.own_rollup_warning("claude", "/work", self.state, "", env=self.env), res["warning"])
        self.assertEqual(self._delete()["action"], "deleted")
        self.assertEqual(self._files(), [])


class TestCombineLabelsWindowsAndSeries(unittest.TestCase):
    def test_single_vs_multi_profile_labels_and_iso_week_year_boundary(self) -> None:
        now = datetime(2027, 1, 5, 14, 7, 0, tzinfo=timezone.utc)
        s_agy = ur.build_live_source(
            harness="agy",
            source_id="1111111111111111",
            plugin_version="1.6.0",
            rows=[
                ("2026-12-31T23:45", "a1", 1000, 200, 2, 2, 0.05),
                ("2027-01-01T00:00", "a2", 2000, 400, 3, 2, 0.10),
            ],
            granularity="1d",
            now=now,
        )
        # Single profile: plain harness name.
        comb_single = ur.combine([s_agy], since_dt=None, until_dt=now, granularity="1d", now=now, window_mode="all")
        self.assertFalse(comb_single["coverage"]["multi_profile"])
        agy_row = next(s for s in comb_single["sources"] if s["harness"] == "agy")
        self.assertEqual(agy_row["display_label"], "Antigravity")
        # 2026-12-31 is ISO 2026-W53, 2027-01-01 is ISO 2026-W53 (Thursday Jan 1 is W53 of 2026 -> Jan 4 is 2027-W01!).
        weeks = [w["week"] for w in comb_single["weekly_series"]]
        self.assertIn("2026-W53", weeks)
        self.assertIn("2027-W01", weeks)
        # Active_sources == 1 omits by_source.
        for d in comb_single["activity"]["daily_series"]:
            self.assertNotIn("by_source", d)

        # Multi-profile: two unnamed profiles (empty sorts last -> Profile 2), plus colliding labels.
        s_cl1 = ur.build_live_source(
            harness="claude", source_id="aaaa111111111111", plugin_version="1.5.0",
            rows=[], granularity="1d", now=now,
        )
        s_cl1["is_own"] = False
        s_cl2 = ur.build_live_source(
            harness="claude", source_id="bbbb222222222222", plugin_version="1.5.0",
            rows=[("2027-01-04T10:00", "c1", 500, 50, 1, 1, 0.02)], granularity="1d", now=now,
        )
        s_cl2["is_own"] = False
        s_cx1 = ur.build_live_source(
            harness="codex", source_id="cccc333333333333", plugin_version="1.2.0",
            profile_label="work", rows=[("2027-01-04T10:00", "x1", 300, 30, 1, 1, 0.01)], granularity="1d", now=now,
        )
        s_cx1["is_own"] = False
        s_cx2 = ur.build_live_source(
            harness="codex", source_id="dddd444444444444", plugin_version="1.2.0",
            profile_label="work", rows=[("2027-01-04T10:00", "x2", 400, 40, 1, 1, 0.02)], granularity="1d", now=now,
        )
        s_cx2["is_own"] = False

        comb_multi = ur.combine(
            [s_agy, s_cl1, s_cl2, s_cx1, s_cx2],
            since_dt=None, until_dt=now, granularity="1d", now=now, window_mode="all",
        )
        self.assertTrue(comb_multi["coverage"]["multi_profile"])
        labels = {s["source_id"]: s["display_label"] for s in comb_multi["sources"] if s["source_id"]}
        self.assertEqual(labels["bbbb222222222222"], "Claude Code (Profile 1)")
        self.assertEqual(labels["aaaa111111111111"], "Claude Code (Profile 2)")
        self.assertEqual(labels["cccc333333333333"], "Codex (work) #cccc")
        self.assertEqual(labels["dddd444444444444"], "Codex (work) #dddd")
        # Sparse integer-indexed by_source present on 2027-01-04 and omits zero-token sources.
        day_jan4 = next(d for d in comb_multi["activity"]["daily_series"] if d["date"] == "2027-01-04")
        self.assertIn("by_source", day_jan4)
        self.assertEqual(len(day_jan4["by_source"]), 3)
        self.assertTrue(all(k.isdigit() and v > 0 for k, v in day_jan4["by_source"].items()))

        # Per-source activity summaries reflect each source's own active days, UTC streaks, and peak day.
        by_sid_multi = {s["source_id"]: s for s in comb_multi["sources"] if s["source_id"]}
        self.assertEqual(
            by_sid_multi["1111111111111111"]["activity"],
            {
                "active_days": 2,
                "current_streak_days": 0,
                "longest_streak_days": 2,
                "peak_day": {"date": "2027-01-01", "tokens": 2000},
            },
        )
        self.assertEqual(
            by_sid_multi["aaaa111111111111"]["activity"],
            {
                "active_days": 0,
                "current_streak_days": 0,
                "longest_streak_days": 0,
                "peak_day": None,
            },
        )
        self.assertEqual(
            by_sid_multi["bbbb222222222222"]["activity"],
            {
                "active_days": 1,
                "current_streak_days": 1,
                "longest_streak_days": 1,
                "peak_day": {"date": "2027-01-04", "tokens": 500},
            },
        )
        missing_row = next(s for s in comb_single["sources"] if s["reason"] == "missing")
        self.assertIsNone(missing_row["activity"])

    def test_granularities_staleness_and_effective_window(self) -> None:
        now = datetime(2026, 12, 20, 12, 7, 30, tzinfo=timezone.utc)
        since_24h = now - timedelta(hours=24)
        s_own = ur.build_live_source(
            harness="agy", source_id="1111111111111111", plugin_version="1.6.0",
            rows=[("2026-12-20T11:15", "a1", 500, 100, 1, 1, 0.02), ("2026-12-20T11:30", "a1", 300, 50, 1, 1, 0.01)],
            since_bucket=ur.floor_bucket_15m(since_24h),
            until_bucket=ur.floor_bucket_15m(now),
            granularity="15m",
            now=now,
        )
        s_peer = ur.build_live_source(
            harness="claude", source_id="2222222222222222", plugin_version="1.5.0",
            rows=[("2026-12-20T11:15", "c1", 200, 40, 1, 1, 0.01)],
            since_bucket=ur.floor_bucket_15m(since_24h),
            until_bucket=ur.floor_bucket_15m(now),
            granularity="15m",
            now=now,
        )
        s_peer["is_own"] = False
        s_peer["verified_at"] = ur.format_utc_iso(now - timedelta(days=10))

        comb_24h = ur.combine([s_own, s_peer], since_dt=since_24h, until_dt=now, granularity="15m", now=now, window_mode="hours")
        self.assertEqual(comb_24h["effective_window"]["start_utc"], "2026-12-19T12:00:00Z")
        self.assertEqual(comb_24h["effective_window"]["end_utc_exclusive"], "2026-12-20T12:15:00Z")
        self.assertEqual(comb_24h["weekly_series"], [])
        self.assertEqual(len(comb_24h["activity"]["bucket_series"]), 2)
        self.assertEqual(comb_24h["activity"]["bucket_series"][0]["sessions"], 2)
        peer_out = next(s for s in comb_24h["sources"] if s["source_id"] == "2222222222222222")
        self.assertTrue(peer_out["stale"])
        self.assertTrue(peer_out["evictable_stale"])

        # 30d window (6h granularity) emits 1-hour UTC buckets and omits sessions.
        since_30d = now - timedelta(days=30)
        s_own_6h = ur.build_live_source(
            harness="agy", source_id="1111111111111111", plugin_version="1.6.0",
            rows=[("2026-12-20T11:15", "a1", 500, 100, 1, 1, 0.02), ("2026-12-20T11:30", "a1", 300, 50, 1, 1, 0.01)],
            since_bucket=ur.floor_bucket_15m(since_30d),
            until_bucket=ur.floor_bucket_15m(now),
            granularity="6h",
            now=now,
        )
        comb_30d = ur.combine([s_own_6h], since_dt=since_30d, until_dt=now, granularity="6h", now=now, window_mode="hours")
        self.assertEqual(len(comb_30d["activity"]["bucket_series"]), 1)
        self.assertEqual(comb_30d["activity"]["bucket_series"][0]["start"], "2026-12-20T11:00:00Z")
        self.assertNotIn("sessions", comb_30d["activity"]["bucket_series"][0])

    def test_weekly_edge_partial_excludes_archive_cutoffs(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        s_own = ur.build_live_source(
            harness="agy", source_id="1111111111111111", plugin_version="1.6.0",
            rows=[("2026-12-08T10:00", "a1", 500, 100, 1, 1, 0.02), ("2026-12-29T10:00", "a2", 500, 100, 1, 1, 0.02)],
            granularity="1d", now=now,
        )
        s_peer = ur.build_live_source(
            harness="claude", source_id="2222222222222222", plugin_version="1.5.0",
            rows=[("2026-12-16T10:00", "c1", 200, 40, 1, 1, 0.01)], granularity="1d", now=now,
            archive={
                "archived_before": "2026-12-15", "archived_total_tokens": 900, "archived_output_tokens": 90,
                "archived_calls": 9, "archived_priced_calls": 9, "archived_sessions": 3, "archived_cost_usd": 0.9,
            },
        )
        s_peer["is_own"] = False

        def flags(**kwargs: Any) -> List[Tuple[str, bool, bool]]:
            comb = ur.combine([s_own, s_peer], until_dt=now, granularity="1d", now=now, **kwargs)
            return [(w["start_date"], w["partial"], w["edge_partial"]) for w in comb["weekly_series"]]

        self.assertEqual(
            flags(since_dt=None, window_mode="all"),
            [
                ("2026-12-07", True, False),
                ("2026-12-14", True, False),
                ("2026-12-21", False, False),
                ("2026-12-28", True, True),
            ],
        )
        # A window that starts mid-week makes its first week an edge week too.
        since = datetime(2026, 12, 9, tzinfo=timezone.utc)
        self.assertEqual(flags(since_dt=since, window_mode="hours")[0], ("2026-12-07", True, True))

    def test_windows_locking_and_replace_delete_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "rollups"
            d.mkdir(mode=0o700)
            os.chmod(d, 0o700)
            src = d / "a.tmp"
            dst = d / "b.sqlite3"
            src.write_bytes(b"hello")
            calls = {"replace": 0, "unlink": 0}
            real_replace = os.replace
            real_unlink = os.unlink

            def flaky_replace(s: str, t: str) -> None:
                calls["replace"] += 1
                if calls["replace"] < 3:
                    raise PermissionError("locked by antivirus")
                real_replace(s, t)

            def flaky_unlink(p: str) -> None:
                calls["unlink"] += 1
                if calls["unlink"] < 3:
                    raise PermissionError("locked by reader")
                real_unlink(p)

            with mock.patch.object(ur.os, "name", "nt"), mock.patch.object(ur.time, "sleep"), \
                 mock.patch.object(ur.os, "replace", side_effect=flaky_replace), \
                 mock.patch.object(ur.os, "unlink", side_effect=flaky_unlink):
                ur._replace_in_dir(None, d, "a.tmp", "b.sqlite3")
                self.assertEqual(calls["replace"], 3)
                self.assertTrue(dst.is_file())
                self.assertTrue(ur._unlink_in_dir(None, d, "b.sqlite3"))
                self.assertEqual(calls["unlink"], 3)
                self.assertFalse(dst.exists())

            # Simulate Windows msvcrt.locking on 1-byte lock file.
            fake_msvcrt = mock.MagicMock()
            fake_msvcrt.LK_NBLCK = 2
            fake_msvcrt.LK_UNLCK = 0
            with mock.patch.object(ur, "fcntl", None), mock.patch.object(ur, "msvcrt", fake_msvcrt), \
                 mock.patch.object(ur.os, "name", "nt"):
                with ur._publish_lock(None, d, "agy", "0" * 16):
                    pass
            self.assertGreaterEqual(fake_msvcrt.locking.call_count, 2)


class TestRemediationRegressions(unittest.TestCase):
    """Targeted regression tests for UPG, Windows O_BINARY/UNC, races, and eviction."""

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX only")
    def test_upg_0775_ancestor_and_uid_map_parsing(self) -> None:
        uid = os.getuid()
        gid = os.getgid()
        st_upg = mock.MagicMock(st_uid=uid, st_gid=gid, st_mode=stat.S_IFDIR | 0o775)
        st_world = mock.MagicMock(st_uid=uid, st_gid=gid, st_mode=stat.S_IFDIR | 0o777)
        pw_rec = mock.MagicMock(pw_name="alice", pw_gid=gid)
        grp_upg = mock.MagicMock(gr_name="alice", gr_mem=[])
        grp_shared = mock.MagicMock(gr_name="staff", gr_mem=["bob"])

        with mock.patch.object(ur, "pwd") as m_pwd, mock.patch.object(ur, "grp") as m_grp:
            m_pwd.getpwuid.return_value = pw_rec
            m_grp.getgrgid.return_value = grp_upg
            self.assertTrue(ur.is_safe_posix_mode(st_upg))
            self.assertFalse(ur.is_safe_posix_mode(st_world))
            m_grp.getgrgid.return_value = grp_shared
            self.assertFalse(ur.is_safe_posix_mode(st_upg))

        # /proc/self/uid_map checks host_start (parts[1]), NOT ns_start (parts[0]).
        with mock.patch.object(ur.sys, "platform", "linux"):
            with mock.patch.object(ur.Path, "read_text", return_value="         0       1000          1\n"):
                trusted = ur._trusted_system_uids()
            self.assertIn(65534, trusted)
            with mock.patch.object(ur.Path, "read_text", return_value="         0          0 4294967295\n"):
                trusted_host = ur._trusted_system_uids()
            self.assertNotIn(65534, trusted_host)

    @unittest.skipUnless(hasattr(os, "getuid") and hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"), "POSIX statvfs only")
    def test_is_trusted_binary_owner_readonly_system_uid(self) -> None:
        ro_vfs = mock.MagicMock(f_flag=os.ST_RDONLY)
        rw_vfs = mock.MagicMock(f_flag=0)
        ro_dir = mock.MagicMock(st_mode=stat.S_IFDIR | 0o555, st_uid=113)
        rw_dir = mock.MagicMock(st_mode=stat.S_IFDIR | 0o755, st_uid=113)
        human_ro_dir = mock.MagicMock(st_mode=stat.S_IFDIR | 0o555, st_uid=1000)

        with mock.patch.object(ur.os, "getuid", return_value=2000), \
             mock.patch.object(ur.Path, "read_text", return_value="         0          0 4294967295\n"):
            with mock.patch.object(ur.sys, "platform", "linux"):
                # Current user and root are trusted on read-write mounts.
                with mock.patch.object(ur.os, "statvfs", return_value=rw_vfs), \
                     mock.patch.object(ur.os, "stat", return_value=rw_dir):
                    self.assertTrue(ur.is_trusted_binary_owner("/opt/tool", mock.MagicMock(st_uid=2000, st_mode=stat.S_IFREG | 0o755)))
                    self.assertTrue(ur.is_trusted_binary_owner("/opt/tool", mock.MagicMock(st_uid=0, st_mode=stat.S_IFREG | 0o755)))
                    # System UID with writable file or writable parent on rw mount is rejected.
                    self.assertFalse(ur.is_trusted_binary_owner("/opt/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o755)))
                    self.assertFalse(ur.is_trusted_binary_owner("/opt/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o555)))
                # System UID with 0555 file in 0555 system-owned dir on rw mount (e.g. immutable FUSE) is accepted.
                with mock.patch.object(ur.os, "statvfs", return_value=rw_vfs), \
                     mock.patch.object(ur.os, "stat", return_value=ro_dir):
                    self.assertTrue(ur.is_trusted_binary_owner("/mnt/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o555)))
                    self.assertFalse(ur.is_trusted_binary_owner("/mnt/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o755)))
                    self.assertFalse(ur.is_trusted_binary_owner("/mnt/tool", mock.MagicMock(st_uid=1000, st_mode=stat.S_IFREG | 0o555)))
                # 0555 parent owned by a human UID is rejected.
                with mock.patch.object(ur.os, "statvfs", return_value=rw_vfs), \
                     mock.patch.object(ur.os, "stat", return_value=human_ro_dir):
                    self.assertFalse(ur.is_trusted_binary_owner("/mnt/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o555)))
                # System UID (< 1000 on Linux) on ST_RDONLY mount is accepted; >= 1000 and nobody are rejected.
                with mock.patch.object(ur.os, "statvfs", return_value=ro_vfs):
                    self.assertTrue(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o755)))
                    self.assertTrue(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=999, st_mode=stat.S_IFREG | 0o755)))
                    self.assertFalse(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=1000, st_mode=stat.S_IFREG | 0o555)))
                    self.assertFalse(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=65534, st_mode=stat.S_IFREG | 0o555)))
                # statvfs + stat errors fail closed.
                with mock.patch.object(ur.os, "statvfs", side_effect=OSError("boom")), \
                     mock.patch.object(ur.os, "stat", side_effect=OSError("boom")):
                    self.assertFalse(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=113, st_mode=stat.S_IFREG | 0o555)))

            with mock.patch.object(ur.sys, "platform", "darwin"):
                with mock.patch.object(ur.os, "statvfs", return_value=ro_vfs):
                    self.assertTrue(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=301, st_mode=stat.S_IFREG | 0o555)))
                    self.assertFalse(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=500, st_mode=stat.S_IFREG | 0o555)))
                with mock.patch.object(ur.os, "statvfs", return_value=rw_vfs), \
                     mock.patch.object(ur.os, "stat", return_value=rw_dir):
                    self.assertFalse(ur.is_trusted_binary_owner("/ro/tool", mock.MagicMock(st_uid=301, st_mode=stat.S_IFREG | 0o555)))

    def test_windows_o_binary_and_unc_and_drive_relative_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            # Windows O_BINARY flag must be OR-ed into os.open on binary reads/writes (V-C3).
            seen_flags: List[int] = []
            real_open = os.open

            def spy_open(path, flags, *args, **kwargs):
                seen_flags.append(flags)
                return real_open(path, flags & ~0x8000, *args, **kwargs)

            with mock.patch.object(ur.os, "O_BINARY", 0x8000, create=True), \
                 mock.patch.object(ur.os, "open", side_effect=spy_open):
                res = ur.write_rollup(
                    harness="agy", canonical_root="/win", plugin_version="1.6.0",
                    pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                    source_watermark=_wm("win"),
                    rows=[("2026-12-20T10:00", "s1", 100, 20, 1, 1, 0.01)],
                    env=env, now=now,
                )
                self.assertEqual(res["status"], "exported")
                ur.read_rollups(env=env, now=now)
            self.assertTrue(any(f & 0x8000 for f in seen_flags), "Expected O_BINARY flag in os.open calls")

            # Post-tilde UNC, mixed-slash UNC, and Windows drive-relative paths rejected (V-M16).
            for bad in ("~///server/share", "//server\\share", "\\/server/share"):
                self.assertIsNone(ur.get_rollup_dir(env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": bad}), bad)
            with mock.patch.object(ur.os, "name", "nt"):
                self.assertIsNone(
                    ur.get_rollup_dir(env={"USERPROFILE": "C:\\Users\\alice", "TOKEN_USAGE_ROLLUP_DIR": "\\drive\\rel"})
                )

    def test_archive_cutoff_boundaries_superseded_writer_and_verified_at_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollup_dir = Path(tmp) / "rollups"
            env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir)}
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

            # V-H5: Phase 1 preserves 90d retention when remaining <= MAX_ACTIVE_ROWS; cutoff_day <= now_day.
            # 10 rows older than 90d + 35 rows within 90d (total 45 > MAX_ACTIVE_ROWS=40, remaining 35 > TARGET=20):
            # Phase 1 stops at 90d because 35 <= MAX_ACTIVE_ROWS (40) -> preserves full 90d retention!
            rows_120d = [
                ((now.date() - timedelta(days=d)).isoformat() + "T10:00", f"old{d}", 100, 10, 1, 1, 0.01)
                for d in range(120, 110, -1)
            ] + [
                ((now.date() - timedelta(days=d)).isoformat() + "T10:00", f"rec{d}", 100, 10, 1, 1, 0.01)
                for d in range(89, 54, -1)
            ]
            with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 40), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20):
                cutoff = ur._select_archive_cutoff(rows_120d, now.date(), None)
                self.assertEqual(cutoff, (now.date() - timedelta(days=ur.ARCHIVE_KEEP_DAYS_MIN)).isoformat())

            # All rows on today exceeding MAX_ACTIVE_ROWS: cutoff_day never exceeds now_day (cannot be tomorrow).
            rows_today = [("2026-12-20T10:00", f"t{i}", 100, 10, 1, 1, 0.01) for i in range(50)]
            with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 25), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20):
                cutoff_today = ur._select_archive_cutoff(rows_today, now.date(), None)
                self.assertIsNone(cutoff_today)

            # V-H4: Superseded writer (lower snapshot_seq) must NOT delete winner's archive file!
            old_and_new = [
                ((now.date() - timedelta(days=d)).isoformat() + "T10:00", f"o{d}", 1000, 100, 1, 1, 0.01)
                for d in range(250, 230, -1)
            ] + [
                ((now.date() - timedelta(days=d)).isoformat() + "T10:00", f"n{d}", 500, 50, 1, 1, 0.01)
                for d in range(15, 0, -1)
            ]
            with mock.patch.object(ur, "MAX_ACTIVE_ROWS", 25), mock.patch.object(ur, "ARCHIVE_TARGET_ROWS", 20):
                r_win = ur.write_rollup(
                    harness="agy", canonical_root="/race", plugin_version="1.6.0",
                    pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                    source_watermark=_wm("w2"), rows=old_and_new, env=env, now=now, snapshot_seq=2000,
                )
                self.assertEqual(r_win["status"], "exported")
                winner_archives = sorted(p.name for p in (rollup_dir / "archive").glob("*.sqlite3"))
                self.assertEqual(len(winner_archives), 1)

                r_late = ur.write_rollup(
                    harness="agy", canonical_root="/race", plugin_version="1.6.0",
                    pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                    source_watermark=_wm("w1"), rows=old_and_new, env=env, now=now, snapshot_seq=1000,
                )
                self.assertEqual(r_late["status"], "superseded")
                self.assertEqual(sorted(p.name for p in (rollup_dir / "archive").glob("*.sqlite3")), winner_archives)

            # V-H6: Stale _atomic_verified_at_refresh must not revert newer export W2.
            sid = r_win["own_source_id"]
            dir_fd, _dir_st = ur._open_verified_dir(rollup_dir)
            try:
                status = ur._atomic_verified_at_refresh(
                    dir_fd, rollup_dir, f"agy.{sid}.sqlite3", "agy", sid,
                    new_verified_at=ur.format_utc_iso(now + timedelta(minutes=30)),
                    snapshot_seq=2500,
                    expected_orig_seq=1000, expected_watermark=_wm("w1"),
                    env=env, check_enabled=None,
                )
                self.assertEqual(status, "superseded")
                status_missing = ur._atomic_verified_at_refresh(
                    dir_fd, rollup_dir, f"agy.{'0'*16}.sqlite3", "agy", "0" * 16,
                    new_verified_at=ur.format_utc_iso(now + timedelta(minutes=30)),
                    snapshot_seq=2500,
                    expected_orig_seq=1, expected_watermark=_wm("none"),
                    env=env, check_enabled=None,
                )
                self.assertEqual(status_missing, "aborted")
            finally:
                if dir_fd is not None:
                    os.close(dir_fd)

            # V-M16: check_enabled=False avoids creating rollup_dir at all; future buckets are dropped.
            uncreated = Path(tmp) / "never_made"
            res_dis = ur.write_rollup(
                harness="agy", canonical_root="/dis", plugin_version="1.6.0",
                pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                source_watermark=_wm("dis"), rows=[("2026-12-20T10:00", "s1", 10, 1, 1, 1, 0.01)],
                env={"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(uncreated)}, now=now,
                check_enabled=lambda: False,
            )
            self.assertEqual(res_dis["status"], "disabled")
            self.assertFalse(uncreated.exists())

            # V-M16: future bucket (> now + 24h) excluded from export so reader is not poisoned.
            res_fut = ur.write_rollup(
                harness="claude", canonical_root="/fut", plugin_version="1.5.0",
                pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                source_watermark=_wm("fut"),
                rows=[
                    ("2026-12-20T10:00", "ok", 100, 10, 1, 1, 0.01),
                    ("2026-12-22T10:00", "future", 9999, 999, 1, 1, 1.0),
                ],
                env=env, now=now,
            )
            self.assertEqual(res_fut["status"], "exported")
            self.assertEqual(res_fut["rows_written"], 1)

            # V-H9: delete_stale_peer_rollup returns uniform non-oracle error for missing/fresh/unreadable, deletes >7d stale.
            r_stale = ur.write_rollup(
                harness="codex", canonical_root="/stale-peer", plugin_version="1.2.0",
                pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                source_watermark=_wm("st"), rows=[("2026-12-01T10:00", "x", 50, 5, 1, 1, 0.01)],
                env=env, now=now - timedelta(days=10),
            )
            e_missing = ur.delete_stale_peer_rollup("codex", "a" * 16, env=env, now=now)
            e_fresh = ur.delete_stale_peer_rollup("agy", sid, env=env, now=now)
            self.assertFalse(e_missing["deleted"])
            self.assertFalse(e_fresh["deleted"])
            self.assertEqual(e_missing["error"], e_fresh["error"])

            e_ok = ur.delete_stale_peer_rollup(
                "codex", r_stale["own_source_id"], env=env, now=now
            )
            self.assertTrue(e_ok["deleted"], e_ok)
            self.assertTrue(e_ok["removed_active"])
            self.assertFalse((rollup_dir / f"codex.{r_stale['own_source_id']}.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()

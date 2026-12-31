#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for scripts/trust_state.py and portable locking / Windows PID checks."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mcp_server  # noqa: E402
import release_manifest as rm  # noqa: E402
import self_update  # noqa: E402
import token_usage  # noqa: E402
import trust_state as ts  # noqa: E402


def _make_release(
    *,
    host: str = "agy",
    channel: str = "stable",
    seq: int = 43,
    version: str = "1.7.0",
    boot_gen: int = 1,
    key_epoch: int = 1,
    salt: str = "v1",
) -> rm.VerifiedRelease:
    keys = rm.TrustedKeys(boot_gen, key_epoch, b"\x11" * 32, b"\x22" * 1952)
    payload = f"{host}:{channel}:{boot_gen}:{key_epoch}:{seq}:{version}:{salt}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    entries = {
        h: rm.HostReleaseEntry(
            host=h,
            tree_sha="a" * 40,
            version=version if h == host else "1.0.0",
            archive_filename=f"{h}-token-usage-{version}.zip",
            archive_size=1024,
            archive_sha256="b" * 64,
        )
        for h in rm.KNOWN_HOSTS
    }
    return rm.VerifiedRelease(
        product="token-usage",
        channel=channel,
        bootstrap_generation=boot_gen,
        key_epoch=key_epoch,
        release_sequence=seq,
        source_commit="c" * 40,
        manifest_bytes=payload,
        manifest_sha256=digest,
        hosts=entries,
        host_entry=entries[host],
        active_keys=keys,
    )


class TestTrustStatePersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state_dir = self.base / "state"
        self.trust_path = self.state_dir / "release-trust.json"

    def test_first_install_rollback_retry_conflict_and_unchanged_host_version(self) -> None:
        # First trusted installation: missing file returns None
        self.assertIsNone(ts.read_trust_record(self.trust_path, host="agy"))

        # Observe 43
        rel43 = _make_release(host="agy", seq=43, version="1.7.0", salt="a")
        out43 = ts.observe_verified_release(self.trust_path, rel43, installed_version="1.6.1")
        self.assertTrue(out43.advanced)
        self.assertFalse(out43.is_retry)
        self.assertTrue(out43.should_install)
        self.assertEqual(out43.record.highest_release_sequence, 43)

        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.lstat(self.trust_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(self.state_dir).st_mode), 0o700)

        # Observe 42 -> rollback rejected
        rel42 = _make_release(host="agy", seq=42, version="1.8.0", salt="old")
        with self.assertRaises(ts.TrustRollbackError):
            ts.observe_verified_release(self.trust_path, rel42, installed_version="1.6.1")

        # Repeat identical 43 -> retry permitted
        retry43 = ts.observe_verified_release(self.trust_path, rel43, installed_version="1.6.1")
        self.assertFalse(retry43.advanced)
        self.assertTrue(retry43.is_retry)
        self.assertTrue(retry43.should_install)

        # Same sequence 43 with different manifest digest -> conflict rejected
        conflict43 = _make_release(host="agy", seq=43, version="1.7.0", salt="tampered")
        with self.assertRaises(ts.TrustConflictError):
            ts.observe_verified_release(self.trust_path, conflict43, installed_version="1.6.1")

        # Release 44 only bumps another host (agy remains 1.7.0 == installed) -> advances trust without reinstall
        rel44 = _make_release(host="agy", seq=44, version="1.7.0", salt="other-host-only")
        out44 = ts.observe_verified_release(self.trust_path, rel44, installed_version="1.7.0")
        self.assertTrue(out44.advanced)
        self.assertFalse(out44.should_install)
        self.assertEqual(ts.read_trust_record(self.trust_path, host="agy").highest_release_sequence, 44)  # type: ignore[union-attr]

    def test_profile_isolation_and_mirror_switch_persistence(self) -> None:
        # Mirror switch uses the same state_dir -> sequence 43 still blocks 42
        env_mirror_a = {"TOKEN_USAGE_UPDATE_STATE_DIR": str(self.state_dir), "TOKEN_USAGE_UPDATE_REPO": "tytso/agy-token-usage"}
        env_mirror_b = {"TOKEN_USAGE_UPDATE_STATE_DIR": str(self.state_dir), "TOKEN_USAGE_UPDATE_REPO": "fork/agy-token-usage"}
        p_a = self_update.trust_state_path("agy", env_mirror_a)
        p_b = self_update.trust_state_path("agy", env_mirror_b)
        self.assertEqual(p_a, p_b)
        ts.observe_verified_release(p_a, _make_release(seq=43))
        with self.assertRaises(ts.TrustRollbackError):
            ts.observe_verified_release(p_b, _make_release(seq=42))

        # Separate profile has its own state_dir
        other_profile = self.base / "other-profile-state"
        p_other = self_update.trust_state_path("agy", {"TOKEN_USAGE_UPDATE_STATE_DIR": str(other_profile)})
        self.assertIsNone(ts.read_trust_record(p_other, host="agy"))
        out = ts.observe_verified_release(p_other, _make_release(seq=42))
        self.assertEqual(out.record.highest_release_sequence, 42)

    def test_concurrent_helpers_and_interrupted_write(self) -> None:
        errors = []

        def worker(seq: int) -> None:
            try:
                ts.observe_verified_release(self.trust_path, _make_release(seq=seq, version=f"1.7.{seq}"))
            except ts.TrustRollbackError:
                pass
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(s,)) for s in range(10, 25)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        rec = ts.read_trust_record(self.trust_path, host="agy")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.highest_release_sequence, 24)  # type: ignore[union-attr]

        # Interrupted write (os.replace fails) leaves prior valid record intact
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(ts.TrustStateError):
                ts.observe_verified_release(self.trust_path, _make_release(seq=25))
        self.assertEqual(ts.read_trust_record(self.trust_path, host="agy").highest_release_sequence, 24)  # type: ignore[union-attr]

    def test_hardening_rejects_symlinks_hardlinks_corrupt_unreadable_and_bad_perms(self) -> None:
        ts.observe_verified_release(self.trust_path, _make_release(seq=10))

        # Corrupt JSON fails closed (never silently resets)
        corrupt = self.base / "corrupt" / "release-trust.json"
        corrupt.parent.mkdir(mode=0o700)
        corrupt.write_text("{not valid json", encoding="utf-8")
        if hasattr(os, "chmod"):
            corrupt.chmod(0o600)
        with self.assertRaises(ts.TrustStateError):
            ts.read_trust_record(corrupt, host="agy")

        if hasattr(os, "getuid"):
            # Unsafe permissions (0644) rejected
            bad_perm = self.base / "badperm" / "release-trust.json"
            bad_perm.parent.mkdir(mode=0o700)
            bad_perm.write_bytes(self.trust_path.read_bytes())
            bad_perm.chmod(0o644)
            with self.assertRaises(ts.TrustStateError):
                ts.read_trust_record(bad_perm, host="agy")

            # Symlink rejected
            sym_dir = self.base / "sym"
            sym_dir.mkdir(mode=0o700)
            sym_file = sym_dir / "release-trust.json"
            sym_file.symlink_to(self.trust_path)
            with self.assertRaises(ts.TrustStateError):
                ts.read_trust_record(sym_file, host="agy")

            # Hard link rejected (st_nlink > 1)
            hl_dir = self.base / "hl"
            hl_dir.mkdir(mode=0o700)
            hl_file = hl_dir / "release-trust.json"
            hl_file.write_bytes(self.trust_path.read_bytes())
            hl_file.chmod(0o600)
            os.link(hl_file, hl_dir / "alias.json")
            with self.assertRaises(ts.TrustStateError):
                ts.read_trust_record(hl_file, host="agy")

            # Unreadable file rejected (if not running as root)
            if os.getuid() != 0:
                unreadable = self.base / "unreadable" / "release-trust.json"
                unreadable.parent.mkdir(mode=0o700)
                unreadable.write_bytes(self.trust_path.read_bytes())
                unreadable.chmod(0o000)
                self.addCleanup(lambda: unreadable.chmod(0o600))
                with self.assertRaises(ts.TrustStateError):
                    ts.read_trust_record(unreadable, host="agy")

    def test_token_usage_is_plugin_state_protects_trust_file(self) -> None:
        host = mcp_server.SELF_UPDATE_HOST
        env = {"HOME": str(self.base / "home"), "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.state_dir)}
        tpath = self_update.trust_state_path(host, env)
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text("{}", encoding="utf-8")
        self.assertTrue(token_usage._is_plugin_state(os.path.realpath(tpath), env=env))

    def test_windows_pid_alive_and_msvcrt_lock_semantics(self) -> None:
        # Verify Windows path uses _pid_alive_windows (never os.kill)
        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(os, "kill", side_effect=AssertionError("os.kill must not run on Windows")),
            mock.patch.object(self_update, "_pid_alive_windows", return_value=True) as win_alive,
        ):
            self.assertTrue(self_update._pid_alive(1234))
            win_alive.assert_called_once_with(1234)
        self.assertFalse(self_update._pid_alive(True))
        self.assertFalse(self_update._pid_alive(0))

        # Verify msvcrt locking path when fcntl is unavailable
        lock_calls = []

        class FakeMsvcrt:
            LK_NBLCK = 2
            LK_UNLCK = 0

            @staticmethod
            def locking(fd, mode, nbytes):
                lock_calls.append((mode, nbytes))

        with (
            mock.patch.object(self_update, "fcntl", None),
            mock.patch.object(self_update, "msvcrt", FakeMsvcrt),
        ):
            with self_update._start_lock(self.state_dir):
                pass
        self.assertEqual(lock_calls, [(FakeMsvcrt.LK_NBLCK, 1), (FakeMsvcrt.LK_UNLCK, 1)])

    def test_duplicate_keys_mismatched_scope_and_impossible_states_rejected(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Duplicate JSON key
        dup_path = self.state_dir / "dup.json"
        dup_path.write_text(
            '{"format":"token-usage-trust-state-v1","entries":{"agy:stable":{}, "agy:stable":{}}}',
            encoding="utf-8",
        )
        if hasattr(os, "chmod"):
            dup_path.chmod(0o600)
        with self.assertRaisesRegex(ts.TrustStateError, "Duplicate JSON key"):
            ts.read_trust_record(dup_path, host="agy")

        # Mismatched scope key
        import json

        scope_path = self.state_dir / "scope.json"
        scope_path.write_text(
            json.dumps({
                "format": ts.TRUST_STATE_FORMAT,
                "entries": {
                    "agy:stable": {
                        "host": "claude",
                        "channel": "stable",
                        "bootstrap_generation": 1,
                        "current_key_epoch": 1,
                        "highest_release_sequence": 5,
                        "manifest_sha256": "a" * 64,
                    }
                },
            }),
            encoding="utf-8",
        )
        if hasattr(os, "chmod"):
            scope_path.chmod(0o600)
        with self.assertRaisesRegex(ts.TrustStateError, "does not match scope"):
            ts.read_trust_record(scope_path, host="agy")

        # Impossible state: sequence 0 with non-empty digest
        imp_path = self.state_dir / "impossible.json"
        imp_path.write_text(
            json.dumps({
                "format": ts.TRUST_STATE_FORMAT,
                "entries": {
                    "agy:stable": {
                        "host": "agy",
                        "channel": "stable",
                        "bootstrap_generation": 1,
                        "current_key_epoch": 1,
                        "highest_release_sequence": 0,
                        "manifest_sha256": "a" * 64,
                    }
                },
            }),
            encoding="utf-8",
        )
        if hasattr(os, "chmod"):
            imp_path.chmod(0o600)
        with self.assertRaisesRegex(ts.TrustStateError, "Impossible trust state"):
            ts.read_trust_record(imp_path, host="agy")

    def test_unsafe_preexisting_state_dir_is_refused_without_chmod(self) -> None:
        if not hasattr(os, "getuid"):
            self.skipTest("POSIX mode check")
        shared = self.base / "shared-override"
        shared.mkdir(mode=0o755)
        sentinel = shared / "keep.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        mode_before = stat.S_IMODE(os.lstat(shared).st_mode)
        self.assertEqual(mode_before, 0o755)

        tpath = shared / "release-trust.json"
        with self.assertRaisesRegex(ts.TrustStateError, "unsafe permissions"):
            ts.observe_verified_release(tpath, _make_release(seq=1))
        # Mode and contents must be untouched (no silent chmod)
        self.assertEqual(stat.S_IMODE(os.lstat(shared).st_mode), mode_before)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        self.assertFalse(tpath.exists())

        # Unreadable/symlinked parent directory also rejected on read
        sym_parent = self.base / "sym-parent"
        sym_parent.symlink_to(shared)
        with self.assertRaises(ts.TrustStateError):
            ts.read_trust_record(sym_parent / "release-trust.json", host="agy")

    def test_two_process_lock_contention_busy_vs_io_error_and_retry(self) -> None:
        import subprocess

        ts.observe_verified_release(self.trust_path, _make_release(seq=5, version="1.7.0"))

        # Hold the single serialized lock in the current process and verify a
        # second process gets UpdateLockBusyError promptly (bounded wait).
        child_code = "\n".join([
            "import sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
            "import release_manifest as rm, self_update, trust_state as ts",
            "keys = rm.TrustedKeys(1, 1, b'\\x11'*32, b'\\x22'*1952)",
            "h = {x: rm.HostReleaseEntry(x, 'a'*40, '1.7.1', f'{x}-1.7.1.zip', 10, 'b'*64) for x in rm.KNOWN_HOSTS}",
            "rel = rm.VerifiedRelease('token-usage', 'stable', 1, 1, 6, 'c'*40, b'm', 'd'*64, h, h['agy'], keys)",
            "try:",
            f"    ts.observe_verified_release(Path({str(self.trust_path)!r}), rel, lock_timeout=0.15)",
            "except self_update.UpdateLockBusyError:",
            "    print('BUSY')",
            "    sys.exit(0)",
            "sys.exit(2)",
        ])
        with self_update._start_lock(self.state_dir):
            # Inside held lock, observe_verified_release_locked succeeds without recursive locking
            rel5 = _make_release(seq=5, version="1.7.0")
            retry = ts.observe_verified_release_locked(self.trust_path, rel5)
            self.assertTrue(retry.is_retry)
            proc = subprocess.run(
                [sys.executable, "-c", child_code],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertEqual(proc.stdout.strip(), "BUSY")

        # After lock release, the child succeeds cleanly
        proc2 = subprocess.run(
            [sys.executable, "-c", child_code.replace("print('BUSY')\n    sys.exit(0)", "sys.exit(3)") + ""],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc2.returncode, 2, proc2.stderr or proc2.stdout)
        self.assertEqual(ts.read_trust_record(self.trust_path, host="agy").highest_release_sequence, 6)  # type: ignore[union-attr]

        # Symlinked lock file fails with OSError (not UpdateLockBusyError)
        if hasattr(os, "symlink"):
            sym_dir = self.base / "sym-lock"
            sym_dir.mkdir(mode=0o700)
            target = self.base / "target.lock"
            target.write_text("", encoding="utf-8")
            (sym_dir / ".update.lock").symlink_to(target)
            with self.assertRaises(OSError) as ctx:
                with self_update._start_lock(sym_dir):
                    pass
            self.assertNotIsInstance(ctx.exception, self_update.UpdateLockBusyError)

    def test_concurrent_windows_lock_init_simulation(self) -> None:
        errors = []
        entered = []
        lock = threading.Lock()

        class FakeMsvcrt:
            LK_NBLCK = 2
            LK_UNLCK = 0

            @staticmethod
            def locking(fd, mode, nbytes):
                if mode == FakeMsvcrt.LK_NBLCK:
                    if not lock.acquire(blocking=False):
                        err = PermissionError(13, "locked")
                        err.winerror = 33
                        raise err
                else:
                    lock.release()

        def worker() -> None:
            try:
                with self_update._start_lock(self.state_dir, timeout=2.0):
                    entered.append(1)
            except Exception as exc:
                errors.append(exc)

        with (
            mock.patch.object(self_update, "fcntl", None),
            mock.patch.object(self_update, "msvcrt", FakeMsvcrt),
        ):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(entered), 4)

    def test_migration_and_bootstrap_generation_recovery_preserves_data_and_monotonicity(self) -> None:
        # Simulate migrating from an unsigned installation (< 1.7.0): preferences,
        # >30-day history, and rollup files already exist, while release-trust.json does not.
        data_dir = self.base / "plugin-data"
        data_dir.mkdir(parents=True)
        prefs = data_dir / "preferences.json"
        hist = data_dir / "history_index.sqlite3"
        rollup = self.base / "rollups" / "profile.sqlite3"
        rollup.parent.mkdir(parents=True)
        prefs.write_text('{"statusline": true}', encoding="utf-8")
        hist.write_text("older-than-30-days-history", encoding="utf-8")
        rollup.write_text("unified-rollup-data", encoding="utf-8")

        self.assertIsNone(ts.read_trust_record(self.trust_path, host="claude"))

        # 1. First verified release under bootstrap_generation=1 (seq 42, version 1.7.0)
        gen1_keys = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952)
        rel_g1 = _make_release(host="claude", seq=42, version="1.7.0", boot_gen=1, key_epoch=1)
        ts.observe_verified_release(self.trust_path, rel_g1, installed_version="1.6.1")

        # 2. Manual recovery: offline enrollment to bootstrap_generation=2 with replacement keys
        gen2_keys = rm.TrustedKeys(2, 1, b"\x33" * 32, b"\x44" * 1952)
        self.assertTrue(ts.enroll_bootstrap_generation(self.trust_path, gen2_keys, host="claude"))
        # Re-enrolling the same generation is a no-op
        self.assertFalse(ts.enroll_bootstrap_generation(self.trust_path, gen2_keys, host="claude"))

        rec_enrolled = ts.read_trust_record(self.trust_path, host="claude")
        assert rec_enrolled is not None
        self.assertEqual(rec_enrolled.bootstrap_generation, 2)
        self.assertEqual(rec_enrolled.current_key_epoch, 1)
        self.assertEqual(rec_enrolled.highest_release_sequence, 42)
        self.assertEqual(rec_enrolled.transition_digests, ())

        resolved, td = ts.resolve_starting_keys(gen2_keys, rec_enrolled)
        self.assertEqual(resolved.bootstrap_generation, 2)
        self.assertEqual(td, {})

        # 3. Restarting with an older generation-1 package cannot resume authority
        with self.assertRaises(ts.TrustRollbackError):
            ts.enroll_bootstrap_generation(self.trust_path, gen1_keys, host="claude")
        with self.assertRaises(ts.TrustRollbackError):
            ts.resolve_starting_keys(gen1_keys, rec_enrolled)
        rel_g1_retry = _make_release(host="claude", seq=43, version="1.7.1", boot_gen=1, key_epoch=1, salt="old-gen")
        with self.assertRaises(ts.TrustRollbackError):
            ts.observe_verified_release(self.trust_path, rel_g1_retry, installed_version="1.7.0")

        # 4. Monotonic highest_release_sequence (42) still rejects seq 41 and digest conflict at seq 42
        rel_g2_old = _make_release(host="claude", seq=41, version="1.7.1", boot_gen=2, key_epoch=1)
        with self.assertRaises(ts.TrustRollbackError):
            ts.observe_verified_release(self.trust_path, rel_g2_old, installed_version="1.7.0")
        rel_g2_conflict = _make_release(host="claude", seq=42, version="1.7.0", boot_gen=2, key_epoch=1, salt="fork")
        with self.assertRaises((ts.TrustRollbackError, ts.TrustConflictError)):
            ts.observe_verified_release(self.trust_path, rel_g2_conflict, installed_version="1.7.0")

        # 5. Signed gen-2 upgrade (seq 43, version 1.7.1) succeeds
        rel_g2_new = _make_release(host="claude", seq=43, version="1.7.1", boot_gen=2, key_epoch=1, salt="g2-new")
        out = ts.observe_verified_release(self.trust_path, rel_g2_new, installed_version="1.7.0")
        self.assertTrue(out.advanced)
        self.assertEqual(out.record.bootstrap_generation, 2)
        self.assertEqual(out.record.highest_release_sequence, 43)

        # 6. Downgrade back to bootstrap_generation=1 remains permanently rejected
        rec2 = ts.read_trust_record(self.trust_path, host="claude")
        with self.assertRaises(ts.TrustRollbackError):
            ts.resolve_starting_keys(gen1_keys, rec2)

        # Preferences, >30-day history_index.sqlite3, and unified rollups remain intact
        self.assertEqual(prefs.read_text(), '{"statusline": true}')
        self.assertEqual(hist.read_text(), "older-than-30-days-history")
        self.assertEqual(rollup.read_text(), "unified-rollup-data")

    def test_legacy_0755_default_dir_migration_and_explicit_override_protection(self) -> None:
        if not hasattr(os, "getuid") or not hasattr(os, "fchmod"):
            self.skipTest("POSIX mode migration test")
        fake_home = self.base / "legacy-home"
        # 1. Antigravity default MCP path (~/.gemini/config/token-usage/update) migrated 0755 -> 0700
        #    even though host_config_env() sets TOKEN_USAGE_UPDATE_STATE_DIR.
        agy_default = fake_home / ".gemini" / "config" / "token-usage" / "update"
        agy_default.mkdir(parents=True)
        os.chmod(agy_default, 0o755)
        (agy_default / "status.json").write_text("{}", encoding="utf-8")
        (agy_default / "update.log").write_text("log\n", encoding="utf-8")
        (agy_default / ".update.lock").write_bytes(b"")
        env_default = {
            "HOME": str(fake_home),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(agy_default),
        }
        rec = ts.read_trust_record(agy_default / "release-trust.json", host="agy", env=env_default)
        self.assertIsNone(rec)
        self.assertEqual(stat.S_IMODE(os.lstat(agy_default).st_mode), 0o700)
        self.assertEqual((agy_default / "status.json").read_text(), "{}")

        # 2. Explicit user override equal to default path is NEVER silently chmod'd,
        #    and prints path-specific chmod 700 diagnostic.
        import re

        os.chmod(agy_default, 0o755)
        env_explicit = {
            "HOME": str(fake_home),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(agy_default),
            "_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT": "1",
        }
        with self.assertRaisesRegex(ts.TrustStateError, f"chmod 700 {re.escape(str(agy_default))}"):
            ts.read_trust_record(agy_default / "release-trust.json", host="agy", env=env_explicit)
        self.assertEqual(stat.S_IMODE(os.lstat(agy_default).st_mode), 0o755)

        # 3. Group-writable (0775) default dir is rejected and not chmod'd.
        legacy_cli = fake_home / ".gemini" / "config" / "token-usage-update"
        legacy_cli.mkdir(parents=True)
        os.chmod(legacy_cli, 0o775)
        with self.assertRaisesRegex(ts.TrustStateError, "chmod 700"):
            ts.read_trust_record(legacy_cli / "release-trust.json", host="agy", env={"HOME": str(fake_home)})
        self.assertEqual(stat.S_IMODE(os.lstat(legacy_cli).st_mode), 0o775)

        # 4. Unexpected extra contents block silent migration of 0755 default dir.
        os.chmod(legacy_cli, 0o755)
        (legacy_cli / "unexpected.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(ts.TrustStateError):
            ts.read_trust_record(legacy_cli / "release-trust.json", host="agy", env={"HOME": str(fake_home)})
        self.assertEqual(stat.S_IMODE(os.lstat(legacy_cli).st_mode), 0o755)

        # 5. FIFO at release-trust.json fails closed without hanging (O_NONBLOCK).
        fifo_dir = self.base / "fifo-state"
        fifo_dir.mkdir(mode=0o700)
        fifo_path = fifo_dir / "release-trust.json"
        if hasattr(os, "mkfifo"):
            os.mkfifo(fifo_path, 0o600)
            with self.assertRaisesRegex(ts.TrustStateError, "not a regular file"):
                ts.read_trust_record(fifo_path, host="agy")

        # 6. Windows non-contention OSError is NOT retried as UpdateLockBusyError.
        import errno as _errno

        class FailingMsvcrt:
            LK_NBLCK = 2
            LK_UNLCK = 0

            @staticmethod
            def locking(fd, mode, nbytes):
                raise OSError(_errno.EIO, "disk i/o error")

        with (
            mock.patch.object(self_update, "fcntl", None),
            mock.patch.object(self_update, "msvcrt", FailingMsvcrt),
        ):
            with self.assertRaises(OSError) as io_ctx:
                with self_update._start_lock(self.state_dir, timeout=0.5):
                    pass
            self.assertNotIsInstance(io_ctx.exception, self_update.UpdateLockBusyError)

    def test_saved_floor_separated_from_transition_floor_and_conflict_merging(self) -> None:
        # 1. Delayed key rotation: observe old-key seq 44, then resolve_starting_keys keeps
        #    transition floor at 1 (NOT 44), allowing a transition with not_before_release_seq=43.
        rel44 = _make_release(host="agy", seq=44, version="1.7.0", key_epoch=1)
        ts.observe_verified_release(self.trust_path, rel44, installed_version="1.6.1")
        rec44 = ts.read_trust_record(self.trust_path, host="agy")
        assert rec44 is not None
        baked = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952, min_release_sequence=1)
        start, _ = ts.resolve_starting_keys(baked, rec44)
        self.assertEqual(start.min_release_sequence, 1)

        # Release 45 carrying epoch 2 with transition floor 43 succeeds;
        # afterwards transition floor becomes 43 (NOT 45), while rollback rejects seq 44.
        ep2_keys = rm.TrustedKeys(1, 2, b"\x33" * 32, b"\x44" * 1952, min_release_sequence=43)
        hosts = {h: rm.HostReleaseEntry(h, "a" * 40, "1.7.1", f"{h}-1.7.1.zip", 10, "b" * 64) for h in rm.KNOWN_HOSTS}
        rel45 = rm.VerifiedRelease(
            "token-usage", "stable", 1, 2, 45, "c" * 40, b"m45", "e" * 64, hosts, hosts["agy"], ep2_keys,
            transition_digests=((2, "f" * 64),),
        )
        ts.observe_verified_release(self.trust_path, rel45, installed_version="1.7.0")
        rec45 = ts.read_trust_record(self.trust_path, host="agy")
        assert rec45 is not None
        self.assertEqual(rec45.last_transition_floor, 43)
        start2, _ = ts.resolve_starting_keys(baked, rec45)
        self.assertEqual(start2.min_release_sequence, 43)
        self.assertEqual(start2.key_epoch, 2)
        with self.assertRaises(ts.TrustRollbackError):
            ts.observe_verified_release(self.trust_path, rel44, installed_version="1.7.0")

        # 2. Conflict merging: key_fork is never downgraded by manifest_collision (both orders).
        p_a = self.base / "conflict-a" / "release-trust.json"
        ts.record_conflict(p_a, host="agy", kind="key_fork", reason="fork", sequence=45)
        ts.record_conflict(p_a, host="agy", kind="manifest_collision", reason="coll", sequence=43)
        ra = ts.read_trust_record(p_a, host="agy")
        assert ra is not None and ra.conflict is not None
        self.assertEqual(ra.conflict["kind"], "key_fork")
        self.assertEqual(ra.conflict["sequence"], 45)

        p_b = self.base / "conflict-b" / "release-trust.json"
        ts.record_conflict(p_b, host="agy", kind="manifest_collision", reason="coll", sequence=43)
        ts.record_conflict(p_b, host="agy", kind="key_fork", reason="fork", sequence=41)
        rb = ts.read_trust_record(p_b, host="agy")
        assert rb is not None and rb.conflict is not None
        self.assertEqual(rb.conflict["kind"], "key_fork")
        self.assertEqual(rb.conflict["sequence"], 43)

        # Stale-generation writer rejected.
        p_gen = self.base / "conflict-gen" / "release-trust.json"
        ts.record_conflict(p_gen, host="agy", kind="manifest_collision", reason="g2", sequence=10, bootstrap_generation=2)
        with self.assertRaises(ts.TrustRollbackError):
            ts.record_conflict(p_gen, host="agy", kind="key_fork", reason="g1", sequence=20, bootstrap_generation=1)

        # Fresh profile rotated collision (key_epoch > 1, no active_keys) stores epoch=1 so reads work.
        p_fresh = self.base / "conflict-fresh" / "release-trust.json"
        ts.record_conflict(p_fresh, host="agy", kind="manifest_collision", reason="fresh", sequence=50, key_epoch=3)
        rf = ts.read_trust_record(p_fresh, host="agy")
        assert rf is not None
        self.assertEqual(rf.current_key_epoch, 1)
        start_f, _ = ts.resolve_starting_keys(baked, rf)
        self.assertEqual(start_f.key_epoch, 1)

    def test_offline_bootstrap_generation_enrollment_empty_existing_fastpath_and_helper(self) -> None:
        gen1 = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952)
        gen2 = rm.TrustedKeys(2, 1, b"\x55" * 32, b"\x66" * 1952)

        # 1. Normal startup (gen=1, file absent): lock-free no-op, zero .update.lock created.
        empty_dir = self.base / "gen-empty-1"
        t_empty1 = empty_dir / "release-trust.json"
        self.assertFalse(ts.enroll_bootstrap_generation(t_empty1, gen1, host="agy"))
        self.assertFalse(t_empty1.exists())
        self.assertFalse((empty_dir / ".update.lock").exists())

        # 2. Fresh profile with gen=2: creates generation-only record offline (seq=0, digest="").
        empty_dir2 = self.base / "gen-empty-2"
        t_empty2 = empty_dir2 / "release-trust.json"
        self.assertTrue(ts.enroll_bootstrap_generation(t_empty2, gen2, host="agy"))
        rec2 = ts.read_trust_record(t_empty2, host="agy")
        assert rec2 is not None
        self.assertEqual(rec2.bootstrap_generation, 2)
        self.assertEqual(rec2.highest_release_sequence, 0)
        self.assertEqual(rec2.manifest_sha256, "")
        # Older gen=1 is now permanently refused before any discovery call.
        with self.assertRaises(ts.TrustRollbackError):
            ts.enroll_bootstrap_generation(t_empty2, gen1, host="agy")
        with self.assertRaises(ts.TrustRollbackError):
            ts.resolve_starting_keys(gen1, rec2)

        # 3. Startup helper honors TOKEN_USAGE_DISABLE_PREFS_WRITE & _TOKEN_USAGE_INVALID_PROFILE,
        #    and DOES enroll even when TOKEN_USAGE_DISABLE_SELF_UPDATE=1.
        s_off = self.base / "gen-off"
        env_base = {"HOME": str(self.base), "TOKEN_USAGE_UPDATE_STATE_DIR": str(s_off)}
        with mock.patch.object(rm, "production_trusted_keys", return_value=gen2):
            self.assertIsNone(
                self_update.enroll_bootstrap_generation_on_startup(
                    "agy", env={**env_base, "TOKEN_USAGE_DISABLE_PREFS_WRITE": "1"}
                )
            )
            self.assertFalse((s_off / "release-trust.json").exists())
            self.assertIsNone(
                self_update.enroll_bootstrap_generation_on_startup(
                    "agy", env={**env_base, "_TOKEN_USAGE_INVALID_PROFILE": "1"}
                )
            )
            self.assertFalse((s_off / "release-trust.json").exists())
            self.assertIsNone(
                self_update.enroll_bootstrap_generation_on_startup(
                    "agy", env={**env_base, "TOKEN_USAGE_DISABLE_SELF_UPDATE": "1"}
                )
            )
            self.assertEqual(
                ts.read_trust_record(s_off / "release-trust.json", host="agy").bootstrap_generation,  # type: ignore[union-attr]
                2,
            )

        # 4. Existing record with seq=42 and retained conflict -> gen=2 preserves seq/digest
        #    while retiring old transitions and conflict; valid gen=2 seq=43 succeeds.
        p_ex = self.base / "gen-existing" / "release-trust.json"
        rel42 = _make_release(host="agy", seq=42, version="1.7.0", boot_gen=1, key_epoch=1)
        ts.observe_verified_release(p_ex, rel42, installed_version="1.6.1")
        ts.record_conflict(p_ex, host="agy", kind="manifest_collision", reason="old", sequence=42)
        self.assertTrue(ts.enroll_bootstrap_generation(p_ex, gen2, host="agy"))
        rec_up = ts.read_trust_record(p_ex, host="agy")
        assert rec_up is not None
        self.assertEqual(rec_up.bootstrap_generation, 2)
        self.assertEqual(rec_up.highest_release_sequence, 42)
        self.assertEqual(rec_up.manifest_sha256, rel42.manifest_sha256)
        self.assertIsNone(rec_up.conflict)
        self.assertEqual(rec_up.transition_digests, ())
        # Re-enrolling same gen=2 is lock-free no-op.
        self.assertFalse(ts.enroll_bootstrap_generation(p_ex, gen2, host="agy"))
        rel43_g2 = _make_release(host="agy", seq=43, version="1.7.1", boot_gen=2, key_epoch=1)
        out = ts.observe_verified_release(p_ex, rel43_g2, installed_version="1.7.0")
        self.assertTrue(out.advanced)

        # 5. Direct helper verify_and_stage_release enrolls gen=2 BEFORE calling fetch().
        p_h = self.base / "gen-helper" / "release-trust.json"
        seen_before_fetch = []

        def fetch_probe(url: str, max_bytes: int) -> bytes:
            r = ts.read_trust_record(p_h, host="agy")
            seen_before_fetch.append(r.bootstrap_generation if r else None)
            raise OSError("offline")

        work_h = self.base / "gen-helper-work"
        work_h.mkdir()
        st_h = self.base / "gen-helper-status.json"
        st_h.write_text("{}")
        ns = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(self.base),
                "--cli", "/fake/agy", "--repo", "tytso/agy-token-usage",
                "--work-dir", str(work_h), "--status-file", str(st_h),
            ]
        )
        helper = self_update._Helper(ns, fetch=fetch_probe)
        with self.assertRaises(OSError):
            helper.verify_and_stage_release(trusted_keys=gen2, trust_path=p_h, installed_version="1.7.0")
        self.assertEqual(seen_before_fetch, [2])

        # 6. Write failure returns diagnostic string cleanly (does not raise).
        with mock.patch.object(ts, "enroll_bootstrap_generation", side_effect=ts.TrustStateError("EROFS")):
            err = self_update.enroll_bootstrap_generation_on_startup("agy", env=env_base)
            self.assertIsNotNone(err)
            self.assertIn("EROFS", err)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

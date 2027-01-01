#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for scripts/self_update.py (plugin self-update from GitHub)."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mcp_server  # noqa: E402
import self_update  # noqa: E402

# The module tests drive the agy flow (the most involved one) in every variant
# of the plugin; self_update.py is identical across variants.
HOST = "agy"
MANIFEST = self_update.HOSTS[HOST]["manifest"]


def _call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Call mcp_server._handle_tool_call, which returns a tuple in some variants."""
    result = mcp_server._handle_tool_call({"name": name, "arguments": arguments})
    return result[0] if isinstance(result, tuple) else result


def _completed(cmd: List[str], rc: int = 0, out: str = "", err: str = "") -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess(cmd, rc, out, err)


def _tarball(files: Dict[str, str], top: str = "agy-token-usage-main", extra=None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        d = tarfile.TarInfo(top)
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tar.addfile(d)
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tar.addfile(info, io.BytesIO(b""))
    return buf.getvalue()


class FakeRunner:
    """Records CLI invocations and answers plugin/marketplace list queries.

    Registration (`listed`, `marketplaces`), active install/running root metadata
    (`active_install`, `running_root`), raw output overrides (`list_stdout`,
    `marketplace_stdout`), CLI errors (`fail_on`), and post-mutation hooks
    (`after_call`, `fail_after_mutation`) are kept independently controllable so
    tests can model unexpected JSON shapes, CLI failures, and partial mutations.
    """

    def __init__(
        self,
        listed: Any = None,
        fail_on: Optional[List[str]] = None,
        marketplaces: Any = None,
        *,
        list_stdout: Optional[str] = None,
        marketplace_stdout: Optional[str] = None,
        active_install: Any = None,
        running_root: Optional[Path] = None,
        after_call: Any = None,
        fail_after_mutation: Optional[List[str]] = None,
    ):
        self.listed = listed if listed is not None else []
        self.fail_on = list(fail_on or [])
        self.marketplaces = marketplaces if marketplaces is not None else []
        self.list_stdout = list_stdout
        self.marketplace_stdout = marketplace_stdout
        self.active_install = active_install
        self.running_root = running_root
        self.after_call = after_call
        self.fail_after_mutation = list(fail_after_mutation or [])
        self.calls: List[List[str]] = []
        self.cwds: List[Optional[str]] = []

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        self.cwds.append(kwargs.get("cwd"))
        joined = " ".join(cmd[1:])
        for i, pattern in enumerate(self.fail_on):
            if joined.startswith(pattern):
                del self.fail_on[i]
                return _completed(cmd, rc=1, err=f"boom: {pattern}")
        if joined == "plugin list --json" or (
            cmd[1:3] == ["plugin", "list"] and "--json" in cmd[3:]
        ):
            out = self.list_stdout if self.list_stdout is not None else json.dumps(self.listed)
            return _completed(cmd, out=out)
        if joined == "plugin marketplace list --json":
            out = (
                self.marketplace_stdout
                if self.marketplace_stdout is not None
                else json.dumps(self.marketplaces)
            )
            return _completed(cmd, out=out)
        if self.after_call is not None:
            self.after_call(cmd, self)
        for i, pattern in enumerate(self.fail_after_mutation):
            if joined.startswith(pattern):
                del self.fail_after_mutation[i]
                return _completed(cmd, rc=1, err=f"post-mutation boom: {pattern}")
        return _completed(cmd)

    def subcommands(self) -> List[str]:
        return [
            " ".join(c[1:])
            for c in self.calls
            if c[1:3] != ["plugin", "list"] and c[1:4] != ["plugin", "marketplace", "list"]
        ]


class DeletingRunner(FakeRunner):
    """Like subprocess.run, refuses a missing cwd; `plugin uninstall` deletes the plugin root.

    When `data_dir` is given (simulating Claude's `CLAUDE_PLUGIN_DATA`),
    `plugin uninstall` also deletes `data_dir` unless `--keep-data` is passed.
    `cache_dir` models a host cache directory independently from registration
    (`listed` / `marketplaces`) and `running_root`.
    `raise_on` patterns raise OSError once, as a CLI that cannot be started would.
    """

    def __init__(
        self,
        root: Path,
        raise_on: Optional[List[str]] = None,
        data_dir: Optional[Path] = None,
        listed: Any = None,
        marketplaces: Any = None,
        *,
        cache_dir: Optional[Path] = None,
        list_stdout: Optional[str] = None,
        marketplace_stdout: Optional[str] = None,
        active_install: Any = None,
        running_root: Optional[Path] = None,
        after_call: Any = None,
        fail_on: Optional[List[str]] = None,
        fail_after_mutation: Optional[List[str]] = None,
    ):
        super().__init__(
            listed=listed,
            fail_on=fail_on,
            marketplaces=marketplaces,
            list_stdout=list_stdout,
            marketplace_stdout=marketplace_stdout,
            active_install=active_install,
            running_root=running_root,
            after_call=after_call,
            fail_after_mutation=fail_after_mutation,
        )
        self.root = root
        self.data_dir = data_dir
        self.cache_dir = cache_dir
        self.raise_on = list(raise_on or [])
        self.cwds: List[Optional[str]] = []

    def __call__(self, cmd, **kwargs):
        cwd = kwargs.get("cwd")
        self.cwds.append(cwd)
        if cwd is not None and not Path(cwd).is_dir():
            raise FileNotFoundError(2, "No such file or directory", str(cwd))
        joined = " ".join(list(cmd)[1:])
        for i, pattern in enumerate(self.raise_on):
            if joined.startswith(pattern):
                del self.raise_on[i]
                raise PermissionError(13, "Permission denied", str(cmd[0]))
        if joined.startswith("plugin uninstall"):
            if self.root.exists():
                shutil.rmtree(self.root)
            if self.data_dir is not None and "--keep-data" not in cmd and self.data_dir.exists():
                shutil.rmtree(self.data_dir)
        return super().__call__(cmd, **kwargs)


class SelfUpdateTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self_update.clear_check_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.home.mkdir()
        self.root = self.home / ".gemini" / "config" / "plugins" / "token-usage"
        (self.root / Path(MANIFEST).parent).mkdir(parents=True, exist_ok=True)
        (self.root / MANIFEST).write_text(json.dumps({"name": "token-usage", "version": "1.4.0"}))
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "mcp_server.py").write_text("# old\n")
        fake_cli = base / "agy"
        fake_cli.write_text("#!/bin/sh\n")
        fake_cli.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "PATH": "/nonexistent",
            "AGY_BIN": str(fake_cli),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(base / "state"),
        }
        self.listed = [{"name": "token-usage", "version": "1.4.0", "path": str(self.root)}]

    def fetch_manifest(self, version: str = "1.5.0", name: str = "token-usage"):
        def fetch(url: str, max_bytes: int) -> bytes:
            self.assertIn("releases/latest/download/token-usage-release.json", url)
            return json.dumps({"mock_version": version, "mock_name": name}).encode()

        return fetch

    def _mock_verify_envelope(self, raw: bytes, *, host: str, trusted_keys, **kwargs):
        import hashlib
        import release_manifest as rm

        data = json.loads(raw.decode("utf-8"))
        if data.get("mock_name", "token-usage") != "token-usage":
            raise rm.ManifestError(f"Manifest product {data.get('mock_name')!r} != 'token-usage'")
        ver = data["mock_version"]
        seq = data.get("mock_seq", 42)
        zbytes = data.get("mock_zip_bytes", b"PK\x03\x04dummy")
        if isinstance(zbytes, str):
            zbytes = zbytes.encode("latin1")
        entry = rm.HostReleaseEntry(
            host=host,
            tree_sha="1" * 40,
            version=ver,
            archive_filename=f"{host}-token-usage-{ver}.zip",
            archive_size=len(zbytes),
            archive_sha256=hashlib.sha256(zbytes).hexdigest(),
        )
        return rm.VerifiedRelease(
            product="token-usage",
            channel="stable",
            bootstrap_generation=trusted_keys.bootstrap_generation,
            key_epoch=trusted_keys.key_epoch,
            release_sequence=seq,
            source_commit="a" * 40,
            manifest_bytes=raw,
            manifest_sha256=hashlib.sha256(raw).hexdigest(),
            hosts={h: entry for h in rm.KNOWN_HOSTS},
            host_entry=entry,
            active_keys=trusted_keys,
        )


class TestVersionParsing(unittest.TestCase):
    def test_parse_version(self) -> None:
        self.assertEqual(self_update.parse_version("1.4.0"), ((1, 4, 0), 1))
        self.assertEqual(self_update.parse_version("v1.5"), ((1, 5, 0), 1))
        self.assertEqual(self_update.parse_version("2.0.0-beta.1"), ((2, 0, 0), 0))
        self.assertIsNone(self_update.parse_version("latest"))
        self.assertIsNone(self_update.parse_version(None))
        self.assertGreater(self_update.parse_version("1.10.0"), self_update.parse_version("1.9.9"))
        self.assertLess(self_update.parse_version("1.5.0-beta.1"), self_update.parse_version("1.5.0"))

    def test_normalize_repo(self) -> None:
        self.assertEqual(self_update.normalize_repo("tytso/agy-token-usage"), "tytso/agy-token-usage")
        self.assertEqual(
            self_update.normalize_repo("https://github.com/tytso/agy-token-usage.git/"),
            "tytso/agy-token-usage",
        )
        for bad in ("justone", "a/b/c", "../evil", "owner/repo with space", ""):
            with self.assertRaises(ValueError):
                self_update.normalize_repo(bad)


class TestNormalizeRef(unittest.TestCase):
    def test_refs(self) -> None:
        for ref in ("main", "v1.5.0", "feature/x"):
            self.assertEqual(self_update.normalize_ref(ref), ref)
        for ref in ("", "../evil", "main?foo=1", "main#frag", "a..b", "main%2f..", "main\n", "/main",
                    "main/", ".main", "a//b", "a b", "x.lock", "a@{1}", "x" * 129):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self_update.normalize_ref(ref)


class TestCheckForUpdate(SelfUpdateTestBase):
    def setUp(self) -> None:
        super().setUp()
        import release_manifest as rm

        self._rm_patch = mock.patch.object(rm, "verify_release_envelope", side_effect=self._mock_verify_envelope)
        self._rm_patch.start()
        self.addCleanup(self._rm_patch.stop)

    def test_update_available_and_managed(self) -> None:
        runner = FakeRunner(self.listed)
        report = self_update.check_for_update(HOST, self.root, env=self.env, fetch=self.fetch_manifest(), runner=runner)
        self.assertEqual(report["installed_version"], "1.4.0")
        self.assertEqual(report["latest_version"], "1.5.0")
        self.assertTrue(report["update_available"])
        self.assertTrue(report["can_update"])
        self.assertTrue(report["verified"])
        self.assertFalse(report["ahead_of_signed_release"])
        self.assertFalse(report["update_running"])
        self.assertFalse(report["source_overridden"])

    def test_installed_ahead_of_signed_release(self) -> None:
        report = self_update.check_for_update(
            HOST, self.root, env=self.env, fetch=self.fetch_manifest("1.3.0"), runner=FakeRunner(self.listed)
        )
        self.assertFalse(report["update_available"])
        self.assertTrue(report["ahead_of_signed_release"])

    def test_bad_signature_and_missing_pin_rejected(self) -> None:
        import release_manifest as rm

        self._rm_patch.stop()
        try:
            # Real verifier rejects unsigned/bad JSON
            report = self_update.check_for_update(
                HOST,
                self.root,
                env=self.env,
                fetch=lambda url, max_bytes: b'{"format":"bad"}',
                runner=FakeRunner(self.listed),
            )
            self.assertIn("check_error", report)
            self.assertFalse(report["verified"])
            self.assertFalse(report["update_available"])

            # Missing/corrupted pinned key fails closed
            with mock.patch.object(rm, "PRODUCTION_ED25519_PUBLIC_KEY_B64", ""):
                report2 = self_update.check_for_update(
                    HOST,
                    self.root,
                    env=self.env,
                    fetch=lambda url, max_bytes: b"{}",
                    runner=FakeRunner(self.listed),
                )
                self.assertIn("check_error", report2)
                self.assertFalse(report2["update_available"])
        finally:
            self._rm_patch.start()

    def test_source_overridden_only_for_other_repo_or_ref(self) -> None:
        def fetch(url: str, max_bytes: int) -> bytes:
            return json.dumps({"mock_name": "token-usage", "mock_version": "1.5.0"}).encode()

        default_repo = self_update.HOSTS[HOST]["repo"]
        cases = [
            ({"TOKEN_USAGE_UPDATE_REPO": f"https://github.com/{default_repo.upper()}.git"}, False, False),
            ({"TOKEN_USAGE_UPDATE_REF": "main"}, False, False),
            ({"TOKEN_USAGE_UPDATE_REF": "test-self-update"}, False, True),
            ({"TOKEN_USAGE_UPDATE_REPO": "someone/fork"}, True, False),
        ]
        for extra, expected_overridden, expected_err in cases:
            with self.subTest(extra=extra):
                self_update.clear_check_cache()
                report = self_update.check_for_update(
                    HOST, self.root, env={**self.env, **extra}, fetch=fetch, runner=FakeRunner(self.listed)
                )
                if expected_err:
                    self.assertIn("not supported", report.get("check_error", ""))
                else:
                    self.assertEqual(report["source_overridden"], expected_overridden)

    def test_up_to_date(self) -> None:
        report = self_update.check_for_update(
            HOST, self.root, env=self.env, fetch=self.fetch_manifest("1.4.0"), runner=FakeRunner(self.listed)
        )
        self.assertFalse(report["update_available"])

    def test_dev_checkout_cannot_update(self) -> None:
        other = [{"name": "token-usage", "path": str(self.home / "elsewhere")}]
        report = self_update.check_for_update(
            HOST, self.root, env=self.env, fetch=self.fetch_manifest(), runner=FakeRunner(other)
        )
        self.assertTrue(report["update_available"])
        self.assertFalse(report["can_update"])
        self.assertIn("development checkout", report["cannot_update_reason"])

    def test_fetch_error_reported_and_not_cached(self) -> None:
        def broken(url: str, max_bytes: int) -> bytes:
            raise OSError("offline")

        report = self_update.check_for_update(HOST, self.root, env=self.env, fetch=broken, runner=FakeRunner(self.listed))
        self.assertIn("offline", report["check_error"])
        self.assertFalse(report["update_available"])
        report = self_update.check_for_update(
            HOST, self.root, env=self.env, fetch=self.fetch_manifest(), runner=FakeRunner(self.listed)
        )
        self.assertTrue(report["update_available"])

    def test_wrong_plugin_name_rejected(self) -> None:
        report = self_update.check_for_update(
            HOST, self.root, env=self.env, fetch=self.fetch_manifest(name="evil"), runner=FakeRunner(self.listed)
        )
        self.assertIn("check_error", report)
        self.assertFalse(report["update_available"])

    def test_result_cached_unless_forced(self) -> None:
        calls = []

        def counting(url: str, max_bytes: int) -> bytes:
            calls.append(url)
            return json.dumps({"mock_name": "token-usage", "mock_version": "1.5.0"}).encode()

        for force in (False, False, True):
            self_update.check_for_update(HOST, self.root, force=force, env=self.env, fetch=counting, runner=FakeRunner(self.listed))
        self.assertEqual(len(calls), 2)

    def test_disabled_by_env(self) -> None:
        env = dict(self.env, TOKEN_USAGE_DISABLE_SELF_UPDATE="1")
        report = self_update.check_for_update(HOST, self.root, env=env, fetch=self.fetch_manifest(), runner=FakeRunner(self.listed))
        self.assertFalse(report["can_update"])
        result = self_update.start_update(HOST, self.root, env=env, runner=FakeRunner(self.listed))
        self.assertFalse(result["started"])

    def test_missing_cli(self) -> None:
        env = dict(self.env)
        env.pop("AGY_BIN")
        env["HOME"] = str(self.home)
        with mock.patch.object(self_update.Path, "is_file", return_value=False):
            ok, reason, _ = self_update.managed_install(HOST, self.root, env=env, runner=FakeRunner(self.listed))
        self.assertFalse(ok)
        self.assertIn("not found", reason)

    def test_find_cli_rejects_relative_and_world_writable_binaries(self) -> None:
        self.assertIsNone(self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": "relative/agy"}))
        if hasattr(os, "getuid"):
            bad_bin = Path(self.tmp.name) / "world_writable_agy"
            bad_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(bad_bin, 0o777)
            self.assertIsNone(
                self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": str(bad_bin)})
            )

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX only")
    def test_find_cli_upg_0775_symlinks_uid_map_and_windows_unc(self) -> None:
        upg_bin = Path(self.tmp.name) / "upg_agy"
        upg_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(upg_bin, 0o775)
        shim_link = Path(self.tmp.name) / "shim_agy"
        shim_link.symlink_to(upg_bin)

        gid = os.lstat(upg_bin).st_gid
        pw_rec = mock.MagicMock(pw_name="alice", pw_gid=gid)
        grp_upg = mock.MagicMock(gr_name="alice", gr_mem=[])
        grp_shared = mock.MagicMock(gr_name="shared", gr_mem=["bob"])
        grp_admin = mock.MagicMock(gr_name="admin", gr_mem=["alice", "bob"])

        # UPG 0775 binary accepted; symlink preserves raw path (for Volta/asdf/Homebrew shims).
        with mock.patch.object(self_update, "pwd") as m_pwd, mock.patch.object(self_update, "grp") as m_grp:
            m_pwd.getpwuid.return_value = pw_rec
            m_grp.getgrgid.return_value = grp_upg
            self.assertEqual(
                self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": str(upg_bin)}),
                str(upg_bin),
            )
            self.assertEqual(
                self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": str(shim_link)}),
                str(shim_link),
            )
            # Non-UPG multi-member group 0775 rejected on Linux.
            m_grp.getgrgid.return_value = grp_shared
            with mock.patch.object(self_update.sys, "platform", "linux"):
                self.assertIsNone(
                    self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": str(upg_bin)})
                )
            # macOS Homebrew admin group 0775 accepted.
            m_grp.getgrgid.return_value = grp_admin
            with mock.patch.object(self_update.sys, "platform", "darwin"):
                self.assertEqual(
                    self_update.find_cli(HOST, env={"HOME": str(self.home), "PATH": "/nonexistent", "AGY_BIN": str(upg_bin)}),
                    str(upg_bin),
                )

        # /proc/self/uid_map uses host_start (parts[1]), not ns_start (parts[0]).
        with mock.patch.object(self_update.sys, "platform", "linux"):
            with mock.patch.object(self_update.Path, "read_text", return_value="         0       1000          1\n"):
                self.assertIn(65534, self_update._trusted_binary_uids())
            with mock.patch.object(self_update.Path, "read_text", return_value="         0          0 4294967295\n"):
                self.assertNotIn(65534, self_update._trusted_binary_uids())

        # Read-only system-owned executables (ST_RDONLY mount or 0555 inside 0555 system dir) are trusted.
        if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
            ro_vfs = mock.MagicMock(f_flag=os.ST_RDONLY)
            rw_vfs = mock.MagicMock(f_flag=0)
            ro_bin = Path(self.tmp.name) / "ro_system_cli"
            ro_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(ro_bin, 0o555)
            real_stat = os.stat
            ro_bin_real = os.path.realpath(str(ro_bin))
            ro_dir_real = os.path.dirname(ro_bin_real)

            def _fake_stat(uid: int, mode: int = stat.S_IFREG | 0o555, dir_mode: Optional[int] = None, dir_uid: Optional[int] = None):
                def _inner(path, *args, **kwargs):
                    rp = os.path.realpath(str(path))
                    if rp == ro_bin_real:
                        return mock.MagicMock(st_mode=mode, st_uid=uid, st_gid=65534)
                    if dir_mode is not None and rp == ro_dir_real:
                        return mock.MagicMock(st_mode=dir_mode, st_uid=uid if dir_uid is None else dir_uid, st_gid=65534)
                    return real_stat(path, *args, **kwargs)
                return _inner

            with mock.patch.object(self_update.os, "getuid", return_value=2000), \
                 mock.patch.object(self_update.Path, "read_text", return_value="         0          0 4294967295\n"):
                with mock.patch.object(self_update.sys, "platform", "linux"):
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(113)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=ro_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertEqual(res, str(ro_bin), reason)
                        self.assertIsNone(reason)
                    # Immutable 0555 binary in 0555 system-owned dir on a rw mount is accepted.
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(113, stat.S_IFREG | 0o555, stat.S_IFDIR | 0o555)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=rw_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertEqual(res, str(ro_bin), reason)
                    # Writable parent dir (0700 tmp dir) on a rw mount is rejected.
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(113)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=rw_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertIsNone(res)
                        self.assertIn("untrusted", reason or "")
                    # Writable binary (0755) inside 0555 dir on a rw mount is rejected.
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(113, stat.S_IFREG | 0o755, stat.S_IFDIR | 0o555)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=rw_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertIsNone(res)
                        self.assertIn("untrusted", reason or "")
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(1000, stat.S_IFREG | 0o555, stat.S_IFDIR | 0o555)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=ro_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertIsNone(res)
                        self.assertIn("untrusted", reason or "")
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(113, stat.S_IFREG | 0o777)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=ro_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertIsNone(res)
                        self.assertIn("unsafe permissions", reason or "")
                with mock.patch.object(self_update.sys, "platform", "darwin"):
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(301)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=ro_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertEqual(res, str(ro_bin), reason)
                    with mock.patch.object(self_update.os, "stat", side_effect=_fake_stat(500)), \
                         mock.patch.object(self_update.os, "statvfs", return_value=ro_vfs):
                        res, reason = self_update._validate_cli_binary_with_reason(str(ro_bin))
                        self.assertIsNone(res)
                        self.assertIn("untrusted", reason or "")

        # Windows UNC paths rejected.
        with mock.patch.object(self_update.os, "name", "nt"):
            for unc in ("\\\\attacker\\share\\agy.exe", "//attacker/share/agy.exe"):
                res, reason = self_update._validate_cli_binary_with_reason(unc)
                self.assertIsNone(res, unc)
                self.assertTrue(reason, unc)

    def test_state_dir_rejects_unsafe_env_and_disabled_reason(self) -> None:
        fallback = self.home / ".gemini" / "config" / "token-usage-update"
        for bad in ("relative/dir", "${PLUGIN_DATA}/update", "/tmp/bad\ndir", "/tmp/bad\x00dir"):
            self.assertEqual(
                self_update.state_dir("agy", {"HOME": str(self.home), "TOKEN_USAGE_UPDATE_STATE_DIR": bad}),
                fallback,
                bad,
            )
        self.assertIn("host.json", self_update.self_update_disabled_reason({"TOKEN_USAGE_DISABLE_SELF_UPDATE": "1", "_TOKEN_USAGE_HOST_DISABLE_SELF_UPDATE": "1"}))
        self.assertIn("TOKEN_USAGE_DISABLE_SELF_UPDATE", self_update.self_update_disabled_reason({"TOKEN_USAGE_DISABLE_SELF_UPDATE": "1"}))

    def test_agy_state_dir_uses_plugin_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            alt_data = Path(tmp) / "data" / "agy-alt"
            env = {"HOME": str(Path(tmp) / "h"), "PLUGIN_DATA": str(alt_data)}
            self.assertEqual(self_update.state_dir("agy", env), alt_data / "update")

    def test_invalid_repo_env_reported_cleanly(self) -> None:
        env = dict(self.env, TOKEN_USAGE_UPDATE_REPO="not/a/valid/repo")
        report = self_update.check_for_update(HOST, self.root, env=env, fetch=self.fetch_manifest(), runner=FakeRunner(self.listed))
        self.assertIn("Invalid GitHub repository", report["check_error"])
        result = self_update.start_update(HOST, self.root, env=env, runner=FakeRunner(self.listed))
        self.assertFalse(result["started"])
        self.assertIn("Invalid GitHub repository", result["error"])

    def test_running_version_behind_installed_marks_restart_required(self) -> None:
        report = self_update.check_for_update(
            HOST,
            self.root,
            env=self.env,
            fetch=self.fetch_manifest("1.4.0"),
            runner=FakeRunner(self.listed),
            running_version="1.3.0",
        )
        self.assertFalse(report["update_available"])
        self.assertEqual(report["running_version"], "1.3.0")
        self.assertTrue(report["restart_required"])


class TestCodexManagedPath(unittest.TestCase):
    def test_codex_cache_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / ".codex"
            root = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.0.0"
            root.mkdir(parents=True)
            env = {"HOME": tmp, "CODEX_HOME": str(codex_home), "CODEX_BIN": "/bin/echo", "PATH": "/nonexistent"}
            codex_runner = FakeRunner(
                listed={
                    "installed": [
                        {
                            "pluginId": "token-usage@teds-token-usage",
                            "version": "1.0.0",
                            "marketplaceSource": {"sourceType": "local", "source": str(codex_home / "plugins" / "local-marketplaces" / "teds-token-usage")},
                        }
                    ],
                    "available": [],
                }
            )
            ok, _, details = self_update.managed_install("codex", root, env=env, runner=codex_runner)
            self.assertTrue(ok)
            self.assertEqual(details["plugin_id"], "token-usage@teds-token-usage")
            # Unlisted / stale cache fails closed
            ok, reason, _ = self_update.managed_install("codex", root, env=env, runner=FakeRunner({"installed": []}))
            self.assertFalse(ok)
            self.assertIn("stale cache", reason)
            ok, reason, _ = self_update.managed_install("codex", Path(tmp) / "checkout", env=env, runner=codex_runner)
            self.assertFalse(ok)
            self.assertIn("development checkout", reason)
            wrong_name = codex_home / "plugins" / "cache" / "teds-token-usage" / "other-plugin" / "1.0.0"
            wrong_name.mkdir(parents=True)
            ok, reason, _ = self_update.managed_install("codex", wrong_name, env=env, runner=codex_runner)
            self.assertFalse(ok)
            self.assertIn("Unexpected Codex plugin cache path", reason)
            shallow = codex_home / "plugins" / "cache" / "teds-token-usage"
            ok, _, _ = self_update.managed_install("codex", shallow, env=env, runner=codex_runner)
            self.assertFalse(ok)


class TestClaudeManagedPath(unittest.TestCase):
    def test_claude_install_path_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".claude" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.3.0"
            root.mkdir(parents=True)
            listed = [
                {"id": "other@x", "installPath": str(root)},
                {"id": "token-usage@teds-token-usage", "scope": "user", "installPath": str(root)},
            ]
            env = {"HOME": tmp, "CLAUDE_BIN": "/bin/echo", "PATH": "/nonexistent"}
            ok, _, details = self_update.managed_install("claude", root, env=env, runner=FakeRunner(listed))
            self.assertTrue(ok)
            self.assertEqual(details["plugin_id"], "token-usage@teds-token-usage")
            self.assertEqual(details["marketplace"], "teds-token-usage")
            self.assertEqual(details["scope"], "user")
            # Dict wrapper {"plugins": [...]} is also accepted.
            ok, _, _ = self_update.managed_install("claude", root, env=env, runner=FakeRunner({"plugins": listed}))
            self.assertTrue(ok)
            ok, _, _ = self_update.managed_install("claude", Path(tmp) / "checkout", env=env, runner=FakeRunner(listed))
            self.assertFalse(ok)

    def test_claude_list_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p"
            root.mkdir()
            env = {"HOME": tmp, "CLAUDE_BIN": "/bin/echo", "PATH": "/nonexistent"}

            def bad_json(cmd, **kwargs):
                return _completed(list(cmd), out="not json")

            ok, reason, _ = self_update.managed_install("claude", root, env=env, runner=bad_json)
            self.assertFalse(ok)
            self.assertIn("did not return JSON", reason)

            def failed_cmd(cmd, **kwargs):
                return _completed(list(cmd), rc=2, err="cli error")

            ok, reason, _ = self_update.managed_install("claude", root, env=env, runner=failed_cmd)
            self.assertFalse(ok)
            self.assertIn("cli error", reason)

    def test_state_dir_uses_plugin_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "h"
            data_dir = Path(tmp) / "data" / "tu"
            env = {"HOME": str(home), "CLAUDE_PLUGIN_DATA": str(data_dir)}
            self.assertEqual(self_update.state_dir("claude", env), data_dir / "update")
            env = {"HOME": str(home), "TOKEN_USAGE_PLUGIN_DATA": "${PLUGIN_DATA}"}
            self.assertEqual(self_update.state_dir("codex", env), home / ".codex" / "plugins" / "data" / "token-usage" / "update")


class TestHelper(SelfUpdateTestBase):
    def setUp(self) -> None:
        super().setUp()
        import release_manifest as rm

        self._rm_patch = mock.patch.object(rm, "verify_release_envelope", side_effect=self._mock_verify_envelope)
        self._rm_patch.start()
        self.addCleanup(self._rm_patch.stop)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                "CODEX_HOME": str(self.home / ".codex"),
                "TOKEN_USAGE_UPDATE_STATE_DIR": str(Path(self.tmp.name) / "state"),
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _zip_archive(self, host: str, version: str = "1.5.0") -> bytes:
        import zipfile

        manifest_rel = self_update.HOSTS[host]["manifest"]
        top = f"{host}-token-usage-{version}"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arc, data, mode in (
                (f"{top}/{manifest_rel}", json.dumps({"name": "token-usage", "version": version}).encode(), 0o100644),
                (f"{top}/scripts/mcp_server.py", b"# new\n", 0o100644),
            ):
                zi = zipfile.ZipInfo(arc)
                zi.create_system = 3
                zi.external_attr = mode << 16
                zf.writestr(zi, data)
        return buf.getvalue()

    def make_helper(self, host: str, runner: FakeRunner, archive: Optional[bytes] = None, version: str = "1.5.0", **overrides: str):
        work = Path(self.tmp.name) / f"work-{host}-{version}"
        work.mkdir(exist_ok=True)
        status = Path(self.tmp.name) / f"status-{host}.json"
        status.write_text(json.dumps({"state": "running"}))
        zbytes = archive if archive is not None else self._zip_archive(host, version)
        repo = self_update.HOSTS[host]["repo"]
        ns = argparse.Namespace(
            run_helper=True,
            host=host,
            plugin_root=str(self.root),
            cli="/usr/bin/fakecli",
            plugin_id=overrides.get("plugin_id", "token-usage"),
            marketplace=overrides.get("marketplace", ""),
            scope=overrides.get("scope", ""),
            repo=repo,
            ref="main",
            work_dir=str(work),
            status_file=str(status),
            expected_manifest_sha256=overrides.get("expected_manifest_sha256", ""),
        )
        env_payload = json.dumps(
            {"mock_version": version, "mock_name": "token-usage", "mock_zip_bytes": zbytes.decode("latin1")}
        ).encode("utf-8")

        def fetch(url: str, max_bytes: int) -> bytes:
            if url.endswith("/token-usage-release.json"):
                return env_payload
            self.assertIn(f"/releases/download/v{version}/", url)
            return zbytes

        return self_update._Helper(ns, fetch=fetch, runner=runner), status, work

    def new_archive(self, version: str = "1.5.0") -> bytes:
        return self._zip_archive("agy", version)

    def _agy_stateful_runner(
        self,
        *,
        version: str = "1.4.0",
        fail_on: Optional[List[str]] = None,
        raise_on: Optional[List[str]] = None,
        deleting: bool = False,
        fail_after_mutation: Optional[List[str]] = None,
    ) -> FakeRunner:
        root = self.root

        def apply(cmd, r):
            joined = " ".join(cmd[1:])
            if cmd[1:3] == ["plugin", "uninstall"]:
                if deleting and root.exists():
                    shutil.rmtree(root)
                r.listed = []
            elif cmd[1:3] == ["plugin", "install"] and len(cmd) == 4:
                src = Path(cmd[3])
                if src.is_dir():
                    if root.exists():
                        shutil.rmtree(root)
                    shutil.copytree(src, root)
                    new_ver = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"]
                    r.listed = [{"name": "token-usage", "version": new_ver, "path": str(root)}]

        listed = [{"name": "token-usage", "version": version, "path": str(root)}]
        if deleting or raise_on:
            return DeletingRunner(
                root,
                listed=listed,
                fail_on=fail_on,
                raise_on=raise_on,
                fail_after_mutation=fail_after_mutation,
                after_call=apply,
            )
        return FakeRunner(
            listed=listed,
            fail_on=fail_on,
            fail_after_mutation=fail_after_mutation,
            after_call=apply,
        )

    def test_agy_success(self) -> None:
        runner = self._agy_stateful_runner()
        helper, status, work = self.make_helper("agy", runner, self.new_archive())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": ""}):
            self.assertEqual(helper.run(), 0, status.read_text())
        new_root = (work / "new" / "agy-token-usage-1.5.0").resolve()
        self.assertEqual(
            runner.subcommands(),
            [
                f"plugin validate --strict {new_root}",
                "plugin uninstall token-usage",
                f"plugin install {new_root}",
            ],
        )
        data = json.loads(status.read_text())
        self.assertEqual(data["state"], "succeeded")
        self.assertEqual(data["to_version"], "1.5.0")
        self.assertTrue(data["restart_required"])
        self.assertFalse((work / "backup").exists())
        self.assertFalse(work.exists())

    def test_agy_refresh_mcp_localhost_only(self) -> None:
        runner = self._agy_stateful_runner()
        helper, status, _ = self.make_helper("agy", runner, self.new_archive())

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.dict(
            os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": "[::1]:5387"}
        ), mock.patch.object(self_update, "_open_local", return_value=FakeResp()) as m_open:
            self.assertEqual(helper.run(), 0, status.read_text())
            self.assertEqual(m_open.call_count, 1)
        self.assertFalse(json.loads(status.read_text())["restart_required"])

        helper2, _, _ = self.make_helper("agy", self._agy_stateful_runner(), self.new_archive())
        with mock.patch.dict(
            os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": "evil.example.com:5387"}
        ), mock.patch.object(self_update, "_open_local") as m_open:
            self.assertFalse(helper2._refresh_agy_mcp())
            m_open.assert_not_called()

        with mock.patch.dict(
            os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:5387"}
        ), mock.patch.object(
            self_update, "_open_local", side_effect=urllib.error.URLError("down")
        ):
            self.assertFalse(helper2._refresh_agy_mcp())

    def test_agy_refresh_rejects_malformed_addresses(self) -> None:
        for address in (
            "localhost", "localhost:", "localhost:abc", "localhost:99999", "localhost:80/evil#",
            "localhost:80?x", "user@localhost:80", "localhost:1@evil.com", "evil.com:5387",
        ):
            with self.subTest(address=address), mock.patch.dict(
                os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": address}
            ), mock.patch.object(self_update, "_open_local") as m_open:
                (self.root / MANIFEST).write_text(json.dumps({"name": "token-usage", "version": "1.4.0"}))
                (self.root / "scripts" / "mcp_server.py").write_text("# old\n")
                helper, status, _ = self.make_helper(
                    "agy",
                    self._agy_stateful_runner(),
                    self.new_archive(),
                )
                self.assertEqual(helper.run(), 0, status.read_text())
                m_open.assert_not_called()
                data = json.loads(status.read_text())
                self.assertEqual(data["state"], "succeeded")
                self.assertTrue(data["restart_required"])

    def test_agy_refresh_survives_http_errors_and_ignores_proxy(self) -> None:
        helper, _, _ = self.make_helper("agy", self._agy_stateful_runner())
        env = {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": "localhost:5387",
               "http_proxy": "http://proxy.invalid:3128"}
        with mock.patch.dict(os.environ, env):
            with mock.patch("http.client.HTTPConnection.request", autospec=True,
                            side_effect=http.client.BadStatusLine("x")) as m_req:
                self.assertFalse(helper._refresh_agy_mcp())
            self.assertEqual(m_req.call_args[0][0].host, "localhost")

    def test_agy_rollback_double_failure_preserves_backup(self) -> None:
        runner = self._agy_stateful_runner(fail_on=["plugin install", "plugin install"])
        helper, status, work = self.make_helper("agy", runner, self.new_archive())
        self.assertEqual(helper.run(), 1)
        data = json.loads(status.read_text())
        self.assertEqual(data["state"], "failed")
        self.assertIn("restoring the previous version also failed", data["message"])
        self.assertIn(f"agy plugin install {work / 'backup'}", data["message"])
        self.assertTrue((work / "backup" / "scripts" / "mcp_server.py").is_file())

    def test_agy_refuses_downgrade(self) -> None:
        runner = self._agy_stateful_runner()
        helper, status, _ = self.make_helper("agy", runner, self.new_archive("1.4.0"), version="1.4.0")
        self.assertEqual(helper.run(), 1)
        self.assertEqual(runner.subcommands(), [])
        self.assertEqual(json.loads(status.read_text())["state"], "failed")

    def test_agy_validation_failure_leaves_install_alone(self) -> None:
        runner = self._agy_stateful_runner(fail_on=["plugin validate"])
        helper, status, _ = self.make_helper("agy", runner, self.new_archive())
        self.assertEqual(helper.run(), 1)
        self.assertEqual(len(runner.subcommands()), 1)
        self.assertIn("validate", json.loads(status.read_text())["message"])

    def test_agy_install_failure_rolls_back(self) -> None:
        runner = self._agy_stateful_runner(fail_on=["plugin install"])
        helper, status, work = self.make_helper("agy", runner, self.new_archive())
        self.assertEqual(helper.run(), 1)
        cmds = runner.subcommands()
        self.assertEqual(cmds[-1], f"plugin install {work / 'backup'}")
        self.assertEqual((self.root / "scripts" / "mcp_server.py").read_text(), "# old\n")
        # Confirmed restoration deletes the backup directory.
        self.assertFalse((work / "backup").exists())
        data = json.loads(status.read_text())
        self.assertEqual(data["state"], "failed")
        self.assertIn("previous version was restored", data["message"])

    def test_agy_commands_survive_uninstall_deleting_plugin_root(self) -> None:
        runner = self._agy_stateful_runner(deleting=True)
        helper, status, work = self.make_helper("agy", runner, self.new_archive())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": ""}):
            self.assertEqual(helper.run(), 0, status.read_text())
        self.assertEqual(json.loads(status.read_text())["state"], "succeeded")
        self.assertEqual(set(runner.cwds), {str(work)})

    def test_agy_install_that_cannot_start_rolls_back(self) -> None:
        runner = self._agy_stateful_runner(deleting=True, raise_on=["plugin install"])
        helper, status, work = self.make_helper("agy", runner, self.new_archive())
        self.assertEqual(helper.run(), 1)
        self.assertEqual(runner.subcommands()[-1], f"plugin install {work / 'backup'}")
        data = json.loads(status.read_text())
        self.assertEqual(data["state"], "failed")
        self.assertIn("could not be run", data["message"])
        self.assertIn("previous version was restored", data["message"])

    def test_claude_verified_local_install_no_remote_refresh(self) -> None:
        claude_root = self.home / ".claude" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.4.0"
        (claude_root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (claude_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.4.0"}))
        new_cache = self.home / ".claude" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.5.0"
        mp_dir = self_update.local_marketplace_dir("claude", os.environ)
        assert mp_dir is not None

        def claude_apply(cmd, r):
            joined = " ".join(cmd[1:])
            if joined.startswith("plugin uninstall --keep-data token-usage@teds-token-usage"):
                r.listed = []
            elif joined == f"plugin marketplace add {mp_dir}":
                r.marketplaces = [{"name": "teds-token-usage", "source": "directory", "path": str(mp_dir)}]
            elif joined.startswith("plugin install token-usage@teds-token-usage"):
                rel = mp_dir / "releases" / "42-1.5.0"
                if new_cache.exists():
                    shutil.rmtree(new_cache)
                shutil.copytree(rel, new_cache)
                r.listed = [
                    {
                        "id": "token-usage@teds-token-usage",
                        "version": "1.5.0",
                        "scope": "user",
                        "installPath": str(new_cache),
                        "readFromFolder": str(rel),
                    }
                ]

        runner = FakeRunner(
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.4.0",
                    "scope": "user",
                    "installPath": str(claude_root),
                }
            ],
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
            after_call=claude_apply,
        )
        helper, status, work = self.make_helper(
            "claude", runner, plugin_id="token-usage@teds-token-usage", marketplace="teds-token-usage", scope="user"
        )
        helper.args.plugin_root = str(claude_root)
        self.assertEqual(helper.run(), 0, status.read_text())
        cmds = runner.subcommands()
        self.assertIn("plugin uninstall --keep-data token-usage@teds-token-usage --scope user", cmds)
        self.assertIn(f"plugin marketplace add {mp_dir}", cmds)
        self.assertIn("plugin install token-usage@teds-token-usage --scope user", cmds)
        self.assertFalse(any("marketplace update" in c for c in cmds))
        self.assertEqual(json.loads(status.read_text())["state"], "succeeded")
        self.assertFalse(work.exists())

    def test_codex_verified_local_install_no_remote_upgrade(self) -> None:
        codex_root = self.home / ".codex" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.4.0"
        (codex_root / ".codex-plugin").mkdir(parents=True, exist_ok=True)
        (codex_root / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.4.0"}))
        new_cache = self.home / ".codex" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.5.0"
        mp_dir = self_update.local_marketplace_dir("codex", os.environ)
        assert mp_dir is not None

        def codex_apply(cmd, r):
            joined = " ".join(cmd[1:])
            if joined == f"plugin marketplace add {mp_dir}":
                r.marketplaces = {
                    "marketplaces": [
                        {
                            "name": "teds-token-usage",
                            "root": str(mp_dir),
                            "marketplaceSource": {"sourceType": "local", "source": str(mp_dir)},
                        }
                    ]
                }
            elif joined == "plugin add token-usage@teds-token-usage":
                if new_cache.exists():
                    shutil.rmtree(new_cache)
                shutil.copytree(mp_dir, new_cache)
                r.listed = {
                    "installed": [
                        {
                            "pluginId": "token-usage@teds-token-usage",
                            "version": "1.5.0",
                            "cachePath": str(new_cache),
                            "marketplaceSource": {"sourceType": "local", "source": str(mp_dir)},
                        }
                    ],
                    "available": [],
                }

        runner = FakeRunner(
            listed={
                "installed": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.4.0",
                        "cachePath": str(codex_root),
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ],
                "available": [],
            },
            marketplaces={
                "marketplaces": [
                    {
                        "name": "teds-token-usage",
                        "root": "/remote/git",
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ]
            },
            after_call=codex_apply,
        )
        helper, status, work = self.make_helper(
            "codex", runner, plugin_id="token-usage@teds-token-usage", marketplace="teds-token-usage"
        )
        helper.args.plugin_root = str(codex_root)
        self.assertEqual(helper.run(), 0, status.read_text())
        cmds = runner.subcommands()
        self.assertIn("plugin marketplace remove teds-token-usage", cmds)
        self.assertIn(f"plugin marketplace add {mp_dir}", cmds)
        self.assertIn("plugin add token-usage@teds-token-usage", cmds)
        self.assertFalse(any("marketplace upgrade" in c for c in cmds))

    def test_stale_cache_invalidation_busy_lock_no_implicit_digest_and_rejected_ref(self) -> None:
        import release_manifest as rm
        import trust_state as ts

        base = Path(self.tmp.name)
        home = base / "p10-home"
        root = home / ".gemini" / "config" / "plugins" / "token-usage"
        root.mkdir(parents=True)
        (root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        sdir = base / "p10-state"
        cli = base / "p10-agy"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        env = {
            "HOME": str(home),
            "AGY_BIN": str(cli),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(sdir),
            "PATH": "/nonexistent",
        }
        listed = [{"name": "token-usage", "version": "1.7.0", "path": str(root)}]
        runner = FakeRunner(listed=listed)
        self_update.clear_check_cache()

        seq_state = {"seq": 10, "ver": "1.7.1", "digest": "a" * 64}

        def fake_verify(raw, *, host, trusted_keys, known_transition_digests=None, vendor_dir=None):
            entry = rm.HostReleaseEntry(
                host=host, tree_sha="1" * 40, version=seq_state["ver"],
                archive_filename=f"{host}-token-usage-{seq_state['ver']}.zip",
                archive_size=10, archive_sha256="b" * 64,
            )
            return rm.VerifiedRelease(
                product="token-usage", channel="stable", bootstrap_generation=1, key_epoch=1,
                release_sequence=seq_state["seq"], source_commit="c" * 40, manifest_bytes=b"{}",
                manifest_sha256=seq_state["digest"], hosts={"agy": entry, "claude": entry, "codex": entry},
                host_entry=entry, active_keys=trusted_keys,
            )

        with mock.patch.object(rm, "verify_release_envelope", side_effect=fake_verify):
            r1 = self_update.check_for_update("agy", root, env=env, fetch=lambda u, m: b"{}", runner=runner)
            self.assertEqual(r1["release_sequence"], 10)
            self.assertEqual(r1["manifest_sha256"], "a" * 64)

            # Advance on-disk trust record out-of-band (simulating another process)
            tpath = self_update.trust_state_path("agy", env)
            newer = fake_verify(b"{}", host="agy", trusted_keys=rm.production_trusted_keys())
            seq_state.update({"seq": 11, "ver": "1.7.2", "digest": "d" * 64})
            newer = fake_verify(b"{}", host="agy", trusted_keys=rm.production_trusted_keys())
            ts.observe_verified_release(tpath, newer, installed_version="1.7.0")

            # Unforced check detects on-disk trust advance and refreshes stale cache
            r2 = self_update.check_for_update("agy", root, env=env, fetch=lambda u, m: b"{}", runner=runner)
            self.assertEqual(r2["release_sequence"], 11)
            self.assertEqual(r2["latest_version"], "1.7.2")

        # start_update() must NOT implicitly bind to unseen cached digest
        launched = []

        class FakeProc:
            pid = 4242

        res = self_update.start_update(
            "agy", root, env=env, runner=runner,
            popen=lambda cmd, **kw: launched.append(cmd) or FakeProc(),
        )
        self.assertTrue(res["started"])
        self.assertNotIn("--expected-manifest-sha256", launched[0])
        st = self_update.read_status("agy", env)
        self.assertNotIn("expected_manifest_sha256", st)
        # Clear running status before next check
        (sdir / "status.json").unlink()

        # Non-default TOKEN_USAGE_UPDATE_REF rejected by start_update()
        bad_ref = self_update.start_update(
            "agy", root, env={**env, "TOKEN_USAGE_UPDATE_REF": "dev"}, runner=runner
        )
        self.assertFalse(bad_ref["started"])
        self.assertIn("not supported", bad_ref["error"])

        # Busy serialized lock returns busy promptly without stalling
        import subprocess as sp

        code = "\n".join([
            "import sys",
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
            "import self_update",
            "from pathlib import Path",
            f"res = self_update.start_update('agy', Path({str(root)!r}), env={env!r})",
            "assert not res['started'] and res.get('busy') is True, res",
            "print('BUSY_OK')",
        ])
        with self_update._start_lock(sdir):
            proc = sp.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "BUSY_OK")

        # Verify dead legacy tarball helpers were removed while zlib stays imported
        for dead in ("_default_fetch", "manifest_url", "archive_url", "_BoundedGzipReader", "safe_extract"):
            self.assertFalse(hasattr(self_update, dead), f"dead helper {dead} still present")
        self.assertTrue(hasattr(self_update, "zlib"))

    def test_codex_failure(self) -> None:
        runner = FakeRunner(fail_on=["plugin add"])
        helper, status, _ = self.make_helper(
            "codex", runner, plugin_id="token-usage@teds-token-usage", marketplace="teds-token-usage"
        )
        self.assertEqual(helper.run(), 1)
        self.assertEqual(json.loads(status.read_text())["state"], "failed")


class TestStartUpdate(SelfUpdateTestBase):
    def test_start_launches_detached_helper(self) -> None:
        launched: List[Dict[str, Any]] = []

        class FakeProc:
            pid = os.getpid()

        def popen(cmd, **kwargs):
            launched.append({"cmd": cmd, "kwargs": kwargs})
            return FakeProc()

        result = self_update.start_update(HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=popen)
        self.assertTrue(result["started"], result)
        cmd = launched[0]["cmd"]
        self.assertEqual(cmd[1:3], ["-I", "-B"])
        self.assertTrue(cmd[3].endswith("self_update_helper.py"))
        self.assertTrue(Path(cmd[3]).is_file())
        self.assertIn("--run-helper", cmd)
        # Only Claude Code needs the MCP server's working directory; agy's is
        # the plugin root, which the update deletes.
        self.assertEqual("--cli-cwd" in cmd, HOST == "claude")
        if os.name != "nt":
            self.assertTrue(launched[0]["kwargs"]["start_new_session"])
        status = self_update.read_status(HOST, self.env)
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["from_version"], "1.4.0")
        # Child PID is persisted to status.json immediately; a second start is refused.
        self.assertEqual(status["pid"], os.getpid())
        again = self_update.start_update(HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=popen)
        self.assertFalse(again["started"])
        self.assertIn("already running", again["error"])

    def test_dead_helper_and_stale_status_reported_as_failed(self) -> None:
        path = self_update.status_path(HOST, self.env)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"state": "running", "pid": 2 ** 22 + 12345, "started_epoch": time.time()}))
        self.assertEqual(self_update.read_status(HOST, self.env)["state"], "failed")
        # Missing PID past startup grace window is also treated as failed.
        path.write_text(
            json.dumps({"state": "running", "pid": None, "started_epoch": time.time() - self_update.STARTUP_GRACE_SECONDS - 5})
        )
        self.assertEqual(self_update.read_status(HOST, self.env)["state"], "failed")
        # Live PID past STALE_RUNNING_SECONDS is treated as failed.
        path.write_text(
            json.dumps({"state": "running", "pid": os.getpid(), "started_epoch": time.time() - self_update.STALE_RUNNING_SECONDS - 5})
        )
        self.assertEqual(self_update.read_status(HOST, self.env)["state"], "failed")

    def test_popen_oserror_marks_failed_and_cleans_work_dir(self) -> None:
        def boom(cmd, **kwargs):
            raise OSError("spawn failed")

        result = self_update.start_update(HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=boom)
        self.assertFalse(result["started"])
        self.assertIn("spawn failed", result["error"])
        sdir = self_update.state_dir(HOST, self.env)
        self.assertEqual(list(sdir.glob("update-*")), [])
        self.assertEqual(self_update.read_status(HOST, self.env)["state"], "failed")

    def test_log_rotation_when_oversized(self) -> None:
        sdir = self_update.state_dir(HOST, self.env)
        sdir.mkdir(parents=True, exist_ok=True)
        log = sdir / "update.log"
        log.write_bytes(b"x" * (self_update.MAX_LOG_BYTES + 16))
        self_update._rotate_log_if_needed(log)
        self.assertFalse(log.exists())
        self.assertTrue((sdir / "update.log.old").is_file())

    def test_start_refuses_dev_checkout(self) -> None:
        result = self_update.start_update(HOST, self.root, env=self.env, runner=FakeRunner([]))
        self.assertFalse(result["started"])
        self.assertIn("development checkout", result["error"])

    def test_start_update_zero_network_io_and_expected_manifest_binding(self) -> None:
        launched: List[List[str]] = []

        class FakeProc:
            pid = os.getpid()

        def popen(cmd, **kwargs):
            launched.append(cmd)
            return FakeProc()

        # Invalid digest rejected cleanly
        bad = self_update.start_update(
            HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=popen, expected_manifest_sha256="not-hex"
        )
        self.assertFalse(bad["started"])
        self.assertIn("expected_manifest_sha256", bad["error"])

        # Direct uncached start_update must never perform synchronous network I/O
        digest = "a" * 64
        with mock.patch.object(self_update, "_fetch_https_only", side_effect=AssertionError("no network in start_update")):
            ok = self_update.start_update(
                HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=popen, expected_manifest_sha256=digest
            )
        self.assertTrue(ok["started"], ok)
        self.assertIn("--expected-manifest-sha256", launched[0])
        self.assertIn(digest, launched[0])

        # Missing verifier refuses to start live updater
        self_update.status_path(HOST, self.env).unlink(missing_ok=True)
        with mock.patch.object(self_update, "_stage_helper_workspace", side_effect=self_update.UpdateError("missing mldsa.py")):
            no_v = self_update.start_update(HOST, self.root, env=self.env, runner=FakeRunner(self.listed), popen=popen)
        self.assertFalse(no_v["started"])
        self.assertIn("missing mldsa.py", no_v["error"])


class TestMcpTools(unittest.TestCase):
    def test_tools_listed(self) -> None:
        names = [t["name"] for t in mcp_server._build_tools_list()]
        self.assertIn(mcp_server.CHECK_UPDATE_TOOL_NAME, names)
        self.assertIn(mcp_server.SELF_UPDATE_TOOL_NAME, names)
        update_def = next(t for t in mcp_server._build_tools_list() if t["name"] == mcp_server.SELF_UPDATE_TOOL_NAME)
        self.assertTrue(update_def["annotations"]["destructiveHint"])

    def test_update_tool_hidden_when_disabled(self) -> None:
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_SELF_UPDATE": "1"}):
            names = [t["name"] for t in mcp_server._build_tools_list()]
            refused = _call_tool(mcp_server.SELF_UPDATE_TOOL_NAME, {})
        self.assertIn(mcp_server.CHECK_UPDATE_TOOL_NAME, names)
        self.assertNotIn(mcp_server.SELF_UPDATE_TOOL_NAME, names)
        self.assertTrue(refused["isError"])

    def test_check_tool_rejects_bad_args(self) -> None:
        result = _call_tool(mcp_server.CHECK_UPDATE_TOOL_NAME, {"bogus": 1})
        self.assertTrue(result["isError"])
        result = _call_tool(mcp_server.CHECK_UPDATE_TOOL_NAME, {"force": "yes"})
        self.assertTrue(result["isError"])

    def test_check_tool_summaries(self) -> None:
        cases = [
            (
                {"installed_version": "1.4.0", "latest_version": "1.5.0", "update_available": True, "can_update": True},
                "1.5.0 is available",
            ),
            (
                {
                    "installed_version": "1.4.0",
                    "latest_version": "1.5.0",
                    "update_available": True,
                    "can_update": False,
                    "cannot_update_reason": "dev checkout",
                },
                "Automatic update unavailable: dev checkout",
            ),
            (
                {"installed_version": "1.4.0", "check_error": "offline", "update_available": False},
                "could not check GitHub: offline",
            ),
            (
                {
                    "installed_version": "1.5.0",
                    "running_version": "1.4.0",
                    "latest_version": "1.5.0",
                    "update_available": False,
                    "restart_required": True,
                },
                "still running 1.4.0",
            ),
            (
                {
                    "installed_version": "1.4.0",
                    "latest_version": "1.4.0",
                    "update_available": False,
                    "last_update": {"state": "failed", "message": "boom"},
                },
                "Last update (failed): boom",
            ),
            (
                {
                    "installed_version": "1.4.0",
                    "latest_version": "1.5.0",
                    "update_available": True,
                    "can_update": True,
                    "repo": "someone/fork",
                    "ref": "test-branch",
                    "source_overridden": True,
                },
                "Signed releases are fetched from github.com/someone/fork, set by TOKEN_USAGE_UPDATE_REPO",
            ),
        ]
        for fake, expected in cases:
            with mock.patch.object(self_update, "check_for_update", return_value=fake):
                result = _call_tool(mcp_server.CHECK_UPDATE_TOOL_NAME, {})
            self.assertFalse(result["isError"])
            self.assertIn(expected, result["content"][0]["text"])

    def test_update_tool_success_bad_args_and_refusal(self) -> None:
        bad = _call_tool(mcp_server.SELF_UPDATE_TOOL_NAME, {"extra": 1})
        self.assertTrue(bad["isError"])
        with mock.patch.object(self_update, "start_update", return_value={"started": False, "error": "nope"}):
            result = _call_tool(mcp_server.SELF_UPDATE_TOOL_NAME, {})
        self.assertTrue(result["isError"])
        self.assertIn("nope", result["content"][0]["text"])
        with mock.patch.object(
            self_update,
            "start_update",
            return_value={"started": True, "message": "Update started.", "log": "/tmp/update.log"},
        ):
            ok = _call_tool(mcp_server.SELF_UPDATE_TOOL_NAME, {})
        self.assertFalse(ok["isError"])
        self.assertIn("Update started.", ok["content"][0]["text"])

    def test_server_host_is_known(self) -> None:
        self.assertIn(mcp_server.SELF_UPDATE_HOST, self_update.HOSTS)
        manifest = Path(__file__).resolve().parent.parent / self_update.HOSTS[mcp_server.SELF_UPDATE_HOST]["manifest"]
        self.assertTrue(manifest.is_file(), manifest)

    def test_codex_mcp_json_forwards_update_env_vars(self) -> None:
        if mcp_server.SELF_UPDATE_HOST != "codex":
            return
        cfg = json.loads((SCRIPTS_DIR.parent / ".mcp.json").read_text(encoding="utf-8"))
        env_vars = set(cfg["mcpServers"]["token-usage-mcp"]["env_vars"])
        for var in (
            "PATH",
            "TOKEN_USAGE_DISABLE_SELF_UPDATE",
            "TOKEN_USAGE_UPDATE_REPO",
            "TOKEN_USAGE_UPDATE_REF",
            "TOKEN_USAGE_UPDATE_STATE_DIR",
            "TOKEN_USAGE_CODEX_BIN",
        ):
            self.assertIn(var, env_vars)


class TestUiAppHtml(unittest.TestCase):
    def test_update_functions_defined_and_host_copy_matches(self) -> None:
        html = (SCRIPTS_DIR.parent / "ui" / "app.html").read_text(encoding="utf-8")
        for fn in (
            "buildUpdateRow",
            "applyUpdateReport",
            "checkForPluginUpdate",
            "scheduleUpdatePoll",
            "stopUpdatePoll",
            "runPluginUpdate",
        ):
            self.assertRegex(html, rf"\bfunction\s+{fn}\s*\(", f"ui/app.html is missing function {fn}")
        if mcp_server.SELF_UPDATE_HOST == "claude":
            self.assertIn("Ed25519 and ML-DSA-65", html)
            self.assertIn("expected_manifest_sha256", html)
            self.assertNotIn("claude plugin marketplace update", html)
            self.assertNotIn("validates it, and reinstalls", html)
        elif mcp_server.SELF_UPDATE_HOST == "codex":
            self.assertIn("Ed25519 and ML-DSA-65", html)
            self.assertIn("expected_manifest_sha256", html)
            self.assertNotIn("codex plugin marketplace upgrade", html)
            self.assertNotIn("validates it, and reinstalls", html)
        else:
            self.assertIn("Ed25519 + ML-DSA-65", html)
            self.assertIn("expected_manifest_sha256", html)

    def test_app_html_js_syntax(self) -> None:
        html = (SCRIPTS_DIR.parent / "ui" / "app.html").read_text(encoding="utf-8")
        scripts = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check"], input=scripts, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return
        jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
        if jsc.is_file():
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as fh:
                fh.write(scripts)
                fh.flush()
                proc = subprocess.run(
                    [str(jsc), "-e", f"new Function(readFile({fh.name!r}))"],
                    text=True,
                    capture_output=True,
                    check=False,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return
        self.skipTest("neither node nor jsc is available")


class TestHostLocalInstallFixtures(unittest.TestCase):
    """Exercise FakeRunner and DeletingRunner local-install and --keep-data semantics."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_deleting_runner_preserves_data_dir_only_with_keep_data(self) -> None:
        root = self.base / "plugin"
        root.mkdir()
        (root / "marker.txt").write_text("v1")
        data_dir = self.base / "claude-data"
        data_dir.mkdir()
        hist = data_dir / "history_index.sqlite3"
        hist.write_text("history-row")

        runner = DeletingRunner(root, data_dir=data_dir)
        runner(["claude", "plugin", "uninstall", "--keep-data", "token-usage@teds-token-usage"])
        self.assertFalse(root.exists())
        self.assertTrue(hist.is_file())
        self.assertEqual(hist.read_text(), "history-row")

        root.mkdir()
        runner(["claude", "plugin", "uninstall", "token-usage@teds-token-usage"])
        self.assertFalse(root.exists())
        self.assertFalse(data_dir.exists())

    def test_fake_runner_distinguishes_local_vs_remote_marketplaces(self) -> None:
        local_mp = str(self.base / "local-mp")
        claude_runner = FakeRunner(
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.0.1",
                    "scope": "user",
                    "installPath": str(self.base / "cache" / "1.0.1"),
                    "readFromFolder": f"{local_mp}/releases/1-1.0.1",
                }
            ],
            marketplaces=[
                {
                    "name": "teds-token-usage",
                    "source": "directory",
                    "path": local_mp,
                    "installLocation": local_mp,
                }
            ],
        )
        mp_proc = claude_runner(["claude", "plugin", "marketplace", "list", "--json"])
        mp_list = json.loads(mp_proc.stdout)
        self.assertEqual(mp_list[0]["source"], "directory")
        self.assertEqual(mp_list[0]["path"], local_mp)

        codex_runner = FakeRunner(
            listed={
                "installed": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.0.1",
                        "source": {"source": "local", "path": local_mp},
                        "marketplaceSource": {"sourceType": "local", "source": local_mp},
                    }
                ],
                "available": [],
            },
            marketplaces={
                "marketplaces": [
                    {
                        "name": "teds-token-usage",
                        "root": local_mp,
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ]
            },
        )
        cx_mp = json.loads(codex_runner(["codex", "plugin", "marketplace", "list", "--json"]).stdout)
        self.assertEqual(cx_mp["marketplaces"][0]["marketplaceSource"]["sourceType"], "github")
        cx_plugins = json.loads(
            codex_runner(["codex", "plugin", "list", "--marketplace", "teds-token-usage", "--json"]).stdout
        )
        self.assertEqual(cx_plugins["installed"][0]["version"], "1.0.1")
        # Listing queries are excluded from subcommands() so assertions stay focused on mutations.
        self.assertEqual(claude_runner.subcommands(), [])
        self.assertEqual(codex_runner.subcommands(), [])

    def test_fixtures_model_scopes_removed_cache_errors_and_post_mutation_failures(self) -> None:
        local_mp = self.base / "claude-mp"
        read_from = local_mp / "releases" / "1-1.6.0"
        user_cache = self.base / "claude-cache" / "user" / "1.6.0"
        project_cache = self.base / "claude-cache" / "project" / "1.5.0"
        claude_runner = FakeRunner(
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.6.0",
                    "scope": "user",
                    "installPath": str(user_cache),
                    "readFromFolder": str(read_from),
                },
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.5.0",
                    "scope": "project",
                    "installPath": str(project_cache),
                    "readFromFolder": str(local_mp / "releases" / "0-1.5.0"),
                },
            ],
            active_install={"scope": "user", "version": "1.6.0"},
            running_root=user_cache,
            fail_on=["plugin list"],
        )
        # First list query fails with a CLI error; second returns both scopes.
        err = claude_runner(["claude", "plugin", "list", "--json"])
        self.assertEqual(err.returncode, 1)
        ok = json.loads(claude_runner(["claude", "plugin", "list", "--json"]).stdout)
        self.assertEqual([e["scope"] for e in ok], ["user", "project"])
        self.assertNotEqual(ok[0]["installPath"], ok[0]["readFromFolder"])
        self.assertEqual(claude_runner.running_root, user_cache)

        # Codex registration can persist even when its on-disk cache directory was removed.
        codex_cache = self.base / "codex-cache" / "1.3.0"
        codex_cache.mkdir(parents=True)
        shutil.rmtree(codex_cache)
        codex_runner = FakeRunner(
            listed={
                "installed": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.3.0",
                        "cachePath": str(codex_cache),
                        "marketplaceSource": {"sourceType": "local", "source": str(local_mp)},
                    }
                ],
                "available": [],
            },
            marketplace_stdout="not valid json",
        )
        self.assertFalse(codex_cache.exists())
        bad_mp = codex_runner(["codex", "plugin", "marketplace", "list", "--json"])
        self.assertEqual(bad_mp.returncode, 0)
        self.assertEqual(bad_mp.stdout, "not valid json")
        cx_listed = json.loads(codex_runner(["codex", "plugin", "list", "--json"]).stdout)
        self.assertEqual(cx_listed["installed"][0]["cachePath"], str(codex_cache))

        # agy uninstall deletes old root while registration/running_root stay independently modeled,
        # and fail_after_mutation models a failure occurring after disk mutation completed.
        agy_root = self.base / "agy-plugin"
        agy_root.mkdir()
        (agy_root / "plugin.json").write_text('{"name":"token-usage","version":"1.6.0"}')
        agy_runner = DeletingRunner(
            agy_root,
            listed=[{"name": "token-usage", "version": "1.6.0", "path": str(agy_root)}],
            running_root=agy_root,
            fail_after_mutation=["plugin uninstall"],
        )
        res = agy_runner(["agy", "plugin", "uninstall", "token-usage"])
        self.assertEqual(res.returncode, 1)
        self.assertFalse(agy_root.exists())
        self.assertEqual(agy_runner.running_root, agy_root)
        listed_after = json.loads(agy_runner(["agy", "plugin", "list", "--json"]).stdout)
        self.assertEqual(listed_after[0]["path"], str(agy_root))


class TestVerifiedHelperAndZipSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _make_zip(self, entries: List[tuple]) -> bytes:
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in entries:
                arcname, data, unix_mode = item
                zi = zipfile.ZipInfo(arcname)
                zi.create_system = 3
                zi.external_attr = unix_mode << 16
                zf.writestr(zi, data)
        return buf.getvalue()

    def test_https_only_redirect_handler_blocks_http_downgrade_and_caps_hops(self) -> None:
        handler = self_update._HttpsOnlyRedirectHandler(max_hops=2)
        req = urllib.request.Request("https://github.com/tytso/agy-token-usage/releases/latest")
        with self.assertRaisesRegex(urllib.error.URLError, "non-HTTPS"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/asset.zip")

        handler2 = self_update._HttpsOnlyRedirectHandler(max_hops=1)
        r1 = handler2.redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com/a")
        self.assertIsNotNone(r1)
        with self.assertRaisesRegex(urllib.error.URLError, "Too many redirects"):
            handler2.redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com/b")

        with self.assertRaisesRegex(ValueError, "non-HTTPS"):
            self_update._fetch_https_only("http://github.com/x", 1024)

    def test_stage_helper_workspace_survives_deleted_original_and_rejects_missing_module(self) -> None:
        # Copy scripts dir to a disposable location, stage helper workspace, delete original,
        # and run python -I verifying modules load strictly from the private workspace.
        orig = self.base / "orig_scripts"
        shutil.copytree(SCRIPTS_DIR, orig)
        work = self.base / "work"
        work.mkdir()
        helper = self_update._stage_helper_workspace(work, scripts_dir=orig)
        shutil.rmtree(orig)

        code = (
            "import importlib.util, sys; "
            f"spec = importlib.util.spec_from_file_location('h', {str(helper)!r}); "
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
            "rm = mod._load_local_module('release_manifest'); "
            "ts = mod._load_local_module('trust_state'); "
            "sv = mod._load_local_module('signature_verify'); "
            "ok, err = sv.check_verifiers_available(); assert ok, err; print('ISOLATED_OK')"
        )
        proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "ISOLATED_OK")

        # Absent module fails cleanly
        incomplete = self.base / "incomplete"
        incomplete.mkdir()
        (incomplete / "self_update.py").write_text("# stub\n", encoding="utf-8")
        with self.assertRaisesRegex(self_update.UpdateError, "missing"):
            self_update._stage_helper_workspace(self.base / "w2", scripts_dir=incomplete)

    def test_safe_extract_zip_rejects_bombs_symlinks_collisions_and_restores_exec_bit(self) -> None:
        import stat as stat_mod

        good_zip = self._make_zip(
            [
                ("top/plugin.json", b'{"name":"token-usage","version":"1.7.0"}', 0o100644),
                ("top/scripts/run.sh", b"#!/bin/sh\n", 0o100755),
            ]
        )
        out = self_update.safe_extract_zip(good_zip, self.base / "good")
        self.assertTrue((out / "plugin.json").is_file())
        if hasattr(os, "getuid"):
            self.assertEqual(stat_mod.S_IMODE((out / "scripts" / "run.sh").stat().st_mode), 0o755)
            self.assertEqual(stat_mod.S_IMODE((out / "plugin.json").stat().st_mode), 0o644)

        # Case-colliding paths (plugin.json vs PLUGIN.JSON)
        colliding = self._make_zip(
            [
                ("top/plugin.json", b"{}", 0o100644),
                ("top/PLUGIN.JSON", b"{}", 0o100644),
            ]
        )
        with self.assertRaisesRegex(self_update.UpdateError, "case-colliding"):
            self_update.safe_extract_zip(colliding, self.base / "col")

        # Unix symlink entry
        symlink_zip = self._make_zip([("top/link", b"/etc/passwd", 0o120777)])
        with self.assertRaisesRegex(self_update.UpdateError, "symlink"):
            self_update.safe_extract_zip(symlink_zip, self.base / "sym")

        # Special permission bit (setuid)
        setuid_zip = self._make_zip([("top/a", b"x", 0o104755)])
        with self.assertRaisesRegex(self_update.UpdateError, "special permission"):
            self_update.safe_extract_zip(setuid_zip, self.base / "suid")

        # Lied-about ZipInfo file_size bomb: compress 200 KiB of zeros, enforce max_bytes=4096
        bomb_zip = self._make_zip([("top/bomb.bin", b"\x00" * (200 * 1024), 0o100644)])
        with self.assertRaisesRegex(self_update.UpdateError, "expands to more than"):
            self_update.safe_extract_zip(bomb_zip, self.base / "bomb", max_bytes=4096)

    def test_helper_verify_and_stage_release_checks_digest_binding_and_variant(self) -> None:
        import hashlib
        import release_manifest as rm

        good_zip = self._make_zip(
            [
                ("agy-token-usage-1.7.0/plugin.json", b'{"name":"token-usage","version":"1.7.0"}', 0o100644),
            ]
        )
        wrong_variant_zip = self._make_zip(
            [
                ("claude-token-usage-1.7.0/.claude-plugin/plugin.json", b'{"name":"token-usage","version":"1.7.0"}', 0o100644),
            ]
        )
        keys = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952)

        def make_verified(zip_bytes: bytes, ver: str = "1.7.0", m_sha: str = "a" * 64):
            entry = rm.HostReleaseEntry(
                host="agy",
                tree_sha="1" * 40,
                version=ver,
                archive_filename="agy-token-usage-1.7.0.zip",
                archive_size=len(zip_bytes),
                archive_sha256=hashlib.sha256(zip_bytes).hexdigest(),
            )
            return rm.VerifiedRelease(
                product="token-usage",
                channel="stable",
                bootstrap_generation=1,
                key_epoch=1,
                release_sequence=42,
                source_commit="c" * 40,
                manifest_bytes=b"{}",
                manifest_sha256=m_sha,
                hosts={"agy": entry, "claude": entry, "codex": entry},
                host_entry=entry,
                active_keys=keys,
            )

        work = self.base / "hwork"
        work.mkdir()
        spath = self.base / "status.json"
        spath.write_text("{}")
        trust_path = self.base / "state" / "release-trust.json"
        args = self_update._parse_helper_args(
            [
                "--run-helper",
                "--host", "agy",
                "--plugin-root", str(self.base / "root"),
                "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage",
                "--work-dir", str(work),
                "--status-file", str(spath),
                "--expected-manifest-sha256", "a" * 64,
            ]
        )
        self.assertEqual(args.expected_manifest_sha256, "a" * 64)

        def fetcher_for(archive_data: bytes):
            def _f(url: str, max_bytes: int) -> bytes:
                if url.endswith("token-usage-release.json"):
                    return b"{}"
                return archive_data
            return _f

        # 1. Expected manifest digest mismatch advances trust, then stops BEFORE archive fetch
        fetched_urls: List[str] = []

        def tracking_fetcher(archive_data: bytes):
            def _f(url: str, max_bytes: int) -> bytes:
                fetched_urls.append(url)
                if url.endswith("token-usage-release.json"):
                    return b"{}"
                return archive_data
            return _f

        mismatch_trust = self.base / "mismatch_state" / "release-trust.json"
        helper = self_update._Helper(args, fetch=tracking_fetcher(good_zip))
        with mock.patch.object(rm, "verify_release_envelope", return_value=make_verified(good_zip, m_sha="f" * 64)):
            with self.assertRaisesRegex(self_update.UpdateError, "changed after approval"):
                helper.verify_and_stage_release(
                    trusted_keys=keys,
                    trust_path=mismatch_trust,
                    expected_manifest_sha256="a" * 64,
                    installed_version="1.6.1",
                )
        # Trust advanced to f*64 even though archive was never fetched
        import trust_state as ts
        rec_mm = ts.read_trust_record(mismatch_trust, host="agy")
        self.assertIsNotNone(rec_mm)
        self.assertEqual(rec_mm.manifest_sha256, "f" * 64)  # type: ignore[union-attr]
        self.assertEqual(len(fetched_urls), 1)
        self.assertTrue(fetched_urls[0].endswith("/releases/latest/download/token-usage-release.json"))

        # 2. Archive SHA-256 mismatch stops before extraction and uses deterministic v{ver} URL
        fetched_urls.clear()
        with mock.patch.object(rm, "verify_release_envelope", return_value=make_verified(good_zip)):
            helper_bad = self_update._Helper(args, fetch=tracking_fetcher(good_zip[:-1] + bytes([good_zip[-1] ^ 1])))
            with self.assertRaisesRegex(self_update.UpdateError, "SHA-256 mismatch"):
                helper_bad.verify_and_stage_release(
                    trusted_keys=keys,
                    trust_path=trust_path,
                    expected_manifest_sha256="a" * 64,
                    installed_version="1.6.1",
                )
        self.assertEqual(
            fetched_urls[1],
            "https://github.com/tytso/agy-token-usage/releases/download/v1.7.0/agy-token-usage-1.7.0.zip",
        )

        # 3. Wrong variant archive (missing agy plugin.json) rejected
        with mock.patch.object(rm, "verify_release_envelope", return_value=make_verified(wrong_variant_zip)):
            helper_wv = self_update._Helper(args, fetch=fetcher_for(wrong_variant_zip))
            with self.assertRaises((self_update.UpdateError, OSError)):
                helper_wv.verify_and_stage_release(
                    trusted_keys=keys,
                    trust_path=trust_path,
                    expected_manifest_sha256="a" * 64,
                    installed_version="1.6.1",
                )

        # 4. Valid verified release succeeds and stages plugin.json
        with mock.patch.object(rm, "verify_release_envelope", return_value=make_verified(good_zip)):
            helper_ok = self_update._Helper(args, fetch=fetcher_for(good_zip))
            verified, staged = helper_ok.verify_and_stage_release(
                trusted_keys=keys,
                trust_path=trust_path,
                expected_manifest_sha256="a" * 64,
                installed_version="1.6.1",
            )
            self.assertEqual(verified.host_entry.version, "1.7.0")
            self.assertTrue((staged / "plugin.json").is_file())

    def test_origin_allowlist_unsupported_zip_and_helper_crash_cleanup(self) -> None:
        # Cross-origin disallowed redirect blocked
        handler = self_update._HttpsOnlyRedirectHandler(
            max_hops=3, allowed_hosts=self_update.GITHUB_ALLOWED_ASSET_HOSTS
        )
        req = urllib.request.Request(
            "https://github.com/tytso/agy-token-usage/releases/latest/download/token-usage-release.json",
            headers={"Authorization": "Bearer secret", "Cookie": "sid=1"},
        )
        with self.assertRaisesRegex(urllib.error.URLError, "disallowed host"):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/asset.zip")
        redir = handler.redirect_request(
            req, None, 302, "Found", {}, "https://objects.githubusercontent.com/asset.zip"
        )
        assert redir is not None
        self.assertIsNone(redir.get_header("Authorization"))
        self.assertIsNone(redir.get_header("Cookie"))

        # thunk.org forbids query string and fragment
        with self.assertRaisesRegex(ValueError, "query string or fragment"):
            self_update._fetch_https_only(
                "https://thunk.org/token-usage/token-usage-release.json?cachebust=1",
                1024,
                allowed_hosts=self_update.THUNK_ALLOWED_HOSTS,
                forbid_query_or_fragment=True,
            )

        # Deterministic versioned asset URL refuses missing version
        with self.assertRaises(ValueError):
            self_update.release_asset_url("tytso/agy-token-usage", "agy-token-usage-1.7.0.zip")

        # Unsupported/RuntimeError ZIP entry yields UpdateError
        import zipfile

        good_zip = self._make_zip([("top/plugin.json", b"{}", 0o100644)])
        with mock.patch.object(zipfile.ZipFile, "open", side_effect=NotImplementedError("unsupported method")):
            with self.assertRaisesRegex(self_update.UpdateError, "unsupported ZIP entry"):
                self_update.safe_extract_zip(good_zip, self.base / "unsup")

        # Unexpected exception in _Helper.run() writes safe terminal failed status & keeps backup/
        work = self.base / "crash_work"
        work.mkdir()
        backup = work / "backup"
        backup.mkdir()
        (backup / "keep.txt").write_text("safe", encoding="utf-8")
        (work / "new").mkdir()
        spath = self.base / "crash_status.json"
        spath.write_text("{}")
        args = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy",
                "--plugin-root", str(self.base / "root"),
                "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage",
                "--work-dir", str(work),
                "--status-file", str(spath),
            ]
        )
        helper = self_update._Helper(args)
        with mock.patch.object(helper, "run_agy", side_effect=KeyError("internal-boom")):
            rc = helper.run()
        self.assertEqual(rc, 1)
        st = json.loads(spath.read_text(encoding="utf-8"))
        self.assertEqual(st["state"], "failed")
        self.assertIn("unexpected internal error", st["message"])
        self.assertFalse((work / "new").exists())
        self.assertTrue((backup / "keep.txt").is_file())

    def test_isolated_subprocess_self_update_helper_registers_module_after_orig_deleted(self) -> None:
        # Stage a private helper workspace, delete the original scripts directory,
        # and run a fresh `python -I -B` subprocess that loads self_update_helper.py
        # as __main__ (registered as sys.modules["self_update"]) and exercises
        # trust_state._load_self_update() -> observe_verified_release().
        orig = self.base / "orig_scripts_main"
        shutil.copytree(SCRIPTS_DIR, orig)
        work = self.base / "work_main"
        work.mkdir()
        helper = self_update._stage_helper_workspace(work, scripts_dir=orig)
        shutil.rmtree(orig)
        trust_path = self.base / "sub_state" / "release-trust.json"

        code = "\n".join([
            "import importlib.util, sys",
            "from pathlib import Path",
            f"spec = importlib.util.spec_from_file_location('self_update_helper', {str(helper)!r})",
            "mod = importlib.util.module_from_spec(spec)",
            "sys.modules['self_update'] = mod",
            "spec.loader.exec_module(mod)",
            "ts = mod._load_local_module('trust_state')",
            "rm = mod._load_local_module('release_manifest')",
            "assert ts._load_self_update() is mod",
            "keys = rm.TrustedKeys(1, 1, b'\\x11'*32, b'\\x22'*1952)",
            "h = {x: rm.HostReleaseEntry(x, 'a'*40, '1.7.0', f'{x}-1.7.0.zip', 10, 'b'*64) for x in rm.KNOWN_HOSTS}",
            "rel = rm.VerifiedRelease('token-usage', 'stable', 1, 1, 1, 'c'*40, b'm', 'd'*64, h, h['agy'], keys)",
            f"out = ts.observe_verified_release(Path({str(trust_path)!r}), rel, installed_version='1.6.1')",
            "assert out.advanced and out.should_install",
            "print('DETACHED_MAIN_OK')",
        ])
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "DETACHED_MAIN_OK")
        self.assertFalse((work / "__pycache__").exists())


class TestVerifiedLocalInstallAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()

    def _make_verified(self, host: str, version: str, seq: int = 42):
        import release_manifest as rm

        keys = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952)
        entry = rm.HostReleaseEntry(
            host=host,
            tree_sha="1" * 40,
            version=version,
            archive_filename=f"{host}-token-usage-{version}.zip",
            archive_size=100,
            archive_sha256="a" * 64,
        )
        return rm.VerifiedRelease(
            product="token-usage",
            channel="stable",
            bootstrap_generation=1,
            key_epoch=1,
            release_sequence=seq,
            source_commit="c" * 40,
            manifest_bytes=b"{}",
            manifest_sha256="b" * 64,
            hosts={"agy": entry, "claude": entry, "codex": entry},
            host_entry=entry,
            active_keys=keys,
        )

    def test_managed_install_rejects_git_checkout_and_worktree(self) -> None:
        repo = self.base / "dev-repo"
        plugin = repo / "agy-plugins" / "token-usage"
        plugin.mkdir(parents=True)
        (repo / ".git").mkdir()
        agy_env = {"HOME": str(self.home), "AGY_BIN": "/bin/echo", "PATH": "/nonexistent"}
        ok, reason, _ = self_update.managed_install(
            "agy",
            plugin,
            env=agy_env,
            runner=FakeRunner([{"name": "token-usage", "version": "1.6.1", "path": str(plugin)}]),
        )
        self.assertFalse(ok)
        self.assertIn("Git checkout", reason)

        # Git worktree uses a .git file instead of a directory
        wt = self.base / "dev-worktree"
        wt_plugin = wt / "claude-plugins" / "token-usage"
        wt_plugin.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: /some/repo/.git/worktrees/wt\n", encoding="utf-8")
        cl_env = {"HOME": str(self.home), "CLAUDE_BIN": "/bin/echo", "PATH": "/nonexistent"}
        ok2, reason2, _ = self_update.managed_install(
            "claude",
            wt_plugin,
            env=cl_env,
            runner=FakeRunner([{"id": "token-usage@teds-token-usage", "scope": "user", "installPath": str(wt_plugin)}]),
        )
        self.assertFalse(ok2)
        self.assertIn("Git checkout", reason2)

        # Copied .git directory at EXACT canonical host-managed agy/codex root is ALLOWED
        agy_managed = self.home / ".gemini" / "config" / "plugins" / "token-usage"
        agy_managed.mkdir(parents=True, exist_ok=True)
        (agy_managed / ".git").mkdir(exist_ok=True)
        ok_agy, reason_agy, _ = self_update.managed_install(
            "agy",
            agy_managed,
            env=agy_env,
            runner=FakeRunner([{"name": "token-usage", "version": "1.6.1", "path": str(agy_managed)}]),
        )
        self.assertTrue(ok_agy, reason_agy)

        # Worktree .git file even at canonical managed root is REJECTED
        shutil.rmtree(agy_managed / ".git")
        (agy_managed / ".git").write_text("gitdir: /some/repo/.git/worktrees/x\n", encoding="utf-8")
        ok_wt, reason_wt, _ = self_update.managed_install(
            "agy",
            agy_managed,
            env=agy_env,
            runner=FakeRunner([{"name": "token-usage", "version": "1.6.1", "path": str(agy_managed)}]),
        )
        self.assertFalse(ok_wt)
        self.assertIn("Git checkout", reason_wt)
        (agy_managed / ".git").unlink()

        # Codex exact canonical cache version dir with copied .git dir is ALLOWED
        codex_home = self.home / ".codex-git"
        cx_managed = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.2.0"
        cx_managed.mkdir(parents=True)
        (cx_managed / ".git").mkdir()
        cx_env = {"HOME": str(self.home), "CODEX_HOME": str(codex_home), "CODEX_BIN": "/bin/echo", "PATH": "/nonexistent"}
        ok_cx, reason_cx, _ = self_update.managed_install(
            "codex",
            cx_managed,
            env=cx_env,
            runner=FakeRunner(
                {
                    "installed": [
                        {
                            "pluginId": "token-usage@teds-token-usage",
                            "version": "1.2.0",
                            "marketplaceSource": {"sourceType": "local", "source": str(codex_home / "plugins" / "local-marketplaces" / "teds-token-usage")},
                        }
                    ]
                }
            ),
        )
        self.assertTrue(ok_cx, reason_cx)

        # Invalid explicit CODEX_HOME / CLAUDE_CONFIG_DIR rejected before mutation
        ok_bad_cx, reason_bad_cx, _ = self_update.managed_install(
            "codex", cx_managed, env={**cx_env, "CODEX_HOME": "relative/codex"}
        )
        self.assertFalse(ok_bad_cx)
        self.assertIn("Invalid CODEX_HOME", reason_bad_cx)
        ok_bad_cl, reason_bad_cl, _ = self_update.managed_install(
            "claude", wt_plugin, env={**cl_env, "CLAUDE_CONFIG_DIR": "${BAD}"}
        )
        self.assertFalse(ok_bad_cl)
        self.assertIn("Invalid CLAUDE_CONFIG_DIR", reason_bad_cl)

    def test_agy_verified_local_install_and_rollback(self) -> None:
        root = self.home / ".gemini" / "config" / "plugins" / "token-usage"
        root.mkdir(parents=True)
        (root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.1"}))
        staged = self.base / "staged-agy"
        staged.mkdir()
        (staged / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        work = self.base / "work-agy"
        work.mkdir()
        spath = self.base / "status.json"
        spath.write_text("{}")
        env = {"HOME": str(self.home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state")}
        args = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(root), "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage", "--work-dir", str(work), "--status-file", str(spath),
            ]
        )
        # Success path: model agy copying staged files into root and updating listed version.
        def agy_apply_install(cmd, r):
            joined = " ".join(cmd[1:])
            if joined == f"plugin install {staged}":
                if root.exists():
                    shutil.rmtree(root)
                shutil.copytree(staged, root)
                r.listed = [{"name": "token-usage", "version": "1.7.0", "path": str(root)}]

        runner = DeletingRunner(
            root,
            listed=[{"name": "token-usage", "version": "1.6.1", "path": str(root)}],
            after_call=agy_apply_install,
        )
        helper = self_update._Helper(args, runner=runner)
        helper._install_verified_agy(self._make_verified("agy", "1.7.0"), staged, env=env)
        self.assertEqual(helper.status["state"], "succeeded")
        self.assertIn(f"plugin install {staged}", runner.subcommands())

        # Failed install rolls back to backup and confirms restored files
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True, exist_ok=True)
        (root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.1"}))

        def agy_apply_rollback(cmd, r):
            if cmd[1:3] == ["plugin", "install"] and len(cmd) == 4:
                src = Path(cmd[3])
                if src.is_dir():
                    if root.exists():
                        shutil.rmtree(root)
                    shutil.copytree(src, root)
                    v = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"]
                    r.listed = [{"name": "token-usage", "version": v, "path": str(root)}]

        fail_runner = FakeRunner(
            listed=[{"name": "token-usage", "version": "1.6.1", "path": str(root)}],
            fail_on=[f"plugin install {staged}"],
            after_call=agy_apply_rollback,
        )
        helper2 = self_update._Helper(args, runner=fail_runner)
        with self.assertRaisesRegex(self_update.UpdateError, "previous version was restored"):
            helper2._install_verified_agy(self._make_verified("agy", "1.7.0"), staged, env=env)
        self.assertTrue(any("backup" in s for s in fail_runner.subcommands()))
        self.assertFalse((work / "backup").exists())
        self.assertEqual(json.loads((root / "plugin.json").read_text())["version"], "1.6.1")

    def test_recoverable_activation_status_failure_post_mutation_sqlite_and_codex_truthful_recovery(self) -> None:
        import sqlite3
        import trust_state as ts

        # 1. Antigravity: plugin uninstall fails post-mutation -> rollback restores cleanly;
        #    also status-write failure during completion does NOT roll back confirmed target.
        agy_root = self.base / "rec-agy"
        agy_root.mkdir()
        (agy_root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.0"}))
        staged_agy = self.base / "rec-staged-agy"
        staged_agy.mkdir()
        (staged_agy / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        work_agy = self.base / "rec-work-agy"
        work_agy.mkdir()
        sp_agy = self.base / "rec-status-agy.json"
        sp_agy.write_text("{}")
        env_agy = {"HOME": str(self.home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "rec-state-agy")}
        args_agy = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(agy_root), "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage", "--work-dir", str(work_agy), "--status-file", str(sp_agy),
            ]
        )

        def agy_apply(cmd, r):
            if cmd[1:3] == ["plugin", "uninstall"]:
                if agy_root.exists():
                    shutil.rmtree(agy_root)
                r.listed = []
            elif cmd[1:3] == ["plugin", "install"] and len(cmd) == 4:
                src = Path(cmd[3])
                if agy_root.exists():
                    shutil.rmtree(agy_root)
                shutil.copytree(src, agy_root)
                v = json.loads((agy_root / "plugin.json").read_text())["version"]
                r.listed = [{"name": "token-usage", "version": v, "path": str(agy_root)}]

        # Post-mutation failure on uninstall triggers rollback and confirms 1.6.0 restored.
        un_fail_runner = DeletingRunner(
            agy_root,
            listed=[{"name": "token-usage", "version": "1.6.0", "path": str(agy_root)}],
            fail_after_mutation=["plugin uninstall"],
            after_call=agy_apply,
        )
        with self.assertRaisesRegex(self_update.UpdateError, "previous version was restored"):
            self_update._Helper(args_agy, runner=un_fail_runner)._install_verified_agy(
                self._make_verified("agy", "1.7.0", seq=42), staged_agy, env=env_agy
            )
        self.assertEqual(json.loads((agy_root / "plugin.json").read_text())["version"], "1.6.0")
        self.assertFalse((work_agy / "backup").exists())

        # Post-mutation failure on install (files DID land!) confirms 1.7.0 and does NOT roll back.
        inst_pm_runner = DeletingRunner(
            agy_root,
            listed=[{"name": "token-usage", "version": "1.6.0", "path": str(agy_root)}],
            fail_after_mutation=[f"plugin install {staged_agy}"],
            after_call=agy_apply,
        )
        h_pm = self_update._Helper(args_agy, runner=inst_pm_runner)
        h_pm._install_verified_agy(self._make_verified("agy", "1.7.0", seq=43), staged_agy, env=env_agy)
        self.assertEqual(h_pm.status["state"], "succeeded")
        self.assertEqual(json.loads((agy_root / "plugin.json").read_text())["version"], "1.7.0")
        self.assertFalse((work_agy / "backup").exists())

        # Status-write failure during rollback must not abort rollback.
        (agy_root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.0"}))
        rb_status_runner = DeletingRunner(
            agy_root,
            listed=[{"name": "token-usage", "version": "1.6.0", "path": str(agy_root)}],
            fail_on=[f"plugin install {staged_agy}"],
            after_call=agy_apply,
        )
        with mock.patch.object(self_update, "_write_status", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(self_update.UpdateError, "previous version was restored"):
                self_update._Helper(args_agy, runner=rb_status_runner)._install_verified_agy(
                    self._make_verified("agy", "1.7.0", seq=44), staged_agy, env=env_agy
                )
        self.assertEqual(json.loads((agy_root / "plugin.json").read_text())["version"], "1.6.0")

        # 2. Claude: remote-to-local switch snapshots live SQLite & prefs, NEVER rolls back trust state,
        #    and retains backup + exact local recovery command when restoration fails.
        claude_cfg = self.home / ".claude-rec"
        data_dir = claude_cfg / "plugins" / "data" / "token-usage-teds-token-usage"
        data_dir.mkdir(parents=True)
        db_path = data_dir / "history_index.sqlite3"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tokens INT)")
        conn.execute("INSERT INTO sessions VALUES ('s1', 42)")
        conn.commit()
        conn.close()
        (data_dir / "preferences.json").write_text('{"theme":"dark"}')
        sdir_cl = data_dir / "update"
        tpath_cl = sdir_cl / "release-trust.json"
        v_newer = self._make_verified("claude", "1.6.0", seq=50)
        ts.observe_verified_release(tpath_cl, v_newer, installed_version="1.5.0")
        trust_before = tpath_cl.read_text(encoding="utf-8")

        old_cl = claude_cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.5.0"
        (old_cl / ".claude-plugin").mkdir(parents=True)
        (old_cl / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.5.0"}))
        staged_cl = self.base / "rec-staged-cl"
        (staged_cl / ".claude-plugin").mkdir(parents=True)
        (staged_cl / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.0"}))
        env_cl = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(claude_cfg), "CLAUDE_PLUGIN_DATA": str(data_dir)}
        work_parent = self_update._helper_work_parent("claude", env_cl, sdir_cl)
        self.assertNotIn(data_dir.resolve(), work_parent.resolve().parents)
        work_cl = work_parent / "job-1"
        work_cl.mkdir(parents=True)
        sp_cl = sdir_cl / "status.json"
        sp_cl.write_text("{}")
        args_cl = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "claude", "--plugin-root", str(old_cl), "--cli", "/fake/claude",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--scope", "user", "--repo", "tytso/claude-token-usage", "--work-dir", str(work_cl),
                "--status-file", str(sp_cl),
            ]
        )

        # Simulate marketplace remove wiping CLAUDE_PLUGIN_DATA and marketplace add failing.
        def cl_wipe(cmd, r):
            joined = " ".join(cmd[1:])
            if joined.startswith("plugin uninstall --keep-data"):
                r.listed = []
            elif joined == "plugin marketplace remove teds-token-usage":
                r.marketplaces = []
                # Wipe everything except update/release-trust.json to simulate partial host deletion
                for p in (db_path, data_dir / "preferences.json"):
                    if p.exists():
                        p.unlink()

        cl_runner = FakeRunner(
            listed=[{"id": "token-usage@teds-token-usage", "version": "1.5.0", "scope": "user", "installPath": str(old_cl)}],
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
            fail_on=["plugin marketplace add", "plugin marketplace add"],
            after_call=cl_wipe,
        )
        with self.assertRaises(self_update.UpdateError) as ctx:
            self_update._Helper(args_cl, runner=cl_runner)._install_verified_claude(
                v_newer, staged_cl, env=env_cl, trust_path=tpath_cl
            )
        msg = str(ctx.exception)
        self.assertIn("claude plugin marketplace add", msg)
        self.assertIn("--scope user", msg)
        self.assertIn("backup_claude_mp", msg)
        # Missing SQLite DB and preferences were restored from the snapshot; trust record untouched!
        self.assertTrue(db_path.is_file())
        c2 = sqlite3.connect(str(db_path))
        self.assertEqual(c2.execute("SELECT tokens FROM sessions WHERE id='s1'").fetchone()[0], 42)
        c2.close()
        self.assertEqual((data_dir / "preferences.json").read_text(), '{"theme":"dark"}')
        self.assertEqual(tpath_cl.read_text(encoding="utf-8"), trust_before)

        # 3. Codex first remote-to-local migration failure never falsely claims restored.
        codex_home = self.home / ".codex-rec"
        env_cx = {"HOME": str(self.home), "CODEX_HOME": str(codex_home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-cx-rec")}
        old_cx = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.2.0"
        (old_cx / ".codex-plugin").mkdir(parents=True)
        (old_cx / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.2.0"}))
        staged_cx = self.base / "rec-staged-cx"
        (staged_cx / ".codex-plugin").mkdir(parents=True)
        (staged_cx / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.3.0"}))
        work_cx = self.base / "rec-work-cx"
        work_cx.mkdir()
        sp_cx = self.base / "rec-status-cx.json"
        sp_cx.write_text("{}")
        args_cx = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "codex", "--plugin-root", str(old_cx), "--cli", "/fake/codex",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--repo", "tytso/codex-token-usage", "--work-dir", str(work_cx), "--status-file", str(sp_cx),
            ]
        )
        cx_runner = FakeRunner(
            listed={
                "installed": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.2.0",
                        "cachePath": str(old_cx),
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ],
                "available": [],
            },
            marketplaces={
                "marketplaces": [
                    {
                        "name": "teds-token-usage",
                        "root": "/remote/git",
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ]
            },
            fail_on=["plugin marketplace add", "plugin marketplace add"],
        )
        with self.assertRaises(self_update.UpdateError) as cx_ctx:
            self_update._Helper(args_cx, runner=cx_runner)._install_verified_codex(
                self._make_verified("codex", "1.3.0", seq=42), staged_cx, env=env_cx
            )
        cx_msg = str(cx_ctx.exception)
        self.assertIn("NOT confirmed restored", cx_msg)
        self.assertNotIn("was restored.", cx_msg)
        self.assertIn("codex plugin marketplace add", cx_msg)
        self.assertTrue((work_cx / "backup_codex_mp").is_dir())

    def test_claude_verified_local_install_remote_to_local_transition_keeps_data_and_prunes(self) -> None:
        claude_cfg = self.home / ".claude"
        data_dir = claude_cfg / "plugins" / "data" / "token-usage-teds-token-usage"
        data_dir.mkdir(parents=True)
        hist = data_dir / "history_index.sqlite3"
        hist.write_text("precious-history")
        old_root = claude_cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.5.1"
        (old_root / ".claude-plugin").mkdir(parents=True)
        (old_root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "token-usage", "version": "1.5.1"})
        )
        new_cache = claude_cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.6.0"
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-claude"),
        }
        mp_dir = self_update.local_marketplace_dir("claude", env)
        assert mp_dir is not None
        # Seed older releases (one still referenced by another plugin!) and active catalog target 20-1.5.1
        (mp_dir / "releases" / "10-1.5.0").mkdir(parents=True)
        (mp_dir / "releases" / "20-1.5.1").mkdir(parents=True)
        (mp_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (mp_dir / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "token-usage", "source": "./releases/20-1.5.1"}]})
        )

        staged = self.base / "staged-claude"
        (staged / ".claude-plugin").mkdir(parents=True)
        (staged / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.0"}))
        work = self.base / "work-claude"
        work.mkdir()
        spath = self.base / "status-claude.json"
        spath.write_text("{}")
        args = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "claude", "--plugin-root", str(old_root), "--cli", "/fake/claude",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--scope", "user", "--repo", "tytso/claude-token-usage", "--work-dir", str(work),
                "--status-file", str(spath),
            ]
        )

        def claude_transition(cmd, r):
            joined = " ".join(cmd[1:])
            if joined.startswith("plugin uninstall --keep-data token-usage@teds-token-usage"):
                r.listed = []
            elif joined == f"plugin marketplace add {mp_dir}":
                r.marketplaces = [{"name": "teds-token-usage", "source": "directory", "path": str(mp_dir)}]
            elif joined.startswith("plugin install token-usage@teds-token-usage"):
                if new_cache.exists():
                    shutil.rmtree(new_cache)
                shutil.copytree(staged, new_cache)
                r.listed = [
                    {
                        "id": "token-usage@teds-token-usage",
                        "version": "1.6.0",
                        "scope": "user",
                        "installPath": str(new_cache),
                        "readFromFolder": str(mp_dir / "releases" / "42-1.6.0"),
                    }
                ]

        # Simulate existing remote GitHub marketplace transitioning to private local marketplace
        runner = DeletingRunner(
            old_root,
            data_dir=data_dir,
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.5.1",
                    "scope": "user",
                    "installPath": str(old_root),
                }
            ],
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
            after_call=claude_transition,
        )
        helper = self_update._Helper(args, runner=runner)
        helper._install_verified_claude(self._make_verified("claude", "1.6.0", seq=42), staged, env=env)

        # CLAUDE_PLUGIN_DATA must survive (--keep-data passed!)
        self.assertTrue(hist.is_file())
        self.assertEqual(hist.read_text(), "precious-history")
        cmds = runner.subcommands()
        self.assertTrue(any("plugin uninstall --keep-data token-usage@teds-token-usage" in c for c in cmds))
        self.assertTrue(any(f"plugin marketplace add {mp_dir}" in c for c in cmds))
        self.assertFalse(any("marketplace update" in c for c in cmds))
        # Pruning kept 42-1.6.0 and 20-1.5.1, removed 10-1.5.0
        remaining = sorted(p.name for p in (mp_dir / "releases").iterdir() if p.is_dir())
        self.assertEqual(remaining, ["20-1.5.1", "42-1.6.0"])

    def test_codex_verified_local_install_replaces_remote_marketplace_without_upgrade(self) -> None:
        codex_home = self.home / ".codex"
        env = {
            "HOME": str(self.home),
            "CODEX_HOME": str(codex_home),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-codex"),
        }
        mp_dir = self_update.local_marketplace_dir("codex", env)
        assert mp_dir is not None
        old_root = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.2.0"
        (old_root / ".codex-plugin").mkdir(parents=True)
        (old_root / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"name": "token-usage", "version": "1.2.0"})
        )
        new_cache = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.3.0"
        staged = self.base / "staged-codex"
        (staged / ".codex-plugin").mkdir(parents=True)
        (staged / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.3.0"}))
        work = self.base / "work-codex"
        work.mkdir()
        spath = self.base / "status-codex.json"
        spath.write_text("{}")
        args = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "codex", "--plugin-root", str(old_root), "--cli", "/fake/codex",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--repo", "tytso/codex-token-usage", "--work-dir", str(work), "--status-file", str(spath),
            ]
        )

        def codex_transition(cmd, r):
            joined = " ".join(cmd[1:])
            if joined == f"plugin marketplace add {mp_dir}":
                r.marketplaces = {
                    "marketplaces": [
                        {
                            "name": "teds-token-usage",
                            "root": str(mp_dir),
                            "marketplaceSource": {"sourceType": "local", "source": str(mp_dir)},
                        }
                    ]
                }
            elif joined == "plugin add token-usage@teds-token-usage":
                if new_cache.exists():
                    shutil.rmtree(new_cache)
                shutil.copytree(staged, new_cache)
                r.listed = {
                    "installed": [
                        {
                            "pluginId": "token-usage@teds-token-usage",
                            "version": "1.3.0",
                            "cachePath": str(new_cache),
                            "marketplaceSource": {"sourceType": "local", "source": str(mp_dir)},
                        }
                    ],
                    "available": [],
                }

        runner = FakeRunner(
            listed={
                "installed": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.2.0",
                        "cachePath": str(old_root),
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ],
                "available": [],
            },
            marketplaces={
                "marketplaces": [
                    {
                        "name": "teds-token-usage",
                        "root": "/remote/git",
                        "marketplaceSource": {"sourceType": "github", "source": "tytso/codex-token-usage"},
                    }
                ]
            },
            after_call=codex_transition,
        )
        helper = self_update._Helper(args, runner=runner)
        helper._install_verified_codex(self._make_verified("codex", "1.3.0", seq=42), staged, env=env)
        cmds = runner.subcommands()
        self.assertIn("plugin marketplace remove teds-token-usage", cmds)
        self.assertIn(f"plugin marketplace add {mp_dir}", cmds)
        self.assertIn("plugin add token-usage@teds-token-usage", cmds)
        self.assertFalse(any("marketplace upgrade" in c for c in cmds))

    def test_stale_cache_invalidation_busy_lock_no_implicit_digest_and_rejected_ref(self) -> None:
        import release_manifest as rm
        import trust_state as ts

        base = Path(self.tmp.name)
        home = base / "p10-home"
        root = home / ".gemini" / "config" / "plugins" / "token-usage"
        root.mkdir(parents=True)
        (root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        sdir = base / "p10-state"
        cli = base / "p10-agy"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        env = {
            "HOME": str(home),
            "AGY_BIN": str(cli),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(sdir),
            "PATH": "/nonexistent",
        }
        listed = [{"name": "token-usage", "version": "1.7.0", "path": str(root)}]
        runner = FakeRunner(listed=listed)
        self_update.clear_check_cache()

        seq_state = {"seq": 10, "ver": "1.7.1", "digest": "a" * 64}

        def fake_verify(raw, *, host, trusted_keys, known_transition_digests=None, vendor_dir=None):
            entry = rm.HostReleaseEntry(
                host=host, tree_sha="1" * 40, version=seq_state["ver"],
                archive_filename=f"{host}-token-usage-{seq_state['ver']}.zip",
                archive_size=10, archive_sha256="b" * 64,
            )
            return rm.VerifiedRelease(
                product="token-usage", channel="stable", bootstrap_generation=1, key_epoch=1,
                release_sequence=seq_state["seq"], source_commit="c" * 40, manifest_bytes=b"{}",
                manifest_sha256=seq_state["digest"], hosts={"agy": entry, "claude": entry, "codex": entry},
                host_entry=entry, active_keys=trusted_keys,
            )

        with mock.patch.object(rm, "verify_release_envelope", side_effect=fake_verify):
            r1 = self_update.check_for_update("agy", root, env=env, fetch=lambda u, m: b"{}", runner=runner)
            self.assertEqual(r1["release_sequence"], 10)
            self.assertEqual(r1["manifest_sha256"], "a" * 64)

            # Advance on-disk trust record out-of-band (simulating another process)
            tpath = self_update.trust_state_path("agy", env)
            newer = fake_verify(b"{}", host="agy", trusted_keys=rm.production_trusted_keys())
            seq_state.update({"seq": 11, "ver": "1.7.2", "digest": "d" * 64})
            newer = fake_verify(b"{}", host="agy", trusted_keys=rm.production_trusted_keys())
            ts.observe_verified_release(tpath, newer, installed_version="1.7.0")

            # Unforced check detects on-disk trust advance and refreshes stale cache
            r2 = self_update.check_for_update("agy", root, env=env, fetch=lambda u, m: b"{}", runner=runner)
            self.assertEqual(r2["release_sequence"], 11)
            self.assertEqual(r2["latest_version"], "1.7.2")

        # start_update() must NOT implicitly bind to unseen cached digest
        launched = []

        class FakeProc:
            pid = 4242

        res = self_update.start_update(
            "agy", root, env=env, runner=runner,
            popen=lambda cmd, **kw: launched.append(cmd) or FakeProc(),
        )
        self.assertTrue(res["started"])
        self.assertNotIn("--expected-manifest-sha256", launched[0])
        st = self_update.read_status("agy", env)
        self.assertNotIn("expected_manifest_sha256", st)
        # Clear running status before next check
        (sdir / "status.json").unlink()

        # Non-default TOKEN_USAGE_UPDATE_REF rejected by start_update()
        bad_ref = self_update.start_update(
            "agy", root, env={**env, "TOKEN_USAGE_UPDATE_REF": "dev"}, runner=runner
        )
        self.assertFalse(bad_ref["started"])
        self.assertIn("not supported", bad_ref["error"])

        # Busy serialized lock returns busy promptly without stalling
        import subprocess as sp

        code = "\n".join([
            "import sys",
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
            "import self_update",
            "from pathlib import Path",
            f"res = self_update.start_update('agy', Path({str(root)!r}), env={env!r})",
            "assert not res['started'] and res.get('busy') is True, res",
            "print('BUSY_OK')",
        ])
        with self_update._start_lock(sdir):
            proc = sp.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "BUSY_OK")

        # Verify dead legacy tarball helpers were removed while zlib stays imported
        for dead in ("_default_fetch", "manifest_url", "archive_url", "_BoundedGzipReader", "safe_extract"):
            self.assertFalse(hasattr(self_update, dead), f"dead helper {dead} still present")
        self.assertTrue(hasattr(self_update, "zlib"))

    def test_git_home_dotfiles_read_from_folder_recheck_and_numeric_pruning(self) -> None:
        # 1. Git-managed $HOME dotfiles repo must NOT block managed plugin installs,
        # while a real .git inside the plugin directory MUST still block.
        fake_home = self.base / "dotfile-home"
        (fake_home / ".git").mkdir(parents=True)
        claude_cfg = fake_home / ".claude"
        cache_root = claude_cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.6.0"
        cache_root.mkdir(parents=True)
        reviewed_root = self.base / "reviewed-local"
        reviewed_root.mkdir()
        env = {"HOME": str(fake_home), "CLAUDE_CONFIG_DIR": str(claude_cfg), "CLAUDE_BIN": "/bin/echo", "PATH": "/nonexistent"}
        runner = FakeRunner(
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "scope": "user",
                    "installPath": str(cache_root),
                    "readFromFolder": str(reviewed_root),
                }
            ]
        )
        ok, reason, _ = self_update.managed_install("claude", cache_root, env=env, runner=runner)
        self.assertTrue(ok, reason)
        # Matching via readFromFolder works for reviewed local installs too
        ok2, reason2, _ = self_update.managed_install("claude", reviewed_root, env=env, runner=runner)
        self.assertTrue(ok2, reason2)
        # Unsupported marketplace rejected
        bad_mp_runner = FakeRunner(
            listed=[{"id": "token-usage@untrusted-mp", "scope": "user", "installPath": str(cache_root)}]
        )
        ok_bad, reason_bad, _ = self_update.managed_install("claude", cache_root, env=env, runner=bad_mp_runner)
        self.assertFalse(ok_bad)
        self.assertIn("Unsupported", reason_bad)
        # Real .git inside plugin dir blocks updates
        (cache_root / ".git").mkdir()
        ok_git, reason_git, _ = self_update.managed_install("claude", cache_root, env=env, runner=runner)
        self.assertFalse(ok_git)
        self.assertIn("Git checkout", reason_git)

        # 2. Numeric Claude pruning keeps [new, previous_active, running] & ignores dotfiles
        rel_dir = self.base / "releases-num"
        for name in ("9-1.0.9", "10-1.0.10", "11-1.0.11", "99-1.0.99", "100-1.0.100", "101-1.0.101", ".staging-tmp"):
            (rel_dir / name).mkdir(parents=True)
        self_update._Helper._prune_old_claude_releases(rel_dir, ["101-1.0.101", "100-1.0.100", "9-1.0.9"])
        kept = sorted(p.name for p in rel_dir.iterdir())
        self.assertEqual(kept, [".staging-tmp", "100-1.0.100", "101-1.0.101", "9-1.0.9"])

        # 3. Lock-held pre-activation recheck aborts with zero mutations if trust advanced
        import trust_state as ts

        agy_root = self.base / "recheck-agy"
        agy_root.mkdir()
        (agy_root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.1"}))
        staged = self.base / "recheck-staged"
        staged.mkdir()
        (staged / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        work = self.base / "recheck-work"
        work.mkdir()
        spath = self.base / "recheck-status.json"
        spath.write_text("{}")
        sdir = self.base / "recheck-state"
        trust_path = sdir / "release-trust.json"
        v_old = self._make_verified("agy", "1.7.0", seq=42)
        v_newer = self._make_verified("agy", "1.7.1", seq=43)
        ts.observe_verified_release(trust_path, v_newer, installed_version="1.6.1")
        args = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(agy_root), "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage", "--work-dir", str(work), "--status-file", str(spath),
            ]
        )
        spy_runner = FakeRunner()
        helper = self_update._Helper(args, runner=spy_runner)
        with self.assertRaisesRegex(self_update.UpdateError, "rollback"):
            helper._install_verified_agy(v_old, staged, env={"HOME": str(fake_home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(sdir)}, trust_path=trust_path)
        self.assertEqual(spy_runner.subcommands(), [])

        # Failed CLI listing before mutation also leaves disk untouched
        fail_list_runner = FakeRunner(fail_on=["plugin list"])
        helper_fl = self_update._Helper(args, runner=fail_list_runner)
        with self.assertRaises(self_update.UpdateError):
            helper_fl._install_verified_agy(v_newer, staged, env={"HOME": str(fake_home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(sdir)}, trust_path=trust_path)
        self.assertTrue((agy_root / "plugin.json").is_file())
        self.assertFalse(
            any(c.startswith(("plugin uninstall", "plugin install")) for c in fail_list_runner.subcommands())
        )

    def test_host_inventory_guards_multiscope_workspace_shared_mp_stale_root_and_missing_cache(self) -> None:
        # 1. Two Claude scopes sharing a path -> refused with zero destructive CLI calls
        claude_cfg = self.home / ".claude-ms"
        cache_root = claude_cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.5.1"
        (cache_root / ".claude-plugin").mkdir(parents=True)
        (cache_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.5.1"}))
        staged_cl = self.base / "staged-ms"
        (staged_cl / ".claude-plugin").mkdir(parents=True)
        (staged_cl / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.6.0"}))
        work_cl = self.base / "work-ms"
        work_cl.mkdir()
        sp_cl = self.base / "status-ms.json"
        sp_cl.write_text("{}")
        env_cl = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "CLAUDE_BIN": "/bin/echo",
            "PATH": "/nonexistent",
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-ms"),
        }
        multi_listed = [
            {
                "id": "token-usage@teds-token-usage",
                "version": "1.5.1",
                "scope": "user",
                "installPath": str(cache_root),
            },
            {
                "id": "token-usage@teds-token-usage",
                "version": "1.5.1",
                "scope": "local",
                "installPath": str(cache_root),
            },
        ]
        ok, reason, _ = self_update.managed_install("claude", cache_root, env=env_cl, runner=FakeRunner(multi_listed))
        self.assertFalse(ok)
        self.assertIn("Multiple Claude Code registrations", reason)
        args_cl = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "claude", "--plugin-root", str(cache_root), "--cli", "/fake/claude",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--scope", "user", "--repo", "tytso/claude-token-usage", "--work-dir", str(work_cl),
                "--status-file", str(sp_cl), "--cli-cwd", str(self.base / "ws-a"),
            ]
        )
        ms_runner = FakeRunner(
            listed=multi_listed,
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
        )
        with self.assertRaisesRegex(self_update.UpdateError, "Multiple Claude Code registrations"):
            self_update._Helper(args_cl, runner=ms_runner)._install_verified_claude(
                self._make_verified("claude", "1.6.0", seq=42), staged_cl, env=env_cl
            )
        self.assertEqual(ms_runner.subcommands(), [])

        # 2. Different workspace for local scope -> refused
        ws_other = self.base / "ws-b"
        ws_runner = FakeRunner(
            listed=[
                {
                    "id": "token-usage@teds-token-usage",
                    "version": "1.5.1",
                    "scope": "local",
                    "projectPath": str(ws_other),
                    "installPath": str(cache_root),
                }
            ],
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
        )
        args_ws = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "claude", "--plugin-root", str(cache_root), "--cli", "/fake/claude",
                "--plugin-id", "token-usage@teds-token-usage", "--marketplace", "teds-token-usage",
                "--scope", "local", "--repo", "tytso/claude-token-usage", "--work-dir", str(work_cl),
                "--status-file", str(sp_cl), "--cli-cwd", str(self.base / "ws-a"),
            ]
        )
        with self.assertRaisesRegex(self_update.UpdateError, "belongs to workspace"):
            self_update._Helper(args_ws, runner=ws_runner)._install_verified_claude(
                self._make_verified("claude", "1.6.0", seq=42), staged_cl, env=env_cl
            )
        self.assertEqual(ws_runner.subcommands(), [])

        # 3. Another plugin in the same marketplace -> refused with zero destructive calls
        shared_runner = FakeRunner(
            listed=[
                {"id": "token-usage@teds-token-usage", "version": "1.5.1", "scope": "user", "installPath": str(cache_root)},
                {"id": "other@teds-token-usage", "version": "1.0.0", "scope": "user", "installPath": str(self.base / "other")},
            ],
            marketplaces=[{"name": "teds-token-usage", "source": "github", "repo": "tytso/claude-token-usage"}],
        )
        with self.assertRaisesRegex(self_update.UpdateError, "shared with other plugin"):
            self_update._Helper(args_cl, runner=shared_runner)._install_verified_claude(
                self._make_verified("claude", "1.6.0", seq=42), staged_cl, env=env_cl
            )
        self.assertEqual(shared_runner.subcommands(), [])

        # 4. Older Claude release referenced by inventory survives _claude_release_keep_names
        rel_dir = self.base / "rel-keep"
        for name in ("5-1.0.5", "10-1.1.0", "42-1.6.0"):
            (rel_dir / name).mkdir(parents=True)
        inv = {
            "ok": True,
            "entries": [{"id": "token-usage@teds-token-usage", "readFromFolder": str(rel_dir / "5-1.0.5")}],
        }
        keep = self_update._claude_release_keep_names(inv, rel_dir, "42-1.6.0")
        assert keep is not None
        self_update._Helper._prune_old_claude_releases(rel_dir, keep)
        self.assertEqual(sorted(p.name for p in rel_dir.iterdir()), ["42-1.6.0", "5-1.0.5"])
        # Incomplete inventory skips pruning
        self.assertIsNone(self_update._claude_release_keep_names({"ok": False, "entries": []}, rel_dir, "42-1.6.0"))

        # 5. Stale running agy process (active registered version != running copy) -> refused
        agy_root = self.base / "stale-agy"
        agy_root.mkdir()
        (agy_root / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.5.0"}))
        staged_agy = self.base / "stale-staged-agy"
        staged_agy.mkdir()
        (staged_agy / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.7.0"}))
        work_agy = self.base / "stale-work-agy"
        work_agy.mkdir()
        sp_agy = self.base / "stale-status-agy.json"
        sp_agy.write_text("{}")
        args_agy = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(agy_root), "--cli", "/fake/agy",
                "--repo", "tytso/agy-token-usage", "--work-dir", str(work_agy), "--status-file", str(sp_agy),
            ]
        )
        stale_runner = FakeRunner(listed=[{"name": "token-usage", "version": "1.6.0", "path": str(agy_root)}])
        with self.assertRaisesRegex(self_update.UpdateError, "does not match running copy"):
            self_update._Helper(args_agy, runner=stale_runner)._install_verified_agy(
                self._make_verified("agy", "1.7.0", seq=42),
                staged_agy,
                env={"HOME": str(self.home), "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-stale-agy")},
            )
        self.assertEqual(stale_runner.subcommands(), [])

        # 6. Codex absent cache & wrong marketplaceSource rejected after activation
        codex_home = self.home / ".codex-chk"
        env_cx = {
            "HOME": str(self.home),
            "CODEX_HOME": str(codex_home),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.base / "state-cx-chk"),
        }
        mp_cx = self_update.local_marketplace_dir("codex", env_cx)
        assert mp_cx is not None
        old_cx = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.2.0"
        (old_cx / ".codex-plugin").mkdir(parents=True)
        (old_cx / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.2.0"}))
        staged_cx = self.base / "staged-cx-chk"
        (staged_cx / ".codex-plugin").mkdir(parents=True)
        (staged_cx / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "token-usage", "version": "1.3.0"}))
        new_cx = codex_home / "plugins" / "cache" / "teds-token-usage" / "token-usage" / "1.3.0"
        missing_cache_inv = {
            "ok": True,
            "entries": [],
            "plugin_entries": [
                {
                    "pluginId": "token-usage@teds-token-usage",
                    "version": "1.3.0",
                    "cachePath": str(new_cx),
                    "marketplaceSource": {"sourceType": "local", "source": str(mp_cx)},
                }
            ],
            "other_plugins_in_marketplace": [],
        }
        new_cx.mkdir(parents=True)
        ok_wrong_src, reason_wrong_src, _ = self_update._resolve_active_registration(
            "codex",
            {
                **missing_cache_inv,
                "plugin_entries": [
                    {
                        "pluginId": "token-usage@teds-token-usage",
                        "version": "1.3.0",
                        "cachePath": str(new_cx),
                        "marketplaceSource": {"sourceType": "local", "source": str(self.base / "wrong-mp")},
                    }
                ],
            },
            new_cx,
            env_cx,
            expected_version="1.3.0",
            expected_mp_dir=mp_cx,
            require_cache_exists=True,
        )
        self.assertFalse(ok_wrong_src)
        self.assertIn("marketplaceSource", reason_wrong_src)
        shutil.rmtree(new_cx)
        ok_no_cache, reason_no_cache, _ = self_update._resolve_active_registration(
            "codex",
            missing_cache_inv,
            new_cx,
            env_cx,
            expected_version="1.3.0",
            expected_mp_dir=mp_cx,
            require_cache_exists=True,
        )
        self.assertFalse(ok_no_cache)
        self.assertIn("does not exist", reason_no_cache)

        # 7. Installed file comparison catches mismatch while allowing __pycache__/.DS_Store/.git
        cmp_staged = self.base / "cmp-staged"
        cmp_active = self.base / "cmp-active"
        (cmp_staged / "scripts").mkdir(parents=True)
        (cmp_active / "scripts" / "__pycache__").mkdir(parents=True)
        (cmp_staged / "scripts" / "a.py").write_text("print('ok')\n")
        (cmp_active / "scripts" / "a.py").write_text("print('ok')\n")
        (cmp_active / "scripts" / "__pycache__" / "a.cpython-313.pyc").write_bytes(b"pyc")
        (cmp_active / ".DS_Store").write_bytes(b"ds")
        (cmp_active / ".git").mkdir()
        (cmp_active / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(self_update._verify_installed_files_match(cmp_staged, cmp_active), (True, ""))
        (cmp_active / "scripts" / "a.py").write_text("print('tampered')\n")
        ok_diff, reason_diff = self_update._verify_installed_files_match(cmp_staged, cmp_active)
        self.assertFalse(ok_diff)
        self.assertIn("differs", reason_diff)


class TestThunkOrgComparison(SelfUpdateTestBase):
    def setUp(self) -> None:
        super().setUp()
        import release_manifest as rm

        self._rm_patch = mock.patch.object(rm, "verify_release_envelope", side_effect=self._mock_verify_envelope)
        self._rm_patch.start()
        self.addCleanup(self._rm_patch.stop)

    def _payload(self, version: str, seq: int, salt: str = "s1") -> bytes:
        return json.dumps({"mock_name": "token-usage", "mock_version": version, "mock_seq": seq, "salt": salt}).encode()

    def test_routine_and_forced_checks_never_contact_thunk_org(self) -> None:
        seen_urls: List[str] = []

        def fetch(url: str, max_bytes: int) -> bytes:
            seen_urls.append(url)
            return self._payload("1.5.0", 42)

        self_update.check_for_update(HOST, self.root, force=False, env=self.env, fetch=fetch, runner=FakeRunner(self.listed))
        self_update.check_for_update(HOST, self.root, force=True, env=self.env, fetch=fetch, runner=FakeRunner(self.listed))
        self.assertTrue(seen_urls)
        self.assertFalse(any("thunk.org" in u for u in seen_urls))

        # _fetch_https_only refuses query params or fragments on thunk.org
        with self.assertRaisesRegex(ValueError, "query string or fragment"):
            self_update._fetch_https_only("https://thunk.org/token-usage/token-usage-release.json?v=1.4.0", 1024)

    def test_comparison_match_github_behind_thunk_behind_conflict_and_incomplete(self) -> None:
        # 1. Both agree (match)
        same = self._payload("1.5.0", 42)
        seen: List[str] = []

        def fetch_match(url: str, max_bytes: int) -> bytes:
            seen.append(url)
            return same

        rep = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_match, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep["comparison"]["status"], "match")
        self.assertTrue(rep["update_available"])
        self.assertTrue(any("thunk.org/token-usage/token-usage-release.json" in u and "?" not in u for u in seen))

        # 2. thunk.org ahead (seq 43) vs GitHub (seq 42) -> advances shared history, blocks older GitHub
        def fetch_th_ahead(url: str, max_bytes: int) -> bytes:
            return self._payload("1.6.0", 43) if "thunk.org" in url else self._payload("1.5.0", 42)

        rep2 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_th_ahead, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep2["comparison"]["status"], "github_behind")
        self.assertFalse(rep2["can_update"])
        self.assertFalse(rep2["update_available"])
        self.assertIn("thunk.org/token-usage/installation.html", rep2["comparison"]["message"])

        # Subsequent ordinary GitHub check serving seq 42 is now permanently refused by trust history!
        rep_after = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=lambda u, m: self._payload("1.5.0", 42), runner=FakeRunner(self.listed)
        )
        self.assertIn("check_error", rep_after)
        self.assertFalse(rep_after["update_available"])

        # 3. GitHub ahead (seq 44) vs thunk.org (seq 43) -> thunk_behind, retains newer GitHub record
        def fetch_gh_ahead(url: str, max_bytes: int) -> bytes:
            return self._payload("1.6.0", 43) if "thunk.org" in url else self._payload("1.7.0", 44)

        rep3 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_gh_ahead, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep3["comparison"]["status"], "thunk_behind")
        self.assertTrue(rep3["update_available"])

        # 4. Same sequence (45) with different signed contents -> conflict stops installation
        def fetch_conflict(url: str, max_bytes: int) -> bytes:
            return self._payload("1.8.0", 45, salt="a") if "thunk.org" in url else self._payload("1.8.0", 45, salt="b")

        rep4 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_conflict, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep4["comparison"]["status"], "conflict")
        self.assertFalse(rep4["can_update"])
        self.assertFalse(rep4["update_available"])
        self.assertIn("different signed manifests", rep4["check_error"])

        # Durable conflict persists on disk and blocks seq 45 until higher seq 46 arrives
        import trust_state as ts
        tpath = self_update.trust_state_path(HOST, self.env)
        rec_c = ts.read_trust_record(tpath, host=HOST)
        self.assertIsNotNone(rec_c)
        self.assertEqual(rec_c.conflict["kind"], "manifest_collision")  # type: ignore[union-attr,index]
        rep_blocked = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=lambda u, m: self._payload("1.8.0", 45, salt="a"), runner=FakeRunner(self.listed)
        )
        self.assertIn("check_error", rep_blocked)
        rep_cleared = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=lambda u, m: self._payload("1.9.0", 46, salt="next"), runner=FakeRunner(self.listed)
        )
        self.assertNotIn("check_error", rep_cleared)
        self.assertIsNone(ts.read_trust_record(tpath, host=HOST).conflict)  # type: ignore[union-attr]

        # 5. Unreachable thunk.org -> incomplete (sets check_error and NEVER persists a durable conflict)
        def fetch_incomplete(url: str, max_bytes: int) -> bytes:
            if "thunk.org" in url:
                raise OSError("timed out")
            return self._payload("1.9.0", 46, salt="next")

        rep5 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_incomplete, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep5["comparison"]["status"], "incomplete")
        self.assertIn("check_error", rep5)
        self.assertFalse(rep5["update_available"])
        self.assertIsNone(ts.read_trust_record(tpath, host=HOST).conflict)  # type: ignore[union-attr]

    def test_sole_site_outage_persists_observation_repeat_lag_cache_fail_closed_and_io_error(self) -> None:
        import trust_state as ts

        tpath = self_update.trust_state_path(HOST, self.env)

        # 1. thunk.org returns valid seq 50 while GitHub fails -> persisted, incomplete, no install offer.
        def fetch_gh_down(url: str, max_bytes: int) -> bytes:
            if "thunk.org" in url:
                return self._payload("1.9.5", 50, salt="th50")
            raise OSError("github down")

        rep = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_gh_down, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep["comparison"]["status"], "incomplete")
        self.assertEqual(rep["observed_release_sequence"], 50)
        self.assertFalse(rep["update_available"])
        self.assertEqual(ts.read_trust_record(tpath, host=HOST).highest_release_sequence, 50)  # type: ignore[union-attr]

        # Subsequent comparison while GitHub serves older seq 45 and thunk.org serves 50 reports github_behind.
        def fetch_lag(url: str, max_bytes: int) -> bytes:
            if "thunk.org" in url:
                return self._payload("1.9.5", 50, salt="th50")
            return self._payload("1.9.0", 45, salt="gh45")

        rep_lag1 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_lag, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep_lag1["comparison"]["status"], "github_behind")
        rep_lag2 = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=fetch_lag, runner=FakeRunner(self.listed), compare_thunk=True
        )
        self.assertEqual(rep_lag2["comparison"]["status"], "github_behind")

        # Routine check against lagging GitHub reports github_behind (not generic unverified error).
        rep_routine_lag = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env,
            fetch=lambda u, m: self._payload("1.9.0", 45, salt="gh45"),
            runner=FakeRunner(self.listed),
        )
        self.assertTrue(rep_routine_lag.get("github_behind"))
        self.assertFalse(rep_routine_lag["update_available"])

        # 2. Storage I/O TrustStateError during comparison maps to "error", NOT "conflict".
        with mock.patch.object(ts, "observe_verified_release", side_effect=ts.TrustStateError("ENOSPC")):
            rep_io = self_update.check_for_update(
                HOST, self.root, force=True, env=self.env,
                fetch=lambda u, m: self._payload("1.9.6", 51, salt="io51"),
                runner=FakeRunner(self.listed),
                compare_thunk=True,
            )
        self.assertEqual(rep_io["comparison"]["status"], "error")
        self.assertNotEqual(rep_io["comparison"]["status"], "conflict")

        # 3. _check_cache fails closed on corrupt release-trust.json AND on persisted conflict.
        self_update.check_for_update(
            HOST, self.root, force=True, env=self.env,
            fetch=lambda u, m: self._payload("1.9.6", 51, salt="ok51"),
            runner=FakeRunner(self.listed),
        )
        self.assertTrue(self_update._check_cache)
        tpath.write_text("{corrupt", encoding="utf-8")
        rep_corrupt = self_update.check_for_update(
            HOST, self.root, force=False, env=self.env,
            fetch=lambda u, m: self._payload("1.9.6", 51, salt="ok51"),
            runner=FakeRunner(self.listed),
        )
        self.assertIn("check_error", rep_corrupt)
        self.assertFalse(rep_corrupt["update_available"])
        self.assertEqual(self_update._check_cache, {})

        # Persisted conflict evicts cache even when sequences match.
        tpath.unlink()
        self_update.check_for_update(
            HOST, self.root, force=True, env=self.env,
            fetch=lambda u, m: self._payload("1.9.6", 51, salt="ok51"),
            runner=FakeRunner(self.listed),
        )
        ts.record_conflict(tpath, host=HOST, kind="key_fork", reason="fork", sequence=51)
        rep_conf = self_update.check_for_update(
            HOST, self.root, force=False, env=self.env,
            fetch=lambda u, m: self._payload("1.9.6", 51, salt="ok51"),
            runner=FakeRunner(self.listed),
        )
        self.assertIn("check_error", rep_conf)
        self.assertFalse(rep_conf["update_available"])

        # 4. Failed lazy sibling module import pops sys.modules so retry can succeed.
        bad_dir = Path(self.tmp.name) / "bad-mod"
        bad_dir.mkdir()
        mod_file = bad_dir / "temp_lazy_probe.py"
        mod_file.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self_update._load_local_module("temp_lazy_probe", bad_dir)
        self.assertNotIn("temp_lazy_probe", sys.modules)
        mod_file.write_text("VALUE = 123\n", encoding="utf-8")
        loaded = self_update._load_local_module("temp_lazy_probe", bad_dir)
        self.assertEqual(loaded.VALUE, 123)
        sys.modules.pop("temp_lazy_probe", None)

    def test_dual_site_comparison_fetches_concurrently(self) -> None:
        # Both sites sleep 0.15s; concurrent execution should finish well under 0.28s (sequential would be >= 0.30s).
        def slow_fetch(url: str, max_bytes: int) -> bytes:
            time.sleep(0.15)
            raise OSError("timeout")

        t0 = time.monotonic()
        rep = self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=slow_fetch, runner=FakeRunner(self.listed), compare_thunk=True
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(rep["comparison"]["status"], "incomplete")
        self.assertLess(elapsed, 0.28, f"expected concurrent fetches, took {elapsed:.3f}s")

    def test_mcp_check_tool_compare_thunk_and_app_html_button(self) -> None:
        fake = {
            "installed_version": "1.4.0",
            "latest_version": "1.5.0",
            "update_available": False,
            "check_error": "Comparison incomplete: thunk.org failed (offline).",
            "comparison": {"status": "incomplete", "message": "Comparison incomplete: thunk.org failed (offline)."},
        }
        with mock.patch.object(self_update, "check_for_update", return_value=fake) as m_chk:
            res = _call_tool(mcp_server.CHECK_UPDATE_TOOL_NAME, {"compare_thunk": True})
        self.assertFalse(res["isError"])
        self.assertTrue(m_chk.call_args.kwargs.get("compare_thunk"))
        text = res["content"][0]["text"]
        self.assertIn("Comparison incomplete", text)
        self.assertIn("comparison (incomplete)", text)
        self.assertNotIn("could not check GitHub", text)
        self.assertNotIn("up to date", text)

        html = (SCRIPTS_DIR.parent / "ui" / "app.html").read_text(encoding="utf-8")
        self.assertIn("Compare thunk.org", html)
        self.assertIn("compare_thunk", html)

    def test_key_fork_at_unequal_sequences_and_cache_invalidation(self) -> None:
        import hashlib
        import release_manifest as rm
        import trust_state as ts

        # Differing transition_digests at shared epoch 2 across unequal sequences (43 vs 44)
        def fork_verify(raw, *, host, trusted_keys, known_transition_digests=None, vendor_dir=None):
            data = json.loads(raw.decode("utf-8"))
            entry = rm.HostReleaseEntry(
                host=host, tree_sha="1" * 40, version=data["v"],
                archive_filename=f"{host}-token-usage-{data['v']}.zip",
                archive_size=10, archive_sha256="b" * 64,
            )
            return rm.VerifiedRelease(
                product="token-usage", channel="stable", bootstrap_generation=1, key_epoch=2,
                release_sequence=data["seq"], source_commit="c" * 40, manifest_bytes=raw,
                manifest_sha256=hashlib.sha256(raw).hexdigest(),
                hosts={"agy": entry, "claude": entry, "codex": entry},
                host_entry=entry, active_keys=trusted_keys,
                transition_digests=((2, data["td"]),),
            )

        def fetch_fork(url: str, max_bytes: int) -> bytes:
            if "thunk.org" in url:
                return json.dumps({"v": "1.7.1", "seq": 44, "td": "2" * 64}).encode()
            return json.dumps({"v": "1.7.0", "seq": 43, "td": "1" * 64}).encode()

        with mock.patch.object(rm, "verify_release_envelope", side_effect=fork_verify):
            rep = self_update.check_for_update(
                HOST, self.root, force=True, env=self.env, fetch=fetch_fork, runner=FakeRunner(self.listed), compare_thunk=True
            )
            self.assertEqual(rep["comparison"]["status"], "conflict")
            self.assertIn("epoch 2", rep["comparison"]["message"])
            tpath = self_update.trust_state_path(HOST, self.env)
            self.assertEqual(ts.read_trust_record(tpath, host=HOST).conflict["kind"], "key_fork")  # type: ignore[union-attr,index]

            # Even a higher sequence in the same bootstrap_generation is blocked by unresolved key_fork
            rep_next = self_update.check_for_update(
                HOST, self.root, force=True, env=self.env,
                fetch=lambda u, m: json.dumps({"v": "1.9.0", "seq": 99, "td": "1" * 64}).encode(),
                runner=FakeRunner(self.listed),
            )
            self.assertIn("key fork", rep_next.get("check_error", ""))

        # Cache invalidation: comparing on a failing response clears prior cache
        self_update.clear_check_cache()
        self_update.check_for_update(
            HOST, self.root, force=True, env=self.env, fetch=lambda u, m: self._payload("1.5.0", 42), runner=FakeRunner(self.listed)
        )
        self_update.check_for_update(
            HOST, self.root, force=True, env=self.env,
            fetch=lambda u, m: (_ for _ in ()).throw(OSError("offline")),
            runner=FakeRunner(self.listed), compare_thunk=True,
        )
        self.assertEqual(len(self_update._check_cache), 0)


class TestSharedModule(unittest.TestCase):
    # Files every plugin variant carries byte-for-byte. self_update.py
    # shares its update logic; cost_attribution.py shares the cost
    # breakdown engine and is tested by the shared test_cost_attribution.py.
    SHARED_FILES = (
        "scripts/self_update.py",
        "scripts/release_manifest.py",
        "scripts/signature_verify.py",
        "scripts/trust_state.py",
        "scripts/_vendor/ed25519.py",
        "scripts/_vendor/mldsa.py",
        "scripts/_vendor/VENDORED.md",
        "scripts/cost_attribution.py",
        "scripts/unified_rollup.py",
        "tests/test_cost_attribution.py",
        "tests/test_release_manifest.py",
        "tests/test_self_update.py",
        "tests/test_signature_verify.py",
        "tests/test_trust_state.py",
        "tests/test_unified_rollup.py",
    )

    def test_variants_share_files(self) -> None:
        """In the monorepo, every plugin variant must carry the same shared files."""
        plugin = SCRIPTS_DIR.parent
        repo = plugin.parent.parent
        variants = [repo / f"{h}-plugins" / "token-usage" for h in ("agy", "claude", "codex")]
        if not all((v / "scripts" / "self_update.py").is_file() for v in variants):
            self.skipTest("not running inside the teds-kernel-skills monorepo")
        for name in self.SHARED_FILES:
            here = plugin / name
            for variant in variants:
                copy = variant / name
                with self.subTest(file=name, variant=variant.parent.name):
                    self.assertTrue(copy.is_file(), f"{copy} is missing")
                    self.assertEqual(copy.read_bytes(), here.read_bytes(), f"{copy} differs from {here}")


class TestPollingAndTimeouts(SelfUpdateTestBase):
    def test_active_update_poll_is_local_only_and_tolerates_missing_manifest(self) -> None:
        sdir = Path(self.env["TOKEN_USAGE_UPDATE_STATE_DIR"])
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "status.json").write_text(
            json.dumps({"state": "running", "stage": "installing", "from_version": "1.4.0", "to_version": "1.7.0"}),
            encoding="utf-8",
        )
        # Simulate mid-swap missing plugin.json
        (self.root / MANIFEST).unlink()
        runner = FakeRunner()
        called_fetch = []

        def fetch_should_not_run(url: str, max_bytes: int) -> bytes:
            called_fetch.append(url)
            raise AssertionError("network fetch must not run during active update poll")

        t0 = time.monotonic()
        rep = self_update.check_for_update(
            HOST, self.root, force=False, env=self.env, fetch=fetch_should_not_run, runner=runner
        )
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(called_fetch, [])
        self.assertEqual(runner.calls, [])
        self.assertTrue(rep["update_running"])
        self.assertEqual(rep["installed_version"], "1.4.0")
        self.assertEqual(rep["latest_version"], "1.7.0")
        self.assertFalse(rep["update_available"])

    def test_slow_drip_read1_respects_deadline_and_single_slot_prevents_thread_leak(self) -> None:
        import threading

        class SlowDripResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read1(self, n: int) -> bytes:
                time.sleep(0.08)
                return b"x"

            def read(self, n: int) -> bytes:
                raise AssertionError("expected read1() to be used")

        class FakeOpener:
            def open(self, req, timeout=None):
                return SlowDripResp()

        t0 = time.monotonic()
        with mock.patch.object(urllib.request, "build_opener", return_value=FakeOpener()):
            with self.assertRaises(TimeoutError):
                self_update._fetch_https_only(
                    "https://github.com/tytso/agy-token-usage/releases/latest/download/token-usage-release.json",
                    65536,
                    timeout=0.2,
                    allowed_hosts=self_update.GITHUB_ALLOWED_ASSET_HOSTS,
                )
        self.assertLess(time.monotonic() - t0, 1.0)

        # Single bounded foreground slot returns "busy" while a prior timed-out job is draining.
        release_evt = threading.Event()
        st1, _, _ = self_update._run_in_foreground_slot(lambda: release_evt.wait(2.0), timeout=0.05)
        self.assertEqual(st1, "timeout")
        st2, _, _ = self_update._run_in_foreground_slot(lambda: "should-not-run", timeout=0.05)
        self.assertEqual(st2, "busy")
        release_evt.set()
        # Wait briefly for daemon slot to clear
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            st3, val3, _ = self_update._run_in_foreground_slot(lambda: "ok", timeout=0.2)
            if st3 == "ok":
                self.assertEqual(val3, "ok")
                break
            time.sleep(0.02)
        else:
            self.fail("foreground slot did not release after background job exited")

    def test_helper_archive_download_uses_generous_budget_and_start_releases_lock_during_cli(self) -> None:
        recorded: List[tuple] = []

        def fake_fetch_https(url, max_bytes, timeout=None, per_socket_timeout=None, **kwargs):
            recorded.append((max_bytes, timeout, per_socket_timeout))
            return b""

        work = Path(self.tmp.name) / "work-budget"
        work.mkdir()
        sp = Path(self.tmp.name) / "status-budget.json"
        sp.write_text("{}")
        ns = self_update._parse_helper_args(
            [
                "--run-helper", "--host", "agy", "--plugin-root", str(self.root),
                "--cli", "/fake/agy", "--repo", "tytso/agy-token-usage",
                "--work-dir", str(work), "--status-file", str(sp),
            ]
        )
        helper = self_update._Helper(ns)
        with mock.patch.object(self_update, "_fetch_https_only", side_effect=fake_fetch_https):
            helper.fetch("https://github.com/a/b", 256 * 1024)
            helper.fetch("https://github.com/a/b.zip", self_update.MAX_ARCHIVE_BYTES)
        self.assertEqual(recorded[0][1], self_update.HTTP_TIMEOUT_SECONDS)
        self.assertEqual(recorded[1][1], self_update.ARCHIVE_HTTP_TIMEOUT_SECONDS)
        self.assertEqual(recorded[1][2], self_update.ARCHIVE_PER_SOCKET_TIMEOUT_SECONDS)

        # Verify start_update() does NOT hold _start_lock while running managed_install() CLI check.
        sdir = Path(self.env["TOKEN_USAGE_UPDATE_STATE_DIR"])
        lock_acquired_during_cli = []

        def runner_checks_lock(cmd, **kwargs):
            try:
                with self_update._start_lock(sdir, nonblocking=True):
                    lock_acquired_during_cli.append(True)
            except self_update.UpdateLockBusyError:
                lock_acquired_during_cli.append(False)
            return _completed(list(cmd), out=json.dumps(self.listed))

        class FakeProc:
            pid = 4242

        res = self_update.start_update(
            HOST, self.root, env=self.env, runner=runner_checks_lock, popen=lambda *a, **kw: FakeProc()
        )
        self.assertTrue(res["started"], res)
        self.assertEqual(lock_acquired_during_cli, [True])


class TestUpdateReminderSnooze(TestCheckForUpdate):
    def test_dismiss_update_reminder_suppresses_for_24h_in_memory(self) -> None:
        runner = FakeRunner(self.listed)
        now_mono = [1000.0]
        now_wall = [1798761600.0]
        with (
            mock.patch.object(self_update.time, "monotonic", side_effect=lambda: now_mono[0]),
            mock.patch.object(self_update.time, "time", side_effect=lambda: now_wall[0]),
        ):
            rep1 = self_update.check_for_update(
                HOST, self.root, env=self.env, fetch=self.fetch_manifest(), runner=runner
            )
            self.assertTrue(rep1["update_available"])
            self.assertFalse(rep1["reminder_suppressed"])
            self.assertIsNone(rep1["reminder_dismissed_until"])

            snooze = self_update.dismiss_update_reminder(HOST, env=self.env)
            self.assertTrue(snooze["reminder_suppressed"])
            self.assertIsNotNone(snooze["reminder_dismissed_until"])

            # Cached check immediately reflects the in-memory snooze without re-fetching.
            fetch_calls = []

            def counting_fetch(url: str, max_bytes: int) -> bytes:
                fetch_calls.append(url)
                return self.fetch_manifest()(url, max_bytes)

            rep2 = self_update.check_for_update(
                HOST, self.root, env=self.env, fetch=counting_fetch, runner=runner
            )
            self.assertEqual(fetch_calls, [])
            self.assertTrue(rep2["update_available"])
            self.assertTrue(rep2["reminder_suppressed"])
            self.assertEqual(rep2["reminder_dismissed_until"], snooze["reminder_dismissed_until"])

            # Still suppressed just before 24 hours elapse.
            now_mono[0] += self_update.REMINDER_DISMISS_TTL_SECONDS - 1.0
            now_wall[0] += self_update.REMINDER_DISMISS_TTL_SECONDS - 1.0
            self.assertIsNotNone(self_update.reminder_dismissed_until(HOST, env=self.env))

            # Expires once 24 hours have elapsed.
            now_mono[0] += 2.0
            now_wall[0] += 2.0
            self.assertIsNone(self_update.reminder_dismissed_until(HOST, env=self.env))
            rep3 = self_update.check_for_update(
                HOST, self.root, force=True, env=self.env, fetch=self.fetch_manifest(), runner=runner
            )
            self.assertTrue(rep3["update_available"])
            self.assertFalse(rep3["reminder_suppressed"])
            self.assertIsNone(rep3["reminder_dismissed_until"])

    def test_clear_check_cache_resets_reminder_snooze_and_rejects_nonpositive_ttl(self) -> None:
        self_update.dismiss_update_reminder(HOST, env=self.env)
        self.assertIsNotNone(self_update.reminder_dismissed_until(HOST, env=self.env))
        self_update.clear_check_cache()
        self.assertIsNone(self_update.reminder_dismissed_until(HOST, env=self.env))
        with self.assertRaises(ValueError):
            self_update.dismiss_update_reminder(HOST, env=self.env, duration_seconds=0)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""End-to-end 9-pair cross-harness unified rollup & sync-rollup-env.sh tests."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
AGY_ROOT = REPO_ROOT / "agy-plugins" / "token-usage"
CLAUDE_ROOT = REPO_ROOT / "claude-plugins" / "token-usage"
CODEX_ROOT = REPO_ROOT / "codex-plugins" / "token-usage"
SYNC_ENV_SCRIPT = REPO_ROOT / "common-plugins" / "scripts" / "sync-rollup-env.sh"


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_ms_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _write_agy_transcript(brain_dir: Path, cid: str, start: datetime, inp: int, cache: int, out: int) -> None:
    logs_dir = brain_dir / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": _iso_utc(start),
            "text": "Analyze unified rollup",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": _iso_utc(start + timedelta(seconds=5)),
            "model": "gemini-2.5-pro",
            "input_tokens": inp,
            "cache_read_tokens": cache,
            "output_tokens": out,
        },
    ]
    with (logs_dir / "transcript.jsonl").open("w", encoding="utf-8") as fh:
        for st in steps:
            fh.write(json.dumps(st) + "\n")


def _write_claude_transcript(claude_dir: Path, sid: str, start: datetime, inp: int, cache: int, out: int) -> None:
    proj = claude_dir / "projects" / "-work-demo"
    proj.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "user",
            "uuid": f"u-{sid}",
            "sessionId": sid,
            "timestamp": _iso_ms_utc(start),
            "message": {"role": "user", "content": "Check Claude usage"},
        },
        {
            "type": "assistant",
            "uuid": f"a-{sid}",
            "parentUuid": f"u-{sid}",
            "sessionId": sid,
            "timestamp": _iso_ms_utc(start + timedelta(seconds=4)),
            "message": {
                "id": f"msg-{sid}",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": inp,
                    "cache_read_input_tokens": cache,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": out,
                },
                "content": [{"type": "text", "text": "Done"}],
            },
        },
    ]
    with (proj / f"{sid}.jsonl").open("w", encoding="utf-8") as fh:
        for row in lines:
            fh.write(json.dumps(row) + "\n")


def _write_codex_rollout(codex_home: Path, tid: str, start: datetime, inp: int, cached: int, out: int) -> None:
    folder = codex_home / "sessions" / start.strftime("%Y/%m/%d")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = start.strftime("%Y-%m-%dT%H-%M-%S")
    usage = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": out,
        "reasoning_output_tokens": 0,
        "total_tokens": inp + out,
    }
    rows = [
        {
            "timestamp": _iso_ms_utc(start),
            "type": "session_meta",
            "payload": {
                "id": tid,
                "session_id": tid,
                "cwd": "/work",
                "originator": "codex_cli_rs",
                "source": "cli",
                "cli_version": "0.179.0",
            },
        },
        {
            "timestamp": _iso_ms_utc(start + timedelta(seconds=1)),
            "type": "turn_context",
            "payload": {"turn_id": "t1", "model": "gpt-5.4", "cwd": "/work"},
        },
        {
            "timestamp": _iso_ms_utc(start + timedelta(seconds=2)),
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "Check Codex usage"},
        },
        {
            "timestamp": _iso_ms_utc(start + timedelta(seconds=4)),
            "type": "token_usage_record",
            "payload": {
                "thread_id": tid,
                "turn_id": "t1",
                "response_id": f"resp-{tid}",
                "model": "gpt-5.4",
                "usage": usage,
                "thread_token_usage": dict(usage),
            },
        },
    ]
    with (folder / f"rollout-{stamp}-{tid}.jsonl").open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _isolated_path(tmp_bin: Path, extra_dirs: Sequence[Path] = (), orig_path: str | None = None) -> str:
    """Return PATH with any directory holding token-usage-ctl filtered out.

    Preserves python3 and node via symlinks in tmp_bin if they shared a
    filtered directory.
    """
    kept: List[str] = [str(d) for d in extra_dirs]
    raw_path = os.environ.get("PATH", "") if orig_path is None else orig_path
    for part in raw_path.split(os.pathsep):
        if not part:
            continue
        p = Path(part)
        if any((p / name).exists() or (p / name).is_symlink() for name in ("token-usage-ctl", "token-usage-ctl.cmd")):
            continue
        kept.append(part)
    filtered = os.pathsep.join(kept)
    for tool in ("python3", "node"):
        found = shutil.which(tool, path=raw_path)
        if found and not shutil.which(tool, path=filtered):
            tmp_bin.mkdir(parents=True, exist_ok=True)
            link = tmp_bin / tool
            if not link.exists() and not link.is_symlink():
                link.symlink_to(found)
            if str(tmp_bin) not in kept:
                kept.insert(0, str(tmp_bin))
                filtered = os.pathsep.join(kept)
    return filtered


def _run_py(script: Path, argv: List[str], env: Dict[str, str], *, isolated: bool = True) -> subprocess.CompletedProcess:
    cmd = [sys.executable]
    if isolated:
        cmd.append("-I")
    cmd.append(str(script))
    cmd.extend(argv)
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30, check=False)


class TestCrossHarnessUnified9Pairs(unittest.TestCase):
    """Verify every (producer, reader) pair across agy, claude, codex + alt profile."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.rollup_dir = self.tmp / "rollups"
        self.rollup_dir.mkdir()
        os.chmod(self.rollup_dir, 0o700)

        # Harness homes
        self.agy_brain = self.home / ".gemini" / "antigravity" / "brain"
        self.claude_home = self.home / ".claude"
        self.claude_alt_home = self.tmp / "claude_work"
        self.codex_home = self.home / ".codex"
        self.codex_empty_home = self.tmp / "codex_empty"
        for d in (self.agy_brain, self.claude_home, self.claude_alt_home, self.codex_home, self.codex_empty_home):
            d.mkdir(parents=True, exist_ok=True)

        self.base_env = {
            "HOME": str(self.home),
            "PATH": _isolated_path(self.tmp / "path_shims"),
            "TOKEN_USAGE_ROLLUP_DIR": str(self.rollup_dir),
        }

    def _env_agy(self) -> Dict[str, str]:
        return dict(self.base_env)

    def _env_claude(self, alt: bool = False) -> Dict[str, str]:
        env = dict(self.base_env)
        if alt:
            env["CLAUDE_CONFIG_DIR"] = str(self.claude_alt_home)
            env["CLAUDE_PLUGIN_DATA"] = str(self.claude_alt_home / "plugins" / "data" / "token-usage")
        else:
            env["CLAUDE_CONFIG_DIR"] = str(self.claude_home)
            env["CLAUDE_PLUGIN_DATA"] = str(self.claude_home / "plugins" / "data" / "token-usage-teds-token-usage")
        return env

    def _env_codex(self, empty: bool = False) -> Dict[str, str]:
        env = dict(self.base_env)
        home = self.codex_empty_home if empty else self.codex_home
        env["CODEX_HOME"] = str(home)
        env["TOKEN_USAGE_PLUGIN_DATA"] = str(home / "plugins" / "data" / "token-usage")
        return env

    def test_nine_pair_ground_truth_skew_empty_and_cleanup(self) -> None:
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        t0 = now - timedelta(hours=2)

        # Populate distinct synthetic data for each profile:
        # 1) Antigravity default: 10,000 uncached + 4,000 cache + 500 out = 14,500 tokens
        _write_agy_transcript(self.agy_brain, "aaaaaaaa-1111-4111-8111-111111111111", t0, 10000, 4000, 500)
        # 2) Claude default: 20,000 uncached + 5,000 cache + 1,000 out = 26,000 tokens
        _write_claude_transcript(self.claude_home, "bbbbbbbb-2222-4222-8222-222222222222", t0 + timedelta(minutes=15), 20000, 5000, 1000)
        # 3) Claude alt ("Work"): 8,000 uncached + 2,000 cache + 400 out = 10,400 tokens
        _write_claude_transcript(self.claude_alt_home, "cccccccc-3333-4333-8333-333333333333", t0 + timedelta(minutes=30), 8000, 2000, 400)
        # 4) Codex default: 30,000 total input (10,000 cached) + 1,200 out = 31,200 tokens
        _write_codex_rollout(self.codex_home, "dddddddd-4444-4444-8444-444444444444", t0 + timedelta(minutes=45), 30000, 10000, 1200)

        # Enable unified & export in every profile (via python3 -I).
        exports = [
            ("agy", AGY_ROOT, self._env_agy(), ["enable-unified"]),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False), ["enable-unified"]),
            ("claude_alt", CLAUDE_ROOT, self._env_claude(alt=True), ["enable-unified", "--label", "Work"]),
            ("codex", CODEX_ROOT, self._env_codex(empty=False), ["enable-unified"]),
            ("codex_empty", CODEX_ROOT, self._env_codex(empty=True), ["enable-unified", "--label", "Empty"]),
        ]
        for tag, root, env, args in exports:
            res = _run_py(root / "scripts" / "token_usage_admin.py", args, env)
            self.assertEqual(res.returncode, 0, f"{tag} enable-unified failed:\n{res.stdout}\n{res.stderr}")

        # Verify rollup directory permissions, 0600 file modes, zero WAL/SHM sidecars.
        self.assertEqual(self.rollup_dir.stat().st_mode & 0o777, 0o700)
        sqlite_files = sorted(p for p in self.rollup_dir.iterdir() if p.name.endswith(".sqlite3"))
        self.assertEqual(len(sqlite_files), 5, [p.name for p in sqlite_files])
        for sf in sqlite_files:
            self.assertEqual(sf.stat().st_mode & 0o777, 0o600, sf.name)
            self.assertFalse(Path(str(sf) + "-wal").exists(), f"Unexpected WAL sidecar for {sf.name}")
            self.assertFalse(Path(str(sf) + "-shm").exists(), f"Unexpected SHM sidecar for {sf.name}")

        # Independently obtain each harness's single-profile ground-truth totals.
        ground_truth: Dict[str, Dict[str, Any]] = {}
        for tag, root, env in (
            ("agy", AGY_ROOT, self._env_agy()),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False)),
            ("claude_alt", CLAUDE_ROOT, self._env_claude(alt=True)),
            ("codex", CODEX_ROOT, self._env_codex(empty=False)),
            ("codex_empty", CODEX_ROOT, self._env_codex(empty=True)),
        ):
            r = _run_py(
                root / "scripts" / "token_usage.py",
                ["--leaderboard", "--all", "all", "--format", "json", "--no-quota"],
                env,
            )
            self.assertEqual(r.returncode, 0, f"{tag} local leaderboard failed:\n{r.stderr}")
            rep = json.loads(r.stdout)
            ct = rep["combined_totals"]
            ground_truth[tag] = {
                "tokens": ct["total_tokens"],
                "output": ct["output_tokens"],
                "calls": ct["calls"],
                "sessions": rep["total_sessions"],
                "cost": float(ct["cost_usd"] or 0.0),
            }

        expected_tokens = sum(v["tokens"] for v in ground_truth.values())
        expected_output = sum(v["output"] for v in ground_truth.values())
        expected_calls = sum(v["calls"] for v in ground_truth.values())
        expected_sessions = sum(v["sessions"] for v in ground_truth.values())
        expected_cost = sum(v["cost"] for v in ground_truth.values())
        self.assertEqual(expected_tokens, 14500 + 26000 + 10400 + 31200)
        self.assertEqual(expected_sessions, 4)

        # Read unified leaderboard from EVERY reader variant (agy, claude, codex) —
        # exercising all 9 (producer, reader) pairs plus multi-profile and empty-profile!
        reader_reports: Dict[str, Dict[str, Any]] = {}
        for reader_name, root, env in (
            ("agy", AGY_ROOT, self._env_agy()),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False)),
            ("codex", CODEX_ROOT, self._env_codex(empty=False)),
        ):
            r_json = _run_py(
                root / "scripts" / "token_usage.py",
                ["--leaderboard", "--unified", "--all", "all", "--format", "json", "--no-quota"],
                env,
            )
            self.assertEqual(r_json.returncode, 0, f"{reader_name} unified json failed:\n{r_json.stderr}")
            rep = json.loads(r_json.stdout)
            reader_reports[reader_name] = rep
            uni = rep["unified"]
            self.assertIsNotNone(uni)
            ut = uni["combined_totals"]
            self.assertEqual(ut["total_tokens"], expected_tokens, reader_name)
            self.assertEqual(ut["output_tokens"], expected_output, reader_name)
            self.assertEqual(ut["calls"], expected_calls, reader_name)
            self.assertEqual(ut["sessions"], expected_sessions, reader_name)
            self.assertAlmostEqual(ut["cost_usd"], expected_cost, places=5, msg=reader_name)

            # Verify every producer harness is present and available in this reader's sources.
            avail = [s for s in uni["sources"] if s.get("available")]
            self.assertEqual(len(avail), 5, (reader_name, avail))
            harnesses_seen = {s["harness"] for s in avail}
            self.assertEqual(harnesses_seen, {"agy", "claude", "codex"})
            # Multi-profile labels: claude has "Work", codex has "Empty", agy is single-profile ("Antigravity").
            labels = {s["display_label"] for s in avail}
            self.assertIn("Antigravity", labels, reader_name)
            self.assertTrue(any("Work" in lbl for lbl in labels), (reader_name, labels))
            self.assertTrue(any("Empty" in lbl for lbl in labels), (reader_name, labels))

            # Verify markdown output also succeeds and puts Unified section first.
            r_md = _run_py(
                root / "scripts" / "token_usage.py",
                ["--leaderboard", "--unified", "--all", "all", "--format", "markdown", "--no-quota"],
                env,
            )
            self.assertEqual(r_md.returncode, 0, r_md.stderr)
            self.assertIn("## Unified Token Usage", r_md.stdout)

        # Inject a future format_version="99" peer DB and verify all 3 readers handle skew cleanly.
        skew_db = self.rollup_dir / "agy.fedcba9876543210.sqlite3"
        con = sqlite3.connect(str(skew_db))
        try:
            con.execute("PRAGMA journal_mode = DELETE")
            con.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
            con.execute(
                "CREATE TABLE buckets("
                "bucket TEXT NOT NULL, session_num INTEGER NOT NULL, "
                "total_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
                "calls INTEGER NOT NULL, priced_calls INTEGER NOT NULL, cost_usd REAL NOT NULL, "
                "PRIMARY KEY (bucket, session_num)) WITHOUT ROWID"
            )
            con.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("format_version", "99"),
                    ("harness", "agy"),
                    ("source_id", "fedcba9876543210"),
                    ("plugin_version", "9.0.0"),
                    ("generated_at", _iso_utc(now)),
                    ("verified_at", _iso_utc(now)),
                    ("source_watermark", "0" * 64),
                    ("source_seq", "1"),
                    ("first_activity", ""),
                    ("last_activity", ""),
                    ("pricing_catalog_version", "custom"),
                    ("pricing_fingerprint", "0" * 16),
                    ("profile_label", "Future"),
                    ("host_label", ""),
                ],
            )
            con.commit()
        finally:
            con.close()
        os.chmod(skew_db, 0o600)

        for reader_name, root, env in (
            ("agy", AGY_ROOT, self._env_agy()),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False)),
            ("codex", CODEX_ROOT, self._env_codex(empty=False)),
        ):
            r = _run_py(
                root / "scripts" / "token_usage.py",
                ["--leaderboard", "--unified", "--all", "all", "--format", "json", "--no-quota"],
                env,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            uni = json.loads(r.stdout)["unified"]
            self.assertEqual(uni["combined_totals"]["total_tokens"], expected_tokens)
            skew_entries = [s for s in uni["sources"] if s.get("source_id") == "fedcba9876543210"]
            self.assertEqual(len(skew_entries), 1, reader_name)
            self.assertFalse(skew_entries[0]["available"])
            self.assertEqual(skew_entries[0]["reason"], "incompatible")
            self.assertEqual(skew_entries[0]["version_skew"], "newer")

        skew_db.unlink()

        # Verify list-rollups works across all three variants.
        for tag, root, env in (
            ("agy", AGY_ROOT, self._env_agy()),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False)),
            ("codex", CODEX_ROOT, self._env_codex(empty=False)),
        ):
            r = _run_py(root / "scripts" / "token_usage_admin.py", ["list-rollups"], env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Work", r.stdout, tag)

        # Install token-usage-ctl from a mock Codex plugin copy while all 5 profiles exist.
        mock_plugin = self.tmp / "mock_codex_plugin"
        shutil.copytree(CODEX_ROOT / "scripts", mock_plugin / "scripts")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        alt_env = self._env_codex(empty=True)
        res_inst = _run_py(
            mock_plugin / "scripts" / "token_usage_admin.py",
            ["install-cli", "--dir", str(bin_dir)],
            alt_env,
        )
        self.assertEqual(res_inst.returncode, 0, res_inst.stderr)
        ctl = bin_dir / "token-usage-ctl"
        self.assertTrue(ctl.is_file())
        # Verify delegation while plugin exists.
        res_list = subprocess.run([str(ctl), "list-rollups"], env=alt_env, capture_output=True, text=True, check=False)
        self.assertEqual(res_list.returncode, 0, res_list.stderr)

        # Prepare-uninstall the first 4 profiles BEFORE final standalone cleanup so each
        # genuinely removes its own rollup file (count drops 5 -> 4 -> 3 -> 2 -> 1).
        expected_left = 5
        for tag, root, env in (
            ("agy", AGY_ROOT, self._env_agy()),
            ("claude", CLAUDE_ROOT, self._env_claude(alt=False)),
            ("claude_alt", CLAUDE_ROOT, self._env_claude(alt=True)),
            ("codex", CODEX_ROOT, self._env_codex(empty=False)),
        ):
            r = _run_py(root / "scripts" / "token_usage_admin.py", ["prepare-uninstall", "--yes"], env)
            self.assertEqual(r.returncode, 0, f"{tag} prepare-uninstall failed:\n{r.stderr}")
            expected_left -= 1
            left = [p for p in self.rollup_dir.iterdir() if p.name.endswith(".sqlite3")]
            self.assertEqual(len(left), expected_left, f"After {tag} uninstall, expected {expected_left} rollups, got {left}")

        # Now delete the mock plugin directory. Bare invocation without args must exit 2
        # non-destructively (V-H1), leaving the 1 remaining rollup and launcher intact.
        shutil.rmtree(mock_plugin)
        res_noarg = subprocess.run([str(ctl)], env=alt_env, capture_output=True, text=True, check=False)
        self.assertEqual(res_noarg.returncode, 2, f"Expected exit 2 for bare standalone launcher:\n{res_noarg.stdout}\n{res_noarg.stderr}")
        self.assertTrue(ctl.exists())
        self.assertEqual(len([p for p in self.rollup_dir.iterdir() if p.name.endswith(".sqlite3")]), 1)

        # Explicit `prepare-uninstall --yes` cleans the last rollup and removes token-usage-ctl.
        res_uninst = subprocess.run(
            [str(ctl), "prepare-uninstall", "--yes"],
            env=alt_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_uninst.returncode, 0, f"Standalone launcher cleanup failed:\n{res_uninst.stdout}\n{res_uninst.stderr}")
        self.assertFalse(ctl.exists(), "Standalone launcher must remove itself after final prepare-uninstall")

        remaining = [p for p in self.rollup_dir.iterdir() if p.name.endswith(".sqlite3")]
        self.assertEqual(remaining, [], f"Expected zero remaining rollups, got {remaining}")

    def test_isolated_path_strips_launcher_dir_and_preserves_tools(self) -> None:
        host_bin = self.tmp / "host_local_bin"
        host_bin.mkdir()
        real_ctl = host_bin / "token-usage-ctl"
        real_ctl.write_text("#!/usr/bin/env python3\n# token-usage-ctl managed launcher v1\n", encoding="utf-8")
        real_ctl.chmod(0o755)
        fake_node = host_bin / "node"
        fake_node.write_text("#!/bin/sh\necho node\n", encoding="utf-8")
        fake_node.chmod(0o755)

        raw = f"{host_bin}{os.pathsep}/usr/bin{os.pathsep}/bin"
        shim_dir = self.tmp / "test_shims"
        isolated = _isolated_path(shim_dir, orig_path=raw)
        self.assertNotIn(str(host_bin), isolated.split(os.pathsep))
        self.assertIsNone(shutil.which("token-usage-ctl", path=isolated))
        self.assertIsNotNone(shutil.which("node", path=isolated))
        self.assertTrue(real_ctl.exists())


class TestSyncRollupEnvScript(unittest.TestCase):
    """Hardening tests for common-plugins/scripts/sync-rollup-env.sh."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def _run(self, *args: str, env_extra: Dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {"HOME": str(self.tmp), "PATH": os.environ.get("PATH", "")}
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["bash", str(SYNC_ENV_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_readonly_default_and_apply_systemd(self) -> None:
        target_dir = self.tmp / "my_rollups"
        env_dir = self.tmp / "env.d"

        # Default is strictly read-only (quoted systemd assignment per V-M19).
        r_ro = self._run("--dir", str(target_dir), "--target", "systemd", "--env-dir", str(env_dir))
        self.assertEqual(r_ro.returncode, 0, r_ro.stderr)
        self.assertIn(f'TOKEN_USAGE_ROLLUP_DIR="{target_dir}"', r_ro.stdout)
        self.assertFalse(env_dir.exists())

        # --apply writes mode 0600 file in 0700 env_dir.
        r_ap = self._run("--dir", str(target_dir), "--target", "systemd", "--env-dir", str(env_dir), "--apply")
        self.assertEqual(r_ap.returncode, 0, r_ap.stderr)
        conf = env_dir / "90-token-usage.conf"
        self.assertTrue(conf.is_file())
        self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
        self.assertEqual(conf.read_text(encoding="utf-8"), f'TOKEN_USAGE_ROLLUP_DIR="{target_dir}"\n')

    def test_expands_tilde_and_ignores_relative_xdg_config_home(self) -> None:
        for args, extra in ((("--dir", "~/my rollups"), {}), ((), {"TOKEN_USAGE_ROLLUP_DIR": "~/my rollups"})):
            r = self._run(*args, "--target", "systemd", env_extra=dict(extra, XDG_CONFIG_HOME="relative"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(f'TOKEN_USAGE_ROLLUP_DIR="{self.tmp / "my rollups"}"', r.stdout)
            self.assertIn(f"# File: {self.tmp}/.config/environment.d/90-token-usage.conf", r.stdout)
        r = self._run("--dir", "~/x", "--target", "systemd", env_extra={"XDG_CONFIG_HOME": str(self.tmp / "cfg")})
        self.assertIn(f"# File: {self.tmp}/cfg/environment.d/", r.stdout)
        for bad in ("~", "~/", "~other/x"):
            self.assertNotEqual(self._run("--dir", bad, "--target", "shell").returncode, 0, bad)

    def test_rejects_injection_traversal_relative_and_symlinks(self) -> None:
        env_dir = self.tmp / "env.d"
        env_dir.mkdir()
        real_dir = self.tmp / "real_rollups"
        real_dir.mkdir()
        sym_dir = self.tmp / "sym_rollups"
        sym_dir.symlink_to(real_dir)
        dangling_sym = self.tmp / "dangling_rollups"
        dangling_sym.symlink_to(self.tmp / "does_not_exist")

        bad_dirs = [
            "relative/path",
            "/",
            "/tmp",
            str(self.tmp),
            "//server/share",
            str(self.tmp / "ads:stream"),
            str(self.tmp / "a\nFOO=bar"),
            str(self.tmp / "a;rm -rf /"),
            str(self.tmp / "$(id)"),
            str(self.tmp / "a`id`"),
            str(self.tmp / "a'b"),
            str(self.tmp / 'a"b'),
            str(self.tmp / ".." / "escape"),
            str(sym_dir),
            str(sym_dir / "child"),
            str(dangling_sym),
        ]
        for bad in bad_dirs:
            with self.subTest(bad=bad):
                r = self._run("--dir", bad, "--target", "systemd", "--env-dir", str(env_dir), "--apply")
                self.assertNotEqual(r.returncode, 0, f"Must reject {bad!r}")
        self.assertFalse((env_dir / "90-token-usage.conf").exists())

        # Refuse to overwrite a symlink 90-token-usage.conf.
        victim = self.tmp / "victim.conf"
        victim.write_text("KEEP\n", encoding="utf-8")
        (env_dir / "90-token-usage.conf").symlink_to(victim)
        r_sym = self._run("--dir", str(real_dir), "--target", "systemd", "--env-dir", str(env_dir), "--apply")
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")


class TestClaudeUninstallScript(unittest.TestCase):
    def test_uninstall_runs_the_newest_cached_admin_cli_without_jq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for version in ("1.9.0", "1.10.0", "1.10.0-rc1"):
                scripts = root / "cfg/plugins/cache/teds-token-usage/token-usage" / version / "scripts"
                scripts.mkdir(parents=True)
                (scripts / "token_usage_admin.py").write_text(f"import sys; print('ADMIN', '{version}', *sys.argv[1:])\n")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            claude_stub = (
                'if [ "$1 $2 $3" = "plugin list --json" ]; then\n'
                '    printf "[]\\n"\n'
                '    exit 0\n'
                'fi\n'
                'echo "claude $*"'
            )
            for tool, body in (("claude", claude_stub), ("jq", "echo jq was called; exit 1")):
                (bin_dir / tool).write_text(f"#!/bin/sh\n{body}\n")
                (bin_dir / tool).chmod(0o755)
            env = {
                "HOME": tmp, "CLAUDE_CONFIG_DIR": str(root / "cfg"),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }
            r_default = subprocess.run(
                ["bash", str(REPO_ROOT / "common-plugins" / "scripts" / "install-claude-token-usage.sh"), "uninstall"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(r_default.returncode, 0, r_default.stderr)
            self.assertNotIn("prepare-uninstall", r_default.stdout)
            self.assertIn("claude plugin uninstall --keep-data token-usage@teds-token-usage", r_default.stdout)
            self.assertNotIn("jq", r_default.stdout)

            r = subprocess.run(
                ["bash", str(REPO_ROOT / "common-plugins" / "scripts" / "install-claude-token-usage.sh"), "uninstall", "--purge-data"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("ADMIN 1.10.0 prepare-uninstall --yes --remove-state\n", r.stdout)
            self.assertIn("claude plugin uninstall token-usage@teds-token-usage", r.stdout)
            self.assertNotIn("jq", r.stdout)


if __name__ == "__main__":
    unittest.main()

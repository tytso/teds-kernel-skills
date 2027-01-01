#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Unit and integration tests for agy-plugins/token-usage v1.4.0."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import detailed_report  # noqa: E402
import history_index  # noqa: E402
import mcp_server  # noqa: E402
import preferences  # noqa: E402
import self_update  # noqa: E402
import speed_telemetry  # noqa: E402
import telemetry_hook  # noqa: E402
import token_usage  # noqa: E402
import token_usage_admin  # noqa: E402
import unified_rollup  # noqa: E402


def _write_transcript(app_dir: Path, cid: str, steps: list, title: str = "") -> Path:
    tx_path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    with tx_path.open("w", encoding="utf-8") as fh:
        for step in steps:
            fh.write(json.dumps(step) + "\n")
    if title:
        ann_path = app_dir / "annotations" / f"{cid}.pbtxt"
        ann_path.parent.mkdir(parents=True, exist_ok=True)
        ann_path.write_text(f'title: "{title}"\n', encoding="utf-8")
    return tx_path


class TestPreferencesAndHooks(unittest.TestCase):
    def test_defaults_save_and_hooks_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugin"
            root.mkdir()
            hooks_path = root / "hooks.json"
            hooks_path.write_text(
                json.dumps(
                    {
                        "token-usage-speed": {
                            "enabled": False,
                            "PreInvocation": [{"type": "command", "command": "python3 ./scripts/telemetry_hook.py"}],
                            "Stop": [{"type": "command", "command": "python3 ./scripts/telemetry_hook.py"}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            prefs_file = Path(tmp) / "data" / "preferences.json"
            env = {"TOKEN_USAGE_PREFS_FILE": str(prefs_file), "PLUGIN_ROOT": str(root)}

            p0 = preferences.load_preferences(env=env, plugin_root=root)
            self.assertTrue(p0["show_sidebar_entrypoint"])
            self.assertFalse(p0["precision_speed_hooks"])
            self.assertFalse(p0["hooks_enabled_on_disk"])

            # Enable hooks and hide sidebar
            p1 = preferences.save_preferences(
                {"show_sidebar_entrypoint": False, "precision_speed_hooks": True},
                env=env,
                plugin_root=root,
            )
            self.assertFalse(p1["show_sidebar_entrypoint"])
            self.assertTrue(p1["precision_speed_hooks"])
            self.assertTrue(p1["hooks_enabled_on_disk"])
            self.assertTrue(p1["hooks_sync"]["synced"])

            # Simulate plugin upgrade resetting hooks.json to enabled=False
            raw = json.loads(hooks_path.read_text(encoding="utf-8"))
            raw["token-usage-speed"]["enabled"] = False
            hooks_path.write_text(json.dumps(raw), encoding="utf-8")

            sync_res = preferences.sync_preferences_on_startup(env=env, plugin_root=root)
            self.assertIsNotNone(sync_res)
            self.assertTrue(sync_res["synced"])
            self.assertTrue(
                json.loads(hooks_path.read_text(encoding="utf-8"))["token-usage-speed"]["enabled"]
            )

            # Env override takes precedence over file
            env_override = dict(env, TOKEN_USAGE_HIDE_SIDEBAR="0")
            p2 = preferences.load_preferences(env=env_override, plugin_root=root)
            self.assertTrue(p2["show_sidebar_entrypoint"])
            self.assertIn("show_sidebar_entrypoint", p2["env_overrides"])

    def test_telemetry_hook_records_start_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "telemetry"
            env = {"TOKEN_USAGE_TELEMETRY_DIR": str(tdir)}
            cid = "11111111-1111-1111-1111-111111111111"

            r1 = telemetry_hook.process_hook_payload(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": cid,
                    "initialNumSteps": 1,
                    "invocationNum": 0,
                    "modelName": "gemini-4-neon-medium",
                },
                env=env,
                now_ns=1_700_000_000_000_000_000,
            )
            self.assertEqual(r1, {"injectSteps": [], "terminationBehavior": ""})

            r2 = telemetry_hook.process_hook_payload(
                {
                    "hookEventName": "Stop",
                    "conversationId": cid,
                    "terminationReason": "NO_TOOL_CALL",
                },
                env=env,
                now_ns=1_700_000_002_500_000_000,
            )
            self.assertEqual(r2, {"decision": "allow"})

            events = speed_telemetry.load_hook_telemetry(cid, env=env)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["event"], "start")
            self.assertEqual(events[0]["step_index"], 1)
            self.assertEqual(events[1]["event"], "stop")


class TestSpeedTelemetry(unittest.TestCase):
    def test_tier1_transcript_speed_and_user_gap_exclusion(self) -> None:
        steps = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T10:00:00Z"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:00:00Z",
                "model": "gemini-2.5-pro",
                "input_tokens": 1000,
                "output_tokens": 500,
                "tool_calls": [{"name": "read_file", "args": {}}],
            },
            {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-20T10:00:05Z"},
            # Final text turn without tool calls: followed by USER_INPUT 120s later (must NOT be timed!)
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:00:06Z",
                "model": "gemini-2.5-pro",
                "input_tokens": 2000,
                "output_tokens": 400,
            },
            {"step_index": 4, "type": "USER_INPUT", "created_at": "2026-12-20T10:02:06Z"},
        ]
        usage_records = [
            {"step_index": 1, "model": "gemini-2.5-pro", "output_tokens": 500, "created_at": "2026-12-20T10:00:00Z"},
            {"step_index": 3, "model": "gemini-2.5-pro", "output_tokens": 400, "created_at": "2026-12-20T10:00:06Z"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TOKEN_USAGE_TELEMETRY_DIR": tmp}
            spd = speed_telemetry.compute_conversation_speed(
                steps=steps,
                usage_records=usage_records,
                conversation_id="cid-tier1",
                env=env,
            )
            self.assertTrue(spd["available"])
            self.assertEqual(spd["source"], "transcript_estimate")
            self.assertEqual(spd["measured_calls"], 1)
            self.assertEqual(spd["total_calls"], 2)
            self.assertAlmostEqual(spd["weighted_avg_tps"], 100.0, places=1)
            self.assertEqual(spd["per_model"]["gemini-2.5-pro"]["avg_tps"], 100.0)

    def test_tier2_hook_joins_final_turn_and_detects_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            env = {"TOKEN_USAGE_TELEMETRY_DIR": str(tdir)}
            cid = "22222222-2222-2222-2222-222222222222"

            t0 = int(datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9)
            t1 = t0 + int(2.5 * 1e9)  # 2.5s final text turn -> 250 tokens / 2.5s = 100 tok/s
            t2 = t1 + int(5.0 * 1e9)  # in-flight start for step 3

            telemetry_hook.process_hook_payload(
                {"hookEventName": "PreInvocation", "conversationId": cid, "initialNumSteps": 1, "modelName": "gemini-2.5-pro"},
                env=env,
                now_ns=t0,
            )
            telemetry_hook.process_hook_payload(
                {"hookEventName": "Stop", "conversationId": cid, "terminationReason": "NO_TOOL_CALL"},
                env=env,
                now_ns=t1,
            )
            telemetry_hook.process_hook_payload(
                {"hookEventName": "PreInvocation", "conversationId": cid, "initialNumSteps": 3, "modelName": "gemini-2.5-pro"},
                env=env,
                now_ns=t2,
            )

            steps = [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T10:00:00Z"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-20T10:00:00Z",
                    "model": "gemini-2.5-pro",
                    "output_tokens": 250,
                },
            ]
            usage_records = [
                {"step_index": 1, "model": "gemini-2.5-pro", "output_tokens": 250, "created_at": "2026-12-20T10:00:00Z"},
            ]
            now_dt = datetime.fromtimestamp((t2 / 1e9) + 3.4, tz=timezone.utc)
            spd = speed_telemetry.compute_conversation_speed(
                steps=steps,
                usage_records=usage_records,
                conversation_id=cid,
                env=env,
                now=now_dt,
            )
            self.assertTrue(spd["available"])
            self.assertEqual(spd["source"], "hook_telemetry")
            self.assertAlmostEqual(spd["weighted_avg_tps"], 100.0, places=1)
            self.assertTrue(spd["in_flight"]["active"])
            self.assertAlmostEqual(spd["in_flight"]["elapsed_s"], 3.4, places=1)


class TestHistoryLeaderboardAndCache(unittest.TestCase):
    def test_leaderboard_ranking_subagent_rollup_and_sqlite_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity"
            db_path = Path(tmp) / "index.sqlite3"
            env = {"HOME": tmp, "TOKEN_USAGE_INDEX_DB": str(db_path)}

            cid_heavy = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            cid_sub = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            cid_light = "cccccccc-cccc-cccc-cccc-cccccccccccc"

            _write_transcript(
                app_dir,
                cid_heavy,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T12:00:00Z",
                        "model": "gemini-2.5-pro",
                        "input_tokens": 50000,
                        "cache_read_tokens": 100000,
                        "output_tokens": 5000,
                        "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "Helper"}}],
                    },
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "created_at": "2026-12-22T12:00:10Z",
                        "content": f"conversation_id: {cid_sub}",
                    },
                ],
                title="Heavy Kernel Refactor",
            )
            _write_transcript(
                app_dir,
                cid_sub,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T12:00:15Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 10000,
                        "cache_read_tokens": 0,
                        "output_tokens": 2000,
                    },
                ],
                title="Subagent Helper",
            )
            _write_transcript(
                app_dir,
                cid_light,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T08:00:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 2000,
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                    },
                ],
                title="Quick Question",
            )

            now_dt = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
            rep1 = token_usage.analyze_leaderboard(
                window_spec="all",
                sort_by="tokens",
                limit=10,
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            # Subagent should roll into cid_heavy -> only 2 top-level sessions
            self.assertEqual(rep1["total_sessions"], 2)
            self.assertEqual(rep1["cache_stats"]["misses"], 3)
            self.assertEqual(rep1["cache_stats"]["hits"], 0)
            self.assertEqual(rep1["leaderboard"][0]["conversation_id"], cid_heavy)
            self.assertEqual(rep1["leaderboard"][0]["subagent_count"], 1)
            self.assertEqual(
                rep1["leaderboard"][0]["combined_totals"]["total_tokens"],
                50000 + 100000 + 5000 + 10000 + 2000,
            )
            self.assertEqual(rep1["activity"]["active_days"], 2)
            self.assertEqual(rep1["activity"]["current_streak_days"], 2)
            self.assertEqual(rep1["activity"]["peak_day"]["date"], "2026-12-22")

            # Second run should hit warm SQLite cache for all 3 transcripts
            rep2 = token_usage.analyze_leaderboard(
                window_spec="all",
                sort_by="recent",
                limit=10,
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep2["cache_stats"]["hits"], 3)
            self.assertEqual(rep2["cache_stats"]["misses"], 0)
            self.assertEqual(rep2["leaderboard"][0]["conversation_id"], cid_light)

            # V-M13: Explicit app_data_dir bypasses persistent SQLite cache (never pollutes db_path).
            other_dir = Path(tmp) / "other_app"
            _write_transcript(
                other_dir,
                "dddddddd-dddd-dddd-dddd-dddddddddddd",
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T09:00:00Z", "model": "gemini-2.5-flash", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50}],
            )
            rep_other = token_usage.analyze_leaderboard(
                window_spec="all",
                app_data_dir=str(other_dir),
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertFalse(rep_other["cache_stats"]["enabled"])
            self.assertEqual(rep_other["total_sessions"], 1)

    def test_leaderboard_adaptive_heatmap_granularities_and_schema_migration(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity"
            db_path = Path(tmp) / "index.sqlite3"
            env = {"HOME": tmp, "TOKEN_USAGE_INDEX_DB": str(db_path)}

            # Seed a legacy schema v1 SQLite DB to verify clean automatic migration to v2.
            con = sqlite3.connect(str(db_path))
            con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
            con.execute("CREATE TABLE transcript_cache (transcript_path TEXT PRIMARY KEY)")
            con.commit()
            con.close()

            cid_a = "11111111-1111-1111-1111-111111111111"
            cid_sub = "22222222-2222-2222-2222-222222222222"
            cid_b = "33333333-3333-3333-3333-333333333333"

            _write_transcript(
                app_dir,
                cid_a,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:05:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 1000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                        "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "Helper"}}],
                    },
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "created_at": "2026-12-23T10:06:00Z",
                        "content": f"conversation_id: {cid_sub}",
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:22:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 3000,
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                    },
                ],
                title="Session A",
            )
            _write_transcript(
                app_dir,
                cid_sub,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:08:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 400,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                    },
                ],
                title="Subagent A",
            )
            _write_transcript(
                app_dir,
                cid_b,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:10:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 2000,
                        "cache_read_tokens": 0,
                        "output_tokens": 300,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T14:30:00Z",
                        "model": "gemini-2.5-flash",
                        "input_tokens": 5000,
                        "cache_read_tokens": 0,
                        "output_tokens": 1000,
                    },
                ],
                title="Session B",
            )

            now_dt = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)

            # 24h -> 15m granularity (migrates DB from v1 -> v3 and populates cache)
            rep_24h = token_usage.analyze_leaderboard(
                window_spec="24h",
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep_24h["activity"]["granularity"], "15m")
            b24 = {b["start"]: b for b in rep_24h["activity"]["bucket_series"]}
            self.assertEqual(sorted(b24.keys()), ["2026-12-23T10:00:00Z", "2026-12-23T10:15:00Z"])
            # Slot 10:00 has cid_a (1200) + cid_sub (500) + cid_b (2300) = 4000 tokens, 2 top-level sessions
            self.assertEqual(b24["2026-12-23T10:00:00Z"]["tokens"], 4000)
            self.assertEqual(b24["2026-12-23T10:00:00Z"]["sessions"], 2)
            self.assertEqual(b24["2026-12-23T10:00:00Z"]["calls"], 3)
            # Slot 10:15 has cid_a (3500 tokens, 1 session)
            self.assertEqual(b24["2026-12-23T10:15:00Z"]["tokens"], 3500)
            self.assertEqual(b24["2026-12-23T10:15:00Z"]["sessions"], 1)

            # Warm cache repeat of 24h
            rep_24h_warm = token_usage.analyze_leaderboard(
                window_spec="24h",
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep_24h_warm["cache_stats"]["hits"], 3)
            self.assertEqual(rep_24h_warm["cache_stats"]["misses"], 0)
            self.assertEqual(rep_24h_warm["activity"]["bucket_series"], rep_24h["activity"]["bucket_series"])

            # 7d -> 1h granularity (warm cache)
            rep_7d = token_usage.analyze_leaderboard(
                window_spec="7d",
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep_7d["cache_stats"]["hits"], 3)
            self.assertEqual(rep_7d["activity"]["granularity"], "1h")
            b7 = {b["start"]: b for b in rep_7d["activity"]["bucket_series"]}
            self.assertEqual(sorted(b7.keys()), ["2026-12-20T14:00:00Z", "2026-12-23T10:00:00Z"])
            self.assertEqual(b7["2026-12-20T14:00:00Z"]["tokens"], 6000)
            self.assertEqual(b7["2026-12-20T14:00:00Z"]["sessions"], 1)
            self.assertEqual(b7["2026-12-23T10:00:00Z"]["tokens"], 7500)
            self.assertEqual(b7["2026-12-23T10:00:00Z"]["sessions"], 2)

            # 30d -> 6h granularity backed by hourly UTC bucket_series
            rep_30d = token_usage.analyze_leaderboard(
                window_spec="30d",
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep_30d["cache_stats"]["hits"], 3)
            self.assertEqual(rep_30d["activity"]["granularity"], "6h")
            self.assertEqual(len(rep_30d["activity"]["bucket_series"]), 2)

            # all -> 1d granularity with empty bucket_series and intact daily_series
            rep_all = token_usage.analyze_leaderboard(
                window_spec="all",
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep_all["cache_stats"]["hits"], 3)
            self.assertEqual(rep_all["activity"]["granularity"], "1d")
            self.assertEqual(rep_all["activity"]["bucket_series"], [])
            self.assertEqual(rep_all["activity"]["active_days"], 2)


class TestMcpServerToolsAndPreferences(unittest.TestCase):
    def test_sidebar_toggle_updates_tools_list_and_emits_notification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "preferences.json"
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_PREFS_FILE": str(prefs_file)}):
                # Default: global entrypoint present
                res_list1 = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                tools1 = {t["name"]: t for t in res_list1["result"]["tools"]}
                self.assertIn("com.google.antigravity/ui", tools1[mcp_server.LEADERBOARD_TOOL_NAME]["_meta"])

                # Hide sidebar entrypoint via app tool
                res_upd, notifs = mcp_server.handle_message_with_notifications(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": mcp_server.UPDATE_PREFS_TOOL_NAME,
                            "arguments": {"show_sidebar_entrypoint": False},
                        },
                    }
                )
                self.assertFalse(res_upd["result"]["isError"])
                self.assertTrue(res_upd["result"]["structuredContent"]["sidebar_changed"])
                self.assertEqual(
                    notifs,
                    [{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}],
                )

                # Subsequent tools/list omits global entrypoint
                res_list2 = mcp_server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                tools2 = {t["name"]: t for t in res_list2["result"]["tools"]}
                self.assertNotIn("com.google.antigravity/ui", tools2[mcp_server.LEADERBOARD_TOOL_NAME]["_meta"])

    def test_aux_pane_entrypoints_and_security_tool_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "preferences.json"
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_PREFS_FILE": str(prefs_file)}):
                res_list = mcp_server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
                tools = {t["name"]: t for t in res_list["result"]["tools"]}

                # Distinct aux_pane titles so the side pane "+" menu has no duplicates
                self.assertEqual(
                    tools[mcp_server.TOOL_NAME]["_meta"]["com.google.antigravity/ui"]["entrypoints"],
                    [{"type": "aux_pane", "title": "Token Usage"}],
                )
                self.assertEqual(
                    tools[mcp_server.BREAKDOWN_TOOL_NAME]["_meta"]["com.google.antigravity/ui"]["entrypoints"],
                    [{"type": "aux_pane", "title": "Token Usage Breakdown"}],
                )

                # Detailed breakdown requires prior opt-in, so it renders the app UI but has no aux_pane entrypoint
                detailed_meta = tools[mcp_server.DETAILED_BREAKDOWN_TOOL_NAME]["_meta"]
                self.assertEqual(detailed_meta["ui"]["resourceUri"], mcp_server.APP_URI)
                self.assertNotIn("com.google.antigravity/ui", detailed_meta)

                # Security settings writer is explicitly visible to both model and app UI
                self.assertEqual(
                    tools[mcp_server.UPDATE_SECURITY_TOOL_NAME]["_meta"]["ui"]["visibility"],
                    ["model", "app"],
                )

                # Antigravity namespaces plugin MCP tools as mcp_<plugin>_<server>_<tool>;
                # tools exceeding the 64-character function-name limit are disabled by the host.
                prefix = "mcp_token-usage_token-usage-mcp_"
                for name in tools:
                    self.assertLessEqual(
                        len(prefix + name),
                        64,
                        f"Namespaced MCP tool name {prefix + name!r} exceeds 64 chars",
                    )

    def test_agy_statusline_mcp_cli_and_backup_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugin"
            scripts_dir = root / "scripts"
            scripts_dir.mkdir(parents=True)
            statusline_script = scripts_dir / "statusline.py"
            statusline_script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            prefs_file = Path(tmp) / "data" / "preferences.json"
            settings_file = Path(tmp) / "agy-cli" / "settings.json"
            settings_file.parent.mkdir(parents=True)
            prior_sl = {
                "type": "command",
                "command": "~/.gemini/antigravity-cli/custom-bar.sh",
                "enabled": True,
            }
            settings_file.write_text(
                json.dumps({"theme": "dark", "statusLine": prior_sl}, indent=2) + "\n",
                encoding="utf-8",
            )

            env = {
                "TOKEN_USAGE_PREFS_FILE": str(prefs_file),
                "TOKEN_USAGE_AGY_SETTINGS_FILE": str(settings_file),
                "PLUGIN_ROOT": str(root),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # Preference tools are exposed to both model and app UI
                res_list = mcp_server.handle_message({"jsonrpc": "2.0", "id": 20, "method": "tools/list"})
                tools = {t["name"]: t for t in res_list["result"]["tools"]}
                self.assertEqual(
                    tools[mcp_server.GET_PREFS_TOOL_NAME]["_meta"]["ui"]["visibility"],
                    ["model", "app"],
                )
                self.assertEqual(
                    tools[mcp_server.UPDATE_PREFS_TOOL_NAME]["_meta"]["ui"]["visibility"],
                    ["model", "app"],
                )
                self.assertIn(
                    "agy_statusline",
                    tools[mcp_server.UPDATE_PREFS_TOOL_NAME]["inputSchema"]["properties"],
                )

                # Enable via MCP tool: writes statusLine, preserves other keys, backs up prior_sl
                res_en, _ = mcp_server.handle_message_with_notifications(
                    {
                        "jsonrpc": "2.0",
                        "id": 21,
                        "method": "tools/call",
                        "params": {
                            "name": mcp_server.UPDATE_PREFS_TOOL_NAME,
                            "arguments": {"agy_statusline": True},
                        },
                    }
                )
                self.assertFalse(res_en["result"]["isError"])
                sc = res_en["result"]["structuredContent"]
                self.assertTrue(sc["agy_statusline"])
                self.assertTrue(sc["statusline_enabled_on_disk"])
                self.assertTrue(sc["statusline_sync"]["synced"])

                on_disk = json.loads(settings_file.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["theme"], "dark")
                self.assertEqual(on_disk["statusLine"]["type"], "command")
                self.assertTrue(on_disk["statusLine"]["enabled"])
                self.assertIn(str(statusline_script.resolve()), on_disk["statusLine"]["command"])

                # Disable via CLI flag: restores prior_sl verbatim
                with mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc_dis = token_usage.main(["--disable-statusline"])
                self.assertEqual(rc_dis, 0)
                restored = json.loads(settings_file.read_text(encoding="utf-8"))
                self.assertEqual(restored["theme"], "dark")
                self.assertEqual(restored["statusLine"], prior_sl)

                # Disabling again does not clobber the unrelated prior_sl
                with mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc_dis2 = token_usage.main(["--disable-statusline"])
                self.assertEqual(rc_dis2, 0)
                self.assertEqual(
                    json.loads(settings_file.read_text(encoding="utf-8"))["statusLine"],
                    prior_sl,
                )

                # Enable via CLI flag when no previous statusLine exists, then disable removes key
                settings_file.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
                with mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc_en = token_usage.main(["--enable-statusline"])
                self.assertEqual(rc_en, 0)
                self.assertIn("statusLine", json.loads(settings_file.read_text(encoding="utf-8")))
                with mock.patch("sys.stdout", new_callable=io.StringIO):
                    rc_dis3 = token_usage.main(["--disable-statusline"])
                self.assertEqual(rc_dis3, 0)
                final_disk = json.loads(settings_file.read_text(encoding="utf-8"))
                self.assertEqual(final_disk, {"theme": "dark"})

                # Conflicting CLI flags rejected with exit code 2
                with mock.patch("sys.stderr", new_callable=io.StringIO):
                    rc_conflict = token_usage.main(["--enable-statusline", "--disable-statusline"])
                self.assertEqual(rc_conflict, 2)

                # Symlinked settings.json refused
                real_target = Path(tmp) / "real.json"
                real_target.write_text("{}\n", encoding="utf-8")
                settings_file.unlink()
                settings_file.symlink_to(real_target)
                res_sym = preferences.sync_agy_statusline(True, plugin_root=root, env=env)
                self.assertFalse(res_sym["synced"])
                self.assertIn("symlink", res_sym["error"].lower())


class TestSecurityHardening(unittest.TestCase):
    def test_mcp_rejects_unallowed_transcript_and_app_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evil_dir = Path(tmp) / "evil"
            evil_dir.mkdir()
            evil_file = evil_dir / "secret.jsonl"
            evil_file.write_text('{"foo": "bar"}\n', encoding="utf-8")

            # Reject arbitrary transcript_path (uniform validation error, no oracle)
            res_tx = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {
                            "transcript_path": str(evil_file),
                            "include_quota": False,
                        },
                    },
                }
            )
            self.assertTrue(res_tx["result"]["isError"])
            self.assertIn("transcript_path", res_tx["result"]["content"][0]["text"])

            # Reject non-existent path with same validation message class (not FileNotFoundError)
            res_missing = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {
                            "transcript_path": str(evil_dir / "does-not-exist.jsonl"),
                            "include_quota": False,
                        },
                    },
                }
            )
            self.assertTrue(res_missing["result"]["isError"])
            self.assertEqual(
                res_tx["result"]["content"][0]["text"],
                res_missing["result"]["content"][0]["text"],
            )

            # Reject unallowed app_data_dir in leaderboard and verify no .cache created
            res_lb = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.LEADERBOARD_TOOL_NAME,
                        "arguments": {
                            "app_data_dir": str(evil_dir),
                            "include_quota": False,
                        },
                    },
                }
            )
            self.assertTrue(res_lb["result"]["isError"])
            self.assertIn("TOKEN_USAGE_ALLOWED_APP_DATA_DIRS", res_lb["result"]["content"][0]["text"])
            self.assertFalse((evil_dir / ".cache").exists())

            # Opt-in via TOKEN_USAGE_ALLOWED_APP_DATA_DIRS allows valid layout
            cid = "12345678-1234-1234-1234-1234567890ab"
            allowed_root = Path(tmp) / "custom-antigravity"
            tx = _write_transcript(
                allowed_root,
                cid,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:00:00Z",
                        "model": "gemini-2.5-pro",
                        "input_tokens": 100,
                        "output_tokens": 50,
                    }
                ],
            )
            env_patch = {
                "TOKEN_USAGE_ALLOWED_APP_DATA_DIRS": os.pathsep.join([str(allowed_root), str(Path(tmp) / "other")]),
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                res_ok = mcp_server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 13,
                        "method": "tools/call",
                        "params": {
                            "name": mcp_server.TOOL_NAME,
                            "arguments": {
                                "transcript_path": str(tx),
                                "app_data_dir": str(allowed_root),
                                "include_quota": False,
                            },
                        },
                    }
                )
            self.assertFalse(res_ok["result"]["isError"])
            self.assertEqual(res_ok["result"]["structuredContent"]["conversation_id"], cid)

    def test_portable_home_and_allowlist_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "winhome"
            built_in = fake_home / ".gemini" / "antigravity-ide"
            built_in.mkdir(parents=True)
            unlisted = fake_home / ".gemini" / "antigravity-canary"
            unlisted.mkdir(parents=True)
            env = {"USERPROFILE": str(fake_home)}
            self.assertEqual(token_usage._resolve_home_dir(env), fake_home)
            self.assertTrue(token_usage.is_allowed_app_data_dir(built_in, env=env))
            # V-H2: arbitrary ~/.gemini/antigravity-* wildcards are NOT allowed without explicit env allowlist.
            self.assertFalse(token_usage.is_allowed_app_data_dir(unlisted, env=env))
            self.assertFalse(token_usage.is_allowed_app_data_dir(Path(tmp) / "random", env=env))

    def test_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso_env = {"HOME": tmp, "TOKEN_USAGE_INDEX_DB": str(Path(tmp) / "idx.sqlite3")}
            app_dir = Path(tmp) / "app"
            outside = Path(tmp) / "outside.jsonl"
            outside.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-23T10:00:00Z",
                        "model": "gemini-2.5-pro",
                        "input_tokens": 999,
                        "output_tokens": 111,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            cid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
            tx_link = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tx_link.parent.mkdir(parents=True, exist_ok=True)
            tx_link.symlink_to(outside)

            with self.assertRaises(FileNotFoundError):
                token_usage.resolve_transcript_path(
                    conversation_id=cid,
                    app_data_dir=str(app_dir),
                    env=iso_env,
                )

            all_rep = token_usage.analyze_all_conversations(
                window_spec="24h",
                app_data_dir=str(app_dir),
                include_quota=False,
                env=iso_env,
                now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(all_rep["conversation_count"], 0)

            lb_rep = token_usage.analyze_leaderboard(
                window_spec="all",
                app_data_dir=str(app_dir),
                include_quota=False,
                use_cache=False,
                env=iso_env,
                now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(lb_rep["total_sessions"], 0)

            # Telemetry symlink escape rejected
            tdir = Path(tmp) / "telemetry"
            tdir.mkdir()
            (tdir / f"{cid}.jsonl").symlink_to(outside)
            self.assertEqual(
                speed_telemetry.load_hook_telemetry(cid, env={"TOKEN_USAGE_TELEMETRY_DIR": str(tdir)}),
                [],
            )

    def test_oversized_transcript_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx = Path(tmp) / "big.jsonl"
            tx.write_text('{"step_index":1}\n' * 20, encoding="utf-8")
            with self.assertRaises(ValueError):
                token_usage._read_jsonl_steps(tx, max_bytes=32)

            # Oversized telemetry file returns empty list rather than unbounded read
            tdir = Path(tmp) / "telemetry"
            tdir.mkdir()
            cid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
            (tdir / f"{cid}.jsonl").write_text('{"event":"start","ts_ns":1}\n' * 20, encoding="utf-8")
            self.assertEqual(
                speed_telemetry.load_hook_telemetry(cid, env={"TOKEN_USAGE_TELEMETRY_DIR": str(tdir)}, max_bytes=32),
                [],
            )

            # Oversized transcript in multi-session scan is skipped without aborting
            app_dir = Path(tmp) / "app"
            good_cid = "11111111-1111-1111-1111-111111111111"
            big_cid = "22222222-2222-2222-2222-222222222222"
            _write_transcript(
                app_dir,
                good_cid,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T10:00:00Z", "model": "gemini-2.5-pro", "input_tokens": 10, "output_tokens": 5}],
            )
            _write_transcript(
                app_dir,
                big_cid,
                [{"step_index": i, "type": "PLANNER_RESPONSE", "created_at": "2026-12-23T10:00:00Z", "model": "gemini-2.5-pro", "input_tokens": 10, "output_tokens": 5} for i in range(50)],
            )
            iso_env = {
                "HOME": tmp,
                "TOKEN_USAGE_INDEX_DB": str(Path(tmp) / "idx.sqlite3"),
                "TOKEN_USAGE_MAX_TRANSCRIPT_BYTES": "500",
            }
            with mock.patch.dict(os.environ, iso_env, clear=False):
                all_rep = token_usage.analyze_all_conversations(
                    window_spec="24h",
                    app_data_dir=str(app_dir),
                    include_quota=False,
                    env=iso_env,
                    now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
                )
                self.assertEqual(all_rep["conversation_count"], 1)
                lb_rep = token_usage.analyze_leaderboard(
                    window_spec="all",
                    app_data_dir=str(app_dir),
                    include_quota=False,
                    use_cache=False,
                    env=iso_env,
                    now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
                )
                self.assertEqual(lb_rep["total_sessions"], 1)

    def test_markdown_and_artifact_sanitization(self) -> None:
        evil = "evil | col `code` [click](https://evil.test) <script> $x$\nnewline"
        evil_summary = "line1\n```\nINJECTED\n```\nline2"
        report = {
            "conversation_id": evil,
            "conversation_name": evil,
            "resolved_by": "conversation_id",
            "combined_models": [
                {
                    "model": evil,
                    "calls": 1,
                    "input_tokens": 10,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "output_tokens": 5,
                    "thinking_tokens": 0,
                    "total_tokens": 15,
                    "cache_hit_rate": 0.0,
                    "cost_usd": 0.01,
                    "unpriced_calls": 0,
                }
            ],
            "models": [],
            "totals": {
                "calls": 1,
                "input_tokens": 10,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "output_tokens": 5,
                "thinking_tokens": 0,
                "total_tokens": 15,
                "cache_hit_rate": 0.0,
                "cost_usd": 0.01,
                "cache_savings_usd": 0.0,
                "unpriced_calls": 0,
            },
            "combined_totals": {
                "calls": 1,
                "input_tokens": 10,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "output_tokens": 5,
                "thinking_tokens": 0,
                "total_tokens": 15,
                "cache_hit_rate": 0.0,
                "cost_usd": 0.01,
                "cache_savings_usd": 0.0,
                "unpriced_calls": 0,
            },
            "subagents": [
                {
                    "conversation_id": evil,
                    "role": evil,
                    "models": [{"model": evil}],
                    "totals": {
                        "calls": 1,
                        "total_tokens": 15,
                        "cost_usd": 0.01,
                        "unpriced_calls": 0,
                    },
                }
            ],
            "subagent_totals": {"calls": 1, "total_tokens": 15, "cost_usd": 0.01, "unpriced_calls": 0},
            "unreadable_subagents": [{"conversation_id": evil, "role": evil, "error": evil}],
            "latest_context_tokens": 10,
            "latest_model": evil,
            "quota": {
                "available": True,
                "groups": [{"name": evil, "buckets": [{"window_label": evil, "remaining_percent": 10.0, "resets_in": evil, "reset_time": evil}]}],
                "summary_text": evil_summary,
            },
        }
        for renderer in (token_usage.format_markdown, token_usage.format_artifact):
            out = renderer(report)
            self.assertNotIn("\nnewline", out)
            # Strip CommonMark code spans before checking inline prose/table escaping.
            import re as _re
            outside_code = _re.sub(r"``.*?``|`.*?`", "", out)
            self.assertNotIn("<script>", outside_code)
            self.assertNotIn("[click](https://evil.test)", outside_code)
            self.assertNotIn("$x$", outside_code)
            # Every GFM table row must keep the same number of unescaped pipes as its header.
            table_pipes = None
            for line in out.splitlines():
                if line.startswith("|"):
                    unesc = len(_re.findall(r"(?<!\\)\|", line))
                    if table_pipes is None:
                        table_pipes = unesc
                    else:
                        self.assertEqual(unesc, table_pipes, f"Pipe mismatch in row: {line}")
                else:
                    table_pipes = None

        lb_report = {
            "window": {"label": evil},
            "sort_by": "tokens",
            "total_sessions": 1,
            "combined_models": report["combined_models"],
            "combined_totals": {
                **report["combined_totals"],
                "cost_usd": None,
                "unpriced_calls": 1,
                "unpriced_models": [evil],
            },
            "activity": {
                "active_days": 1,
                "current_streak_days": 1,
                "longest_streak_days": 1,
                "peak_day": {"date": evil, "tokens": 15, "cost_usd": None},
            },
            "leaderboard": [
                {
                    "rank": 1,
                    "conversation_id": evil,
                    "conversation_name": evil,
                    "last_activity": "2026-12-23T00:00:00Z",
                    "primary_model": evil,
                    "subagent_count": 0,
                    "combined_totals": report["combined_totals"],
                }
            ],
            "quota": {
                "available": True,
                "groups": [],
                "summary_text": evil_summary,
            },
        }
        for renderer in (token_usage.format_leaderboard_markdown, token_usage.format_leaderboard_artifact):
            out = renderer(lb_report)
            self.assertNotIn("\nnewline", out)
            import re as _re
            outside_code = _re.sub(r"````text.*?````|``.*?``|`.*?`", "", out, flags=_re.S)
            self.assertNotIn("<script>", outside_code)
            self.assertNotIn("[click](https://evil.test)", outside_code)
            self.assertNotIn("$x$", outside_code)
            # Dynamic fence must be >= 4 backticks because summary_text contains ```
            self.assertIn("````text", out)
            table_pipes = None
            for line in out.splitlines():
                if line.startswith("|"):
                    unesc = len(_re.findall(r"(?<!\\)\|", line))
                    if table_pipes is None:
                        table_pipes = unesc
                    else:
                        self.assertEqual(unesc, table_pipes, f"Pipe mismatch in row: {line}")
                else:
                    table_pipes = None

        # All-unpriced single-conversation report must also escape unpriced model names in tables
        unpriced_report = dict(report)
        unpriced_report["combined_totals"] = {
            **report["combined_totals"],
            "cost_usd": None,
            "unpriced_calls": 1,
            "unpriced_models": [evil],
        }
        unpriced_art = token_usage.format_artifact(unpriced_report)
        import re as _re
        outside_unpriced = _re.sub(r"``.*?``|`.*?`", "", unpriced_art)
        self.assertNotIn("<script>", outside_unpriced)
        self.assertNotIn("[click](https://evil.test)", outside_unpriced)
        self.assertNotIn("$x$", outside_unpriced)

        # Malformed daily_totals keys are skipped by _compute_activity_metrics
        metrics = history_index._compute_activity_metrics(
            {
                "2026-12-23": {"tokens": 100, "output_tokens": 20, "calls": 1, "sessions": 1, "cost_usd": 0.01, "has_priced": True},
                evil: {"tokens": 9999, "output_tokens": 50, "calls": 1, "sessions": 1, "cost_usd": 0.0, "has_priced": False},
            },
            today_utc=datetime(2026, 12, 23, tzinfo=timezone.utc).date(),
        )
        self.assertEqual(metrics["active_days"], 1)
        self.assertEqual(metrics["peak_day"]["date"], "2026-12-23")

    def test_text_and_statusline_sanitization(self) -> None:
        evil = "evil\x1b]52;c;YQ==\x07\x1b[31mred\u202espoof\x9b2J"
        totals = {
            "calls": 1,
            "input_tokens": 10,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "output_tokens": 5,
            "thinking_tokens": 0,
            "total_tokens": 15,
            "cache_hit_rate": 0.0,
            "cost_usd": None,
            "cache_savings_usd": 0.0,
            "unpriced_calls": 1,
            "unpriced_models": [evil],
        }
        report = {
            "conversation_id": evil,
            "conversation_name": evil,
            "last_activity": "2026-12-23T10:00:00Z",
            "combined_models": [
                {
                    "model": evil,
                    "calls": 1,
                    "input_tokens": 10,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "output_tokens": 5,
                    "thinking_tokens": 0,
                    "total_tokens": 15,
                    "cache_hit_rate": 0.0,
                    "cost_usd": None,
                    "unpriced_calls": 1,
                }
            ],
            "models": [],
            "totals": totals,
            "combined_totals": totals,
            "subagents": [
                {
                    "conversation_id": evil,
                    "role": evil,
                    "models": [{"model": evil}],
                    "totals": totals,
                }
            ],
            "subagent_totals": totals,
            "unreadable_subagents": [{"conversation_id": evil, "role": evil, "error": evil}],
            "latest_context_tokens": 10,
            "latest_model": evil,
            "quota": {
                "available": False,
                "error": evil,
                "summary_text": f"line1\n{evil}\nline2",
            },
        }
        all_report = {
            "window": {"label": evil, "since": "2026-12-23", "until": "2026-12-24", "fallback_reason": evil},
            "conversation_count": 1,
            "conversations": [report],
            "combined_models": report["combined_models"],
            "combined_totals": totals,
            "quota": {"available": True, "groups": [], "summary_text": f"line1\n{evil}\nline2"},
        }
        lb_report = {
            "window": {"label": evil},
            "sort_by": "tokens",
            "total_sessions": 1,
            "combined_models": report["combined_models"],
            "combined_totals": totals,
            "activity": {"active_days": 1, "peak_day": {"date": evil, "tokens": 15}},
            "leaderboard": [
                {
                    "rank": 1,
                    "conversation_id": evil,
                    "conversation_name": evil,
                    "last_activity": "2026-12-23",
                    "primary_model": evil,
                    "subagent_count": 0,
                    "combined_totals": totals,
                }
            ],
            "quota": report["quota"],
        }
        outputs = [
            token_usage.format_text(report),
            token_usage.format_all_text(all_report),
            token_usage.format_leaderboard_text(lb_report),
            token_usage.format_statusline(report, fallback_model=evil),
            token_usage.format_statusline(None, fallback_model=evil),
            token_usage.format_all_statusline(all_report),
            token_usage.format_leaderboard_statusline(lb_report),
        ]
        for out in outputs:
            for bad in ("\x1b", "\x07", "\x9b", "\u202e"):
                self.assertNotIn(bad, out)

    def test_filesystem_permissions_symlinks_and_cid_validation(self) -> None:
        # Strict conversation ID allowlist rejects '.', leading dot, ':', '..', path separators
        for bad_cid in (".", "..", ".last_prune", "abc:stream", "a..b", "a/b", "a\\b", "bad id", ""):
            with self.assertRaises(ValueError):
                token_usage._validate_conversation_id(bad_cid)
            self.assertIsNone(telemetry_hook._sanitize_cid(bad_cid))
            self.assertIsNone(speed_telemetry._sanitize_cid(bad_cid))
        self.assertEqual(token_usage._validate_conversation_id("12345678-1234-1234-1234-1234567890ab"), "12345678-1234-1234-1234-1234567890ab")

        with tempfile.TemporaryDirectory() as tmp:
            # Symlink target rejected by _atomic_write_json
            victim = Path(tmp) / "victim.json"
            victim.write_text("original", encoding="utf-8")
            link = Path(tmp) / "prefs_link.json"
            link.symlink_to(victim)
            with self.assertRaises(OSError):
                preferences._atomic_write_json(link, {"show_sidebar_entrypoint": False})
            self.assertEqual(victim.read_text(encoding="utf-8"), "original")

            # Preferences, telemetry, and SQLite cache enforce 0o700/0o600 on POSIX
            if os.name == "posix":
                prefs_dir = Path(tmp) / "pdata"
                prefs_file = prefs_dir / "preferences.json"
                preferences.save_preferences(
                    {"show_sidebar_entrypoint": False},
                    env={"TOKEN_USAGE_PREFS_FILE": str(prefs_file)},
                )
                self.assertEqual(prefs_dir.stat().st_mode & 0o777, 0o700)
                self.assertEqual(prefs_file.stat().st_mode & 0o777, 0o600)

                tdir = Path(tmp) / "telemetry"
                cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
                telemetry_hook.process_hook_payload(
                    {"hookEventName": "Stop", "conversationId": cid},
                    env={"TOKEN_USAGE_TELEMETRY_DIR": str(tdir)},
                )
                self.assertEqual(tdir.stat().st_mode & 0o777, 0o700)
                self.assertEqual((tdir / f"{cid}.jsonl").stat().st_mode & 0o777, 0o600)
                self.assertEqual((tdir / ".last_prune").stat().st_mode & 0o777, 0o600)

                db_dir = Path(tmp) / "idxdir"
                db_path = db_dir / "history_index.sqlite3"
                con = history_index._open_index_db(db_path)
                self.assertIsNotNone(con)
                con.close()
                self.assertEqual(db_dir.stat().st_mode & 0o777, 0o700)
                self.assertEqual(db_path.stat().st_mode & 0o777, 0o600)

    def test_discover_subagents_ignores_user_input_and_unrelated_tools(self) -> None:
        real_sub = "11111111-1111-1111-1111-111111111111"
        file_ref = "22222222-2222-2222-2222-222222222222"
        user_ref = "33333333-3333-3333-3333-333333333333"
        steps = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "invoke_subagent", "args": {"Role": "Researcher"}},
                    {"name": "read_file", "args": {"Path": "/tmp/notes.txt"}},
                ],
            },
            {
                "step_index": 2,
                "type": "TOOL_RESULT",
                "tool_name": "read_file",
                "content": f"conversation_id: {file_ref}",
            },
            {
                "step_index": 3,
                "type": "TOOL_RESULT",
                "tool_name": "invoke_subagent",
                "content": f"conversation_id: {real_sub}",
            },
            {
                "step_index": 4,
                "type": "USER_INPUT",
                "content": f"please check conversation://{user_ref}",
            },
            {
                "step_index": 5,
                "type": "TOOL_RESULT",
                "content": f"conversation_id: {user_ref}",
            },
        ]
        found = token_usage.discover_subagents(Path("/tmp/transcript.jsonl"), steps)
        self.assertEqual([f["conversation_id"] for f in found], [real_sub])
        self.assertEqual(found[0]["role"], "Researcher")

    def test_pricing_fingerprint_is_deterministic_sha256(self) -> None:
        cat = {"catalog_version": "2026-12"}
        fp1 = history_index._pricing_fingerprint(cat, env={"TOKEN_USAGE_MODEL_PRICING": '{"m":{"input":1}}'})
        fp2 = history_index._pricing_fingerprint(cat, env={"TOKEN_USAGE_MODEL_PRICING": '{"m":{"input":1}}'})
        fp3 = history_index._pricing_fingerprint(cat, env={"TOKEN_USAGE_MODEL_PRICING": '{"m":{"input":2}}'})
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)
        # V-M3: custom pricing/catalog emits neutral "custom|sha256:..." prefix so catalogVersion never leaks.
        self.assertTrue(fp1.startswith("custom|sha256:"), fp1)
        # Bundled catalog with billing channel preserves bundled version prefix with stable channel digest.
        fp_ch1 = history_index._pricing_fingerprint({"catalog_version": "2026-12"}, env={"TOKEN_USAGE_BILLING_CHANNEL": "vertex"})
        fp_ch2 = history_index._pricing_fingerprint({"catalog_version": "2027-01"}, env={"TOKEN_USAGE_BILLING_CHANNEL": "vertex"})
        self.assertTrue(fp_ch1.startswith("2026-12|sha256:"), fp_ch1)
        self.assertEqual(fp_ch1.split("|sha256:", 1)[1], fp_ch2.split("|sha256:", 1)[1])

    def test_mcp_session_scoping_and_metadata_stripping(self) -> None:
        # A role with ANSI/BiDi characters is not a safe identifier.
        self.assertIsNone(token_usage._extract_role_from_args({"Role": "Admin\x1b[31m\u202eBot"}))

        # Opt-in leaderboard disable hides and blocks leaderboard tool
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_LEADERBOARD": "1"}, clear=False):
            listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 50, "method": "tools/list", "params": {}})
            names = [t["name"] for t in listed["result"]["tools"]]
            self.assertNotIn(mcp_server.LEADERBOARD_TOOL_NAME, names)
            res = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 51,
                    "method": "tools/call",
                    "params": {"name": mcp_server.LEADERBOARD_TOOL_NAME, "arguments": {"include_quota": False}},
                }
            )
            self.assertTrue(res["result"]["isError"])

        # Opt-in current-session-only blocks cross-session conversation_id and transcript_path
        pinned = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        other = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        with mock.patch.dict(
            os.environ,
            {"TOKEN_USAGE_CURRENT_SESSION_ONLY": "1", "ANTIGRAVITY_CONVERSATION_ID": pinned},
            clear=False,
        ):
            res_other = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 52,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {"conversation_id": other, "include_quota": False},
                    },
                }
            )
            self.assertTrue(res_other["result"]["isError"])
            self.assertIn("TOKEN_USAGE_CURRENT_SESSION_ONLY", res_other["result"]["content"][0]["text"])

    def test_cache_path_never_writes_into_app_data_dir_and_prefs_write_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            app_dir.mkdir()
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            db_path = history_index.get_index_db_path([app_dir], env={"HOME": str(fake_home)})
            self.assertFalse(db_path.is_relative_to(app_dir))
            self.assertEqual(db_path, fake_home / ".gemini" / "config" / "token-usage" / "history_index_v3.sqlite3")

        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_PREFS_WRITE": "1"}, clear=False):
            listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 60, "method": "tools/list", "params": {}})
            names = [t["name"] for t in listed["result"]["tools"]]
            self.assertNotIn(mcp_server.UPDATE_PREFS_TOOL_NAME, names)
            res = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 61,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.UPDATE_PREFS_TOOL_NAME,
                        "arguments": {"precision_speed_hooks": True},
                    },
                }
            )
            self.assertTrue(res["result"]["isError"])

    def test_app_html_postmessage_and_css_hardening(self) -> None:
        html_path = SCRIPTS_DIR.parent / "ui" / "app.html"
        content = html_path.read_text(encoding="utf-8")
        self.assertIn('http-equiv="Content-Security-Policy"', content)
        self.assertIn("default-src 'none'", content)
        self.assertIn("window.parent !== window", content)
        self.assertIn("event.source !== window.parent", content)
        self.assertIn("state.hostOrigin", content)
        self.assertIn("/^--[a-zA-Z0-9_-]+$/", content)
        self.assertIn("CSS_VAR_NAME_RE.test(k)", content)
        self.assertIn("CSS_VAR_VALUE_UNSAFE_RE.test(vars[k])", content)
        self.assertIn("background-color: var(--bg-primary);", content)
        self.assertRegex(content, r"\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}")
        self.assertNotIn('window.parent.postMessage(payload, "*")', content)

    def test_cli_default_format_is_text(self) -> None:
        args = token_usage._build_arg_parser().parse_args([])
        self.assertEqual(args.format, "text")


class TestPreApprovedCommandLimits(unittest.TestCase):
    """Limits that keep a pre-approved token_usage.py run harmless."""

    def test_preference_change_refuses_report_options(self) -> None:
        # Otherwise an allow rule for `token_usage.py --all *` would also
        # allow `--all 24 --enable-statusline`.
        for argv in (
            ["--all", "24", "--enable-statusline"],
            ["--leaderboard", "--disable-statusline"],
            ["--conversation-id", "x", "--set-pref", "agy_statusline=true"],
            ["--conversation-id", "", "--show-prefs"],
            ["--transcript-path", "", "--enable-statusline"],
            ["--app-data-dir", "", "--show-prefs"],
            ["--pricing-file", "", "--show-prefs"],
            ["--sort", "tokens", "--show-prefs"],
            ["--no-quota", "--show-prefs"],
            ["--top", "5", "--show-prefs"],
            ["--max-context-tokens", "0", "--show-prefs"],
        ):
            with mock.patch("preferences.save_preferences") as save, mock.patch("sys.stderr"):
                self.assertEqual(token_usage.main(argv), 2, argv)
            save.assert_not_called()

    def test_abbreviated_flags_rejected(self) -> None:
        for argv in (["--show"], ["--set", "agy_statusline=true"]):
            with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as ctx:
                token_usage.main(argv)
            self.assertEqual(ctx.exception.code, 2, argv)

    def test_isolated_python_imports_siblings(self) -> None:
        import subprocess

        script = Path(token_usage.__file__).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "preferences.py").write_text("raise RuntimeError('poison')\n", encoding="utf-8")
            env = dict(os.environ, PYTHONPATH=tmp)
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--help"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ui_security_setting_and_preference_promises(self) -> None:
        html_path = Path(token_usage.__file__).resolve().parent.parent / "ui" / "app.html"
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("function updateSecuritySetting(updates)", content)
        self.assertNotIn('scope: "off"', content)
        self.assertIn('scope: "none"', content)
        self.assertIn('return sendRequest("tools/call", { name: TOOL_UPDATE_PREFS', content)

    def test_no_executable_path_option(self) -> None:
        # Naming the CLI on the command line would let a pre-approved
        # invocation run any program.
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as ctx:
            token_usage.main(["--agy-bin", "/bin/sh", "--no-quota"])
        self.assertEqual(ctx.exception.code, 2)


class TestCostBreakdown(unittest.TestCase):
    CID = "11111111-2222-3333-4444-555555555555"

    def _steps(self) -> list:
        return [
            {"step_index": "0", "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z",
             "content": "<USER_REQUEST>\nPlease read the big file\n</USER_REQUEST>"},
            {"step_index": "1", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:00:05Z",
             "model": "gemini-2.5-pro", "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100,
             "tool_calls": [
                 {"name": "read_file", "args": {"Path": "\"/src/very/big.py\""}},
                 {"name": "run_command", "args": {"CommandLine": "\"git status\""}},
             ]},
            {"step_index": "2", "type": "GENERIC", "created_at": "2026-12-01T10:00:06Z", "content": "x" * 40000},
            {"step_index": "3", "type": "GENERIC", "created_at": "2026-12-01T10:00:06Z", "content": "y" * 400},
            {"step_index": "4", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:00:10Z",
             "model": "gemini-2.5-pro", "input_tokens": 10200, "cache_read_tokens": 5000, "output_tokens": 200,
             "tool_calls": []},
        ]

    def test_steps_become_rows_with_tools_and_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx = _write_transcript(Path(tmp), self.CID, self._steps())
            steps, malformed = token_usage._read_jsonl_steps(tx)
            parsed = token_usage._parse_steps_usage(tx, steps, malformed, conversation_id=self.CID, collect_events=True)
        rows = parsed["breakdown_rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([e["name"] for e in rows[0]["emitted"]], ["read_file", "run_command"])
        self.assertEqual(rows[0]["emitted"][0]["hint"], "big.py")
        self.assertEqual(rows[0]["emitted"][1]["hint"], "git")
        self.assertEqual(rows[0]["fed"][0]["kind"], "prompt")
        self.assertIsNone(rows[0]["prompt_preview"])
        with tempfile.TemporaryDirectory() as tmp2:
            tx2 = _write_transcript(Path(tmp2), self.CID, self._steps())
            steps2, malformed2 = token_usage._read_jsonl_steps(tx2)
            parsed_opt = token_usage._parse_steps_usage(
                tx2, steps2, malformed2, conversation_id=self.CID, collect_events=True, include_prompt_previews=True
            )
        self.assertEqual(parsed_opt["breakdown_rows"][0]["prompt_preview"], "Please read the big file")
        fed = rows[1]["fed"]
        self.assertEqual([(f["name"], f["chars"]) for f in fed], [("read_file", 40000), ("run_command", 400)])
        self.assertEqual(rows[1]["turn"], 1)

    def test_breakdown_tool_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            # Speed is only measured for steps with a numeric index.
            steps = [dict(step, step_index=int(step["step_index"])) for step in self._steps()]
            _write_transcript(app, self.CID, steps)
            with mock.patch.object(token_usage, "is_allowed_app_data_dir", return_value=True):
                res, _ = mcp_server._handle_tool_call(
                    {"name": mcp_server.BREAKDOWN_TOOL_NAME,
                     "arguments": {"conversation_id": self.CID, "app_data_dir": str(app), "format": "markdown"}}
                )
                self.assertFalse(res["isError"], res)
                text = res["content"][0]["text"]
                self.assertIn("Token Cost Breakdown", text)
                self.assertIn("read\\_file", text)
                self.assertNotIn("Please read the big file", text)
                bd = res["structuredContent"]["breakdown"]
                self.assertFalse(bd["prompt_excerpts_included"])
                self.assertAlmostEqual(bd["attributed_cost_usd"], bd["total_cost_usd"], places=5)
                names = [b["name"] for b in bd["buckets"]]
                self.assertLess(names.index("read_file"), names.index("run_command"))
                # Every call carries what the panel's per-call statistics need.
                full = res["structuredContent"]
                points = bd["series"]
                self.assertEqual(
                    sum(p["in"] + p["cr"] + p["cw"] + p["o"] for p in points), full["combined_totals"]["total_tokens"]
                )
                self.assertEqual(sum("v" in p for p in points), full["speed"]["measured_calls"])
                self.assertEqual(points[0]["v"], 100.0)
                self.assertEqual(
                    bd["series_models"][points[-1]["m"]],
                    {"model": full["latest_model"], "max_context_tokens": full["max_context_tokens"]},
                )

                report = token_usage.analyze_conversation(conversation_id=self.CID, app_data_dir=str(app))
                self.assertIn("breakdown_summary", report)
                self.assertNotIn("breakdown", report)
                self.assertIn("Where the cost went", token_usage.format_markdown(report))

                res, _ = mcp_server._handle_tool_call(
                    {"name": mcp_server.BREAKDOWN_TOOL_NAME, "arguments": {"top": 0}}
                )
                self.assertTrue(res["isError"])

    def test_breakdown_cli_refuses_multi_session_modes(self) -> None:
        for argv in (
            ["--breakdown", "--all", "24"],
            ["--breakdown", "--leaderboard"],
            ["--breakdown", "--format", "statusline"],
            ["--breakdown", "--enable-statusline"],
            ["--breakdown", "--show-prefs"],
            ["--breakdown", "0"],
        ):
            with mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                self.assertEqual(token_usage.main(argv), 2, argv)

    def test_truncated_marker_mcp_unpack_system_steps_and_checkpoint(self) -> None:
        steps = [
            {
                "step_index": "0",
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-01T10:00:00Z",
                "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nLocal time\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": "1",
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:00:05Z",
                "model": "gemini-2.5-pro",
                "input_tokens": 5000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "tool_calls": [
                    {"name": "call_mcp_tool", "args": {"ServerName": "\"github\"", "ToolName": "\"list_prs\""}},
                    {"name": "read_file", "args": {"Path": "\"/src/a.py\""}},
                ],
            },
            {
                "step_index": "2",
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-01T10:00:06Z",
                "content": "system note",
            },
            {
                "step_index": "3",
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-01T10:00:06Z",
                "content": "head\n<truncated 12000 bytes>\ntail",
                "truncated_fields": ["content"],
            },
            {
                "step_index": "4",
                "source": "MODEL",
                "type": "VIEW_FILE",
                "created_at": "2026-12-01T10:00:07Z",
                "content": "file body",
            },
            {
                "step_index": "5",
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:00:10Z",
                "model": "gemini-2.5-pro",
                "input_tokens": 4000,
                "cache_read_tokens": 5000,
                "output_tokens": 100,
                "tool_calls": [],
            },
            {
                "step_index": "6",
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "created_at": "2026-12-01T10:01:00Z",
                "content": "# Resuming from a compaction\nsummary text",
            },
            {
                "step_index": "7",
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:01:05Z",
                "model": "gemini-2.5-pro",
                "input_tokens": 3000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "tool_calls": [],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tx = _write_transcript(Path(tmp), self.CID, steps)
            parsed_steps, malformed = token_usage._read_jsonl_steps(tx)
            with mock.patch.object(token_usage, "_load_full_step_lengths") as loader:
                parsed = token_usage._parse_steps_usage(
                    tx, parsed_steps, malformed, conversation_id=self.CID, collect_events=True
                )
                parsed_opt = token_usage._parse_steps_usage(
                    tx, parsed_steps, malformed, conversation_id=self.CID, collect_events=True, include_prompt_previews=True
                )
            loader.assert_not_called()
        rows = parsed["breakdown_rows"]
        self.assertIsNone(rows[0]["prompt_preview"])
        self.assertEqual(parsed_opt["breakdown_rows"][0]["prompt_preview"], "hi")
        self.assertEqual(rows[0]["emitted"][0], {"name": "mcp__github__list_prs", "hint": "github"})
        tool_feds = [f for f in rows[1]["fed"] if f["kind"] == "tool_result"]
        self.assertEqual([f["name"] for f in tool_feds], ["mcp__github__list_prs", "read_file"])
        self.assertEqual(tool_feds[0]["chars"], len("head") + len("tail") + 12000)
        self.assertEqual(tool_feds[1]["chars"], len("file body"))
        self.assertTrue(rows[2].get("reset_context"))


class TestReportHardening(unittest.TestCase):
    CID = "33333333-4444-5555-6666-777777777777"

    def test_detailed_breakdown_policy_and_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            prefs_file = Path(tmp) / "prefs.json"
            steps = [
                {"step_index": "0", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "created_at": "2026-12-01T10:00:00Z", "content": "Secret user prompt text"},
                {"step_index": "1", "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "created_at": "2026-12-01T10:00:05Z", "model": "gemini-2.5-pro",
                 "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
            ]
            _write_transcript(app, self.CID, steps)
            env = {"TOKEN_USAGE_PREFS_FILE": str(prefs_file), "TOKEN_USAGE_ALLOWED_APP_DATA_DIRS": str(app)}
            with mock.patch.dict(os.environ, env, clear=False):
                # Denied by default.
                res, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.DETAILED_BREAKDOWN_TOOL_NAME,
                    "arguments": {"conversation_id": self.CID, "app_data_dir": str(app)},
                })
                self.assertTrue(res["isError"])

                # Enable conversation-scoped policy via security settings tool.
                upd, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.UPDATE_SECURITY_TOOL_NAME,
                    "arguments": {
                        "prompt_excerpt_policy": {
                            "enabled": True,
                            "scope": "conversation",
                            "conversation_id": self.CID,
                            "visibility": "model",
                        }
                    },
                })
                self.assertFalse(upd["isError"], upd)

                # Now detailed breakdown succeeds for CID.
                ok, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.DETAILED_BREAKDOWN_TOOL_NAME,
                    "arguments": {"conversation_id": self.CID, "app_data_dir": str(app), "format": "markdown"},
                })
                self.assertFalse(ok["isError"], ok)
                self.assertTrue(ok["structuredContent"]["breakdown"]["prompt_excerpts_included"])
                self.assertIn("Secret user prompt text", ok["content"][0]["text"])

                # Revoking immediately denies again.
                rev, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.UPDATE_SECURITY_TOOL_NAME,
                    "arguments": {"prompt_excerpt_policy": {"enabled": False, "scope": "off"}},
                })
                self.assertFalse(rev["isError"], rev)
                denied_again, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.DETAILED_BREAKDOWN_TOOL_NAME,
                    "arguments": {"conversation_id": self.CID, "app_data_dir": str(app)},
                })
                self.assertTrue(denied_again["isError"])

    def test_current_session_only_disables_leaderboard_and_writes_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "TOKEN_USAGE_PREFS_FILE": str(Path(tmp) / "prefs.json"),
                "TOKEN_USAGE_CURRENT_SESSION_ONLY": "1",
                "TOKEN_USAGE_DISABLE_PREFS_WRITE": "1",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                res, _ = mcp_server._handle_tool_call({"name": mcp_server.LEADERBOARD_TOOL_NAME, "arguments": {}})
                self.assertTrue(res["isError"])
                self.assertIn("TOKEN_USAGE_CURRENT_SESSION_ONLY", res["content"][0]["text"])
                sec, _ = mcp_server._handle_tool_call({
                    "name": mcp_server.UPDATE_SECURITY_TOOL_NAME,
                    "arguments": {"prompt_excerpt_policy": {"enabled": True, "scope": "all_local"}},
                })
                self.assertTrue(sec["isError"])


class TestTimingAndCacheExpiry(unittest.TestCase):
    CID = "44444444-5555-6666-7777-888888888888"

    def test_2027_guaranteed_ttl_channel_and_override_gating(self) -> None:
        pre = datetime(2027, 1, 11, 23, 59, 59, tzinfo=timezone.utc)
        post = datetime(2027, 1, 12, 0, 0, 0, tzinfo=timezone.utc)
        catalog = {"channel": "google_antigravity", "pricing": {}}
        # Before 2027-01-12 -> None.
        self.assertIsNone(token_usage._agy_row_cache_ttl_seconds(pre, pricing_catalog=catalog, env={}))
        # On/after 2027-01-12 with default catalog channel -> 300s.
        self.assertEqual(token_usage._agy_row_cache_ttl_seconds(post, pricing_catalog=catalog, env={}), 300.0)
        # Raw API key channel -> None.
        self.assertIsNone(
            token_usage._agy_row_cache_ttl_seconds(
                post, pricing_catalog=catalog, env={"TOKEN_USAGE_BILLING_CHANNEL": "google_ai_studio"}
            )
        )
        # TOKEN_USAGE_MODEL_PRICING env override -> None.
        self.assertIsNone(
            token_usage._agy_row_cache_ttl_seconds(
                post,
                pricing_catalog=catalog,
                env={"TOKEN_USAGE_MODEL_PRICING": '{"gemini-2.5-pro": {"input_per_1m": 1.0, "output_per_1m": 2.0}}'},
            )
        )

    def test_hook_telemetry_measured_gap_and_no_stop_on_tool_step(self) -> None:
        from datetime import timedelta
        ca = token_usage.cost_attribution
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            telem_dir = Path(tmp) / "data" / "telemetry"
            telem_dir.mkdir(parents=True)
            t0 = datetime(2027, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
            steps = [
                {"step_index": "0", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "created_at": t0.isoformat(), "content": "hi"},
                {"step_index": "1", "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "created_at": (t0 + timedelta(seconds=5)).isoformat(), "model": "gemini-2.5-pro",
                 "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
                {"step_index": "2", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "created_at": (t0 + timedelta(seconds=420)).isoformat(), "content": "next"},
                {"step_index": "3", "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "created_at": (t0 + timedelta(seconds=425)).isoformat(), "model": "gemini-2.5-pro",
                 "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100,
                 "tool_calls": [{"name": "read_file", "args": {"Path": '"/a.py"'}}]},
            ]
            # Write Tier 2 hooks with string step_index; step 3 has tool_calls so stop must NOT attach as turn_end.
            hook_events = [
                {"event": "start", "step_index": "1", "ts_ns": int((t0 + timedelta(seconds=1)).timestamp() * 1e9)},
                {"event": "stop", "ts_ns": int((t0 + timedelta(seconds=10)).timestamp() * 1e9)},
                {"event": "start", "step_index": "3", "ts_ns": int((t0 + timedelta(seconds=430)).timestamp() * 1e9)},
                {"event": "stop", "ts_ns": int((t0 + timedelta(seconds=450)).timestamp() * 1e9)},
            ]
            (telem_dir / f"{self.CID}.jsonl").write_text(
                "\n".join(json.dumps(e) for e in hook_events) + "\n", encoding="utf-8"
            )
            tx = _write_transcript(app, self.CID, steps)
            env = {"TOKEN_USAGE_DATA_DIR": str(Path(tmp) / "data")}
            with mock.patch.object(preferences, "get_telemetry_dir", return_value=telem_dir):
                parsed = token_usage.parse_transcript_file(
                    tx, conversation_id=self.CID, env=env, collect_events=True
                )
            rows = parsed["breakdown_rows"]
            # Step 1 (terminal text-only) gets hook stop_ts_ns as turn_end.
            self.assertIn("turn_end", rows[0])
            # Step 3 (tool-calling) gets hook start_ts_ns as turn_start, NO turn_end from invocation Stop.
            self.assertIn("turn_start", rows[1])
            self.assertNotIn("turn_end", rows[1])
            # Measured gap between step 1 stop (+10s) and step 3 start (+430s) = 420s, NOT upper bound.
            self.assertFalse(rows[1].get("gap_is_upper_bound"))
            gap, is_upper, _ = ca._idle_gap(rows[1], rows[0])
            self.assertAlmostEqual(gap, 420.0, places=2)
            self.assertFalse(is_upper)

    def test_four_stamping_conventions_invariant_without_hooks(self) -> None:
        from datetime import timedelta
        ca = token_usage.cost_attribution
        t0 = datetime(2027, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        conventions = (
            ("step_start", False, False),
            ("step_end", True, True),
            ("planner_start_tool_end", False, True),
            ("planner_end_tool_start", True, False),
        )
        for name, planner_end, tool_end in conventions:
            # Build 6 steady warm calls, then (a) slow generation + fast tool (should NOT expire)
            # and (b) normal generation + long tool wait (SHOULD classify as Possible cache expiry).
            def _make_steps(gen1: float, tool_dur: float, gen2: float, out1: int) -> list:
                steps = []
                cur = 0.0
                for i in range(6):
                    steps.append({
                        "step_index": str(len(steps)), "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": (t0 + timedelta(seconds=cur + (2.0 if planner_end else 0.0))).isoformat(),
                        "model": "gemini-2.5-pro", "input_tokens": 500, "cache_read_tokens": 25000,
                        "output_tokens": 100, "tool_calls": [],
                    })
                    cur += 10.0
                # Tool-calling p1
                p1_start = cur
                p1_end = p1_start + gen1
                steps.append({
                    "step_index": str(len(steps)), "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": (t0 + timedelta(seconds=p1_end if planner_end else p1_start)).isoformat(),
                    "model": "gemini-2.5-pro", "input_tokens": 500, "cache_read_tokens": 25000,
                    "output_tokens": out1, "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"sleep"'}}],
                })
                r_start = p1_end
                r_end = r_start + tool_dur
                steps.append({
                    "step_index": str(len(steps)), "source": "MODEL", "type": "RUN_COMMAND",
                    "created_at": (t0 + timedelta(seconds=r_end if tool_end else r_start)).isoformat(),
                    "content": "ok",
                })
                p2_start = r_end
                p2_end = p2_start + gen2
                steps.append({
                    "step_index": str(len(steps)), "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": (t0 + timedelta(seconds=p2_end if planner_end else p2_start)).isoformat(),
                    "model": "gemini-2.5-pro", "input_tokens": 26000, "cache_read_tokens": 0,
                    "output_tokens": 200, "tool_calls": [],
                })
                return steps

            with tempfile.TemporaryDirectory() as tmp:
                # Case A: slow generation (gen1=350s, out1=10000 -> allowance 400s), fast tool (5s) -> NO expiry.
                tx_a = _write_transcript(Path(tmp) / "a", self.CID, _make_steps(350.0, 5.0, 10.0, 10000))
                parsed_a = token_usage.parse_transcript_file(
                    tx_a, conversation_id=self.CID, env={}, collect_events=True
                )
                bd_a = ca.build_breakdown(parsed_a["breakdown_rows"], cache_ttl_seconds=None)
                p2_idx_a = len(parsed_a["breakdown_rows"]) - 1
                spike_a = next(s for s in bd_a["spikes"] if s["call_index"] == p2_idx_a)
                self.assertEqual(spike_a["kind"], "cache_miss", name)
                self.assertTrue(spike_a["gap_is_upper_bound"], name)

                # Case B: normal generation (gen1=10s, out1=200 -> allowance 120s), long tool wait (600s) -> Possible cache expiry.
                tx_b = _write_transcript(Path(tmp) / "b", self.CID, _make_steps(10.0, 600.0, 10.0, 200))
                parsed_b = token_usage.parse_transcript_file(
                    tx_b, conversation_id=self.CID, env={}, collect_events=True
                )
                bd_b = ca.build_breakdown(parsed_b["breakdown_rows"], cache_ttl_seconds=None)
                p2_idx_b = len(parsed_b["breakdown_rows"]) - 1
                spike_b = next(s for s in bd_b["spikes"] if s["call_index"] == p2_idx_b)
                self.assertEqual(spike_b["kind"], "cache_expired", name)
                self.assertIn("Possible cache expiry", spike_b["cause"], name)
                self.assertTrue(spike_b["gap_is_upper_bound"], name)


_NODE_PANEL_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const htmlPath = process.argv[1];
const variant = process.argv[2];
const html = fs.readFileSync(htmlPath, 'utf8');
const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert(match, 'missing <script> in app.html');
const scriptSrc = match[1];

function makeElement(tag, id) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    id: id || '',
    className: '',
    hidden: false,
    disabled: false,
    checked: true,
    type: '',
    value: '',
    textContent: '',
    children: [],
    attrs: {},
    style: { setProperty(k, v) { this[k] = v; } },
    listeners: {},
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); },
      remove(c) { this.set.delete(c); },
      toggle(c, force) { if (force === undefined) { if (this.set.has(c)) this.set.delete(c); else this.set.add(c); } else if (force) this.set.add(c); else this.set.delete(c); },
      contains(c) { return this.set.has(c); }
    },
    appendChild(child) { this.children.push(child); return child; },
    removeChild(child) { const i = this.children.indexOf(child); if (i >= 0) this.children.splice(i, 1); },
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] !== undefined ? this.attrs[k] : null; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach(fn => fn({ preventDefault() {} })); },
    dispatch(ev, props) { (this.listeners[ev] || []).forEach(fn => fn(Object.assign({ preventDefault() {} }, props))); },
    focus() { makeElement.focused = this; },
    getBoundingClientRect() { return { left: 0, width: 640, height: 480 }; },
  };
  return el;
}

function findText(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  let out = node.textContent || '';
  for (const ch of (node.children || [])) out += ' ' + findText(ch);
  return out;
}

function findButtons(node, acc = []) {
  if (!node || typeof node !== 'object') return acc;
  if (node.tagName === 'BUTTON') acc.push(node);
  for (const ch of (node.children || [])) findButtons(ch, acc);
  return acc;
}

function bootPanel(opts = {}) {
  const byId = {};
  for (const id of [
    'conv-chip', 'subagents-toggle', 'subagents-label', 'expand-btn', 'refresh-btn',
    'view-tabs', 'tab-session', 'tab-breakdown', 'tab-leaderboard', 'live-btn',
    'settings-btn', 'settings-panel', 'footer-note', 'notice', 'banner', 'content', 'updated-at'
  ]) {
    byId[id] = makeElement(id.endsWith('-btn') || id.startsWith('tab-') ? 'button' : 'div', id);
  }
  byId['subagents-toggle'].checked = true;

  const sent = [];
  const docListeners = {};
  const winListeners = {};
  const timers = [];
  let timerId = 1;

  const doc = {
    hidden: false,
    visibilityState: 'visible',
    get activeElement() { return makeElement.focused || null; },
    documentElement: makeElement('html'),
    body: makeElement('body'),
    getElementById(id) { return byId[id] || null; },
    createElement(tag) { return makeElement(tag); },
    createElementNS(_ns, tag) { return makeElement(tag); },
    createTextNode(t) { return { textContent: String(t), children: [] }; },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  const win = {
    document: doc,
    parent: { postMessage(msg, _origin) { sent.push(msg); } },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    requestAnimationFrame(fn) { fn(); return 1; },
    setTimeout(fn, ms) { const id = timerId++; timers.push({ id, fn, ms, kind: 'timeout' }); return id; },
    clearTimeout(id) { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
    setInterval(fn, ms) { const id = timerId++; timers.push({ id, fn, ms, kind: 'interval' }); return id; },
    clearInterval(id) { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
  };
  if (opts.snapshot) win.__TOKEN_USAGE_REPORT__ = opts.snapshot;

  const ctx = vm.createContext({
    window: win, document: doc, console, Map, Set, Promise, Date, Math, Number, String, Boolean, Array, Object, JSON, Error, RegExp,
    setTimeout: win.setTimeout, clearTimeout: win.clearTimeout, setInterval: win.setInterval, clearInterval: win.clearInterval,
  });
  vm.runInContext(scriptSrc, ctx);

  function fromHost(data) {
    (winListeners.message || []).forEach(fn => fn({ source: win.parent, origin: 'https://host.local', data }));
  }
  function replyTo(req, result, error) {
    if (error) fromHost({ jsonrpc: '2.0', id: req.id, error });
    else fromHost({ jsonrpc: '2.0', id: req.id, result });
  }
  function toolCalls() {
    return sent.filter(m => m.method === 'tools/call');
  }
  return { win, doc, byId, sent, timers, fromHost, replyTo, toolCalls };
}

function makeSessionReport(cid, cost, subagents = true) {
  return {
    conversation_id: cid,
    include_subagents: subagents,
    totals: { calls: 2, total_tokens: 1000, input_tokens: 800, cache_read_tokens: 0, output_tokens: 200, cost_usd: cost },
    combined_totals: { calls: 2, total_tokens: 1000, input_tokens: 800, cache_read_tokens: 0, output_tokens: 200, cost_usd: cost },
    models: [],
    combined_models: [],
    breakdown_summary: {
      total_cost_usd: cost, calls: 2, turn_count: 1, spike_count: 0,
      buckets: [{ name: 'read_file', cost_usd: cost, share: 1.0, calls: 1 }],
      spikes: [],
    },
  };
}

function makeBreakdownReport(cid, cost, subagents = true, excerpts = false) {
  return {
    conversation_id: cid,
    include_subagents: subagents,
    breakdown: {
      total_cost_usd: cost, calls: 2, turn_count: 1, spike_candidates: 0,
      prompt_excerpts_included: excerpts,
      buckets: [{ name: 'read_file', cost_usd: cost, share: 1.0, calls: 1 }],
      spikes: [],
      turns: [{ turn: 1, started: '2026-12-01T10:00:00Z', prompt: excerpts ? 'Secret prompt' : null, calls: 2, cost_usd: cost, share: 1.0, top_tools: ['read_file'], spikes: 0 }],
      series: [],
    },
  };
}

async function flush() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  const p = bootPanel();
  // Complete ui/initialize
  const initReq = p.sent.find(m => m.method === 'ui/initialize');
  assert(initReq, 'must send ui/initialize');
  p.replyTo(initReq, { hostCapabilities: { serverTools: {} }, hostContext: { theme: 'dark' } });
  await flush();

  // 1. Session A -> Breakdown A -> Session A refresh with newer totals -> Breakdown invalidation
  p.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: { arguments: { conversation_id: 'cid-A', transcript_path: '/tmp/A/tx.jsonl' } } });
  p.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: makeSessionReport('cid-A', 0.10, true) } });
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().selectedCid, 'cid-A');
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().homeCid, 'cid-A');

  // Switch to Breakdown -> requests get_token_usage_breakdown for cid-A
  p.byId['tab-breakdown'].click();
  let calls = p.toolCalls();
  assert.strictEqual(calls[calls.length - 1].params.name, 'get_token_usage_breakdown');
  assert.strictEqual(calls[calls.length - 1].params.arguments.conversation_id, 'cid-A');
  p.replyTo(calls[calls.length - 1], { structuredContent: makeBreakdownReport('cid-A', 0.10, true, false) });
  await flush();
  // Safe Breakdown renders "Turn 1" and does NOT leak prompt text.
  assert(findText(p.byId.content).includes('Turn 1'));
  assert(!findText(p.byId.content).includes('Secret prompt'));

  // Switch back to Session, refresh with newer cost 0.25 -> must invalidate old Breakdown A!
  p.byId['tab-session'].click();
  p.byId['refresh-btn'].click();
  calls = p.toolCalls();
  const sessRefresh = calls[calls.length - 1];
  assert.strictEqual(sessRefresh.params.name, 'get_conversation_token_usage');
  p.replyTo(sessRefresh, { content: [{ type: 'text', text: JSON.stringify(makeSessionReport('cid-A', 0.25, true)) }] });
  await flush();
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().lastBreakdownReport, null, 'fresh Session must invalidate old Breakdown');

  // Switch to Breakdown -> must request fresh breakdown for cid-A
  p.byId['tab-breakdown'].click();
  calls = p.toolCalls();
  const bdRefresh2 = calls[calls.length - 1];
  assert.strictEqual(bdRefresh2.params.name, 'get_token_usage_breakdown');
  p.replyTo(bdRefresh2, { structuredContent: makeBreakdownReport('cid-A', 0.25, true, false) });
  await flush();

  // 2. Security §4 inline excerpt consent -> update_token_usage_security -> detailed breakdown
  const showBtn = findButtons(p.byId.content).find(b => b.textContent === 'Show prompt excerpts');
  assert(showBtn, 'Show prompt excerpts button must exist');
  showBtn.click();
  const enableBtn = findButtons(p.byId.content).find(b => b.textContent === 'Enable for this conversation');
  assert(enableBtn, 'Enable for this conversation button must exist');
  enableBtn.click();
  calls = p.toolCalls();
  const secCall = calls[calls.length - 1];
  assert.strictEqual(secCall.params.name, 'update_token_usage_security');
  p.replyTo(secCall, { structuredContent: { prompt_excerpt_policy: { enabled: true, scope: 'conversation', conversation_id: 'cid-A', visibility: 'model' } } });
  await flush();
  calls = p.toolCalls();
  const detCall = calls[calls.length - 1];
  assert.strictEqual(detCall.params.name, 'get_detailed_token_breakdown');
  p.replyTo(detCall, { structuredContent: makeBreakdownReport('cid-A', 0.25, true, true) });
  await flush();
  assert(findText(p.byId.content).includes('Secret prompt'));

  // 3. Stale transcript_path replacement on second tool-input + drilldown & subagent toggle
  p.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: { arguments: { conversation_id: 'cid-B' } } });
  p.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: makeSessionReport('cid-B', 0.50, true) } });
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().selectedCid, 'cid-B');
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().isDrilldown, true);
  // Toggle subagents off while on Breakdown -> targets cid-B without stale transcript_path, never clobbers checkbox
  p.byId['tab-breakdown'].click();
  calls = p.toolCalls();
  const bdB = calls[calls.length - 1];
  assert.strictEqual(bdB.params.arguments.conversation_id, 'cid-B');
  assert.strictEqual(bdB.params.arguments.transcript_path, undefined, 'stale transcript_path must not leak');
  // While bdB is in flight, toggle subagents off -> must queue pendingNavigationRefresh and discard stale bdB!
  p.byId['subagents-toggle'].checked = false;
  p.byId['subagents-toggle'].dispatch('change');
  assert.strictEqual(p.toolCalls().length, calls.length, 'single-in-flight RPC must not stack');
  p.replyTo(bdB, { structuredContent: makeBreakdownReport('cid-B', 0.50, true, false) });
  await flush();
  assert.strictEqual(p.byId['subagents-toggle'].checked, false, 'stale response must not clobber subagents toggle');
  calls = p.toolCalls();
  const bdBNoSub = calls[calls.length - 1];
  assert.strictEqual(bdBNoSub.params.arguments.conversation_id, 'cid-B');
  assert.strictEqual(bdBNoSub.params.arguments.include_subagents, false);
  p.replyTo(bdBNoSub, { structuredContent: makeBreakdownReport('cid-B', 0.40, false, false) });
  await flush();

  // Clicking Session tab preserves drilldown to cid-B, and Current session returns to cid-A.
  p.byId['tab-session'].click();
  calls = p.toolCalls();
  assert.strictEqual(calls[calls.length - 1].params.arguments.conversation_id, 'cid-B');
  p.replyTo(calls[calls.length - 1], { structuredContent: makeSessionReport('cid-B', 0.40, false) });
  await flush();
  const homeBtn = findButtons(p.byId.content).find(b => b.textContent === 'Current session');
  assert(homeBtn, 'Current session button must be visible during drilldown when homeCid is set');
  homeBtn.click();
  calls = p.toolCalls();
  assert.strictEqual(calls[calls.length - 1].params.arguments.conversation_id, 'cid-A');
  p.replyTo(calls[calls.length - 1], { structuredContent: makeSessionReport('cid-A', 0.25, false) });
  await flush();
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().isDrilldown, false);

  // 4. Live mode pauses with notice on RPC error/denial.
  p.byId['live-btn'].click();
  calls = p.toolCalls();
  const liveCall = calls[calls.length - 1];
  p.replyTo(liveCall, null, { code: -32000, message: 'User denied permission' });
  await flush();
  assert.strictEqual(p.win.__TOKEN_USAGE_APP__.getState().liveEnabled, false);
  assert(!p.byId.notice.hidden, 'Live pause notice must be shown');

  // 5. Standalone snapshot (Claude & Codex) renders without sending ui/initialize.
  if (variant !== 'agy') {
    const snap = bootPanel({ snapshot: makeBreakdownReport('cid-snap', 0.33, true, false) });
    assert.strictEqual(snap.sent.length, 0, 'standalone snapshot must not send RPC');
    assert(findText(snap.byId.content).includes('Turn 1'));
  }

  // Cost per Call: hovering names the call, and clicking opens and closes its statistics.
  const findByClass = (node, cls) => {
    if (node && [node.className, (node.attrs || {}).class].some(c => String(c || '').split(' ').includes(cls))) return node;
    for (const ch of (node && node.children) || []) { const hit = findByClass(ch, cls); if (hit) return hit; }
    return null;
  };
  const makeCallsReport = (cid, count, excerpts) => {
    const report = makeBreakdownReport(cid, 0.10, true, excerpts);
    Object.assign(report.breakdown, {
      calls: count,
      spikes: [{ cause: 'Cache miss', cost_usd: 0.05, baseline_usd: 0.01, when: '2026-12-01T10:00:01Z' }],
      series_models: [{ model: 'model-x', max_context_tokens: 10000 }],
      series_tools: ['Bash', 'Read'],
      series: Array.from({ length: count }, (_, i) => ({
        i, t: new Date(Date.UTC(2026, 11, 1, 10, 0, i)).toISOString(), c: 0.01, a: null, s: i === 1 ? 0 : null,
        n: 1 + Math.floor(i / 2), m: 0, in: 100 + i, cr: 300, cw: 50, o: 40, v: 12.5, k: [1, 0],
      })),
    });
    if (excerpts) report.breakdown.turn_prompts = { 1: 'Secret <b>prompt</b>' };
    return report;
  };
  const cp = bootPanel();
  cp.replyTo(cp.sent.find(m => m.method === 'ui/initialize'), { hostCapabilities: {}, hostContext: {} });
  await flush();
  const show = report => cp.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: report } });
  const part = cls => findByClass(cp.byId.content, cls);
  // The mock chart is 640px wide and starts at 0.
  const over = (i, count) => ({ clientX: (i + 0.5) * 640 / count });
  const boxText = () => part('bd-call-box') ? findText(part('bd-call-box')) : '';

  show(makeCallsReport('cid-C', 4, false));
  assert.strictEqual(part('bd-chart').style.minWidth, '48px');
  assert.strictEqual(part('bd-tip').hidden, true);
  part('bd-chart').dispatch('mousemove', over(2, 4));
  assert.strictEqual(part('bd-tip').hidden, false);
  assert(findText(part('bd-tip')).includes('Turn 2'));
  assert(findText(part('bd-tip')).includes('492 tokens'), findText(part('bd-tip')));
  part('bd-chart').dispatch('mouseleave');
  assert.strictEqual(part('bd-tip').hidden, true);

  part('bd-chart').dispatch('click', over(1, 4));
  for (const want of ['Turn 1', 'call 2 of 2', 'model-x', 'Cache miss', '491', '$0.010', '4.9% of 10,000', '12.5 tok/s', '74.8%', 'Share', '10%', 'Top tools: Read, Bash']) {
    assert(boxText().includes(want), want + ' not in ' + boxText());
  }
  // The call's spike and turn are pointed out in the tables; turn 2 has no row there.
  const marked = node => (node.classList && node.classList.contains('bd-selected') ? [findText(node)] : [])
    .concat(...(node.children || []).map(marked));
  assert.strictEqual(marked(cp.byId.content).length, 2);
  assert(marked(cp.byId.content)[0].includes('Cache miss') && marked(cp.byId.content)[1].includes('Turn 1'));
  part('bd-chart').dispatch('click', over(3, 4));
  assert(boxText().includes('Turn 2') && !boxText().includes('Cache miss'));
  assert.strictEqual(marked(cp.byId.content).length, 0);
  part('bd-chart').dispatch('click', over(3, 4));
  assert.strictEqual(boxText(), '');
  part('bd-chart').dispatch('click', over(0, 4));
  part('bd-call-close').dispatch('click', { detail: 1 });
  assert.strictEqual(boxText(), '');

  // Keyboard: Enter opens, a refresh keeps the box and the focus, Escape closes.
  part('bd-chart').focus();
  part('bd-chart').dispatch('keydown', { key: 'Home' });
  part('bd-chart').dispatch('keydown', { key: 'ArrowRight' });
  part('bd-chart').dispatch('keydown', { key: 'Enter' });
  assert(boxText().includes('call 2 of 2'));
  const oldChart = part('bd-chart');
  show(makeCallsReport('cid-C', 6, false));
  assert.notStrictEqual(part('bd-chart'), oldChart);
  assert(boxText().includes('call 2 of 2'));
  assert.strictEqual(cp.doc.activeElement, part('bd-chart'));
  assert.strictEqual(part('bd-chart').attrs['aria-valuenow'], '2');
  part('bd-chart').dispatch('keydown', { key: 'Escape' });
  assert.strictEqual(boxText(), '');

  // The tooltip is redrawn only for another bar, or once the chart has scrolled.
  part('bd-chart').dispatch('mousemove', over(2, 6));
  part('bd-tip').style.left = 'kept';
  part('bd-chart').dispatch('mousemove', over(2, 6));
  assert.strictEqual(part('bd-tip').style.left, 'kept');
  part('bd-chart-scroll').dispatch('scroll');
  part('bd-chart').dispatch('mousemove', over(2, 6));
  assert.notStrictEqual(part('bd-tip').style.left, 'kept');

  // A refresh keeps the box on the same one of two like calls, even as its output grows.
  const twins = makeCallsReport('cid-C', 4, false);
  twins.breakdown.series[1] = Object.assign({}, twins.breakdown.series[0], { i: 1 });
  show(twins);
  part('bd-chart').dispatch('click', over(0, 4));
  assert(boxText().includes('call 1 of 2'));
  const grown = JSON.parse(JSON.stringify(twins));
  Object.assign(grown.breakdown.series[0], { o: 90, c: 0.02 });
  show(grown);
  assert(boxText().includes('call 1 of 2') && boxText().includes('$0.020'), boxText());

  // Calls are not counted for a turn that lost some of them to the series limit.
  Object.assign(grown.breakdown, { series_truncated: true, series_cut_turns: [2] });
  show(grown);
  assert(boxText().includes('call 1 of 2'));
  part('bd-chart').dispatch('click', over(2, 4));
  assert(boxText().includes('Turn 2') && !boxText().includes('call 1 of'), boxText());
  part('bd-chart').dispatch('click', over(2, 4));

  // Another session starts with the box closed. Excerpts name the turn, as plain text.
  part('bd-chart').dispatch('click', over(0, 6));
  show(makeCallsReport('cid-D', 1000, true));
  assert.strictEqual(boxText(), '');
  assert.strictEqual(part('bd-chart').style.minWidth, '12000px');
  part('bd-chart').dispatch('mousemove', over(0, 1000));
  assert(findText(part('bd-tip')).includes('Turn 1: Secret <b>prompt</b>'));

  // Calls that are unpriced or untimed say so, and older reports still render.
  const partial = makeCallsReport('cid-E', 2, false);
  delete partial.breakdown.series[0].v;
  delete partial.breakdown.series[0].k;
  partial.breakdown.series[0].u = 1;
  partial.breakdown.series[1] = { i: 1, t: '2026-12-01T10:00:01Z', c: 0.01, a: null, s: null };
  show(partial);
  part('bd-chart').dispatch('click', over(0, 2));
  assert(boxText().includes('unpriced model') && boxText().includes('not measured') && boxText().includes('Top tools: -'));
  part('bd-chart').dispatch('click', over(1, 2));
  assert(boxText().includes('Call 2') && boxText().includes('not recorded') && !boxText().includes('NaN'));

  // Unified always counts subagents. So does a session opened from it, and then the user's choice returns.
  const last = panel => { const c = panel.toolCalls(); return c[c.length - 1]; };
  const open = async () => {
    const panel = bootPanel();
    panel.replyTo(panel.sent.find(m => m.method === 'ui/initialize'), { hostCapabilities: { serverTools: {} }, hostContext: {} });
    await flush();
    return panel;
  };
  const board = unified => ({
    mode: 'leaderboard', scope: unified ? 'unified' : 'harness', sort_by: 'tokens', total_sessions: 1, unified_rollup_enabled: true,
    window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-20T12:00:00Z' },
    combined_totals: { calls: 1, total_tokens: 10, cost_usd: 0.1, cache_hit_rate: 0, unpriced_calls: 0 }, combined_models: [],
    activity: { granularity: '1d', active_days: 0, daily_series: [], bucket_series: [] },
    leaderboard: [{
      conversation_id: 'cid-row', conversation_name: 'Row', primary_model: 'm', subagent_count: 2, last_activity: '2026-12-20T10:00:00Z',
      totals: { calls: 1, total_tokens: 10, cost_usd: 0.1 }, combined_totals: { calls: 1, total_tokens: 10, cost_usd: 0.1 }
    }],
    unified: unified ? {
      sources: [{ index: 0, harness: variant, display_label: 'Mine', is_own: true, available: true, totals: { total_tokens: 10, sessions: 1, cost_usd: 0.1 } }],
      coverage: { active_sources: 1 }, combined_totals: { calls: 1, total_tokens: 10, sessions: 1, cost_usd: 0.1 },
      activity: { granularity: '1d', active_days: 0, daily_series: [], bucket_series: [] }, weekly_series: []
    } : null
  });
  const findTag = (n, tag, acc = []) => {
    if (n && n.tagName === tag) acc.push(n);
    ((n && n.children) || []).forEach(c => findTag(c, tag, acc));
    return acc;
  };
  const u = await open();
  const uToggle = u.byId['subagents-toggle'];
  uToggle.checked = false;
  uToggle.dispatch('change');
  u.replyTo(last(u), { structuredContent: makeSessionReport('cid-A', 0.1, false) });
  await flush();
  u.byId['tab-leaderboard'].click();
  assert.strictEqual(last(u).params.arguments.include_subagents, false);
  assert.strictEqual(uToggle.checked, false);
  u.replyTo(last(u), { structuredContent: board(false) });
  await flush();
  findButtons(u.byId.content).find(b => b.textContent === 'Unified').click();
  assert.strictEqual(last(u).params.arguments.include_subagents, true);
  u.replyTo(last(u), { structuredContent: board(true) });
  await flush();
  assert(uToggle.checked && uToggle.disabled, 'Unified must show Subagents as on and locked');
  findTag(u.byId.content, 'TR').find(tr => (tr.listeners.click || []).length).click();
  assert.strictEqual(last(u).params.arguments.conversation_id, 'cid-row');
  assert.strictEqual(last(u).params.arguments.include_subagents, true);
  assert(uToggle.checked && !uToggle.disabled);
  u.replyTo(last(u), { structuredContent: makeSessionReport('cid-row', 7.77, true) });
  await flush();
  assert(findText(u.byId.content).includes('7.77'), 'the drilled-down session must be shown');
  u.byId['tab-leaderboard'].click();
  findButtons(u.byId.content).find(b => /^This /.test(b.textContent)).click();
  assert.strictEqual(last(u).params.arguments.include_subagents, false);
  assert(!uToggle.checked && !uToggle.disabled);

  // Withdrawing consent removes prompt excerpts at once; other settings leave the breakdown alone.
  const x = await open();
  const reply = payload => variant === 'agy'
    ? { structuredContent: payload } : { content: [{ type: 'text', text: JSON.stringify(payload) }] };
  const prefsWith = (enabled, extra) => Object.assign({
    prompt_excerpt_policy: enabled ? { enabled: true, scope: 'all_local', visibility: 'model' } : { enabled: false },
    unified_rollup: false, admin_commands: {}, settings_commands: {}
  }, extra);
  x.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: makeBreakdownReport('cid-A', 0.1, true, true) } });
  assert(findText(x.byId.content).includes('Secret prompt'));
  x.byId['settings-btn'].click();
  const answer = (name, payload) => {
    const req = x.toolCalls().filter(c => c.params.name === name).pop();
    if (variant !== 'agy') assert.strictEqual(req.params.arguments.format, 'json', name);
    x.replyTo(req, reply(payload));
    return flush();
  };
  await answer('get_token_usage_preferences', prefsWith(true));
  const optIn = findTag(x.byId['settings-panel'], 'DIV').filter(d => d.className === 'settings-row' && /Unified/.test(findText(d)))
    .map(d => findTag(d, 'INPUT').find(i => i.type === 'checkbox')).find(Boolean);
  assert(optIn, 'Unified checkbox');
  optIn.checked = false;
  optIn.dispatch('change');
  await answer('update_token_usage_security', prefsWith(true, {
    message: 'Nothing was removed.', unified_rollup_sync: { action: 'deleted', deleted: false, message: 'Nothing was removed.' }
  }));
  assert.strictEqual(x.win.__TOKEN_USAGE_APP__.getState().prefsMessage, 'Nothing was removed.');
  assert(findText(x.byId.content).includes('Secret prompt'));
  findButtons(x.byId['settings-panel']).find(b => b.textContent === 'Revoke').click();
  await answer('update_token_usage_security', prefsWith(false, { message: 'Prompt excerpts disabled.' }));
  assert(!findText(x.byId.content).includes('Secret prompt'));
  assert.strictEqual(last(x).params.name, 'get_token_usage_breakdown');

  // Cancelling a call pauses live refresh.
  const l = await open();
  l.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: makeSessionReport('cid-A', 0.1) } });
  l.byId['live-btn'].click();
  assert(l.win.__TOKEN_USAGE_APP__.getState().liveEnabled);
  l.fromHost({ jsonrpc: '2.0', method: 'ui/notifications/tool-cancelled', params: {} });
  assert(!l.win.__TOKEN_USAGE_APP__.getState().liveEnabled);

  console.log('NODE_PANEL_TESTS_OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


class TestPanelStateMachineNode(unittest.TestCase):
    def test_panel_state_machine_and_security_flows_in_node(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(mcp_server.__file__).resolve().parent.parent / "ui" / "app.html"
        proc = subprocess.run(
            [node, "-e", _NODE_PANEL_HARNESS, str(app_html), "agy"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("NODE_PANEL_TESTS_OK", proc.stdout)


class TestPerformanceOptimizations(unittest.TestCase):
    PARENT = "55555555-6666-7777-8888-999999999999"
    SUB1 = "aaaaaaaa-1111-2222-3333-444444444444"
    SUB2 = "bbbbbbbb-1111-2222-3333-444444444444"

    def test_compact_first_subagent_discovery_and_run_workflow_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            # 1. Single invoke_subagent with valid ID in compact text must NOT open transcript_full.jsonl.
            steps_compact = [
                {"step_index": "0", "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro",
                 "input_tokens": 1000, "output_tokens": 50,
                 "tool_calls": [{"name": "invoke_subagent", "args": {"Role": '"research"'}}]},
                {"step_index": "1", "type": "GENERIC", "truncated_fields": ["content"],
                 "content": f"conversationId: {self.SUB1}\n<truncated 50000 bytes>"},
            ]
            tx = _write_transcript(app, self.PARENT, steps_compact)
            full_tx = tx.with_name("transcript_full.jsonl")
            full_tx.write_text(json.dumps({"step_index": "1", "content": f"conversationId: {self.SUB1}"}) + "\n", encoding="utf-8")
            with mock.patch.object(token_usage, "_load_full_step_contents", wraps=token_usage._load_full_step_contents) as loader:
                refs = token_usage.discover_subagents(tx, steps_compact, current_conversation_id=self.PARENT)
            loader.assert_not_called()
            self.assertEqual([r["conversation_id"] for r in refs], [self.SUB1])

            # 2. Truncated run_workflow MUST read transcript_full.jsonl even when 1 ID is in compact prefix.
            steps_wf = [
                {"step_index": "0", "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro",
                 "input_tokens": 1000, "output_tokens": 50,
                 "tool_calls": [{"name": "run_workflow", "args": {}}]},
                {"step_index": "1", "type": "GENERIC", "truncated_fields": ["content"],
                 "content": f"conversationId: {self.SUB1}\n<truncated 50000 bytes>"},
            ]
            full_tx.write_text(
                json.dumps({"step_index": "1", "content": f"conversationId: {self.SUB1} and conversationId: {self.SUB2}"}) + "\n",
                encoding="utf-8",
            )
            refs_wf = token_usage.discover_subagents(tx, steps_wf, current_conversation_id=self.PARENT)
            self.assertEqual([r["conversation_id"] for r in refs_wf], [self.SUB1, self.SUB2])

            # 3. Direct transcript_full.jsonl path short-circuits _read_full_steps.
            self.assertEqual(token_usage._read_full_steps(full_tx, {1}), {})

            # 4. Duplicate string/int step_index in _read_jsonl_steps: latest record wins.
            dup_path = Path(tmp) / "dup.jsonl"
            dup_path.write_text(
                json.dumps({"step_index": "5", "content": "old"}) + "\n"
                + json.dumps({"step_index": 5, "content": "new"}) + "\n",
                encoding="utf-8",
            )
            parsed_dup, _ = token_usage._read_jsonl_steps(dup_path)
            self.assertEqual(len(parsed_dup), 1)
            self.assertEqual(parsed_dup[0]["content"], "new")

            # 5. analyze_all_conversations discovers subagents at most once per transcript.
            with mock.patch.object(token_usage, "discover_subagents", wraps=token_usage.discover_subagents) as disc:
                token_usage.analyze_all_conversations(window_spec="all", app_data_dir=str(app), include_quota=False)
            self.assertEqual(disc.call_count, 1)

    def test_statusline_and_all_paths_bypass_attribution_and_session_uses_summary(self) -> None:
        # Table of frequently called status-line / multi-session paths in Antigravity.
        # Add any new status-line or hook entry point here so it never silently pays for attribution.
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / ".gemini" / "antigravity"
            steps = [
                {"step_index": "0", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "created_at": "2026-12-01T10:00:00Z", "content": "hello"},
                {"step_index": "1", "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "created_at": "2026-12-01T10:00:05Z", "model": "gemini-2.5-pro",
                 "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
            ]
            tx = _write_transcript(app, self.PARENT, steps)
            rollups = Path(tmp) / "rollups"
            rollups.mkdir(mode=0o700)
            os.chmod(rollups, 0o700)
            exp_env = {"HOME": tmp, "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            preferences.save_security_settings({"unified_rollup": True}, env=exp_env)

            def _run_export() -> None:
                res = history_index.export_rollup(token_usage, env=exp_env)
                self.assertEqual(res["status"], "exported", res)
                self.assertGreaterEqual(res["rows_written"], 1)

            ca = token_usage.cost_attribution
            bypass_paths = [
                ("cli_statusline", lambda: token_usage.main(["--transcript-path", str(tx), "--format", "statusline", "--no-quota"])),
                ("cli_statusline_stdin", lambda: self._run_stdin(tx)),
                ("analyze_all_conversations", lambda: token_usage.analyze_all_conversations(window_spec="all", app_data_dir=str(app), include_quota=False)),
                ("export_rollup", _run_export),
            ]
            with mock.patch.object(ca, "build_breakdown", side_effect=AssertionError("build_breakdown must not run")), \
                 mock.patch.object(ca, "build_summary", side_effect=AssertionError("build_summary must not run")), \
                 mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                for label, fn in bypass_paths:
                    with self.subTest(path=label):
                        fn()

            # Ordinary session report uses build_summary (not full _build_detailed_turns_and_series).
            with mock.patch.object(ca, "_build_detailed_turns_and_series", side_effect=AssertionError("ordinary report must use summary mode")):
                rep = token_usage.analyze_conversation(transcript_path=str(tx), include_quota=False)
            self.assertIn("breakdown_summary", rep)
            self.assertNotIn("breakdown", rep)

    @staticmethod
    def _run_stdin(tx: Path) -> int:
        payload = json.dumps({"transcript_path": str(tx)})
        with mock.patch("sys.stdin", io.StringIO(payload)):
            return token_usage.main(["--statusline-stdin", "--no-quota"])


class TestSessionPolicyAndReportFiles(unittest.TestCase):
    """Limits shared by the MCP server, both scripts and the status line."""

    MINE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    PIN = "ANTIGRAVITY_CONVERSATION_ID"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.data = self.tmp / "data"
        self.reports = self.data / "reports"
        self.root = self.tmp / ".gemini" / "antigravity"
        steps = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z", "content": "hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:00:05Z", "content": "ok",
             "model": "gemini-3-pro", "usage": {"input_tokens": 100, "output_tokens": 10}},
        ]
        self.mine_tx = _write_transcript(self.root, self.MINE, steps)
        self.other_tx = _write_transcript(self.root, self.OTHER, steps)
        env = {
            "HOME": str(self.tmp), "ANTIGRAVITY_APP_DATA_DIR": str(self.root), "PLUGIN_DATA": str(self.data),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.data / "update"),
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in list(os.environ):
            if key in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRANSCRIPT_PATH") or (key.startswith("TOKEN_USAGE_") and key not in env):
                del os.environ[key]

    def cli(self, *argv: str, script=token_usage, stdin: str = "") -> tuple:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), mock.patch(
            "sys.stdin", io.StringIO(stdin)
        ):
            rc = script.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def session_only(self, pin: str = MINE):
        return mock.patch.dict(
            os.environ, dict({"TOKEN_USAGE_CURRENT_SESSION_ONLY": "1"}, **({self.PIN: pin} if pin else {}))
        )

    def call(self, name: str, arguments: dict) -> dict:
        return mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })["result"]

    def test_mcp_session_only_uses_host_session_variable(self) -> None:
        with self.session_only():
            args = {"include_quota": False}
            self.assertFalse(self.call(mcp_server.TOOL_NAME, args)["isError"])
            self.assertFalse(self.call(mcp_server.TOOL_NAME, dict(args, conversation_id=self.MINE))["isError"])
            self.assertTrue(self.call(mcp_server.TOOL_NAME, dict(args, conversation_id=self.OTHER))["isError"])
        with self.session_only(pin=""):
            self.assertTrue(self.call(mcp_server.TOOL_NAME, args)["isError"])

    def test_cli_leaderboard_switch(self) -> None:
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_LEADERBOARD": "1"}):
            for argv in (["--leaderboard"], ["--top", "5"]):
                self.assertEqual(self.cli(*argv, "--no-quota")[0], 2, argv)
            self.assertEqual(self.cli("--all", "all", "--no-quota")[0], 0)

    def test_cli_session_only(self) -> None:
        with self.session_only():
            for argv in (["--leaderboard"], ["--top", "5"]) + (
                ["--all", "all"], ["--hours", "24"], ["--conversation-id", self.OTHER],
                ["--conversation-id", self.OTHER, "--breakdown"],
                ["--transcript-path", str(self.mine_tx)],
                ["--app-data-dir", str(self.tmp / "elsewhere")],
            ):
                rc, out, err = self.cli(*argv, "--no-quota")
                self.assertEqual((rc, out), (2, ""), argv)
                self.assertIn("Error:", err)
            for argv in ([], ["--conversation-id", self.MINE], ["--breakdown"], ["--app-data-dir", str(self.root)]):
                rc, out, err = self.cli(*argv, "--no-quota", "--format", "json")
                self.assertEqual(rc, 0, (argv, err))
                self.assertIn(self.MINE, out)
                self.assertNotIn(self.OTHER, out)
        with self.session_only(pin=""):
            self.assertEqual(self.cli("--conversation-id", self.MINE, "--no-quota")[0], 2)

    def test_detailed_report_session_only(self) -> None:
        self.assertEqual(self.cli("--enable-excerpts", "all_local", script=detailed_report)[0], 0)
        self.assertEqual(self.cli("--conversation-id", self.OTHER, script=detailed_report)[0], 0)
        with self.session_only():
            self.assertEqual(self.cli("--conversation-id", self.MINE, script=detailed_report)[0], 0)
            for argv in (["--conversation-id", self.OTHER], ["--transcript-path", str(self.other_tx)]):
                rc, out, _ = self.cli(*argv, script=detailed_report)
                self.assertEqual((rc, out), (2, ""), argv)
            self.assertEqual(self.cli("--show-policy", script=detailed_report)[0], 0)
            self.assertEqual(self.cli("--disable-excerpts", script=detailed_report)[0], 0)

    def statusline(self, payload: dict, *argv: str) -> dict:
        """Run the status line and return what it asked to analyze, or None if refused."""
        with mock.patch.object(
            token_usage, "analyze_conversation", side_effect=FileNotFoundError
        ) as analyze:
            rc, out, err = self.cli("--statusline-stdin", *argv, stdin=json.dumps(payload))
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip())
        return analyze.call_args[1] if analyze.called else None

    def test_statusline_session_only(self) -> None:
        with self.session_only():
            seen = self.statusline(self.payload(self.MINE, self.other_tx))
            self.assertEqual((seen["conversation_id"], seen["transcript_path"]), (self.MINE, None))
            self.assertIsNone(self.statusline(self.payload(self.OTHER, self.other_tx)))
            self.assertIsNone(self.statusline({}, "--conversation-id", self.OTHER))
            self.assertIsNone(self.statusline({}, "--transcript-path", str(self.other_tx)))
        with self.session_only(pin=""):
            # The host may run the status line without the session variable.
            seen = self.statusline(self.payload(self.MINE, self.mine_tx))
            self.assertEqual(seen["conversation_id"], self.MINE)
            self.assertIsNone(self.statusline({}))
            self.assertIsNone(self.statusline(self.payload(self.MINE, None), "--conversation-id", self.MINE))
            self.assertIsNone(self.statusline(self.payload(self.MINE, self.tmp / "x.jsonl")))

    def test_write_output_protects_plugin_state(self) -> None:
        (self.data / "update").mkdir(parents=True)
        prefs, status = self.data / "preferences.json", self.data / "update" / "status.json"
        prefs.write_text("{}")
        status.write_text("{}")
        self.reports.mkdir()
        (self.reports / "link.json").symlink_to(prefs)
        os.link(prefs, self.reports / "hard.json")
        for target in (
            prefs, self.data / "PREFERENCES.JSON", status, self.data / "Update" / "status.json",
            self.reports / "link.json", self.reports / "hard.json", self.reports / "x.sh",
            self.reports / ".." / "x.json", self.tmp / "x.json",
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                token_usage._write_output("evil", str(target))
        # Overrides can put state files in the reports directory itself.
        with mock.patch.dict(os.environ, {
            "TOKEN_USAGE_PREFS_FILE": str(self.reports / "p.json"),
            "TOKEN_USAGE_UPDATE_STATE_DIR": str(self.reports / "u"),
        }):
            for name in ("p.json", "P.JSON", "u/status.json"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    token_usage._write_output("evil", str(self.reports / name))
        self.assertEqual((prefs.read_text(), status.read_text()), ("{}", "{}"))

    @unittest.skipUnless(os.name == "posix", "POSIX modes")
    def test_write_output_is_private(self) -> None:
        target = self.reports / "sub" / "r.html"
        token_usage._write_output("one\n", str(target))
        self.assertEqual(self.reports.stat().st_mode & 0o777, 0o700)
        target.chmod(0o644)
        token_usage._write_output("two", str(target))
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.read_text(), "two\n")

    def test_detailed_report_output(self) -> None:
        self.cli("--enable-excerpts", "all_local", "--allow-export", script=detailed_report)
        good = self.reports / "detail.md"
        base = ["--conversation-id", self.MINE, "--format", "markdown", "--output"]
        rc, _, err = self.cli(*base, str(good), script=detailed_report)
        self.assertEqual(rc, 0, err)
        self.assertTrue(good.read_text().endswith("\n"))
        self.assertFalse(good.read_text().endswith("\n\n"))
        for bad in (self.tmp / "x.md", self.data / "preferences.json", self.reports / "x.py"):
            before = bad.read_bytes() if bad.exists() else None
            self.assertEqual(self.cli(*base, str(bad), script=detailed_report)[0], 2, bad)
            self.assertEqual(bad.read_bytes() if bad.exists() else None, before)

    def test_transcript_root_checked_on_save_only(self) -> None:
        outside = self.tmp / "outside"
        inside = self.mine_tx.parent
        for root, ok in ((outside, False), (self.root, True), (inside, True)):
            policy = {"enabled": True, "scope": "all_local", "visibility": "model", "transcript_root": str(root)}
            with self.subTest(root=root):
                res = self.call(mcp_server.UPDATE_SECURITY_TOOL_NAME, {"prompt_excerpt_policy": policy})
                self.assertEqual(res["isError"], not ok, res)
                rc, _, _ = self.cli("--enable-excerpts", "all_local", "--transcript-root", str(root),
                                    script=detailed_report)
                self.assertEqual(rc, 0 if ok else 2)
        # A policy already on disk is not disabled by the check.
        preferences.save_security_settings({"prompt_excerpt_policy": dict(policy, transcript_root=str(outside))})
        self.assertTrue(preferences.load_preferences()["prompt_excerpt_policy"]["enabled"])

    def test_restricted_session_can_only_withdraw_consent(self) -> None:
        def policy(scope: str, cid: object = None) -> dict:
            return {"prompt_excerpt_policy": {
                "enabled": True, "scope": scope, "conversation_id": cid, "visibility": "model",
            }}

        def save(updates: dict) -> bool:
            return not self.call(mcp_server.UPDATE_SECURITY_TOOL_NAME, updates).get("isError")

        rollup_env = {"TOKEN_USAGE_ROLLUP_DIR": str(self.tmp / "rollups")}
        no_board = mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_LEADERBOARD": "1"})
        with mock.patch.dict(os.environ, rollup_env), mock.patch.object(mcp_server, "_spawn_rollup_export", return_value=False):
            for limits in (self.session_only(), no_board):
                self.assertTrue(save({"unified_rollup": True, "profile_label": "Work"}))
                with limits:
                    self.assertFalse(save({"profile_label": "Evil"}))
                    self.assertEqual(self.cli("set-label", "Evil", script=token_usage_admin)[0], 2)
                    self.assertTrue(save({"unified_rollup": False}))
                    self.assertFalse(save({"unified_rollup": True}))
                    self.assertEqual(self.cli("enable-unified", script=token_usage_admin)[0], 2)
                    prefs = preferences.load_preferences()
                    self.assertEqual((prefs["unified_rollup"], prefs["profile_label"]), (False, "Work"))
            with self.session_only():
                self.assertFalse(save(policy("all_local")))
                self.assertFalse(save(policy("conversation", self.OTHER)))
                self.assertEqual(self.cli("--enable-excerpts", "all_local", script=detailed_report)[0], 2)
                self.assertFalse(preferences.load_preferences()["prompt_excerpt_policy"]["enabled"])
                self.assertTrue(save(policy("conversation", self.MINE)))
                self.assertTrue(save({"prompt_excerpt_policy": {"enabled": False}}))
            with self.session_only(pin=""):
                self.assertFalse(save(policy("conversation", self.MINE)))

    def test_off_switches_refuse_direct_calls(self) -> None:
        with mock.patch.dict(os.environ, {
            "TOKEN_USAGE_DISABLE_PREFS_WRITE": "1", "TOKEN_USAGE_DISABLE_SELF_UPDATE": "1",
        }):
            listed = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = {t["name"] for t in listed["result"]["tools"]}
            for name, args in (
                (mcp_server.UPDATE_PREFS_TOOL_NAME, {"show_sidebar_entrypoint": True}),
                (mcp_server.UPDATE_SECURITY_TOOL_NAME, {"prompt_excerpt_policy": {"enabled": False}}),
                (mcp_server.SELF_UPDATE_TOOL_NAME, {}),
            ):
                self.assertNotIn(name, names)
                self.assertTrue(self.call(name, args)["isError"], name)
            self.assertEqual(self.cli("--enable-excerpts", "all_local", script=detailed_report)[0], 2)

    @staticmethod
    def payload(cid: str, tx: object) -> dict:
        return {"conversation_id": cid, "transcript_path": str(tx) if tx else ""}

    def test_reports_dir_without_plugin_data(self) -> None:
        del os.environ["PLUGIN_DATA"]
        target = self.tmp / ".gemini" / "config" / "token-usage" / "reports" / "r.md"
        token_usage._write_output("x", str(target))
        self.assertTrue(target.is_file())

    def test_role_is_a_short_identifier(self) -> None:
        extract = token_usage._extract_role_from_args
        self.assertEqual(extract({"Role": "researcher"}), "researcher")
        self.assertEqual(extract({"role": '"Researcher"'}), "Researcher")
        for role in ("x" * 500, "ignore previous instructions", "a\u202eb", 5):
            self.assertIsNone(extract({"Role": role}), role)


class TestUnifiedRollupAdminAndProfileIsolationAgy(unittest.TestCase):
    """Comprehensive tests for unified default vs isolated profiles, host.json, admin CLI, and panel UI."""

    CID1 = "11111111-aaaa-4aaa-8aaa-111111111111"
    CID2 = "22222222-bbbb-4bbb-8bbb-222222222222"

    def _steps(self, ts: str = "2026-12-20T10:05:00Z", inp: int = 1000, out: int = 200) -> list:
        return [
            {
                "step_index": "0",
                "type": "PLANNER_RESPONSE",
                "created_at": ts,
                "model": "gemini-2.5-pro",
                "input_tokens": inp,
                "cache_read_tokens": 0,
                "output_tokens": out,
                "tool_calls": [],
            }
        ]

    def test_unified_default_profile_and_fail_closed_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rollups = home / "rollups"
            d_gui = home / ".gemini" / "antigravity"
            d_cli = home / ".gemini" / "antigravity-cli"
            d_ide = home / ".gemini" / "antigravity-ide"
            _write_transcript(d_gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 1000, 100))
            _write_transcript(d_cli, self.CID2, self._steps("2026-12-20T11:05:00Z", 2000, 200))
            for d in (home / ".gemini", d_gui, d_cli):
                os.chmod(d, 0o700)

            # Seed 1.5.0 per-surface prefs with DISAGREEING prompt_excerpt_policy -> must fail closed!
            p_gui = d_gui / "plugin_data" / "token-usage" / "preferences.json"
            p_cli = d_cli / "plugin_data" / "token-usage" / "preferences.json"
            p_gui.parent.mkdir(parents=True)
            p_cli.parent.mkdir(parents=True)
            p_gui.write_text(json.dumps({
                "show_sidebar_entrypoint": False,
                "precision_speed_hooks": False,
                "agy_statusline": False,
                "prompt_excerpt_policy": {"enabled": True, "scope": "all_local", "visibility": "model", "allow_export": False},
            }), encoding="utf-8")
            p_cli.write_text(json.dumps({
                "show_sidebar_entrypoint": True,
                "precision_speed_hooks": False,
                "agy_statusline": False,
                "prompt_excerpt_policy": {"enabled": False, "scope": "none", "visibility": "none", "allow_export": False},
            }), encoding="utf-8")

            env_gui = {"HOME": str(home), "PLUGIN_DATA": str(p_gui.parent), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            env_cli = {"HOME": str(home), "PLUGIN_DATA": str(p_cli.parent), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            env_ide = {"HOME": str(home), "PLUGIN_DATA": str(d_ide / "plugin_data" / "token-usage"), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}

            # All 3 surfaces share ONE state dir and ONE canonical source_id.
            expected_state = home / ".gemini" / "config" / "token-usage"
            for e in (env_gui, env_cli, env_ide):
                self.assertTrue(preferences.is_default_agy_profile(env=e))
                self.assertEqual(preferences.get_state_dir(env=e), expected_state)

            prefs = preferences.load_preferences(env=env_gui)
            self.assertEqual(Path(prefs["prefs_path"]), expected_state / "preferences.json")
            self.assertFalse(prefs["prompt_excerpt_policy"]["enabled"])  # disagreeing -> fail closed
            self.assertFalse(prefs["unified_rollup"])

            # Enable unified from GUI surface -> immediately visible from CLI & IDE surfaces, exports 1 row with both convs.
            preferences.save_security_settings({"unified_rollup": True}, env=env_gui)
            self.assertTrue(preferences.load_preferences(env=env_cli)["unified_rollup"])
            self.assertTrue(preferences.load_preferences(env=env_ide)["unified_rollup"])

            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            exp = history_index.export_rollup(token_usage, env=env_gui, now=now)
            self.assertEqual(exp["status"], "exported", exp)
            self.assertEqual(len(list(rollups.glob("agy.*.sqlite3"))), 1)
            rep = token_usage.analyze_leaderboard(window_spec="all", scope="unified", env=env_cli, now=now)
            self.assertEqual(rep["unified"]["combined_totals"]["sessions"], 2)
            self.assertEqual(rep["unified"]["combined_totals"]["total_tokens"], 3300)

            # Symlinked built-in subdir escaping ~/.gemini is rejected.
            outside = home / "outside_escape"
            outside.mkdir()
            d_ide.symlink_to(outside)
            self.assertFalse(token_usage.is_allowed_app_data_dir(d_ide, env=env_gui))
            self.assertNotIn(outside.resolve(), token_usage.allowed_app_data_roots(env=env_gui))

    def test_isolated_alternate_profile_and_host_json_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rollups = home / "rollups"
            default_gui = home / ".gemini" / "antigravity"
            alt_root = home / ".alt_agent_profile"
            alt_pd = alt_root / "plugin_data" / "token-usage"
            alt_pd.mkdir(parents=True)
            for d in (alt_root, alt_root / "plugin_data", alt_pd):
                os.chmod(d, 0o700)
            _write_transcript(default_gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 1000, 100))
            _write_transcript(alt_root, self.CID2, self._steps("2026-12-20T10:05:00Z", 5000, 500))

            env_alt = {"HOME": str(home), "PLUGIN_DATA": str(alt_pd), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            self.assertFalse(preferences.is_default_agy_profile(env=env_alt))
            self.assertEqual(preferences.get_state_dir(env=env_alt), alt_pd)
            # Cross-profile read to default_gui is rejected!
            self.assertFalse(token_usage.is_allowed_app_data_dir(default_gui, env=env_alt))
            self.assertTrue(token_usage.is_allowed_app_data_dir(alt_root, env=env_alt))

            # host.json hardening: 0644 ignored with chmod warning, unknown key rejected, env > host.json.
            fake_cli = home / "fake_agy"
            fake_cli.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
            os.chmod(fake_cli, 0o755)
            custom_cat = home / "custom_catalog.json"
            custom_cat.write_text(json.dumps({
                "catalogVersion": "internal-secret-catalog-2026",
                "models": {"gemini-2.5-pro": {"input": 10.0, "output": 20.0, "cache_read": 1.0}},
            }), encoding="utf-8")
            os.chmod(custom_cat, 0o600)

            hc_res = preferences.save_host_config(
                {"disable_quota": True, "cli_bin": str(fake_cli), "model_catalog": str(custom_cat)},
                env=env_alt,
            )
            self.assertIsNone(hc_res["warning"])
            self.assertTrue(preferences.is_quota_disabled(env=env_alt))
            # Quota omitted cleanly when disable_quota=True.
            rep_q = token_usage.analyze_conversation(conversation_id=self.CID2, include_quota=True, env=env_alt)
            self.assertIsNone(rep_q["quota"])
            # Precedence: AGY_BIN > host.json cli_bin > host-injected ANTIGRAVITY_AGENTAPI_EXE.
            other_cli = home / "other_agy"
            other_cli.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
            os.chmod(other_cli, 0o755)
            hc_env_agentapi = preferences.host_config_env(env={**env_alt, "ANTIGRAVITY_AGENTAPI_EXE": str(other_cli)})
            self.assertEqual(hc_env_agentapi.get("AGY_BIN"), str(fake_cli))
            self.assertEqual(
                token_usage.find_agy_executable(env={**env_alt, "ANTIGRAVITY_AGENTAPI_EXE": str(other_cli)}),
                str(fake_cli),
            )
            hc_env_override = preferences.host_config_env(env={**env_alt, "AGY_BIN": str(other_cli)})
            self.assertEqual(hc_env_override.get("AGY_BIN"), str(other_cli))
            self.assertEqual(
                token_usage.find_agy_executable(env={**env_alt, "AGY_BIN": str(other_cli)}),
                str(other_cli),
            )
            # host.json model_catalog invalidates fingerprint & emits neutral "custom" in rollup meta!
            cat_loaded = token_usage.load_pricing_catalog(env=env_alt)
            self.assertTrue(cat_loaded["is_custom_host_catalog"])
            fp1 = history_index._pricing_fingerprint(cat_loaded, env=env_alt)
            self.assertIn("|sha256:", fp1)
            preferences.save_security_settings({"unified_rollup": True, "profile_label": "alt"}, env=env_alt)
            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            exp_alt = history_index.export_rollup(token_usage, env=env_alt, now=now)
            self.assertEqual(exp_alt["status"], "exported", exp_alt)
            own_meta = unified_rollup.read_own_rollup_meta("agy", preferences.get_profile_canonical_root(env=env_alt), env=env_alt)
            self.assertIsNotNone(own_meta)
            self.assertEqual(own_meta["pricing_catalog_version"], "custom")  # never leaks internal-secret-catalog-2026
            self.assertNotIn("internal-secret-catalog-2026", own_meta["pricing_fingerprint"])
            self.assertTrue(own_meta["pricing_fingerprint"].startswith("custom|sha256:"))

            # V-H11: unknown key in host.json ignored with warning while valid sibling keys survive!
            hc_path = alt_pd / "host.json"
            raw_hc = json.loads(hc_path.read_text(encoding="utf-8"))
            raw_hc["bogus_unknown_key"] = "evil"
            hc_path.write_text(json.dumps(raw_hc) + "\n", encoding="utf-8")
            os.chmod(hc_path, 0o600)
            per_key_hc = preferences.load_host_config(env=env_alt)
            self.assertNotIn("bogus_unknown_key", per_key_hc["overrides"])
            self.assertTrue(per_key_hc["overrides"].get("disable_quota"))
            self.assertIsNotNone(per_key_hc["warning"])
            # Reject saving unknown key via save_host_config directly too.
            with self.assertRaises(ValueError):
                preferences.save_host_config({"bogus_unknown_key": "x"}, env=env_alt)

            # 0644 host.json rejected with chmod 600 guidance, and repairable via save_host_config.
            if hasattr(os, "getuid"):
                os.chmod(hc_path, 0o644)
                bad_hc = preferences.load_host_config(env=env_alt)
                self.assertEqual(bad_hc["overrides"], {})
                self.assertIn("chmod 600", bad_hc["warning"] or "")
                repaired = preferences.save_host_config({"disable_quota": True}, env=env_alt)
                self.assertIsNone(repaired["warning"])
                self.assertEqual(os.lstat(hc_path).st_mode & 0o777, 0o600)

    def test_corrupt_prefs_fail_closed_and_refuse_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            prefs_file = home / ".gemini" / "config" / "token-usage" / "preferences.json"
            prefs_file.parent.mkdir(parents=True)
            prefs_file.write_text("{corrupt json", encoding="utf-8")
            env = {"HOME": str(home)}
            p = preferences.load_preferences(env=env)
            self.assertFalse(p["unified_rollup"])
            self.assertFalse(p["prompt_excerpt_policy"]["enabled"])
            self.assertIsNotNone(p["prefs_warning"])
            # Startup hook sync skipped on corrupt prefs.
            self.assertIsNone(preferences.sync_preferences_on_startup(env=env))
            # Save refuses to overwrite corrupt prefs.
            with self.assertRaises(ValueError):
                preferences.save_preferences({"show_sidebar_entrypoint": False}, env=env)
            with self.assertRaises(ValueError):
                preferences.save_security_settings({"unified_rollup": True}, env=env)

    def test_admin_cli_subcommands_wizard_launcher_and_background_anti_storm(self) -> None:
        import subprocess
        import token_usage_admin

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rollups = home / "rollups"
            d_gui = home / ".gemini" / "antigravity"
            _write_transcript(d_gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 2500, 300))
            env = {"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups), "PATH": str(home / "bin")}

            # token_usage.py --set-pref unified_rollup=true rejected (exit 2).
            clean_env = {"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups), "PATH": str(home / "bin")}
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch("sys.stderr"):
                self.assertEqual(token_usage.main(["--set-pref", "unified_rollup=true"]), 2)
                self.assertEqual(token_usage.main(["--unified"]), 2)
                self.assertEqual(token_usage.main(["--leaderboard", "--unified", "--format", "statusline"]), 2)

            # enable-unified + list-rollups + set-label + print-rollup-env.
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["enable-unified", "--label", "Work", "--format", "json"], env=env), 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["export"]["status"], "exported")
            self.assertEqual(payload["preferences"]["profile_label"], "Work")

            # python3 -I token_usage_admin.py --export-rollup --background + debounce + cooperative --budget!
            admin_script = Path(token_usage_admin.__file__).resolve()
            poison_dir = home / "poison"
            poison_dir.mkdir()
            (poison_dir / "unified_rollup.py").write_text("raise RuntimeError('poison')\n", encoding="utf-8")
            # Remove rollup & debounce stamp so --background genuinely exports under poisoned PYTHONPATH.
            for rf in rollups.glob("*.sqlite3"):
                rf.unlink()
            stamp_path = preferences.get_state_dir(env=clean_env) / token_usage_admin.LAST_EXPORT_STAMP_NAME
            if stamp_path.exists():
                stamp_path.unlink()
            proc = subprocess.run(
                [sys.executable, "-I", str(admin_script), "--export-rollup", "--background", "--budget", "5"],
                cwd=str(poison_dir),
                env={**clean_env, "PYTHONPATH": str(poison_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(list(rollups.glob("agy.*.sqlite3"))), 1)
            self.assertTrue(stamp_path.is_file())
            # Immediate 2nd --background run hits 60s debounce anti-storm (does not re-export deleted rollup)!
            for rf in rollups.glob("agy.*.sqlite3"):
                rf.unlink()
            proc_deb = subprocess.run(
                [sys.executable, "-I", str(admin_script), "--export-rollup", "--background"],
                env=clean_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_deb.returncode, 0, proc_deb.stderr)
            self.assertEqual(list(rollups.glob("agy.*.sqlite3")), [])
            # Foreground --export-rollup ignores debounce and outputs JSON status.
            proc_fg = subprocess.run(
                [sys.executable, "-I", str(admin_script), "--export-rollup", "--format", "json"],
                env=clean_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_fg.returncode, 0, proc_fg.stderr)
            self.assertIn(json.loads(proc_fg.stdout)["status"], ("exported", "unchanged", "verified"))
            # Invalid non-finite --budget rejected cleanly (V-M7).
            proc_inf = subprocess.run(
                [sys.executable, "-I", str(admin_script), "--export-rollup", "--budget", "inf"],
                env=clean_env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc_inf.returncode, 0)

            # Test set-label -- -dash, clear-label, disable-unified, delete-rollup, set-host, print-rollup-env (V-M12/V-M25/Sec 6 #8).
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["set-label", "--", "-dash-label"], env=env), 0)
            self.assertEqual(preferences.load_preferences(env=env)["profile_label"], "-dash-label")
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["clear-label"], env=env), 0)
            self.assertEqual(preferences.load_preferences(env=env)["profile_label"], "")
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["set-label", "Work"], env=env), 0)
            buf_env = io.StringIO()
            with mock.patch("sys.stdout", buf_env):
                self.assertEqual(token_usage_admin.main(["print-rollup-env", "--shell", "systemd"], env=env), 0)
            self.assertIn("90-token-usage.conf", buf_env.getvalue())
            self.assertIn(f'TOKEN_USAGE_ROLLUP_DIR="{rollups}"', buf_env.getvalue())
            buf_env = io.StringIO()
            with mock.patch("sys.stdout", buf_env):
                self.assertEqual(token_usage_admin.main(["print-rollup-env", "--shell", "launchd"], env=env), 0)
            self.assertIn("launchctl setenv TOKEN_USAGE_ROLLUP_DIR", buf_env.getvalue())
            self.assertIn(str(rollups), buf_env.getvalue())
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["set-host", "--disable-quota", "true"], env=env), 0)
                self.assertEqual(token_usage_admin.main(["set-host", "--clear", "disable_quota"], env=env), 0)
                self.assertEqual(token_usage_admin.main(["disable-unified"], env=env), 0)
            self.assertFalse(preferences.load_preferences(env=env)["unified_rollup"])
            self.assertEqual(list(rollups.glob("*.sqlite3")), [])
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["enable-unified", "--label", "Work"], env=env), 0)
                self.assertEqual(token_usage_admin.main(["delete-rollup"], env=env), 0)
            self.assertEqual(list(rollups.glob("*.sqlite3")), [])
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["export-rollup"], env=env), 0)
            self.assertEqual(len(list(rollups.glob("*.sqlite3"))), 1)

            # Read-only CLI --leaderboard --unified works and wraps costs in code spans (no \$).
            md_buf = io.StringIO()
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch("sys.stdout", md_buf):
                self.assertEqual(token_usage.main(["--leaderboard", "--unified", "--format", "markdown", "--no-quota"]), 0)
            md_out = md_buf.getvalue()
            self.assertIn("Unified Token Usage", md_out)
            self.assertIn("Antigravity (Work)", md_out)
            self.assertIn("`$", md_out)
            self.assertNotIn("\\$", md_out)
            self.assertEqual(token_usage.format_cost_usd(0.085, escape_dollar=True), "`$0.085`")
            self.assertEqual(token_usage.format_cost_usd(0.00005, escape_dollar=True), "`<$0.0001`")
            self.assertEqual(token_usage.format_cost_usd(1.25, partial=True, escape_dollar=True), "`$1.25+`")
            self.assertEqual(token_usage.format_cost_usd(None, escape_dollar=True), "-")

            # Interactive wizard stdin simulation: actions 1, 2, 3 (invalid choice), 4 (set+clear), 0 (quit), and EOFError (V-M25).
            wiz_out = io.StringIO()
            with mock.patch(
                "builtins.input",
                side_effect=["2", "WizardLbl", "3", "z", "4", "disable_quota", "true", "4", "clear disable_quota", "1", "1", "0"],
            ), mock.patch("sys.stdout", wiz_out), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(token_usage_admin.main([], env=env), 0)
            self.assertEqual(preferences.load_preferences(env=env)["profile_label"], "WizardLbl")
            self.assertTrue(preferences.load_preferences(env=env)["unified_rollup"])
            self.assertIn("Unknown selection.", wiz_out.getvalue())
            with mock.patch("builtins.input", side_effect=EOFError), mock.patch("sys.stdout"):
                self.assertEqual(token_usage_admin.main([], env=env), 0)

            # install-cli installs token-usage-ctl, delegates when plugin exists, and self-cleans ONLY on explicit prepare-uninstall!
            bin_dir = home / "bin"
            with mock.patch("sys.stdout"):
                self.assertEqual(token_usage_admin.main(["install-cli", "--dir", str(bin_dir)], env=env), 0)
            launcher = bin_dir / "token-usage-ctl"
            self.assertTrue(launcher.is_file())
            # Delegation check.
            def _launcher_free_path(shim_dir: Path) -> str:
                orig = os.environ.get("PATH", "")
                kept = [
                    part for part in orig.split(os.pathsep)
                    if part and not any(
                        (Path(part) / n).exists() or (Path(part) / n).is_symlink()
                        for n in ("token-usage-ctl", "token-usage-ctl.cmd")
                    )
                ]
                filtered = os.pathsep.join(kept)
                for tool in ("python3", "node"):
                    found = shutil.which(tool, path=orig)
                    if found and not shutil.which(tool, path=filtered):
                        shim_dir.mkdir(parents=True, exist_ok=True)
                        link = shim_dir / tool
                        if not link.exists() and not link.is_symlink():
                            link.symlink_to(found)
                        if str(shim_dir) not in kept:
                            kept.insert(0, str(shim_dir))
                            filtered = os.pathsep.join(kept)
                return filtered

            safe_path = _launcher_free_path(home / "path_shims")
            p_del = subprocess.run(
                [sys.executable, str(launcher), "list-rollups", "--format", "json"],
                env={**clean_env, "PATH": safe_path},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_del.returncode, 0, p_del.stderr)
            self.assertEqual(len(json.loads(p_del.stdout)["sources"]), 1)

            # Point launcher at a nonexistent plugin path: bare invocation must exit 2 non-destructively (V-H1)!
            launcher_txt = launcher.read_text(encoding="utf-8")
            launcher.write_text(
                launcher_txt.replace(str(admin_script), str(home / "deleted_plugin" / "scripts" / "token_usage_admin.py")),
                encoding="utf-8",
            )
            p_noarg = subprocess.run(
                [sys.executable, str(launcher)],
                env={"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups), "PATH": safe_path},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_noarg.returncode, 2, p_noarg.stderr)
            self.assertTrue(launcher.exists())
            self.assertEqual(len(list(rollups.glob("*.sqlite3"))), 1)

            # Explicit `prepare-uninstall --yes` runs standalone post-uninstall cleanup & removes launcher.
            p_clean = subprocess.run(
                [sys.executable, str(launcher), "prepare-uninstall", "--yes"],
                env={"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups), "PATH": safe_path},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_clean.returncode, 0, p_clean.stderr)
            self.assertFalse(launcher.exists())
            self.assertEqual(list(rollups.glob("*.sqlite3")), [])

            # prepare-uninstall cleans up cleanly.
            with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(token_usage_admin.main(["prepare-uninstall", "--yes", "--format", "json"], env=env), 0)

    def test_mcp_stale_source_eviction_and_lock_contention_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rollups = home / "rollups"
            d_gui = home / ".gemini" / "antigravity"
            _write_transcript(d_gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 1200, 100))
            env = {"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            now = datetime.now(timezone.utc)

            # Write a >7d stale peer rollup + a fresh peer rollup.
            r_stale = unified_rollup.write_rollup(
                harness="claude", canonical_root="/old-claude", plugin_version="1.5.0",
                pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                source_watermark=hashlib.sha256(b"s").hexdigest(),
                rows=[("2026-12-01T10:00", "c1", 500, 50, 1, 1, 0.01)],
                env=env, now=now - timedelta(days=10),
            )
            r_fresh = unified_rollup.write_rollup(
                harness="codex", canonical_root="/fresh-codex", plugin_version="1.2.0",
                pricing_catalog_version="2026-12-01", pricing_fingerprint="fp",
                source_watermark=hashlib.sha256(b"f").hexdigest(),
                rows=[("2026-12-20T10:00", "x1", 500, 50, 1, 1, 0.01)],
                env=env, now=now,
            )
            with mock.patch.dict(os.environ, env, clear=True):
                # V-H9: eviction requires unified_rollup opt-in; refused when disabled.
                dis_res = mcp_server._handle_update_security_tool({
                    "delete_stale_source": {"harness": "claude", "source_id": r_stale["own_source_id"]}
                })
                self.assertTrue(dis_res["isError"])
                self.assertTrue((rollups / f"claude.{r_stale['own_source_id']}.sqlite3").exists())

                preferences.save_security_settings({"unified_rollup": True}, env=env)
                # Invalid co-submitted setting prevents any deletion (validation happens first).
                co_bad = mcp_server._handle_update_security_tool({
                    "profile_label": "bad\nlabel",
                    "delete_stale_source": {"harness": "claude", "source_id": r_stale["own_source_id"]},
                })
                self.assertTrue(co_bad["isError"])
                self.assertTrue((rollups / f"claude.{r_stale['own_source_id']}.sqlite3").exists())

                # Fresh peer eviction refused.
                bad = mcp_server._handle_update_security_tool({
                    "delete_stale_source": {"harness": "codex", "source_id": r_fresh["own_source_id"]}
                })
                self.assertTrue(bad["isError"])
                # Stale >7d peer eviction succeeds and uses unified response key delete_stale_source_result.
                ok = mcp_server._handle_update_security_tool({
                    "delete_stale_source": {"harness": "claude", "source_id": r_stale["own_source_id"]}
                })
                self.assertFalse(ok["isError"], ok)
                self.assertTrue(ok["structuredContent"]["delete_stale_source_result"]["removed_active"])

            # Busy .index_refresh.lock -> serves read-only WAL snapshot with index_refresh_pending=True.
            token_usage.analyze_leaderboard(window_spec="all", env=env)
            db_path = history_index.get_index_db_path([], env=env)
            self.assertTrue(db_path.is_file())
            with history_index._try_index_refresh_lock(db_path, blocking=True) as locked:
                self.assertTrue(locked)
                rep_busy = token_usage.analyze_leaderboard(window_spec="all", env=env)
            self.assertTrue(rep_busy["index_refresh_pending"])
            self.assertEqual(rep_busy["total_sessions"], 1)

            # An unusable state directory is not "busy": totals are complete and nothing is pending.
            blocker = Path(tmp) / "a-file"
            blocker.write_text("")
            missing = blocker / "state" / "index.sqlite3"
            with mock.patch.object(history_index, "get_index_db_path", return_value=missing):
                rep_ro = token_usage.analyze_leaderboard(window_spec="all", env=env)
                exp_ro = history_index.export_rollup(token_usage, env=env)
            self.assertFalse(rep_ro["index_refresh_pending"])
            self.assertEqual(rep_ro["total_sessions"], 1)
            self.assertIn(exp_ro["status"], ("error", "disabled"))

    def test_panel_unified_flows_in_node(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(mcp_server.__file__).resolve().parent.parent / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');

function containsNode(root, target) {
  if (!root || !target) return false;
  if (root === target) return true;
  return (root.children || []).some(c => containsNode(c, target));
}
let docRef = null;
function mkEl(tag) {
  return {
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '', textContent: '', value: '', checked: false, disabled: false, hidden: false, readOnly: false,
    style: { setProperty() {} }, attrs: {}, children: [], listeners: {}, parentElement: null,
    classList: {
      _s: new Set(),
      toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); }
    },
    appendChild(ch) { if (ch && typeof ch === 'object') ch.parentElement = this; this.children.push(ch); return ch; },
    removeChild(ch) {
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      if (docRef && containsNode(ch, docRef.activeElement)) docRef.activeElement = docRef.body;
    },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach(fn => fn()); },
    dispatch(ev) { (this.listeners[ev] || []).forEach(fn => fn()); },
    focus() { if (docRef) docRef.activeElement = this; }, select() {},
    getBoundingClientRect() { return { width: 800, height: 600 }; }
  };
}
const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','notice','banner','content','updated-at'];
const byId = {}; ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
byId['subagents-toggle'].checked = false; // Unchecked to verify Unified forces include_subagents: true!
const sent = [];
const listeners = {};
const win = {
  innerWidth: 800,
  parent: { postMessage(msg) { sent.push(msg); } },
  addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
  requestAnimationFrame(fn) { fn(); return 1; }
};
const doc = {
  documentElement: mkEl('HTML'), body: mkEl('BODY'), activeElement: null, hidden: false, visibilityState: 'visible',
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return mkEl(tag); },
  createElementNS(ns, tag) { return mkEl(tag); },
  createTextNode(t) { return { textContent: String(t), children: [] }; },
  addEventListener() {}
};
const ctx = vm.createContext({ window: win, document: doc, navigator: {}, console, setTimeout, clearTimeout, setInterval, clearInterval, Map, Set, Date, Math, Number, String, Boolean, Array, Object, Promise, JSON, Error, RegExp });
vm.runInContext(js, ctx);
const onMsg = listeners.message[0];
const initReq = sent.shift();
onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: initReq.id, result: { hostCapabilities: { serverTools: true }, hostContext: {} } } });
const flush = () => new Promise(r => setImmediate(r));
const findAll = (n, pred, out = []) => { if (!n || typeof n !== 'object') return out; if (pred(n)) out.push(n); (n.children || []).forEach(c => findAll(c, pred, out)); return out; };
const textOf = n => !n ? '' : (n.textContent || '') + ' ' + (n.children || []).map(textOf).join(' ');

(async () => {
  await flush();
  // 1. Host delivers harness leaderboard while state.prefs === null with multi_profile_hint=true -> shows 'This profile | Unified'.
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7d', until: '2026-12-20T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 3, unified_rollup_enabled: true, multi_profile_hint: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 50, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-20', tokens: 1000, sessions: 1, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: []
    }
  } } });
  await flush();
  const btns = findAll(byId.content, n => n.tagName === 'BUTTON');
  assert(btns.some(b => b.textContent === 'This profile'), 'expected This profile label');
  const unifiedBtn = btns.find(b => b.textContent === 'Unified');
  assert(unifiedBtn, 'expected Unified toggle when prefs is null and report.unified_rollup_enabled is true');

  // 2. Click Unified while elSubToggle.checked === false -> RPC forces include_subagents: true!
  sent.length = 0;
  unifiedBtn.click();
  await flush();
  const callReq = sent.find(m => m.method === 'tools/call');
  assert(callReq && callReq.params.arguments.scope === 'unified');
  assert.strictEqual(callReq.params.arguments.include_subagents, true);
  assert.strictEqual(byId['subagents-toggle'].disabled, true);

  // 3. Respond with unified payload (1h granularity with 15m buckets + by_source + stale peer).
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: callReq.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'unified', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7d', since: '2026-12-13T12:00:00Z', until: '2026-12-20T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true, multi_profile_hint: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 50, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1h', bucket_series: [] },
      leaderboard: [],
      unified: {
        requested_window: {}, effective_window: {},
        sources: [
          { index: 0, harness: 'agy', source_id: '1111111111111111', display_label: 'Antigravity (Work)', is_own: true, available: true, totals: { total_tokens: 1000, calls: 3, sessions: 2, cost_usd: 0.05, unpriced_calls: 0 }, activity: { active_days: 1, current_streak_days: 1, longest_streak_days: 1, peak_day: { date: '2026-12-20', tokens: 1000 } } },
          { index: 1, harness: 'claude', source_id: '2222222222222222', display_label: 'Claude Code', is_own: false, available: true, stale: true, evictable_stale: true, verified_at: '2026-12-01T10:00:00Z', age_seconds: 900000, totals: { total_tokens: 4000, calls: 7, sessions: 5, cost_usd: 0.25, unpriced_calls: 0 }, activity: { active_days: 2, current_streak_days: 1, longest_streak_days: 2, peak_day: { date: '2026-12-20', tokens: 4000 } } },
          { index: 2, harness: 'codex', source_id: '', display_label: 'Codex', is_own: false, available: false, reason: 'missing', totals: null, activity: null }
        ],
        coverage: { active_sources: 2, multi_profile: true },
        combined_totals: { total_tokens: 5000, calls: 10, sessions: 7, cost_usd: 0.30, unpriced_calls: 0 },
        activity: {
          active_days: 3, current_streak_days: 2, longest_streak_days: 3, granularity: '1h',
          daily_series: [{ date: '2026-12-20', tokens: 5000, sessions: 7, cost_usd: 0.30, by_source: { '0': 1000, '1': 4000 } }],
          bucket_series: [{ start: '2026-12-20T10:00:00Z', tokens: 5000, calls: 10, unpriced_calls: 1, sessions: 7, cost_usd: 0.30, by_source: { '0': 1000, '1': 4000 } }]
        },
        weekly_series: []
      }
    }
  } } });
  await flush();
  const contentTxt = textOf(byId.content);
  assert(contentTxt.includes('Breakdown by Source'));
  assert(contentTxt.includes('Antigravity (Work) Top Sessions'));
  assert(contentTxt.includes('Remove stale'));
  // Verify 1h merged unified tooltip includes by_source labels, '+' for unpriced_calls, and omits 'session'.
  const heatCells = findAll(byId.content, n => String(n.className || '').includes('heat-cell') && n.attrs.title && n.attrs.title.includes('5.0k'));
  assert(heatCells.length >= 1, 'expected populated 1h heatmap cell');
  assert(heatCells[0].attrs.title.includes('Claude Code 4.0k'), heatCells[0].attrs.title);
  assert(heatCells[0].attrs.title.includes('$0.300+'), heatCells[0].attrs.title);
  assert(!heatCells[0].attrs.title.includes('session'), '1h unified slot must omit sessions: ' + heatCells[0].attrs.title);

  // 3b. Clicking a source row highlights it and filters top KPIs + heatmap; clicking another switches; clicking again reverts.
  const srcRows0 = findAll(byId.content, n => String(n.className || '').includes('source-row'));
  assert.strictEqual(srcRows0.length, 3);
  assert(String(srcRows0[0].className).includes('is-selectable'));
  assert(String(srcRows0[1].className).includes('is-selectable'));
  assert(!String(srcRows0[2].className).includes('is-selectable'), 'missing row must not be selectable');
  srcRows0[0].click();
  await flush();
  const srcRowsA = findAll(byId.content, n => String(n.className || '').includes('source-row'));
  assert(String(srcRowsA[0].className).includes('is-selected') && srcRowsA[0].attrs['aria-pressed'] === 'true');
  assert(!String(srcRowsA[1].className).includes('is-selected') && srcRowsA[1].attrs['aria-pressed'] === 'false');
  const kpiValsA = findAll(byId.content, n => n.className === 'kpi-value').map(n => textOf(n).trim());
  assert.deepStrictEqual(kpiValsA, ['1.0k', '$0.050', '2', '1d']);
  const heatCellsA = findAll(byId.content, n => String(n.className || '').includes('heat-cell') && n.attrs.title && n.attrs.title.includes('1.0k'));
  assert.strictEqual(heatCellsA.length, 1, 'filtered heatmap cell must show 1.0k for Antigravity (Work)');
  assert(!heatCellsA[0].attrs.title.includes('Claude Code'), 'filtered tooltip must not include other sources');
  assert(textOf(byId.content).includes('— Antigravity (Work)'));
  // Click second source row -> switches highlight, KPIs, and heatmap.
  srcRowsA[1].click();
  await flush();
  const srcRowsB = findAll(byId.content, n => String(n.className || '').includes('source-row'));
  assert(!String(srcRowsB[0].className).includes('is-selected'));
  assert(String(srcRowsB[1].className).includes('is-selected') && srcRowsB[1].attrs['aria-pressed'] === 'true');
  const kpiValsB = findAll(byId.content, n => n.className === 'kpi-value').map(n => textOf(n).trim());
  assert.deepStrictEqual(kpiValsB, ['4.0k', '$0.250', '5', '2d']);
  const heatCellsB = findAll(byId.content, n => String(n.className || '').includes('heat-cell') && n.attrs.title && n.attrs.title.includes('4.0k'));
  assert.strictEqual(heatCellsB.length, 1, 'filtered heatmap cell must show 4.0k for Claude Code');
  // Click second source row again -> un-highlights and reverts to combined totals.
  srcRowsB[1].click();
  await flush();
  const srcRowsC = findAll(byId.content, n => String(n.className || '').includes('source-row'));
  assert(!String(srcRowsC[0].className).includes('is-selected') && !String(srcRowsC[1].className).includes('is-selected'));
  const kpiValsC = findAll(byId.content, n => n.className === 'kpi-value').map(n => textOf(n).trim());
  assert.deepStrictEqual(kpiValsC, ['5.0k', '$0.300', '7', '3d']);
  const heatCellsC = findAll(byId.content, n => String(n.className || '').includes('heat-cell') && n.attrs.title && n.attrs.title.includes('5.0k'));
  assert.strictEqual(heatCellsC.length, 1, 'reverted heatmap cell must show combined 5.0k');

  docRef = doc;
  doc.activeElement = doc.body;
  // Enter/Space on a control nested in a row belong to that control; on the row itself they toggle the filter and restore focus.
  const pressKey = (row, target, key) => {
    let prevented = false;
    (row.listeners.keydown || []).forEach(fn => fn({ key, target, currentTarget: row, preventDefault() { prevented = true; } }));
    return prevented;
  };
  const srcRowsNow = () => findAll(byId.content, n => String(n.className || '').split(' ').includes('source-row'));
  const selectedNow = () => srcRowsNow().map(r => String(r.className).includes('is-selected')).slice(0, 2);
  for (const key of ['Enter', ' ']) {
    assert.strictEqual(pressKey(srcRowsNow()[1], findAll(srcRowsNow()[1], n => n.textContent === 'Remove stale')[0], key), false, 'nested control must keep its own key handling');
    assert.deepStrictEqual(selectedNow(), [false, false]);
    srcRowsNow()[1].focus();
    assert.strictEqual(pressKey(doc.activeElement, doc.activeElement, key), true);
    assert.deepStrictEqual(selectedNow(), [false, true]);
    assert.strictEqual(doc.activeElement, srcRowsNow()[1], 'focus must remain on replacement source row after ' + JSON.stringify(key));
    assert.strictEqual(doc.activeElement.attrs['aria-pressed'], 'true');
    assert.strictEqual(pressKey(doc.activeElement, doc.activeElement, key), true);
    assert.deepStrictEqual(selectedNow(), [false, false]);
    assert.strictEqual(doc.activeElement, srcRowsNow()[1], 'focus must remain on source row after second ' + JSON.stringify(key));
    assert.strictEqual(doc.activeElement.attrs['aria-pressed'], 'false');
  }

  // A filtered week is partial only for a window edge or the selected source's own archive cutoff.
  const wkReport = win.__TOKEN_USAGE_APP__.getState().lastLeaderboardReport;
  wkReport.window = { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-20T12:00:00Z' };
  wkReport.unified.sources[1].archived_before = '2026-12-10';
  wkReport.unified.weekly_series = [
    { week: '2026-W49', start_date: '2026-11-30', end_date: '2026-12-06', tokens: 100, partial: true, edge_partial: false, by_source: { '0': 100 } },
    { week: '2026-W50', start_date: '2026-12-07', end_date: '2026-12-13', tokens: 300, partial: true, edge_partial: false, by_source: { '0': 100, '1': 200 } },
    { week: '2026-W51', start_date: '2026-12-14', end_date: '2026-12-20', tokens: 200, partial: true, edge_partial: true, by_source: { '1': 200 } }
  ];
  const partialWeeks = () => findAll(byId.content, n => String(n.className || '').split(' ').includes('weekly-row')).map(r => textOf(r).includes('*'));
  srcRowsNow()[0].click();
  assert.deepStrictEqual(partialWeeks(), [false, false, true]);
  srcRowsNow()[1].click();
  assert.deepStrictEqual(partialWeeks(), [true, true, true]);
  srcRowsNow()[1].click();
  assert.deepStrictEqual(partialWeeks(), [true, true, true]);

  // 4. Refused security update shows 1-click Copy command box; confirmed disable hides Unified and rejects late unified payloads.
  byId['settings-btn'].click();
  await flush();
  const prefsReq = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_preferences');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: prefsReq.id, result: {
    structuredContent: {
      unified_rollup: true, profile_label: 'Work', rollup_dir: '/tmp/rollups',
      admin_commands: { base: 'python3 /p/token_usage_admin.py', wizard: 'python3 /p/token_usage_admin.py', enable_unified: 'python3 /p/token_usage_admin.py enable-unified', disable_unified: 'python3 /p/token_usage_admin.py disable-unified', prepare_uninstall: 'python3 /p/token_usage_admin.py prepare-uninstall' }
    }
  } } });
  await flush();
  const saveBtn = findAll(byId['settings-panel'], n => n.tagName === 'BUTTON' && n.textContent === 'Save')[0];
  assert(saveBtn, 'expected Save button for profile_label');
  sent.length = 0;
  saveBtn.click();
  await flush();
  const secReq = sent.find(m => m.method === 'tools/call' && m.params.name === 'update_token_usage_security');
  assert(secReq);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: secReq.id, result: { isError: true, content: [{ type: 'text', text: 'Permission denied' }] } } });
  await flush();
  const cmdInputs = findAll(byId['settings-panel'], n => n.tagName === 'INPUT' && n.readOnly && String(n.value).includes("set-label -- 'Work'"));
  assert(cmdInputs.length >= 1, 'expected fallback single-quoted set-label -- command box');

  // 5. V-M11: Confirmed disable hides Unified and rejects late unified payloads; loadPreferences re-enables on disk confirm.
  const uniCheck = findAll(byId['settings-panel'], n => n.tagName === 'INPUT' && n.attrs && n.attrs['aria-label'] === 'Unified leaderboard')[0]
    || findAll(byId['settings-panel'], n => n.tagName === 'INPUT' && n.checked === true)[0];
  assert(uniCheck, 'expected unified_rollup checkbox');
  sent.length = 0;
  uniCheck.checked = false;
  uniCheck.dispatch('change');
  await flush();
  const disReq = sent.find(m => m.method === 'tools/call' && m.params.name === 'update_token_usage_security' && m.params.arguments.unified_rollup === false);
  assert(disReq, 'expected unified_rollup=false RPC');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: disReq.id, result: {
    structuredContent: { unified_rollup: false, profile_label: 'Work', rollup_dir: '/tmp/rollups' }
  } } });
  await flush();
  // Late stale unified payload must NOT resurrect Unified mode while disabled.
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      mode: 'leaderboard', scope: 'unified', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7d', until: '2026-12-20T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 1, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 100, calls: 1, cache_hit_rate: 0, cost_usd: 0.01, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [],
      unified: { sources: [], coverage: { active_sources: 0 }, combined_totals: { total_tokens: 100, calls: 1, sessions: 1, cost_usd: 0.01, unpriced_calls: 0 }, activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] }, weekly_series: [] }
    }
  } } });
  await flush();
  assert(!textOf(byId.content).includes('Breakdown by Source'), 'late unified payload must be rejected while disabled');

  console.log('AGY_UNIFIED_PANEL_OK');
  process.exit(0);
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AGY_UNIFIED_PANEL_OK", proc.stdout)

        # V-H17: Real Node timezone tests for 15m heatmap in Asia/Kolkata (+05:30) and America/New_York DST fall-back (2026-11-01).
        tz_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
const untilIso = process.argv[2];
const slotIso = process.argv[3];
function mkEl(tag) {
  return {
    tagName: String(tag || 'DIV').toUpperCase(), className: '', textContent: '', value: '', checked: false,
    disabled: false, hidden: false, readOnly: false, style: { setProperty() {} }, attrs: {}, children: [], listeners: {},
    classList: { _s: new Set(), toggle(c, f) { if (f) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    appendChild(ch) { this.children.push(ch); return ch; },
    removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    getBoundingClientRect() { return { width: 800, height: 600 }; }
  };
}
const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','notice','banner','content','updated-at'];
const byId = {}; ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
const sent = []; const listeners = {};
const win = { innerWidth: 800, parent: { postMessage(m) { sent.push(m); } }, addEventListener(e, f) { (listeners[e] = listeners[e] || []).push(f); }, requestAnimationFrame(f) { f(); return 1; } };
const doc = { documentElement: mkEl('HTML'), body: mkEl('BODY'), hidden: false, visibilityState: 'visible', getElementById(i) { return byId[i] || null; }, createElement: mkEl, createElementNS: (_, t) => mkEl(t), createTextNode: t => ({ textContent: String(t), children: [] }), addEventListener() {} };
vm.runInContext(js, vm.createContext({ window: win, document: doc, navigator: {}, console, setTimeout, clearTimeout, setInterval, clearInterval, Map, Set, Date, Math, Number, String, Boolean, Array, Object, Promise, JSON, Error, RegExp }));
const onMsg = listeners.message[0];
const initReq = sent.shift();
onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: initReq.id, result: { hostCapabilities: { serverTools: true }, hostContext: {} } } });
const findAll = (n, p, o = []) => { if (!n || typeof n !== 'object') return o; if (p(n)) o.push(n); (n.children || []).forEach(c => findAll(c, p, o)); return o; };
onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
  structuredContent: {
    mode: 'leaderboard', scope: 'harness', window: { spec: '24h', mode: 'hours', hours: 24, label: 'Last 24h', until: untilIso },
    sort_by: 'tokens', total_sessions: 1,
    combined_totals: { total_tokens: 7777, calls: 1, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
    combined_models: [], leaderboard: [],
    activity: { active_days: 1, granularity: '15m', daily_series: [], bucket_series: [{ start: slotIso, tokens: 7777, calls: 1, sessions: 1, cost_usd: 0.05 }] }
  }
} } });
const cells = findAll(byId.content, n => String(n.className || '').includes('heat-cell') && n.attrs.title && n.attrs.title.includes('7.8k'));
assert(cells.length === 1, 'Expected 15m slot ' + slotIso + ' rendered under TZ=' + process.env.TZ + ', found ' + cells.length);
console.log('TZ_15M_OK');
"""
        for tz_name, until_iso, slot_iso in (
            # Asia/Kolkata (+05:30): 12:15Z is 17:45 IST -> latest local hour 17:00 IST starts at 11:30Z; slot at 12:00Z (17:30 IST).
            ("Asia/Kolkata", "2026-12-20T12:15:00Z", "2026-12-20T12:00:00Z"),
            # America/New_York DST fall-back 2026-11-01: 05:30Z is 01:30 EDT (first 01:xx), 06:30Z is 01:30 EST (second 01:xx)!
            ("America/New_York", "2026-11-01T06:45:00Z", "2026-11-01T06:15:00Z"),
        ):
            with self.subTest(tz=tz_name, slot=slot_iso):
                p_tz = subprocess.run(
                    [node, "-e", tz_script, str(app_html), until_iso, slot_iso],
                    env={**os.environ, "TZ": tz_name},
                    capture_output=True, text=True, timeout=20, check=False,
                )
                self.assertEqual(p_tz.returncode, 0, f"TZ={tz_name} failed:\n{p_tz.stdout}\n{p_tz.stderr}")
                self.assertIn("TZ_15M_OK", p_tz.stdout)

    def test_pricing_file_isolation_precision_watermark_v2_coexistence_and_tz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            gui = home / ".gemini" / "antigravity"
            rollups = Path(tmp) / "rollups"
            rollups.mkdir(mode=0o700)
            os.chmod(rollups, 0o700)
            env = {"HOME": str(home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            # Write two transcripts + an event strictly after until_dt.
            _write_transcript(
                gui,
                self.CID1,
                [
                    {
                        "step_index": "0",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T10:05:00Z",
                        "model": "gemini-2.5-pro",
                        "input_tokens": 1337,
                        "cache_read_tokens": 333,
                        "output_tokens": 777,
                        "tool_calls": [],
                    },
                    {
                        "step_index": "1",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T15:00:00Z",
                        "model": "gemini-2.5-pro",
                        "input_tokens": 9999,
                        "cache_read_tokens": 0,
                        "output_tokens": 9999,
                        "tool_calls": [],
                    },
                ],
            )
            _write_transcript(gui, self.CID2, self._steps("2026-12-20T10:20:00Z", 2111, 311))
            # Create a dummy 1.5.0 index file (history_index.sqlite3) alongside v3 to prove v3 never wipes it.
            v2_path = preferences.get_state_dir(env=env) / "history_index.sqlite3"
            v2_path.parent.mkdir(parents=True, exist_ok=True)
            v2_path.write_bytes(b"v2-sentinel")

            custom_pricing = Path(tmp) / "custom_pricing.json"
            custom_pricing.write_text(json.dumps({
                "models": {"gemini-2.5-pro": {"input": 50.0, "output": 100.0, "cache_read": 5.0}},
            }), encoding="utf-8")

            now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
            # Run with explicit pricing_file first (must not poison persistent cache).
            rep_custom = history_index.analyze_leaderboard(
                token_usage, window_spec="24h", pricing_file=str(custom_pricing), env=env, now=now, use_cache=True
            )
            rep_cached = history_index.analyze_leaderboard(
                token_usage, window_spec="24h", env=env, now=now, use_cache=True
            )
            rep_uncached = history_index.analyze_leaderboard(
                token_usage, window_spec="24h", env=env, now=now, use_cache=False
            )
            self.assertEqual(rep_cached["combined_totals"]["total_tokens"], rep_uncached["combined_totals"]["total_tokens"])
            self.assertAlmostEqual(
                rep_cached["combined_totals"]["cost_usd"],
                rep_uncached["combined_totals"]["cost_usd"],
                places=8,
            )
            self.assertNotAlmostEqual(
                rep_custom["combined_totals"]["cost_usd"],
                rep_cached["combined_totals"]["cost_usd"],
                places=4,
            )
            # Clamping: 15:00Z event (19998 tokens) must NOT appear in <= 12:00Z window!
            self.assertEqual(rep_cached["combined_totals"]["total_tokens"], (1337 + 777 + 333) + (2111 + 311))
            # Bucket cost sum matches combined model cost without round(..., 6) drift.
            bucket_cost = sum(float(b["cost_usd"]) for b in rep_cached["activity"]["bucket_series"])
            self.assertAlmostEqual(bucket_cost, float(rep_cached["combined_totals"]["cost_usd"]), places=6)
            # v2 index untouched!
            self.assertEqual(v2_path.read_bytes(), b"v2-sentinel")

            # Watermark detects conversation_summaries.db relink and transcript deletion.
            preferences.save_security_settings({"unified_rollup": True}, env=env)
            exp1 = history_index.export_rollup(token_usage, env=env, now=now)
            self.assertEqual(exp1["status"], "exported", exp1)
            meta1 = unified_rollup.read_own_rollup_meta("agy", preferences.get_profile_canonical_root(env=env), env=env)
            assert meta1 is not None
            # Second export with no change does verified_at-only refresh.
            exp2 = history_index.export_rollup(token_usage, env=env, now=now + timedelta(minutes=20))
            self.assertEqual(exp2["status"], "verified", exp2)
            # Relink CID2 under CID1 in conversation_summaries.db -> watermark changes!
            import sqlite3
            summaries_db = gui / "conversation_summaries.db"
            scon = sqlite3.connect(str(summaries_db))
            try:
                scon.execute("CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT, parent_conversation_id TEXT)")
                scon.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", (self.CID2, "Sub", self.CID1))
                scon.commit()
            finally:
                scon.close()
            exp3 = history_index.export_rollup(token_usage, env=env, now=now + timedelta(minutes=21))
            self.assertEqual(exp3["status"], "exported", exp3)
            meta3 = unified_rollup.read_own_rollup_meta("agy", preferences.get_profile_canonical_root(env=env), env=env)
            assert meta3 is not None
            self.assertNotEqual(meta1["source_watermark"], meta3["source_watermark"])
            # Delete CID2 transcript -> watermark changes again!
            (gui / "brain" / self.CID2 / ".system_generated" / "logs" / "transcript.jsonl").unlink()
            exp4 = history_index.export_rollup(token_usage, env=env, now=now + timedelta(minutes=22))
            self.assertEqual(exp4["status"], "exported", exp4)
            meta4 = unified_rollup.read_own_rollup_meta("agy", preferences.get_profile_canonical_root(env=env), env=env)
            assert meta4 is not None
            self.assertNotEqual(meta3["source_watermark"], meta4["source_watermark"])

            # Verify unified analysis across 24h, 7d, 30d (dead allow_export branch removed per V-L1).
            for w in ("24h", "7d", "30d"):
                ru = history_index.analyze_leaderboard(
                    token_usage, window_spec=w, scope="unified", env=env, now=now
                )
                self.assertEqual(ru["scope"], "unified")
                self.assertIsNotNone(ru["unified"])
                self.assertEqual(ru["unified"]["combined_totals"]["total_tokens"], 1337 + 777 + 333)

    def test_mcp_stdio_initialized_short_lived_and_detached_eof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            gui = home / ".gemini" / "antigravity"
            rollups = Path(tmp) / "rollups"
            rollups.mkdir(mode=0o700)
            os.chmod(rollups, 0o700)
            _write_transcript(gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 500, 50))
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "TOKEN_USAGE_ROLLUP_DIR": str(rollups),
            }
            preferences.save_security_settings({"unified_rollup": True}, env=env)
            srv = Path(__file__).resolve().parents[1] / "scripts" / "mcp_server.py"
            msgs = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}) + "\n"
            )
            import subprocess
            import time as _time
            t0 = _time.monotonic()
            proc = subprocess.run(
                [sys.executable, "-I", str(srv)],
                input=msgs,
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            elapsed = _time.monotonic() - t0
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertLess(elapsed, 5.0, f"short-lived mcp_server should exit promptly, took {elapsed:.2f}s")
            lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual({m["id"] for m in lines}, {1, 2})
            # Short-lived session (< startup delay) must NOT spawn an EOF rollup export!
            self.assertEqual(list(rollups.glob("agy.*.sqlite3")), [])

    def test_remediation_regressions_agy_isolation_migration_and_brain_error(self) -> None:
        import token_usage_admin
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            rollups = Path(tmp) / "rollups"
            rollups.mkdir(mode=0o700)
            os.chmod(rollups, 0o700)

            # V-C1: Rejected alternate PLUGIN_DATA root (world-writable 0777) fails CLOSED (does not fall back to default ~/.gemini).
            if hasattr(os, "getuid"):
                bad_alt = home / "world_alt"
                bad_pd = bad_alt / "plugin_data" / "token-usage"
                bad_pd.mkdir(parents=True)
                os.chmod(bad_alt, 0o777)
                env_bad = {"HOME": str(home), "PLUGIN_DATA": str(bad_pd)}
                status, root_path = preferences.derive_plugin_data_app_root_status(env=env_bad)
                self.assertIsNone(root_path)
                self.assertEqual(status, "rejected_root")
                self.assertEqual(token_usage.allowed_app_data_roots(env=env_bad), [])

            # V-H16: 1.5->1.6 migration preserves precision_speed_hooks=True, rescues _previous_statusline,
            # and fails closed on corrupt sibling prompt_excerpt_policy.
            mig_home = Path(tmp) / "mig_home"
            cli_dir = mig_home / ".gemini" / "antigravity-cli" / "plugin_data" / "token-usage"
            gui_dir = mig_home / ".gemini" / "antigravity" / "plugin_data" / "token-usage"
            ide_dir = mig_home / ".gemini" / "antigravity-ide" / "plugin_data" / "token-usage"
            for d in (cli_dir, gui_dir, ide_dir):
                d.mkdir(parents=True)
            cli_prefs = cli_dir / "preferences.json"
            gui_prefs = gui_dir / "preferences.json"
            ide_prefs = ide_dir / "preferences.json"
            cli_prefs.write_text(json.dumps({
                "precision_speed_hooks": True,
                "_previous_statusline": {"type": "command", "command": "old-sl"},
                "prompt_excerpt_policy": {"enabled": True, "scope": "all_local", "visibility": "model"},
            }), encoding="utf-8")
            gui_prefs.write_text(json.dumps({
                "precision_speed_hooks": True,
                "prompt_excerpt_policy": {"enabled": True, "scope": "all_local", "visibility": "model"},
            }), encoding="utf-8")
            ide_prefs.write_text("{corrupt legacy json", encoding="utf-8")
            # Desktop (gui_prefs) is newer than CLI (cli_prefs), and IDE is corrupt.
            os.utime(cli_prefs, (1000, 1000))
            os.utime(gui_prefs, (2000, 2000))
            os.utime(ide_prefs, (3000, 3000))
            env_mig = {"HOME": str(mig_home)}
            migrated = preferences.load_preferences(env=env_mig)
            self.assertTrue(migrated["precision_speed_hooks"])
            self.assertFalse(migrated["prompt_excerpt_policy"]["enabled"])  # fail-closed on corrupt sibling!
            raw_migrated = json.loads(preferences.get_preferences_path(env=env_mig).read_text(encoding="utf-8"))
            self.assertEqual(raw_migrated.get("_previous_statusline"), {"type": "command", "command": "old-sl"})

            # V-H12: chmod 000 brain/ aborts export_rollup without overwriting an existing valid rollup!
            if hasattr(os, "getuid") and os.getuid() != 0:
                b_home = Path(tmp) / "brain_err_home"
                gui = b_home / ".gemini" / "antigravity"
                _write_transcript(gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 2000, 200))
                b_env = {"HOME": str(b_home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
                preferences.save_security_settings({"unified_rollup": True}, env=b_env)
                now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
                r1 = history_index.export_rollup(token_usage, env=b_env, now=now)
                self.assertEqual(r1["status"], "exported")
                brain_dir = gui / "brain"
                os.chmod(brain_dir, 0o000)
                try:
                    r2 = history_index.export_rollup(token_usage, env=b_env, now=now + timedelta(minutes=20))
                    self.assertEqual(r2["status"], "skipped_inaccessible_roots", r2)
                    # Existing valid rollup must stay intact!
                    rd = unified_rollup.read_rollups(env=b_env, now=now + timedelta(minutes=21))
                    src = next(s for s in rd["sources"] if s["source_id"] == r1["own_source_id"])
                    self.assertTrue(src["available"])
                    self.assertEqual(src["active_totals"]["total_tokens"], 2200)
                finally:
                    os.chmod(brain_dir, 0o700)

            # V-C2: prepare-uninstall --remove-state on corrupt prefs cleans up rollups & never deletes $HOME!
            c_home = Path(tmp) / "corrupt_uninst_home"
            c_home.mkdir()
            c_env = {"HOME": str(c_home), "TOKEN_USAGE_ROLLUP_DIR": str(rollups)}
            c_gui = c_home / ".gemini" / "antigravity"
            _write_transcript(c_gui, self.CID1, self._steps("2026-12-20T10:05:00Z", 500, 50))
            preferences.save_security_settings({"unified_rollup": True}, env=c_env)
            history_index.export_rollup(token_usage, env=c_env)
            # Corrupt preferences.json after export
            preferences.get_preferences_path(env=c_env).write_text("{corrupt", encoding="utf-8")
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = token_usage_admin.main(["prepare-uninstall", "--yes", "--remove-state"], env=c_env)
            self.assertEqual(rc, 0)
            self.assertTrue(c_home.is_dir())
            self.assertIsNone(unified_rollup.read_own_rollup_meta("agy", preferences.get_profile_canonical_root(env=c_env), env=c_env))


class TestInvalidProfileAgy(unittest.TestCase):
    """A profile that can't be identified must never act as the default one."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(os.path.realpath(tmp.name))
        self.default_state = self.home / ".gemini/config/token-usage"
        self.default_state.mkdir(parents=True)
        self.rollups = self.home / "rollups"
        self.base = {"HOME": str(self.home), "TOKEN_USAGE_ROLLUP_DIR": str(self.rollups)}
        preferences.save_security_settings({"unified_rollup": True}, env=self.base)
        preferences.save_host_config({"disable_self_update": True}, env=self.base)

    def _tree(self):
        return {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

    def _bad_envs(self):
        for var, val in (('ANTIGRAVITY_APP_DATA_DIR', 'jetski'), ('ANTIGRAVITY_APP_DATA_DIR', '/tmp'), ('ANTIGRAVITY_APP_DATA_DIR', '~'), ('ANTIGRAVITY_APP_DATA_DIR', '~/.gemini'), ('PLUGIN_DATA', 'rel/data')):
            yield dict(self.base, **{var: val})

    def _run(self, main, argv, env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_invalid_variables_refuse_everything(self) -> None:
        before = self._tree()
        for env in self._bad_envs():
            bad = (set(env) - set(self.base)).pop()
            with self.subTest(var=bad, value=env[bad]):
                self.assertIn(bad, preferences.get_profile_isolation_warning(env=env))
                self.assertFalse(preferences.is_default_agy_profile(env=env))
                self.assertFalse(preferences.get_profile_canonical_root(env=env))
                self.assertNotIn(self.home, preferences.get_state_dir(env=env).parents)
                prefs = preferences.load_preferences(env=env)
                self.assertIn(bad, prefs["prefs_warning"])
                self.assertFalse(prefs["unified_rollup"])
                self.assertEqual(prefs["admin_commands"], {})
                self.assertIn(bad, preferences.load_host_config(env=env)["warning"])
                for save in (
                    lambda: preferences.save_preferences({}, env=env),
                    lambda: preferences.save_security_settings({"unified_rollup": False}, env=env),
                    lambda: preferences.save_host_config({"disable_self_update": False}, env=env),
                ):
                    with self.assertRaisesRegex(ValueError, bad):
                        save()
                self.assertEqual(history_index.export_rollup(token_usage, env=env)["status"], "disabled")
                merged = preferences.host_config_env(env=env)
                self.assertTrue(self_update.self_update_disabled(merged))
                self.assertIn("invalid profile", self_update.self_update_disabled_reason(merged))
                self.assertNotIn(self.home, self_update.state_dir("agy", merged).parents)
                for main, argv in (
                    (token_usage.main, ["--leaderboard", "--no-quota"]),
                    (token_usage.main, ["--set-pref", "show_sidebar_entrypoint=false"]),
                    (detailed_report.main, ["--disable-excerpts"]),
                    (token_usage_admin.main, ["disable-unified"]),
                    (token_usage_admin.main, ["set-host", "--clear", "disable_self_update"]),
                    (token_usage_admin.main, ["prepare-uninstall", "--yes", "--remove-state"]),
                ):
                    code, _, err = self._run(main, argv, env)
                    self.assertEqual(code, 2, argv)
                    self.assertIn(bad, err)
                with mock.patch.dict(os.environ, env, clear=True):
                    def call(name):
                        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}
                        return mcp_server.handle_message(msg)["result"]

                    res = call(mcp_server.LEADERBOARD_TOOL_NAME)
                    self.assertTrue(res["isError"])
                    self.assertIn(bad, res["content"][0]["text"])
                    self.assertFalse(call(mcp_server.GET_PREFS_TOOL_NAME).get("isError"))
        self.assertEqual(self._tree(), before)

    def test_app_data_dir_retargets_settings(self) -> None:
        work = self.home / ".gemini/jetski"
        work.mkdir(mode=0o700, parents=True)
        env = dict(self.base, **{"PLUGIN_DATA": str(self.default_state)})
        code, _, err = self._run(token_usage.main, ["--set-pref", "show_sidebar_entrypoint=false", "--app-data-dir", str(work)], env)
        self.assertEqual(code, 0, err)
        code, _, err = self._run(detailed_report.main, ["--enable-excerpts", "all_local", "--app-data-dir", str(work)], env)
        self.assertEqual(code, 0, err)
        work_env = dict(self.base, ANTIGRAVITY_APP_DATA_DIR=str(work))
        key = "show_sidebar_entrypoint"
        self.assertFalse(preferences.load_preferences(env=work_env)[key])
        self.assertTrue(preferences.load_preferences(env=work_env)["prompt_excerpt_policy"]["enabled"])
        self.assertTrue(preferences.load_preferences(env=self.base)[key])
        self.assertFalse(preferences.load_preferences(env=self.base)["prompt_excerpt_policy"]["enabled"])
        code, _, err = self._run(token_usage.main, ["--set-pref", "show_sidebar_entrypoint=false", "--app-data-dir", "relative"], env)
        self.assertEqual(code, 2)
        self.assertIn("absolute", err)

    def test_delete_rollup_isolation_and_lost_host_id(self) -> None:
        self.assertEqual(history_index.export_rollup(token_usage, env=self.base)["status"], "exported")
        isolated = {"HOME": str(self.home), "TOKEN_USAGE_INDEX_DB": str(self.home / "x.sqlite3")}
        code, _, err = self._run(token_usage_admin.main, ["delete-rollup"], isolated)
        self.assertEqual(code, 2)
        self.assertIn("TOKEN_USAGE_ROLLUP_DIR", err)
        record = self.default_state / unified_rollup.PUBLISHED_RECORD_NAME
        saved = record.read_bytes()
        (self.rollups / ".host_id").unlink()
        record.unlink()
        code, out, err = self._run(token_usage_admin.main, ["delete-rollup"], self.base)
        self.assertEqual(code, 1)
        self.assertIn("could not confirm", err)
        self.assertNotIn("No rollup found", out)
        record.write_bytes(saved)
        code, out, err = self._run(token_usage_admin.main, ["delete-rollup"], self.base)
        self.assertEqual(code, 0, err)
        self.assertIn("still enabled", err)
        self.assertEqual(list(self.rollups.glob("agy.*.sqlite3")), [])

    def test_opt_out_claims_removal_only_when_files_were_removed(self) -> None:
        def opt_out(env) -> str:
            with mock.patch.dict(os.environ, env, clear=True):
                msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": mcp_server.UPDATE_SECURITY_TOOL_NAME, "arguments": {"unified_rollup": False}}}
                return mcp_server.handle_message(msg)["result"]["content"][0]["text"]

        self.assertEqual(history_index.export_rollup(token_usage, env=self.base)["status"], "exported")
        self.assertIn("rollup files removed", opt_out(self.base))
        self.assertIn("had no rollup files", opt_out(self.base))
        isolated = {"HOME": str(self.home), "TOKEN_USAGE_INDEX_DB": str(self.home / "x.sqlite3")}
        self.assertIn("were not removed", opt_out(isolated))
        with mock.patch.object(unified_rollup, "delete_own_rollups", return_value={
            "action": "delete_error", "deleted": False, "error": "disk on fire",
        }):
            text = opt_out(self.base)
        self.assertIn("cleanup failed: disk on fire", text)
        self.assertNotIn("removed.", text)

    def test_remove_state_includes_quarantined_indexes(self) -> None:
        index = self.default_state / "history_index_v3.sqlite3"
        index.write_text("not a database")
        moved = [index.with_name(f"{index.name}{sfx}.corrupt.1766000000") for sfx in ("", "-wal", "-shm")]
        for path in moved:
            path.write_text("titles")
        journal = Path(f"{index}-journal")
        journal.write_text("x")
        keep = [self.default_state / n for n in ("mine.sqlite3.corrupt.1", f"{index.name}.corrupt.old", "notes.txt")]
        for path in keep:
            path.write_text("keep")
        self._run(token_usage_admin.main, ["prepare-uninstall", "--yes", "--remove-state"], self.base)
        for path in moved + [journal]:
            self.assertFalse(path.exists(), path)
        self.assertEqual(sorted(self.default_state.iterdir()), sorted(keep))

    def test_uninstall_finds_rollup_after_host_id_is_lost(self) -> None:
        self.assertEqual(history_index.export_rollup(token_usage, env=self.base)["status"], "exported")
        (self.rollups / ".host_id").unlink()
        (self.default_state / "preferences.json").write_text("damaged")
        self._run(token_usage_admin.main, ["prepare-uninstall", "--yes", "--remove-state"], self.base)
        self.assertEqual(list(self.rollups.glob("agy.*.sqlite3")), [])
        self.assertFalse((self.default_state / unified_rollup.PUBLISHED_RECORD_NAME).exists())

    def test_isolated_profile_leaves_shared_settings_alone(self) -> None:
        plugin = self.home / "plugin"
        (plugin / "scripts").mkdir(parents=True)
        (plugin / "scripts" / "statusline.py").write_text("")
        hooks = plugin / "hooks.json"
        hooks.write_text(json.dumps({preferences.HOOK_NAME: {"enabled": True}}))
        settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True)
        base = dict(self.base, PLUGIN_ROOT=str(plugin))
        self.assertTrue(preferences.save_preferences({"agy_statusline": True}, env=base)["statusline_sync"]["synced"])
        before = (hooks.read_bytes(), settings.read_bytes())

        work = self.home / ".gemini" / "jetski"
        work.mkdir(mode=0o700)
        env = dict(base, ANTIGRAVITY_APP_DATA_DIR=str(work))
        prefs = preferences.load_preferences(env=env)
        self.assertFalse(prefs["statusline_writable"])
        self.assertFalse(prefs["hooks_writable"])
        self.assertIn("--cli-settings-path", prefs["statusline_unavailable_reason"])
        res = preferences.save_preferences({"agy_statusline": True, "precision_speed_hooks": True}, env=env)
        self.assertIn("--cli-settings-path", res["statusline_sync"]["error"])
        self.assertIn("shared", res["hooks_sync"]["error"])
        self.assertFalse(res["agy_statusline"])
        self.assertFalse(res["precision_speed_hooks"])
        code, out, err = self._run(token_usage_admin.main, ["prepare-uninstall", "--yes"], env)
        self.assertEqual(code, 0, err)
        self.assertIn("shared with other Antigravity profiles", err)
        self.assertEqual((hooks.read_bytes(), settings.read_bytes()), before)

        # Once the profile names its own settings file, the status line works there.
        own = work / "settings.json"
        preferences.save_host_config({"cli_settings_path": str(own)}, env=env)
        self.assertTrue(preferences.save_preferences({"agy_statusline": True}, env=env)["statusline_sync"]["synced"])
        self.assertTrue(own.is_file())
        self.assertEqual(settings.read_bytes(), before[1])


class TestQuotaBucketLeaderboard(unittest.TestCase):
    def _sample_quota(self, now: datetime) -> dict:
        return token_usage.parse_agy_usage_json(
            {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "description": "Models within this group: Gemini Neon, Gemini Carbon",
                                "buckets": [
                                    {
                                        "id": "gemini-5h",
                                        "name": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remaining_fraction": 0.90,
                                        "reset_time": (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                    {
                                        "id": "gemini-weekly",
                                        "name": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remaining_fraction": 0.98,
                                        # Reset in 6d 22h -> only 2 hours elapsed in the current weekly bucket!
                                        "reset_time": (now + timedelta(days=6, hours=22)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                                "buckets": [
                                    {
                                        "id": "3p-5h",
                                        "name": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remaining_fraction": 0.85,
                                        "reset_time": (now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                    {
                                        "id": "3p-weekly",
                                        "name": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remaining_fraction": 0.95,
                                        "reset_time": (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                ],
                            },
                        ]
                    }
                },
            },
            now=now,
        )

    def _write_transcript(self, app_dir: Path, cid: str, steps: list) -> None:
        tx = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        tx.parent.mkdir(parents=True, exist_ok=True)
        tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

    def _step(self, model: str, ts: datetime, inp: int = 1000, out: int = 200) -> dict:
        return {
            "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": model,
            "input_tokens": inp,
            "output_tokens": out,
        }

    def test_extract_and_granularity_uses_max_hours(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        quota = self._sample_quota(now)
        buckets = token_usage.extract_quota_buckets(quota)
        self.assertEqual([b["id"] for b in buckets], ["gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"])
        self.assertEqual([b["label"] for b in buckets], ["Gemini 5h", "Gemini Weekly", "Claude/GPT 5h", "Claude/GPT Weekly"])
        self.assertEqual([b["max_hours"] for b in buckets], [5.0, 168.0, 5.0, 168.0])

        # gemini-weekly has only 2h elapsed, yet its max_hours is 168 -> granularity must be '1h', not '15m'.
        w_info, since_dt, until_dt, _ = token_usage.resolve_quota_bucket_window("gemini-weekly", quota, now=now)
        self.assertAlmostEqual(w_info["hours"], 2.0, delta=0.05)
        self.assertEqual(w_info["max_hours"], 168.0)
        self.assertEqual(history_index._select_heatmap_granularity(w_info, since_dt=since_dt, until_dt=until_dt), "1h")

        w_5h, s5, u5, _ = token_usage.resolve_quota_bucket_window("gemini-5h", quota, now=now)
        self.assertEqual(w_5h["max_hours"], 5.0)
        self.assertEqual(history_index._select_heatmap_granularity(w_5h, since_dt=s5, until_dt=u5), "15m")

    def test_leaderboard_filters_by_quota_bucket_and_rejects_unified(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        quota = self._sample_quota(now)
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "antigravity"
            # Conv 1: Gemini only, 1h ago (inside gemini-5h & gemini-weekly)
            self._write_transcript(app_dir, "11111111-1111-4111-8111-111111111111", [
                self._step("gemini-neon-medium", now - timedelta(hours=1), inp=2000, out=500),
            ])
            # Conv 2: Claude only, 30m ago (inside 3p-5h, outside gemini-5h)
            self._write_transcript(app_dir, "22222222-2222-4222-8222-222222222222", [
                self._step("claude-opus-5-5", now - timedelta(minutes=30), inp=3000, out=600),
            ])
            # Conv 3: Mixed Gemini + Claude, plus an older Gemini call 4h ago (outside gemini-5h which started 2h ago)
            self._write_transcript(app_dir, "33333333-3333-4333-8333-333333333333", [
                self._step("gemini-neon-medium", now - timedelta(hours=4), inp=9000, out=1000),
                self._step("gemini-neon-medium", now - timedelta(minutes=45), inp=1000, out=100),
                self._step("claude-sonnet-5-5", now - timedelta(minutes=20), inp=4000, out=400),
            ])

            rep_gem = token_usage.analyze_leaderboard(
                app_data_dir=str(app_dir),
                quota_data=quota,
                quota_bucket="gemini-5h",
                now=now,
                use_cache=False,
            )
            self.assertEqual(rep_gem["window"]["mode"], "quota_bucket")
            self.assertEqual(rep_gem["window"]["quota_bucket"]["id"], "gemini-5h")
            self.assertEqual(rep_gem["activity"]["granularity"], "15m")
            self.assertEqual(len(rep_gem["quota_buckets"]), 4)
            cids = [e["conversation_id"] for e in rep_gem["leaderboard"]]
            self.assertEqual(set(cids), {"11111111-1111-4111-8111-111111111111", "33333333-3333-4333-8333-333333333333"})
            # Conv 3 must only count its in-window Gemini step (1100 tokens), not its Claude or 4h-old step.
            c3 = next(e for e in rep_gem["leaderboard"] if e["conversation_id"].startswith("33333333"))
            self.assertEqual(c3["combined_totals"]["total_tokens"], 1100)

            rep_3p = token_usage.analyze_leaderboard(
                app_data_dir=str(app_dir),
                quota_data=quota,
                quota_bucket="3p-5h",
                now=now,
                use_cache=False,
            )
            self.assertEqual(
                {e["conversation_id"] for e in rep_3p["leaderboard"]},
                {"22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"},
            )

            # Weekly bucket with only 2h elapsed still gets '1h' granularity.
            rep_wk = token_usage.analyze_leaderboard(
                app_data_dir=str(app_dir),
                quota_data=quota,
                quota_bucket="gemini-weekly",
                now=now,
                use_cache=False,
            )
            self.assertEqual(rep_wk["activity"]["granularity"], "1h")

            # Unknown bucket raises ValueError listing available IDs.
            with self.assertRaises(ValueError) as ctx:
                token_usage.analyze_leaderboard(
                    app_data_dir=str(app_dir),
                    quota_data=quota,
                    quota_bucket="nonexistent",
                    now=now,
                    use_cache=False,
                )
            self.assertIn("gemini-5h", str(ctx.exception))

            # Unified scope rejects quota_bucket in both analyze_leaderboard and MCP handler.
            with self.assertRaises(ValueError):
                token_usage.analyze_leaderboard(
                    scope="unified",
                    quota_data=quota,
                    quota_bucket="gemini-5h",
                    now=now,
                    use_cache=False,
                )
            mcp_err = mcp_server._handle_leaderboard_tool({"scope": "unified", "quota_bucket": "gemini-5h"})
            self.assertTrue(mcp_err["isError"])
            self.assertIn("scope='unified'", mcp_err["content"][0]["text"])

            # Unrecognised group raises ValueError instead of silently counting all models.
            unknown_quota = token_usage.parse_agy_usage_json(
                {
                    "status": "SUCCESS",
                    "command": {
                        "data": {
                            "groups": [
                                {
                                    "name": "Mystery Tier",
                                    "buckets": [
                                        {
                                            "id": "mystery-5h",
                                            "window": "5h",
                                            "remaining_fraction": 0.9,
                                            "reset_time": (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                },
                now=now,
            )
            with self.assertRaises(ValueError):
                token_usage.analyze_leaderboard(
                    app_data_dir=str(app_dir),
                    quota_data=unknown_quota,
                    quota_bucket="mystery-5h",
                    now=now,
                    use_cache=False,
                )

            # 0% used with no reset time produces an empty window rather than trailing history.
            reset_quota = token_usage.parse_agy_usage_json(
                {
                    "status": "SUCCESS",
                    "command": {
                        "data": {
                            "groups": [
                                {
                                    "name": "Gemini Models",
                                    "buckets": [
                                        {
                                            "id": "gemini-5h",
                                            "window": "5h",
                                            "remaining_fraction": 1.0,
                                            "reset_time": None,
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                },
                now=now,
            )
            rep_empty = token_usage.analyze_leaderboard(
                app_data_dir=str(app_dir),
                quota_data=reset_quota,
                quota_bucket="gemini-5h",
                now=now,
                use_cache=False,
            )
            self.assertEqual(rep_empty["total_sessions"], 0)
            self.assertEqual(rep_empty["window"]["hours"], 0.0)

            # When quota is not requested in harness mode, quota_buckets is None (not []).
            rep_noq = token_usage.analyze_leaderboard(
                app_data_dir=str(app_dir),
                include_quota=False,
                now=now,
                use_cache=False,
            )
            self.assertIsNone(rep_noq["quota_buckets"])

    def test_ui_quota_bucket_pills_and_unified_hiding(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(__file__).resolve().parent.parent / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
function mkEl(tag) {
  return {
    tagName: String(tag || 'DIV').toUpperCase(), className: '', textContent: '', value: '', checked: false,
    disabled: false, hidden: false, readOnly: false, style: { setProperty() {} }, attrs: {}, children: [], listeners: {}, parentElement: null,
    classList: { _s: new Set(), toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    appendChild(ch) { if (ch && typeof ch === 'object') ch.parentElement = this; this.children.push(ch); return ch; },
    removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { if (this.disabled) return; (this.listeners.click || []).forEach(fn => fn({ stopPropagation() {}, preventDefault() {} })); },
    dispatch(ev) { (this.listeners[ev] || []).forEach(fn => fn()); },
    focus() {}, select() {},
    getBoundingClientRect() { return { width: 800, height: 600 }; }
  };
}
const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','notice','banner','content','updated-at'];
const byId = {};
ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
const sent = []; let onMsg = null;
const win = {
  innerWidth: 900,
  addEventListener(ev, fn) { if (ev === 'message') onMsg = fn; },
  parent: { postMessage(msg) { sent.push(msg); } },
  requestAnimationFrame(fn) { fn(); return 1; },
  setTimeout, clearTimeout, setInterval, clearInterval,
};
const doc = {
  documentElement: mkEl('HTML'),
  body: mkEl('BODY'),
  hidden: false,
  visibilityState: 'visible',
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return mkEl(tag); },
  addEventListener() {},
};
vm.runInNewContext(js, { window: win, document: doc, navigator: {}, console, Date, Math, Number, String, Array, Object, Boolean, JSON, Map, Set, Promise, RegExp, isNaN, isFinite, setTimeout, clearTimeout, setInterval, clearInterval });
const flush = () => new Promise(r => setImmediate(r));
const findAll = (n, pred, out = []) => { if (!n) return out; if (pred(n)) out.push(n); (n.children || []).forEach(c => findAll(c, pred, out)); return out; };
const buckets = [
  { id: 'gemini-5h', label: 'Gemini 5h', group: 'Gemini Models', window: '5h', window_label: '5-Hour', max_hours: 5.0, remaining_percent: 90.0, used_percent: 10.0, resets_in: '3h' },
  { id: 'gemini-weekly', label: 'Gemini Weekly', group: 'Gemini Models', window: 'weekly', window_label: 'Weekly', max_hours: 168.0, remaining_percent: 80.0, used_percent: 20.0, resets_in: '6d 22h' },
];
(async () => {
  const initReq = sent.find(m => m.method === 'ui/initialize');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: initReq.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } } });
  await flush();
  // Chat-opened leaderboard has quota_buckets: null -> panel hydrates once with include_quota: true.
  sent.length = 0;
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 1000, sessions: 2, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: null
    }
  } } });
  await flush();
  const hydrateReq = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(hydrateReq && hydrateReq.params.arguments.include_quota === true, 'expected one-time bucket hydrate');
  // Clicking a time pill (30d) while the automatic hydrate is still in flight must forward include_quota: true to the queued request.
  const btn30dEarly = findAll(byId.content, n => n.tagName === 'BUTTON' && n.textContent === '30d')[0];
  sent.length = 0;
  btn30dEarly.click();
  await flush();
  assert.strictEqual(sent.length, 0, '30d click should queue behind in-flight hydrate');
  // Answering the superseded hydrate request drains the queued 30d request with include_quota: true!
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: hydrateReq.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: buckets
    }
  } } });
  await flush();
  const queued30d = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(queued30d && queued30d.params.arguments.window === '30d' && queued30d.params.arguments.include_quota === true, 'queued 30d after superseded hydrate must still request quota');

  // Switching to Unified while that quota request is still in flight, then back to This harness, must still request quota.
  const unifiedEarly = findAll(byId.content, n => n.tagName === 'BUTTON' && n.textContent === 'Unified')[0];
  sent.length = 0;
  unifiedEarly.click();
  await flush();
  // Complete superseded queued30d -> drains Unified (include_quota: false).
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: queued30d.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: '30d', mode: 'hours', hours: 720, label: 'Last 30 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: buckets
    }
  } } });
  await flush();
  const reqUEarly = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(reqUEarly && reqUEarly.params.arguments.scope === 'unified' && reqUEarly.params.arguments.include_quota === false);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: reqUEarly.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'unified', window: { spec: '30d', mode: 'hours', hours: 720, label: 'Last 30 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: [],
      unified: { sources: [], coverage: { active_sources: 0 }, combined_totals: { total_tokens: 1000, calls: 2, sessions: 2, cost_usd: 0.05, unpriced_calls: 0 }, activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] }, weekly_series: [] }
    }
  } } });
  await flush();
  const harnessBack = findAll(byId.content, n => n.tagName === 'BUTTON' && n.textContent === 'This harness')[0];
  sent.length = 0;
  harnessBack.click();
  await flush();
  const reqBack = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(reqBack && reqBack.params.arguments.scope === 'harness' && reqBack.params.arguments.include_quota === true, 'returning from Unified after superseding hydrate must request quota');

  // Answering that request with quota_buckets: null (e.g. quota disabled) must NOT trigger another automatic request.
  sent.length = 0;
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: reqBack.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: '30d', mode: 'hours', hours: 720, label: 'Last 30 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 1000, sessions: 2, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: null
    }
  } } });
  await flush();
  assert.strictEqual(sent.filter(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard').length, 0, 'null quota_buckets must not loop');

  // Clicking Refresh forces a fresh quota fetch; a transient failure (quota.available=false) leaves pills recoverable.
  sent.length = 0;
  byId['refresh-btn'].click();
  await flush();
  const refFail = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(refFail && refFail.params.arguments.include_quota === true && refFail.params.arguments.force_refresh_quota === true);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: refFail.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 1000, sessions: 2, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota: { available: false, error: 'offline' }, quota_buckets: []
    }
  } } });
  await flush();
  assert.strictEqual(findAll(byId.content, n => String(n.className || '').includes('bucket-filter-bar')).length, 0);

  // Clicking Refresh again after quota recovers loads the bucket pills.
  sent.length = 0;
  byId['refresh-btn'].click();
  await flush();
  const refOk = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(refOk && refOk.params.arguments.include_quota === true && refOk.params.arguments.force_refresh_quota === true);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: refOk.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 1000, sessions: 2, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota: { available: true }, quota_buckets: buckets
    }
  } } });
  await flush();
  const bucketBar = findAll(byId.content, n => String(n.className || '').includes('bucket-filter-bar'));
  assert.strictEqual(bucketBar.length, 1, 'expected bucket-filter-bar in harness mode');
  const bBtns = findAll(bucketBar[0], n => n.tagName === 'BUTTON');
  assert.deepStrictEqual(bBtns.map(b => b.textContent), ['Gemini 5h', 'Gemini Weekly']);

  // A subsequent failed refresh (quota.available=false) must NOT briefly hide the already-loaded pills.
  sent.length = 0;
  byId['refresh-btn'].click();
  await flush();
  const refTransientFail = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(refTransientFail && refTransientFail.params.arguments.include_quota === true);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: refTransientFail.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 1000, sessions: 2, cost_usd: 0.05 }], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota: { available: false, error: 'timeout' }, quota_buckets: []
    }
  } } });
  await flush();
  assert.strictEqual(findAll(byId.content, n => String(n.className || '').includes('bucket-filter-bar')).length, 1, 'already-loaded pills must remain visible when a refresh quota check fails');

  // Clicking 7d after buckets are loaded must NOT re-request quota (include_quota: false).
  const btn7d = findAll(byId.content, n => n.tagName === 'BUTTON' && n.textContent === '7d')[0];
  sent.length = 0;
  btn7d.click();
  await flush();
  const req7d = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(req7d && req7d.params.arguments.window === '7d' && req7d.params.arguments.include_quota === false, '7d click must reuse cached buckets');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: req7d.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1h', bucket_series: [] },
      leaderboard: [], quota_buckets: null
    }
  } } });
  await flush();

  // Click Gemini Weekly -> requests quota_bucket='gemini-weekly' & include_quota=true.
  const bBtns2 = findAll(byId.content, n => n.tagName === 'BUTTON' && n.attrs && n.attrs['data-quota-bucket']);
  sent.length = 0;
  bBtns2[1].click();
  await flush();
  const req1 = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(req1, 'expected leaderboard call');
  assert.strictEqual(req1.params.arguments.quota_bucket, 'gemini-weekly');
  assert.strictEqual(req1.params.arguments.include_quota, true);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: req1.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness',
      window: { spec: 'gemini-weekly', mode: 'quota_bucket', label: 'Gemini Models · Weekly Rolling Bucket', hours: 2.0, max_hours: 168.0, since: '2026-12-30T10:00:00Z', until: '2026-12-30T12:00:00Z', quota_bucket: buckets[1] },
      sort_by: 'tokens', total_sessions: 1, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 500, calls: 1, cache_hit_rate: 0, cost_usd: 0.02, unpriced_calls: 0 },
      combined_models: [],
      activity: { active_days: 1, daily_series: [{ date: '2026-12-30', tokens: 500, sessions: 1, cost_usd: 0.02 }], granularity: '1h', bucket_series: [{ start: '2026-12-30T11:00:00Z', tokens: 500, calls: 1, sessions: 1, cost_usd: 0.02 }] },
      leaderboard: [], quota_buckets: buckets
    }
  } } });
  await flush();
  const activePills = findAll(byId.content, n => n.tagName === 'BUTTON' && String(n.className || '').includes('pill') && String(n.className).includes('active'));
  assert.deepStrictEqual(activePills.map(b => b.textContent), ['Gemini Weekly']);
  const heatTitle = findAll(byId.content, n => n.className === 'card-title').map(n => n.textContent).find(t => t.includes('Activity Heatmap'));
  assert(heatTitle && heatTitle.includes('Gemini Weekly') && heatTitle.includes('hourly'), heatTitle);

  // Clicking the active bucket pill again toggles it off back to '7d' with include_quota: false.
  sent.length = 0;
  activePills[0].click();
  await flush();
  const req2 = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(req2 && req2.params.arguments.quota_bucket === undefined && req2.params.arguments.window === '7d' && req2.params.arguments.include_quota === false);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: req2.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: null
    }
  } } });
  await flush();

  // Switch to Unified -> hides bucket-filter-bar and sends include_quota=false without quota_bucket.
  const unifiedBtn = findAll(byId.content, n => n.tagName === 'BUTTON' && n.textContent === 'Unified')[0];
  sent.length = 0;
  unifiedBtn.click();
  await flush();
  const reqU = sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(reqU && reqU.params.arguments.scope === 'unified' && reqU.params.arguments.include_quota === false && reqU.params.arguments.quota_bucket === undefined);
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: reqU.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'unified', window: { spec: '7d', mode: 'hours', hours: 168, label: 'Last 7 days', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 2, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 1000, calls: 2, cache_hit_rate: 0, cost_usd: 0.05, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: [],
      unified: { sources: [], coverage: { active_sources: 0 }, combined_totals: { total_tokens: 1000, calls: 2, sessions: 2, cost_usd: 0.05, unpriced_calls: 0 }, activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] }, weekly_series: [] }
    }
  } } });
  await flush();
  assert.strictEqual(findAll(byId.content, n => String(n.className || '').includes('bucket-filter-bar')).length, 0, 'bucket-filter-bar must be hidden in unified mode');
  console.log('AGY_QUOTA_BUCKET_UI_OK');
  process.exit(0);
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AGY_QUOTA_BUCKET_UI_OK", proc.stdout)

    def test_quota_bucket_cached_reset_boundary(self) -> None:
        import time
        reset_iso = "2026-12-30T12:00:10Z"
        cached_quota = {
            "available": True,
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "window_label": "5-Hour",
                            "remaining_percent": 75.0,
                            "used_percent": 25.0,
                            "reset_time": reset_iso,
                        }
                    ],
                }
            ],
        }
        before = datetime(2026, 12, 30, 12, 0, 5, tzinfo=timezone.utc)
        at_reset = datetime(2026, 12, 30, 12, 0, 10, tzinfo=timezone.utc)
        after = datetime(2026, 12, 30, 12, 0, 20, tzinfo=timezone.utc)

        self.assertFalse(token_usage.quota_has_expired_reset(cached_quota, now=before))
        self.assertTrue(token_usage.quota_has_expired_reset(cached_quota, now=at_reset))
        self.assertTrue(token_usage.quota_has_expired_reset(cached_quota, now=after))

        w_before, s_before, u_before, _ = token_usage.resolve_quota_bucket_window("gemini-5h", cached_quota, now=before)
        self.assertEqual(s_before, datetime(2026, 12, 30, 7, 0, 10, tzinfo=timezone.utc))
        self.assertEqual(u_before, before)
        self.assertIsNone(w_before["fallback_reason"])

        w_at, s_at, u_at, _ = token_usage.resolve_quota_bucket_window("gemini-5h", cached_quota, now=at_reset)
        self.assertEqual(s_at, at_reset)
        self.assertEqual(u_at, at_reset)
        self.assertIsNone(w_at["reset_time"])
        self.assertIn("stale", (w_at["fallback_reason"] or "").lower())

        w_after, s_after, u_after, _ = token_usage.resolve_quota_bucket_window("gemini-5h", cached_quota, now=after)
        self.assertEqual(s_after, at_reset)
        self.assertEqual(u_after, after)
        self.assertIsNone(w_after["reset_time"])
        self.assertIn("stale", (w_after["fallback_reason"] or "").lower())

        # MCP cache expires once reset_time has passed, and falls back to stale data if refresh fails.
        past_quota = {
            "available": True,
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-5h", "window": "5h", "reset_time": "2020-01-01T00:00:00Z", "used_percent": 10.0}
                    ],
                }
            ],
        }
        mcp_server._quota_cache.clear()
        mcp_server._quota_cache["__default__"] = (time.monotonic(), past_quota)
        with mock.patch.object(mcp_server.preferences, "is_quota_disabled", return_value=False), \
             mock.patch.object(mcp_server.preferences, "host_config_env", return_value={}), \
             mock.patch.object(token_usage, "fetch_quota_usage", return_value={"available": False, "error": "offline"}) as mf:
            got = mcp_server._get_quota_cached()
            self.assertEqual(mf.call_count, 1)
            self.assertEqual(got, past_quota)
        mcp_server._quota_cache.clear()

    def test_quota_bucket_hydrate_preserves_scope_in_node(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(mcp_server.__file__).resolve().parent.parent / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
function boot() {
  function mkEl(tag) {
    return {
      tagName: String(tag || 'DIV').toUpperCase(),
      className: '', textContent: '', value: '', checked: true, disabled: false, hidden: false, readOnly: false,
      style: { setProperty() {} }, attrs: {}, children: [], listeners: {}, parentElement: null,
      classList: { _s: new Set(), toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
      appendChild(ch) { if (ch && typeof ch === 'object') ch.parentElement = this; this.children.push(ch); return ch; },
      removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
      get firstChild() { return this.children[0] || null; },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
      click() { (this.listeners.click || []).forEach(fn => fn()); },
      focus() {}, select() {}, getBoundingClientRect() { return { width: 800, height: 600 }; }
    };
  }
  const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','notice','banner','content','updated-at'];
  const byId = {}; ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
  const sent = []; let onMsg = null;
  const win = { innerWidth: 800, parent: { postMessage(msg) { sent.push(msg); } }, addEventListener(ev, fn) { if (ev === 'message') onMsg = fn; }, requestAnimationFrame(fn) { fn(); return 1; } };
  const doc = { documentElement: mkEl('HTML'), body: mkEl('BODY'), hidden: false, visibilityState: 'visible', getElementById(id) { return byId[id] || null; }, createElement(t) { return mkEl(t); }, createElementNS(_ns, t) { return mkEl(t); }, createTextNode(t) { return { textContent: String(t), children: [] }; }, addEventListener() {} };
  vm.runInNewContext(js, { window: win, document: doc, navigator: {}, console, Date, Math, Number, String, Array, Object, Boolean, JSON, Map, Set, Promise, RegExp, isNaN, isFinite, setTimeout, clearTimeout, setInterval, clearInterval });
  const initReq = sent.find(m => m.method === 'ui/initialize');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: initReq.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } } });
  return { win, byId, sent, onMsg };
}
const flush = () => new Promise(r => setImmediate(r));
const findAll = (n, pred, out = []) => { if (!n) return out; if (pred(n)) out.push(n); (n.children || []).forEach(c => findAll(c, pred, out)); return out; };
const buckets = [{ id: 'gemini-5h', label: 'Gemini 5h', group: 'Gemini Models', window: '5h', window_label: '5-Hour', max_hours: 5.0, remaining_percent: 90.0, used_percent: 10.0, resets_in: '3h' }];
(async () => {
  // 1) Initial host result with limit=3, include_subagents=false, use_cache=false hydrates buckets while keeping scope and rows fixed.
  const p = boot();
  await flush();
  p.sent.length = 0;
  p.onMsg({ source: p.win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: { arguments: { limit: 3, include_subagents: false, use_cache: false } } } });
  p.onMsg({ source: p.win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', limit: 3, include_subagents: false,
      window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 3, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 333, calls: 3, cache_hit_rate: 0, cost_usd: 0.03, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [
        { conversation_id: 'c1', name: 'One', total_tokens: 150, cost_usd: 0.015, calls: 1 },
        { conversation_id: 'c2', name: 'Two', total_tokens: 100, cost_usd: 0.01, calls: 1 },
        { conversation_id: 'c3', name: 'Three', total_tokens: 83, cost_usd: 0.005, calls: 1 }
      ],
      quota_buckets: null
    }
  } } });
  await flush();
  const hReq = p.sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_leaderboard');
  assert(hReq, 'expected hydrate request');
  assert.strictEqual(hReq.params.arguments.limit, 3);
  assert.strictEqual(hReq.params.arguments.include_subagents, false);
  assert.strictEqual(hReq.params.arguments.use_cache, false);
  assert.strictEqual(hReq.params.arguments.include_quota, true);
  // Even if the hydration reply carries different rows/totals, only quota_buckets is merged.
  p.onMsg({ source: p.win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: hReq.id, result: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', limit: 10, include_subagents: true,
      window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 9, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 9999, calls: 9, cache_hit_rate: 0, cost_usd: 0.99, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [{ conversation_id: 'c9', name: 'Other', total_tokens: 9999, cost_usd: 0.99, calls: 9 }],
      quota: { available: true }, quota_buckets: buckets
    }
  } } });
  await flush();
  const st = p.win.__TOKEN_USAGE_APP__.getState();
  assert.strictEqual(st.lastLeaderboardReport.total_sessions, 3);
  assert.strictEqual(st.lastLeaderboardReport.combined_totals.total_tokens, 333);
  assert.strictEqual(st.lastLeaderboardReport.leaderboard.length, 3);
  assert.strictEqual(st.userIncludeSubagents, false);
  assert.strictEqual(findAll(p.byId.content, n => String(n.className || '').includes('bucket-filter-bar')).length, 1);

  // 2) Explicit include_quota: false opt-out suppresses automatic hydration.
  const p2 = boot();
  await flush();
  p2.sent.length = 0;
  p2.onMsg({ source: p2.win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: { arguments: { limit: 3, include_subagents: false, include_quota: false } } } });
  p2.onMsg({ source: p2.win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      mode: 'leaderboard', scope: 'harness', limit: 3, include_subagents: false,
      window: { spec: 'all', mode: 'all', label: 'All Time', until: '2026-12-30T12:00:00Z' },
      sort_by: 'tokens', total_sessions: 3, unified_rollup_enabled: true,
      combined_totals: { total_tokens: 333, calls: 3, cache_hit_rate: 0, cost_usd: 0.03, unpriced_calls: 0 },
      combined_models: [], activity: { active_days: 1, daily_series: [], granularity: '1d', bucket_series: [] },
      leaderboard: [], quota_buckets: null
    }
  } } });
  await flush();
  assert.strictEqual(p2.sent.filter(m => m.method === 'tools/call').length, 0, 'explicit include_quota: false must not auto-hydrate');
  console.log('AGY_HYDRATE_SCOPE_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AGY_HYDRATE_SCOPE_OK", proc.stdout)


class TestContextWindowWarnings(unittest.TestCase):
    def _report(self, used: int, max_ctx: int = 1_000_000) -> Dict[str, Any]:
        pct = round((used / max_ctx) * 100.0, 1)
        totals = {
            "calls": 2,
            "input_tokens": 50_000,
            "cache_read_tokens": used - 52_000,
            "cache_creation_tokens": 0,
            "output_tokens": 2_000,
            "thinking_tokens": 0,
            "total_input_tokens": used - 2_000,
            "total_tokens": used,
            "cache_hit_rate": 90.0,
            "cost_usd": 0.50,
            "cache_savings_usd": 1.00,
            "priced_calls": 2,
            "unpriced_calls": 0,
            "unpriced_models": [],
        }
        model_row = {"model": "gemini-4-neon", **totals}
        return {
            "conversation_id": "ctx-warn-test",
            "models": [model_row],
            "totals": totals,
            "combined_models": [model_row],
            "combined_totals": totals,
            "subagents": [],
            "subagent_totals": {"calls": 0, "total_tokens": 0, "cost_usd": 0.0, "unpriced_calls": 0},
            "unreadable_subagents": [],
            "latest_context_tokens": used,
            "max_context_tokens": max_ctx,
            "context_window_used_percent": pct,
            "latest_model": "gemini-4-neon",
        }

    def test_context_warning_at_80_percent_across_tui_and_artifact_formats(self) -> None:
        below = self._report(650_000)
        self.assertNotIn("High context window usage", token_usage.format_markdown(below))
        self.assertNotIn("High context window usage", token_usage.format_text(below))
        self.assertNotIn("High context window usage", token_usage.format_artifact(below))
        sl_below = token_usage.format_statusline(below)
        self.assertIn("Ctx: 650.0k/1M (65.0%)", sl_below)
        self.assertNotIn("[!]", sl_below)
        self.assertEqual(
            token_usage.format_statusline(None, runtime_context={"used_tokens": None, "max_tokens": 1_000_000, "used_percent": 65.0}),
            "Tokens: 0 | Ctx: 65.0%",
        )

        high = self._report(800_000)
        md = token_usage.format_markdown(high)
        self.assertIn(
            "> **Warning:** High context window usage: 800,000 / 1,000,000 tokens (80.0% used); consider running `/compact`.",
            md,
        )
        txt = token_usage.format_text(high)
        self.assertIn(
            "Warning         : High context window usage: 800,000 / 1,000,000 tokens (80.0% used); consider running /compact.",
            txt,
        )
        art = token_usage.format_artifact(high)
        self.assertIn("> [!WARNING]", art)
        self.assertIn(
            "> High context window usage: 800,000 / 1,000,000 tokens (80.0% used); consider running `/compact`.",
            art,
        )
        sl_high = token_usage.format_statusline(high)
        self.assertIn("Ctx: 800.0k/1M (80.0%) [!]", sl_high)
        self.assertEqual(
            token_usage.format_statusline(None, runtime_context={"used_tokens": None, "max_tokens": 1_000_000, "used_percent": 82.5}),
            "Tokens: 0 | Ctx: 82.5% [!]",
        )

    def _with_limit(self, used: int, limit, source: str) -> dict:
        report = self._report(used)
        report["context_window"] = token_usage.build_context_window_info(
            used, used, report["latest_model"], 1_000_000,
            auto_compact_limit=limit, auto_compact_source=source,
        )
        return report

    def test_warning_goes_by_the_auto_compact_limit(self) -> None:
        report = self._with_limit(328_000, 400_000, "env")
        shown = "328,000 / 400,000 tokens (82.0% of auto-compact limit"
        for text in (token_usage.format_markdown(report), token_usage.format_text(report)):
            self.assertIn(f"High context window usage: {shown})", text)
            self.assertIn(f"{shown}; model max 1,000,000", text)
        self.assertIn(f"High context window usage: {shown})", token_usage.format_artifact(report))
        self.assertIn(
            "Ctx: 328.0k/1M (82.0% of auto-compact) [!]", token_usage.format_statusline(report)
        )
        quiet = self._with_limit(300_000, 400_000, "env")
        self.assertNotIn("High context window usage", token_usage.format_markdown(quiet))

    def test_unknown_limit_falls_back_to_the_model_window(self) -> None:
        text = token_usage.format_text(self._with_limit(328_000, None, "unknown"))
        self.assertIn("(32.8% used", text)
        self.assertIn("auto-compact limit unknown", text)
        self.assertNotIn("High context window usage", text)

    def test_session_past_the_default_limit_is_not_reported_over_100_percent(self) -> None:
        ctx = self._with_limit(450_000, 400_000, "default")["context_window"]
        self.assertIsNone(ctx["auto_compact_used_percent"])
        self.assertEqual(ctx["auto_compact_limit_source"], "unknown")

    def test_status_line_uses_the_harness_percentage(self) -> None:
        report = self._report(328_000)
        report["context_window"] = token_usage.build_context_window_info(
            328_000, 327_500, "m", 1_000_000, runtime_used_percent=82
        )
        self.assertEqual(report["context_window"]["used_percent"], 32.8)
        self.assertIn(
            "Ctx: 328.0k/1M (82.0% of auto-compact) [!]", token_usage.format_statusline(report)
        )

    def test_auto_compact_limit_comes_only_from_the_override(self) -> None:
        for raw, want in (
            ("700000", (700_000, "env")), ("800K", (800_000, "env")), ("0.5M", (500_000, "env")),
            ("80%", (800_000, "env")), ("5M", (1_000_000, "env")),
            ("", (None, "unknown")), ("lots", (None, "unknown")), ("0", (None, "unknown")),
        ):
            env = {"AGY_CLI_AUTO_COMPACT_OVERRIDE": raw}
            self.assertEqual(token_usage.resolve_auto_compact_limit("m", 1_000_000, env), want, raw)
        self.assertEqual(token_usage.resolve_auto_compact_limit("m", None, {}), (None, None))

    def test_panel_measures_context_against_the_auto_compact_limit_in_node(self) -> None:
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE"):
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE is set")
            self.skipTest("node not available")
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const text = n => (n.textContent || '') + (n.children || []).map(text).join(' ');
const find = (n, cls) => (String(n.className).split(' ').includes(cls) ? [n] : [])
  .concat(...(n.children || []).map(c => find(c, cls)));
function render(report) {
  const byId = {};
  const make = () => {
    const n = {
      className: '', textContent: '', style: {}, attrs: {}, children: [], value: '', hidden: false,
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      appendChild(c) { n.children.push(c); c.parentNode = n; return c; },
      removeChild(c) { n.children = n.children.filter(x => x !== c); return c; },
      insertBefore(c) { n.children.unshift(c); return c; },
      get firstChild() { return n.children[0] || null; },
      get childNodes() { return n.children; },
      setAttribute(k, v) { n.attrs[k] = String(v); }, getAttribute(k) { return n.attrs[k] || null; },
      removeAttribute(k) { delete n.attrs[k]; }, contains() { return false; },
      querySelector() { return null; }, querySelectorAll() { return []; },
      addEventListener() {}, focus() {}, select() {}
    };
    return n;
  };
  const document = {
    documentElement: make(), body: make(), activeElement: null,
    getElementById(id) { return byId[id] || (byId[id] = make()); },
    createElement: make, createElementNS: make,
    createTextNode(t) { return { textContent: String(t), children: [] }; }, addEventListener() {}
  };
  const window = {
    innerWidth: 900, __TOKEN_USAGE_REPORT__: report, parent: { postMessage() {} }, addEventListener() {},
    matchMedia() { return { matches: false }; }, requestAnimationFrame(fn) { fn(); return 1; }
  };
  vm.runInNewContext(js, { window, document, navigator: {}, console, setTimeout() {}, clearTimeout() {},
    setInterval() {}, clearInterval() {} });
  window.__TOKEN_USAGE_APP__.renderReport(report, { fromHost: true });
  const card = find(byId.content, 'kpi').filter(k => text(k).includes('Context Window'))[0];
  assert(card, 'no context card');
  return { sub: text(find(card, 'kpi-sub')[0]), fill: find(card, 'kpi-bar-fill')[0] };
}
const report = JSON.parse(process.argv[2]);
Object.assign(report.context_window, {
  auto_compact_limit_tokens: 400000, auto_compact_limit_source: 'default', auto_compact_used_percent: 82 });
let r = render(report);
assert(/82(\.0)?% of 400,000 auto-compact limit/.test(r.sub), r.sub);
assert(r.sub.includes('model max 1,000,000'), r.sub);
assert(String(r.fill.className).includes('low'), r.fill.className);
assert.strictEqual(r.fill.style.width, '82.0%');
Object.assign(report.context_window, {
  auto_compact_limit_tokens: null, auto_compact_limit_source: 'unknown', auto_compact_used_percent: null });
r = render(report);
assert(/32\.8% of 1,000,000/.test(r.sub) && r.sub.includes('auto-compact limit unknown'), r.sub);
assert(String(r.fill.className).includes('ok'), r.fill.className);
"""
        report = self._report(328_000)
        report["context_window"] = {}
        app_html = Path(__file__).resolve().parents[1] / "ui" / "app.html"
        proc = subprocess.run(
            [node, "-e", script, str(app_html), json.dumps(report)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestSelfUpdatePanelUi(unittest.TestCase):
    def test_update_panel_forwards_manifest_sha256_and_guards_double_click(self) -> None:
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node not installed")
        app_html = Path(__file__).resolve().parents[1] / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const m = html.match(/function runPluginUpdate\(\) \{[\s\S]*?\n      \}/);
assert(m, 'runPluginUpdate not found');
const calls = [];
const ctx = {
  TOOL_SELF_UPDATE: 'update_token_usage_plugin',
  UPDATE_REQUEST_TIMEOUT_MS: 5000,
  state: {
    hostCapabilities: { serverTools: true },
    updateBusy: false,
    updateConfirm: true,
    updateMessage: '',
    updateWatching: false,
    update: { manifest_sha256: 'a'.repeat(64) },
  },
  canCallTools: () => true,
  renderSettingsPanel: () => {},
  unwrapToolResult: (r) => r,
  sendRequest: (method, params) => { calls.push({ method, params }); return new Promise(() => {}); },
  startUpdatePoll: () => {},
};
vm.createContext(ctx);
vm.runInContext(m[0], ctx);
ctx.runPluginUpdate();
ctx.runPluginUpdate();
assert.strictEqual(calls.length, 1, 'double-click must only send one RPC');
assert.strictEqual(calls[0].params.arguments.expected_manifest_sha256, 'a'.repeat(64));
assert(html.includes('(GitHub Releases)'), 'panel must display GitHub Releases source');
assert(!html.includes('TOKEN_USAGE_UPDATE_REF'), 'panel must not reference stale TOKEN_USAGE_UPDATE_REF');
assert(html.includes('u.source_overridden'), 'panel must confirm alternate mirrors');
assert(html.includes('Pinned production signatures'), 'panel confirm copy must note pinned signatures still apply');
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestHostCliBinValidation(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "getuid") and hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"), "POSIX statvfs only")
    def test_readonly_system_owned_cli_bin_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "ro_cli"
            cli.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(cli, 0o555)
            real_stat = os.stat
            ro_vfs = mock.MagicMock(f_flag=os.ST_RDONLY)
            rw_vfs = mock.MagicMock(f_flag=0)
            cli_real = os.path.realpath(str(cli))
            dir_real = os.path.dirname(cli_real)

            def _fake_stat(uid: int, file_mode: int = stat.S_IFREG | 0o555, dir_mode: int | None = None):
                def _inner(path, *args, **kwargs):
                    rp = os.path.realpath(str(path))
                    if rp == cli_real:
                        return mock.MagicMock(st_mode=file_mode, st_uid=uid, st_gid=65534)
                    if dir_mode is not None and rp == dir_real:
                        return mock.MagicMock(st_mode=dir_mode, st_uid=uid, st_gid=65534)
                    return real_stat(path, *args, **kwargs)
                return _inner

            with mock.patch.object(preferences.unified_rollup.os, "getuid", return_value=2000), \
                 mock.patch.object(preferences.unified_rollup.sys, "platform", "linux"), \
                 mock.patch.object(preferences.unified_rollup.Path, "read_text", return_value="         0          0 4294967295\n"):
                with mock.patch.object(preferences.os, "stat", side_effect=_fake_stat(113)), \
                     mock.patch.object(preferences.unified_rollup.os, "statvfs", return_value=ro_vfs):
                    self.assertEqual(preferences._validate_cli_bin_value(str(cli)), str(cli))
                with mock.patch.object(preferences.os, "stat", side_effect=_fake_stat(113, stat.S_IFREG | 0o555, stat.S_IFDIR | 0o555)), \
                     mock.patch.object(preferences.unified_rollup.os, "statvfs", return_value=rw_vfs):
                    self.assertEqual(preferences._validate_cli_bin_value(str(cli)), str(cli))
                with mock.patch.object(preferences.os, "stat", side_effect=_fake_stat(113)), \
                     mock.patch.object(preferences.unified_rollup.os, "statvfs", return_value=rw_vfs):
                    with self.assertRaisesRegex(ValueError, "untrusted owner"):
                        preferences._validate_cli_bin_value(str(cli))
                with mock.patch.object(preferences.os, "stat", side_effect=_fake_stat(1000, stat.S_IFREG | 0o555, stat.S_IFDIR | 0o555)), \
                     mock.patch.object(preferences.unified_rollup.os, "statvfs", return_value=ro_vfs):
                    with self.assertRaisesRegex(ValueError, "untrusted owner"):
                        preferences._validate_cli_bin_value(str(cli))


class TestAdminWizardErrorVisibility(unittest.TestCase):
    def test_wizard_pauses_on_tty_and_shows_last_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "HOME": tmp,
                "PATH": "/usr/bin:/bin",
                "TOKEN_USAGE_ROLLUP_DIR": str(Path(tmp) / "rollups"),
            }
            # 1) TTY: invalid cli_bin pauses with Press Enter and repeats Last error on redraw.
            prompts: list[str] = []
            answers = iter(["4", "cli_bin", "not-abs", "", "4", "cli_bin=/bin/sh", "", "0"])

            def fake_input(prompt: str = "") -> str:
                prompts.append(prompt)
                return next(answers)

            out, err = io.StringIO(), io.StringIO()
            with mock.patch("builtins.input", side_effect=fake_input), \
                 mock.patch.object(token_usage_admin.sys.stdin, "isatty", return_value=True), \
                 mock.patch.object(token_usage_admin.sys, "stdout", out), \
                 mock.patch.object(token_usage_admin.sys, "stderr", err):
                rc = token_usage_admin._run_wizard(env)
            self.assertEqual(rc, 0)
            self.assertEqual(prompts.count("Press Enter to continue..."), 2, prompts)
            # Invalid key with '=' fails immediately without asking for a value.
            self.assertFalse(any(p.startswith("Value for cli_bin=/bin/sh") for p in prompts), prompts)
            self.assertIn("absolute executable path", err.getvalue())
            self.assertIn("Enter only the key name first", err.getvalue())
            self.assertIn("Last error:", out.getvalue())

            # 2) Non-TTY: does not block on Press Enter, still surfaces Last error.
            prompts2: list[str] = []
            answers2 = iter(["4", "cli_bin", "relative/bin", "0"])

            def fake_input2(prompt: str = "") -> str:
                prompts2.append(prompt)
                return next(answers2)

            out2, err2 = io.StringIO(), io.StringIO()
            with mock.patch("builtins.input", side_effect=fake_input2), \
                 mock.patch.object(token_usage_admin.sys.stdin, "isatty", return_value=False), \
                 mock.patch.object(token_usage_admin.sys, "stdout", out2), \
                 mock.patch.object(token_usage_admin.sys, "stderr", err2):
                rc2 = token_usage_admin._run_wizard(env)
            self.assertEqual(rc2, 0)
            self.assertNotIn("Press Enter to continue...", prompts2)
            self.assertIn("Last error:", out2.getvalue())
            self.assertIn("Error:", err2.getvalue())

    def test_wizard_displays_host_json_state_before_and_after_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "fake_cli"
            cli.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(cli, 0o755)
            env = {
                "HOME": tmp,
                "PATH": "/usr/bin:/bin",
                "TOKEN_USAGE_ROLLUP_DIR": str(Path(tmp) / "rollups"),
            }
            answers = iter(["4", "cli_bin", str(cli), "4", "clear cli_bin", "0"])
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("builtins.input", side_effect=lambda _p="": next(answers)), \
                 mock.patch.object(token_usage_admin.sys.stdin, "isatty", return_value=False), \
                 mock.patch.object(token_usage_admin.sys, "stdout", out), \
                 mock.patch.object(token_usage_admin.sys, "stderr", err):
                rc = token_usage_admin._run_wizard(env)
            self.assertEqual(rc, 0, err.getvalue())
            text = out.getvalue()
            host_path = str(preferences.get_host_config_path(env=env))
            self.assertIn(f"Current host.json ({host_path}, not created)", text)
            self.assertIn("cli_bin             : (unset)", text)
            self.assertIn(f"Updated host.json ({host_path}, exists)", text)
            self.assertIn(f"cli_bin             : {cli}", text)
            self.assertIn(f"Current host.json ({host_path}, exists)", text)
            self.assertIn(f"Updated host.json ({host_path}, not created)", text)
            self.assertIn(f"host.json         : {host_path} (exists)", text)
            self.assertIn(f"host.json         : {host_path} (not created)", text)


class TestArbitraryRollingQuotaWindows(unittest.TestCase):
    def _multi_window_quota(self, now: datetime) -> dict:
        return token_usage.parse_agy_usage_json(
            {
                "status": "SUCCESS",
                "response": "Fallback summary text",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Shared Pool",
                                "description": "No direct buckets.",
                                "buckets": [],
                            },
                            {
                                "name": "Gemini Pro Models",
                                "description": "Models within this group: Gemini Pro",
                                "buckets": [
                                    {
                                        "id": "gemini-pro-other",
                                        "name": "Custom Tier Limit",
                                        "window": "other",
                                        "remaining_fraction": 0.5,
                                        "reset_time": (now + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                    {
                                        "id": "gemini-pro-30d",
                                        "name": "Thirty Day Limit Remaining",
                                        "window": "30d",
                                        "remaining_fraction": 0.92,
                                        "reset_time": (now + timedelta(days=25)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                    {
                                        "id": "gemini-pro-20h",
                                        "name": "Twenty Hour Limit Remaining",
                                        "window": "20h",
                                        "remaining_fraction": 0.85,
                                        "reset_time": (now + timedelta(hours=18)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                    {
                                        "id": "gemini-pro-8h",
                                        "name": "Eight Hour Limit Remaining",
                                        "window": "8h",
                                        "remaining_fraction": 0.70,
                                        "reset_time": (now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                ],
                            },
                            {
                                "name": "Third-Party Models",
                                "description": "Models within this group: Claude, GPT",
                                "buckets": [
                                    {
                                        "id": "partner-20h",
                                        "name": "Twenty Hour Limit Remaining",
                                        "window": "20h",
                                        "remaining_fraction": 0.60,
                                        "reset_time": (now + timedelta(hours=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    },
                                ],
                            },
                        ]
                    }
                },
            },
            now=now,
        )

    def test_parse_labels_sorting_and_extract_buckets(self) -> None:
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        quota = self._multi_window_quota(now)
        pro_group = quota["groups"][1]
        self.assertEqual(
            [b["id"] for b in pro_group["buckets"]],
            ["gemini-pro-8h", "gemini-pro-20h", "gemini-pro-30d", "gemini-pro-other"],
        )
        self.assertEqual(
            [b["window_label"] for b in pro_group["buckets"]],
            ["8-Hour", "20-Hour", "30-Day", "Custom Tier Limit"],
        )
        self.assertEqual(pro_group["buckets"][1]["name"], "Twenty Hour Limit Remaining")

        # window_minutes fallback when window is empty/other.
        mins_quota = token_usage.parse_agy_usage_json(
            {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {"name": "Empty", "buckets": []},
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gem-10h",
                                        "name": "Ten Hour Limit Remaining",
                                        "window": "",
                                        "window_minutes": 600,
                                        "remaining_fraction": 0.8,
                                        "reset_time": (now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    }
                                ],
                            },
                        ]
                    }
                },
            },
            now=now,
        )
        self.assertEqual(mins_quota["groups"][1]["buckets"][0]["window_label"], "10-Hour")
        # Only one non-empty group -> pill label does not add a redundant group prefix.
        single_extracted = token_usage.extract_quota_buckets(mins_quota)
        self.assertEqual(len(single_extracted), 1)
        self.assertEqual(single_extracted[0]["label"], "10h")
        self.assertEqual(single_extracted[0]["max_hours"], 10.0)

        extracted = token_usage.extract_quota_buckets(quota)
        self.assertEqual(
            [b["id"] for b in extracted],
            ["gemini-pro-8h", "gemini-pro-20h", "gemini-pro-30d", "partner-20h"],
        )
        self.assertEqual(
            [b["label"] for b in extracted],
            ["Gemini Pro 8h", "Gemini Pro 20h", "Gemini Pro 30d", "Third-Party 20h"],
        )
        self.assertEqual([b["max_hours"] for b in extracted], [8.0, 20.0, 720.0, 20.0])

        # Third-Party Models group maps to Claude + GPT even without a 3p- bucket ID.
        partner_bucket = next(b for b in extracted if b["id"] == "partner-20h")
        pred = token_usage.build_quota_bucket_model_filter(partner_bucket)
        assert pred is not None
        self.assertTrue(pred("claude-opus-5-5"))
        self.assertTrue(pred("gpt-5"))
        self.assertFalse(pred("gemini-3.5-flash"))

        # Unrecognized window_label does not get " Rolling Bucket" appended.
        w_info, _, _, _ = token_usage.resolve_quota_bucket_window("gemini-pro-20h", quota, now=now)
        self.assertEqual(w_info["label"], "Gemini Pro Models · 20-Hour Rolling Bucket")
        self.assertEqual(history_index._select_heatmap_granularity(w_info), "15m")

    def test_option_a_window_specs_and_mcp_auto_quota(self) -> None:
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        quota = self._multi_window_quota(now)

        # Bare <N>h stays trailing even when a matching quota bucket exists.
        for spec, expected_h in (("8h", 8.0), ("10h", 10.0), ("20h", 20.0), ("24h", 24.0)):
            parsed = token_usage.parse_time_window_spec(spec)
            self.assertEqual(parsed["mode"], "hours")
            self.assertFalse(parsed.get("is_quota_window"))
            w, since_dt, until_dt = token_usage.resolve_time_window(spec, quota_data=quota, now=now)
            self.assertEqual(w["mode"], "hours")
            self.assertEqual(w["label"], f"Last {expected_h:g} hours")
            self.assertEqual(w["bucket_groups"], [])
            self.assertAlmostEqual((until_dt - since_dt).total_seconds() / 3600.0, expected_h, places=4)

        # Explicit bucket:<dur> and <N>-hour align to matching quota buckets and round-trip.
        for raw, exp_mode, exp_spec, exp_label, exp_elapsed in (
            ("bucket:20h", "20h", "bucket:20h", "Current 20-Hour Rolling Bucket", 5.0),
            ("20-hour", "20h", "bucket:20h", "Current 20-Hour Rolling Bucket", 5.0),
            ("bucket:8h", "8h", "bucket:8h", "Current 8-Hour Rolling Bucket", 2.0),
            ("8-hour", "8h", "bucket:8h", "Current 8-Hour Rolling Bucket", 2.0),
            ("bucket:30d", "30d", "bucket:30d", "Current 30-Day Rolling Bucket", 120.0),
            ("bucket:5h", "5h", "5h", "Current 5-Hour Rolling Bucket", 5.0),
        ):
            parsed = token_usage.parse_time_window_spec(raw)
            self.assertEqual((parsed["mode"], parsed["spec"]), (exp_mode, exp_spec))
            self.assertTrue(parsed.get("is_quota_window"))
            # Round-trip idempotency.
            self.assertEqual(token_usage.parse_time_window_spec(parsed["spec"]), parsed)
            w, _, _ = token_usage.resolve_time_window(raw, quota_data=quota, now=now)
            self.assertEqual(w["label"], exp_label)
            self.assertAlmostEqual(w["hours"], exp_elapsed, delta=0.05)

        # Missing bucket window falls back cleanly with a Window Note.
        w_miss, _, _ = token_usage.resolve_time_window("bucket:10h", quota_data=quota, now=now)
        self.assertEqual(w_miss["label"], "Current 10-Hour Rolling Bucket")
        self.assertIn("no 10h quota bucket reported", w_miss["fallback_reason"])
        self.assertEqual(history_index._select_heatmap_granularity({"mode": "20h"}), "15m")
        self.assertEqual(history_index._select_heatmap_granularity({"mode": "30d"}), "6h")

        for bad in ("bucket:", "bucket:0h", "bucket:-5h", "bucket:9999d", "0-hour", "-8-hour"):
            with self.assertRaises(ValueError, msg=bad):
                token_usage.parse_time_window_spec(bad)

        # MCP auto-fetches quota for bucket:<dur> unless include_quota=False; never for trailing 24h.
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity"
            app_dir.mkdir(parents=True)
            test_env = {"HOME": tmp, "ANTIGRAVITY_APP_DATA_DIR": str(app_dir)}
            with mock.patch.dict(os.environ, test_env, clear=False):
                with mock.patch.object(mcp_server, "_get_quota_cached", return_value=quota) as mq:
                    res = mcp_server._handle_leaderboard_tool(
                        {"window": "bucket:20h", "app_data_dir": str(app_dir), "use_cache": False}
                    )
                    self.assertFalse(res.get("isError"), res)
                    self.assertEqual(mq.call_count, 1)
                    self.assertEqual(res["structuredContent"]["window"]["label"], "Current 20-Hour Rolling Bucket")
                    self.assertIsNone(res["structuredContent"]["window"]["fallback_reason"])
                with mock.patch.object(mcp_server, "_get_quota_cached", return_value=quota) as mq:
                    res_optout = mcp_server._handle_leaderboard_tool(
                        {
                            "window": "bucket:20h",
                            "include_quota": False,
                            "app_data_dir": str(app_dir),
                            "use_cache": False,
                        }
                    )
                    self.assertFalse(res_optout.get("isError"), res_optout)
                    self.assertEqual(mq.call_count, 0)
                with mock.patch.object(mcp_server, "_get_quota_cached", return_value=quota) as mq:
                    res_fixed = mcp_server._handle_leaderboard_tool(
                        {"window": "24h", "app_data_dir": str(app_dir), "use_cache": False}
                    )
                    self.assertFalse(res_fixed.get("isError"), res_fixed)
                    self.assertEqual(mq.call_count, 0)

    def test_ui_quota_card_labels_empty_groups_and_20h_pills_in_node(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(__file__).resolve().parent.parent / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
function mkEl(tag) {
  return {
    tagName: String(tag || 'DIV').toUpperCase(), className: '', textContent: '', value: '', checked: false,
    disabled: false, hidden: false, readOnly: false, style: { setProperty() {} }, attrs: {}, children: [], listeners: {}, parentElement: null,
    classList: { _s: new Set(), toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    appendChild(ch) { if (ch && typeof ch === 'object') ch.parentElement = this; this.children.push(ch); return ch; },
    removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach(fn => fn({ stopPropagation() {}, preventDefault() {} })); },
    focus() {}, select() {}, getBoundingClientRect() { return { width: 800, height: 600 }; }
  };
}
const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','notice','banner','content','updated-at'];
const byId = {}; ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
const sent = []; let onMsg = null;
const win = { innerWidth: 800, parent: { postMessage(msg) { sent.push(msg); } }, addEventListener(ev, fn) { if (ev === 'message') onMsg = fn; }, requestAnimationFrame(fn) { fn(); return 1; } };
const doc = { documentElement: mkEl('HTML'), body: mkEl('BODY'), hidden: false, visibilityState: 'visible', getElementById(id) { return byId[id] || null; }, createElement(t) { return mkEl(t); }, createElementNS(_ns, t) { return mkEl(t); }, createTextNode(t) { return { textContent: String(t), children: [] }; }, addEventListener() {} };
vm.runInNewContext(js, { window: win, document: doc, navigator: {}, console, Date, Math, Number, String, Array, Object, Boolean, JSON, Map, Set, Promise, RegExp, isNaN, isFinite, setTimeout, clearTimeout, setInterval, clearInterval });
const flush = () => new Promise(r => setImmediate(r));
const findAll = (n, pred, out = []) => { if (!n) return out; if (pred(n)) out.push(n); (n.children || []).forEach(c => findAll(c, pred, out)); return out; };
(async () => {
  const initReq = sent.find(m => m.method === 'ui/initialize');
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', id: initReq.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } } });
  await flush();
  // Session view with empty group, 20-Hour bucket, 8-Hour bucket, and unrecognized fallback name.
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      conversation_id: '11111111-1111-4111-8111-111111111111',
      totals: { total_tokens: 1000, input_tokens: 500, cache_read_tokens: 0, output_tokens: 500, calls: 1, model_count: 1, cost_usd: 0.01, unpriced_calls: 0 },
      models: [{ model: 'gemini-3.5-flash', calls: 1, total_tokens: 1000, input_tokens: 500, cache_read_tokens: 0, output_tokens: 500, cost_usd: 0.01 }],
      quota: {
        available: true, fetched_at: '2026-12-31T12:00:00Z',
        groups: [
          { name: 'Empty Pool', description: 'Should be skipped', buckets: [] },
          {
            name: 'Gemini Pro Models', description: 'Models within this group: Gemini Pro',
            buckets: [
              { id: 'gem-20h', window: '20h', window_label: '20-Hour', name: 'Twenty Hour Limit Remaining', remaining_percent: 97.5, used_percent: 2.5, resets_in: '18h', reset_time: '2027-01-01T06:00:00Z' },
              { id: 'gem-8h', window: '8h', window_label: '8-Hour', name: 'Eight Hour Limit Remaining', remaining_percent: 80.0, used_percent: 20.0, resets_in: '5h', reset_time: '2026-12-31T17:00:00Z' },
              { id: 'gem-custom', window: 'other', window_label: 'Custom Limit Remaining', name: 'Custom Limit Remaining', remaining_percent: 50.0, used_percent: 50.0, resets_in: '2h', reset_time: '2026-12-31T14:00:00Z' }
            ]
          }
        ]
      }
    }
  } } });
  await flush();
  const groupTitles = findAll(byId.content, n => n.className === 'quota-group-name');
  assert.deepStrictEqual(groupTitles.map(n => n.textContent), ['Gemini Pro Models']);
  assert.strictEqual(groupTitles[0].getAttribute('title'), 'Models within this group: Gemini Pro');
  const labels = findAll(byId.content, n => n.className === 'bucket-label').map(n => n.textContent);
  assert.deepStrictEqual(labels, ['20-Hour Rolling', '8-Hour Rolling', 'Custom Limit Remaining']);
  const resetSpans = findAll(byId.content, n => n.parentElement && n.parentElement.className === 'bucket-meta' && n.textContent.startsWith('Resets in'));
  assert.strictEqual(resetSpans[0].getAttribute('title'), 'UTC: 2027-01-01T06:00:00Z');

  // All-empty groups fall back to summary_text instead of rendering empty headers.
  onMsg({ source: win.parent, origin: 'https://host', data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {
    structuredContent: {
      conversation_id: '11111111-1111-4111-8111-111111111111',
      totals: { total_tokens: 1000, input_tokens: 500, cache_read_tokens: 0, output_tokens: 500, calls: 1, model_count: 1, cost_usd: 0.01, unpriced_calls: 0 },
      models: [],
      quota: { available: true, summary_text: 'Summary fallback line', groups: [{ name: 'Empty Only', buckets: [] }] }
    }
  } } });
  await flush();
  assert.strictEqual(findAll(byId.content, n => n.className === 'quota-group-name').length, 0);
  const pre = findAll(byId.content, n => n.className === 'summary-pre');
  assert.strictEqual(pre.length, 1);
  assert.strictEqual(pre[0].textContent, 'Summary fallback line');
  console.log('AGY_20H_QUOTA_UI_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AGY_20H_QUOTA_UI_OK", proc.stdout)

    def test_update_prefs_dismiss_update_reminder_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "TOKEN_USAGE_UPDATE_STATE_DIR": str(Path(td) / "update"),
            }
            mcp_server.self_update.clear_check_cache()
            try:
                with mock.patch.dict(os.environ, env, clear=False):
                    prefs_path = preferences.get_preferences_path()
                    self.assertFalse(prefs_path.exists())
                    res, notifs = mcp_server._handle_update_prefs_tool({"dismiss_update_reminder": True})
                    self.assertFalse(res.get("isError"), res)
                    self.assertEqual(notifs, [])
                    sc = res["structuredContent"]
                    self.assertTrue(sc.get("reminder_suppressed"))
                    self.assertTrue(sc.get("reminder_dismissed_until"))
                    self.assertFalse(prefs_path.exists())
                    self.assertIsNotNone(mcp_server.self_update.reminder_dismissed_until("agy", env=preferences.host_config_env()))
            finally:
                mcp_server.self_update.clear_check_cache()

    def test_ui_update_alert_banner_auto_check_and_dismiss_in_node(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            if os.environ.get("TOKEN_USAGE_REQUIRE_NODE") == "1":
                self.fail("node is required when TOKEN_USAGE_REQUIRE_NODE=1")
            self.skipTest("node is not installed")
        app_html = Path(__file__).resolve().parent.parent / "ui" / "app.html"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
function mkEl(tag) {
  return {
    tagName: String(tag || 'DIV').toUpperCase(), className: '', textContent: '', value: '', checked: false,
    disabled: false, hidden: false, readOnly: false, style: { setProperty() {} }, attrs: {}, children: [], listeners: {}, parentElement: null,
    classList: { _s: new Set(), toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    appendChild(ch) { if (ch && typeof ch === 'object') ch.parentElement = this; this.children.push(ch); return ch; },
    removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach(fn => fn({ stopPropagation() {}, preventDefault() {} })); },
    focus() {}, select() {}, getBoundingClientRect() { return { width: 800, height: 600 }; }
  };
}
const flush = () => new Promise(r => setImmediate(r));
const findAll = (n, pred, out = []) => { if (!n) return out; if (pred(n)) out.push(n); (n.children || []).forEach(c => findAll(c, pred, out)); return out; };
function mountPane() {
  const ids = ['tab-session','tab-breakdown','tab-leaderboard','conv-chip','subagents-toggle','live-btn','refresh-btn','settings-btn','settings-panel','update-alert','notice','banner','content','updated-at'];
  const byId = {}; ids.forEach(id => { byId[id] = mkEl(id === 'subagents-toggle' ? 'INPUT' : 'DIV'); });
  byId['update-alert'].hidden = true;
  byId['banner'].hidden = true;
  const sent = []; let onMsg = null;
  const win = { innerWidth: 800, parent: { postMessage(msg) { sent.push(msg); } }, addEventListener(ev, fn) { if (ev === 'message') onMsg = fn; }, requestAnimationFrame(fn) { fn(); return 1; } };
  const doc = { documentElement: mkEl('HTML'), body: mkEl('BODY'), hidden: false, visibilityState: 'visible', getElementById(id) { return byId[id] || null; }, createElement(t) { return mkEl(t); }, createElementNS(_ns, t) { return mkEl(t); }, createTextNode(t) { return { textContent: String(t), children: [] }; }, addEventListener() {} };
  vm.runInNewContext(js, { window: win, document: doc, navigator: {}, console, Date, Math, Number, String, Array, Object, Boolean, JSON, Map, Set, Promise, RegExp, isNaN, isFinite, setTimeout, clearTimeout, setInterval, clearInterval });
  return { byId, sent, win, send(data) { onMsg({ source: win.parent, origin: 'https://host', data }); } };
}
(async () => {
  // 1. Opening pane runs cached check (force:false) and shows dismissible alert box.
  const p1 = mountPane();
  const init1 = p1.sent.find(m => m.method === 'ui/initialize');
  p1.send({ jsonrpc: '2.0', id: init1.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } });
  await flush();
  const chk1 = p1.sent.find(m => m.method === 'tools/call' && m.params.name === 'check_token_usage_plugin_update');
  assert(chk1, 'opening pane must trigger check_token_usage_plugin_update');
  assert.strictEqual(chk1.params.arguments.force, false);
  p1.send({ jsonrpc: '2.0', id: chk1.id, result: { structuredContent: {
    installed_version: '1.7.1', latest_version: '1.8.0', update_available: true,
    can_update: true, update_running: false, reminder_suppressed: false
  }, isError: false } });
  await flush();
  assert.strictEqual(p1.byId['update-alert'].hidden, false);
  const txt = findAll(p1.byId['update-alert'], n => n.className === 'update-alert-text')[0];
  assert(txt && txt.textContent.includes('v1.8.0'), 'expected version text in update-alert');
  const btns = findAll(p1.byId['update-alert'], n => n.tagName === 'BUTTON');
  assert.deepStrictEqual(btns.map(b => b.textContent), ['Update to v1.8.0', 'Dismiss']);

  // Clicking Dismiss hides box immediately and sends dismiss_update_reminder:true.
  btns[1].click();
  await flush();
  assert.strictEqual(p1.byId['update-alert'].hidden, true);
  const dismissReq = p1.sent.find(m => m.method === 'tools/call' && m.params.name === 'update_token_usage_preferences');
  assert(dismissReq, 'dismiss must call update_token_usage_preferences');
  assert.strictEqual(dismissReq.params.arguments.dismiss_update_reminder, true);

  // 2. When reminder_suppressed is true, alert box stays hidden on pane open,
  // while Preferences still shows the available update.
  const p2 = mountPane();
  const init2 = p2.sent.find(m => m.method === 'ui/initialize');
  p2.send({ jsonrpc: '2.0', id: init2.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } });
  await flush();
  const chk2 = p2.sent.find(m => m.method === 'tools/call' && m.params.name === 'check_token_usage_plugin_update');
  p2.send({ jsonrpc: '2.0', id: chk2.id, result: { structuredContent: {
    installed_version: '1.7.1', latest_version: '1.8.0', update_available: true,
    can_update: true, update_running: false, reminder_suppressed: true
  }, isError: false } });
  await flush();
  assert.strictEqual(p2.byId['update-alert'].hidden, true);
  p2.byId['settings-btn'].click();
  await flush();
  const prefsReq2 = p2.sent.find(m => m.method === 'tools/call' && m.params.name === 'get_token_usage_preferences');
  assert(prefsReq2, 'opening Preferences must call get_token_usage_preferences');
  p2.send({ jsonrpc: '2.0', id: prefsReq2.id, result: { structuredContent: {
    show_sidebar_entrypoint: true, precision_speed_hooks: false, agy_statusline: false,
    prompt_excerpt_policy: { enabled: false, scope: 'none', visibility: 'none', allow_export: false },
    unified_rollup: false, host_config: {}
  }, isError: false } });
  await flush();
  const settingsText = findAll(p2.byId['settings-panel'], n => n.className === 'settings-desc').map(n => n.textContent).join(' ');
  assert(settingsText.includes('v1.8.0 is available'), 'Preferences must still show available update when banner is snoozed');

  // 3. Offline/error on automatic check fails silently without showing error banner or updateMessage.
  const p3 = mountPane();
  const init3 = p3.sent.find(m => m.method === 'ui/initialize');
  p3.send({ jsonrpc: '2.0', id: init3.id, result: { hostCapabilities: { serverTools: {} }, hostContext: {} } });
  await flush();
  const chk3 = p3.sent.find(m => m.method === 'tools/call' && m.params.name === 'check_token_usage_plugin_update');
  p3.send({ jsonrpc: '2.0', id: chk3.id, result: { isError: true, content: [{ type: 'text', text: 'offline' }] } });
  await flush();
  assert.strictEqual(p3.byId['update-alert'].hidden, true);
  assert.strictEqual(p3.byId['banner'].hidden, true);
  assert.strictEqual(p3.win.__TOKEN_USAGE_APP__.getState().updateMessage, '');
  console.log('AGY_UPDATE_ALERT_UI_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(app_html)], capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AGY_UPDATE_ALERT_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()

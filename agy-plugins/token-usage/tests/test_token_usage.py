#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Unit and integration tests for agy-plugins/token-usage v1.4.0."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import history_index  # noqa: E402
import mcp_server  # noqa: E402
import preferences  # noqa: E402
import speed_telemetry  # noqa: E402
import telemetry_hook  # noqa: E402
import token_usage  # noqa: E402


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
            app_dir = Path(tmp) / "app"
            db_path = Path(tmp) / "index.sqlite3"
            env = {"TOKEN_USAGE_INDEX_DB": str(db_path)}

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
                app_data_dir=str(app_dir),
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
                app_data_dir=str(app_dir),
                include_subagents=True,
                include_quota=False,
                env=env,
                now=now_dt,
            )
            self.assertEqual(rep2["cache_stats"]["hits"], 3)
            self.assertEqual(rep2["cache_stats"]["misses"], 0)
            self.assertEqual(rep2["leaderboard"][0]["conversation_id"], cid_light)

    def test_leaderboard_adaptive_heatmap_granularities_and_schema_migration(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            db_path = Path(tmp) / "index.sqlite3"
            env = {"TOKEN_USAGE_INDEX_DB": str(db_path)}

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

            # 24h -> 15m granularity (migrates DB from v1 -> v2 and populates cache)
            rep_24h = token_usage.analyze_leaderboard(
                window_spec="24h",
                app_data_dir=str(app_dir),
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
                app_data_dir=str(app_dir),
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
                app_data_dir=str(app_dir),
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
                app_data_dir=str(app_dir),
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
                app_data_dir=str(app_dir),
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
            custom = fake_home / ".gemini" / "antigravity-canary"
            custom.mkdir(parents=True)
            env = {"USERPROFILE": str(fake_home)}
            self.assertEqual(token_usage._resolve_home_dir(env), fake_home)
            self.assertTrue(token_usage.is_allowed_app_data_dir(custom, env=env))
            self.assertFalse(token_usage.is_allowed_app_data_dir(Path(tmp) / "random", env=env))

    def test_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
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
                )

            all_rep = token_usage.analyze_all_conversations(
                window_spec="24h",
                app_data_dir=str(app_dir),
                include_quota=False,
                now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(all_rep["conversation_count"], 0)

            lb_rep = token_usage.analyze_leaderboard(
                window_spec="all",
                app_data_dir=str(app_dir),
                include_quota=False,
                use_cache=False,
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
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_MAX_TRANSCRIPT_BYTES": "500"}, clear=False):
                all_rep = token_usage.analyze_all_conversations(
                    window_spec="24h",
                    app_data_dir=str(app_dir),
                    include_quota=False,
                    now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
                )
                self.assertEqual(all_rep["conversation_count"], 1)
                lb_rep = token_usage.analyze_leaderboard(
                    window_spec="all",
                    app_data_dir=str(app_dir),
                    include_quota=False,
                    use_cache=False,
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
        self.assertTrue(fp1.startswith("2026-12|sha256:"))

    def test_mcp_session_scoping_and_metadata_stripping(self) -> None:
        # Extraction-time stripping removes ANSI/BiDi from roles
        cleaned_role = token_usage._extract_role_from_args({"Role": "Admin\x1b[31m\u202eBot"})
        self.assertNotIn("\x1b", cleaned_role)
        self.assertNotIn("\u202e", cleaned_role)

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
            self.assertEqual(db_path, fake_home / ".gemini" / "config" / "token-usage-index.sqlite3")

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
            ["--conversation-id", "x", "--set-pref", "statusline=true"],
        ):
            with mock.patch("preferences.save_preferences") as save, mock.patch("sys.stderr"):
                self.assertEqual(token_usage.main(argv), 2, argv)
            save.assert_not_called()

    def test_no_executable_path_option(self) -> None:
        # Naming the CLI on the command line would let a pre-approved
        # invocation run any program.
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as ctx:
            token_usage.main(["--agy-bin", "/bin/sh", "--no-quota"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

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

import detailed_report  # noqa: E402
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
            _write_transcript(app, self.CID, self._steps())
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
    get firstChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] !== undefined ? this.attrs[k] : null; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach(fn => fn({ preventDefault() {} })); },
    dispatch(ev) { (this.listeners[ev] || []).forEach(fn => fn({ preventDefault() {} })); },
    getBoundingClientRect() { return { width: 640, height: 480 }; },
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
  return { win, byId, sent, timers, fromHost, replyTo, toolCalls };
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
            app = Path(tmp) / "app"
            steps = [
                {"step_index": "0", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "created_at": "2026-12-01T10:00:00Z", "content": "hello"},
                {"step_index": "1", "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "created_at": "2026-12-01T10:00:05Z", "model": "gemini-2.5-pro",
                 "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
            ]
            tx = _write_transcript(app, self.PARENT, steps)
            ca = token_usage.cost_attribution
            bypass_paths = [
                ("cli_statusline", lambda: token_usage.main(["--transcript-path", str(tx), "--format", "statusline", "--no-quota"])),
                ("cli_statusline_stdin", lambda: self._run_stdin(tx)),
                ("analyze_all_conversations", lambda: token_usage.analyze_all_conversations(window_spec="all", app_data_dir=str(app), include_quota=False)),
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
        target = self.tmp / ".gemini" / "config" / "token-usage-reports" / "r.md"
        token_usage._write_output("x", str(target))
        self.assertTrue(target.is_file())

    def test_role_is_a_short_identifier(self) -> None:
        extract = token_usage._extract_role_from_args
        self.assertEqual(extract({"Role": "researcher"}), "researcher")
        self.assertEqual(extract({"role": '"Researcher"'}), "Researcher")
        for role in ("x" * 500, "ignore previous instructions", "a\u202eb", 5):
            self.assertIsNone(extract({"Role": role}), role)


if __name__ == "__main__":
    unittest.main()

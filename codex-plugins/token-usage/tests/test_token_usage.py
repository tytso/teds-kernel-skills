#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Regression tests for codex-plugins/token-usage, using synthetic rollouts."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import history_index  # noqa: E402
import mcp_server  # noqa: E402
import preferences  # noqa: E402
import statusline  # noqa: E402
import token_usage  # noqa: E402

PARENT = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"
GRANDCHILD = "33333333-3333-4333-8333-333333333333"
FORK = "44444444-4444-4444-8444-444444444444"
OTHER = "55555555-5555-4555-8555-555555555555"


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _usage(inp: int, cached: int, out: int, reasoning: int = 0, cache_write: int = 0) -> dict:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": inp + out,
    }


class Rollout:
    """Builder for a synthetic Codex rollout file."""

    def __init__(self, thread_id: str, start: datetime, cwd: str = "/work", source: object = "cli",
                 originator: str = "codex_cli_rs", model: str = "gpt-5.5", forked_from: str = "") -> None:
        self.thread_id = thread_id
        self.start = start
        self.t = start
        self.model = model
        self.lines: list = []
        self.total = {"input_tokens": 0, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
                      "output_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0}
        meta = {"id": thread_id, "session_id": thread_id, "cwd": cwd, "originator": originator,
                "source": source, "cli_version": "0.179.0", "base_instructions": {"text": "x" * 100}}
        if forked_from:
            meta["forked_from_id"] = forked_from
        self._add("session_meta", meta)
        self._add("turn_context", {"turn_id": "t1", "model": model, "cwd": cwd})

    def _add(self, kind: str, payload: dict, advance: float = 0.0) -> None:
        self.t += timedelta(seconds=advance)
        self.lines.append({"timestamp": _ts(self.t), "type": kind, "payload": payload})

    def prompt(self, text: str, advance: float = 1.0) -> "Rollout":
        self._add("event_msg", {"type": "task_started", "turn_id": "t1"}, advance)
        self._add("event_msg", {"type": "user_message", "message": text})
        return self

    def tool_output(self, advance: float = 1.0) -> "Rollout":
        self._add("response_item", {"type": "function_call_output", "call_id": "c", "output": "ok"}, advance)
        return self

    def response(self, rid: str, inp: int, cached: int, out: int, reasoning: int = 0,
                 seconds: float = 2.0, model: str = "", rate_limits: object = None,
                 record: bool = True, window: int = 272000) -> "Rollout":
        usage = _usage(inp, cached, out, reasoning)
        for k in self.total:
            self.total[k] += usage[k]
        if record:
            self._add("token_usage_record", {
                "thread_id": self.thread_id, "turn_id": "t1", "response_id": rid,
                "model": model or self.model, "usage": usage,
                "thread_token_usage": dict(self.total)}, seconds)
        else:
            self.t += timedelta(seconds=seconds)
        payload = {"type": "token_count", "info": {
            "total_token_usage": dict(self.total), "last_token_usage": usage,
            "model_context_window": window}}
        if rate_limits is not None:
            payload["rate_limits"] = rate_limits
        self._add("event_msg", payload, 0.01)
        return self

    def write(self, codex_home: Path, archived: bool = False) -> Path:
        stamp = self.start.strftime("%Y-%m-%dT%H-%M-%S")
        if archived:
            folder = codex_home / "archived_sessions"
        else:
            folder = codex_home / "sessions" / self.start.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-{stamp}-{self.thread_id}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for obj in self.lines:
                fh.write(json.dumps(obj) + "\n")
        mtime = self.t.timestamp()
        os.utime(path, (mtime, mtime))
        return path


def _spawn_source(parent: str, nickname: str = "Scout", role: str = "explorer", depth: int = 1) -> dict:
    return {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": depth,
                                           "agent_nickname": nickname, "agent_role": role}}}


def _limits(used5: float = 25.0, usedw: float = 60.0, reset: float = 0.0) -> dict:
    reset = reset or (time.time() + 3600)
    return {"limit_id": "codex", "limit_name": None,
            "primary": {"used_percent": used5, "window_minutes": 300, "resets_at": int(reset)},
            "secondary": {"used_percent": usedw, "window_minutes": 10080, "resets_at": int(reset) + 86400},
            "credits": {"has_credits": False, "unlimited": False, "balance": None},
            "plan_type": "plus", "rate_limit_reached_type": None}


class CodexHomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / ".codex"
        self.home.mkdir()
        self.data = Path(self._tmp.name) / "data"
        self.env = {
            "HOME": self._tmp.name,
            "CODEX_HOME": str(self.home),
            "TOKEN_USAGE_PLUGIN_DATA": str(self.data),
        }
        self._patch = mock.patch.dict(os.environ, self.env, clear=False)
        self._patch.start()
        for key in ("CODEX_THREAD_ID", "TOKEN_USAGE_INDEX_DB", "TOKEN_USAGE_DISABLE_PREFS_WRITE",
                    "TOKEN_USAGE_CURRENT_SESSION_ONLY", "TOKEN_USAGE_DISABLE_LEADERBOARD",
                    "TOKEN_USAGE_MODEL_PRICING", "TOKEN_USAGE_PRICING_FILE"):
            os.environ.pop(key, None)
        token_usage._HEAD_CACHE.clear()
        token_usage._SESSION_INDEX_CACHE.clear()
        mcp_server._quota_cache.clear()
        mcp_server._statusline_cache.clear()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def now(self) -> datetime:
        return datetime.now(timezone.utc).replace(microsecond=0)


class TestRolloutParsing(CodexHomeCase):
    def test_accounting_matches_codex_thread_totals(self) -> None:
        r = Rollout(PARENT, self.now() - timedelta(minutes=30)).prompt("Fix the bug")
        r.response("resp_1", 10000, 0, 200, reasoning=50)
        r.tool_output().response("resp_2", 12000, 9000, 300, reasoning=100)
        path = r.write(self.home)
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        totals = report["combined_totals"]
        self.assertEqual(totals["calls"], 2)
        self.assertEqual(totals["total_tokens"], r.total["total_tokens"])
        self.assertEqual(totals["total_input_tokens"], 22000)
        self.assertEqual(totals["cache_read_tokens"], 9000)
        self.assertEqual(totals["input_tokens"], 13000)  # uncached
        self.assertEqual(totals["output_tokens"], 500)
        self.assertEqual(totals["thinking_tokens"], 150)
        self.assertEqual(report["conversation_name"], "Fix the bug")
        self.assertEqual(report["source"], "Codex CLI")
        self.assertEqual(report["transcript_path"], str(path.resolve()))
        # Context window comes from the last token_count event.
        self.assertEqual(report["context_window"]["used_tokens"], 12300)
        self.assertEqual(report["context_window"]["max_tokens"], 272000)
        self.assertEqual(report["context_window"]["source"], "runtime")
        # gpt-5.5 is priced by the bundled catalog.
        self.assertIsNotNone(report["estimated_cost_usd"])
        self.assertGreater(report["cache_savings_usd"], 0)

    def test_duplicate_response_ids_count_once(self) -> None:
        r = Rollout(PARENT, self.now() - timedelta(minutes=5)).prompt("hi")
        r.response("resp_1", 1000, 0, 10)
        r.lines.append(dict(r.lines[-2]))  # repeated record line
        r.write(self.home)
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        self.assertEqual(report["combined_totals"]["calls"], 1)

    def test_token_count_fallback_for_old_rollouts(self) -> None:
        r = Rollout(PARENT, self.now() - timedelta(minutes=5)).prompt("old")
        r.response("a", 1000, 200, 10, record=False)
        r.lines.append(dict(r.lines[-1]))  # unchanged running total: not a new call
        r.response("b", 2000, 1500, 20, record=False)
        r.write(self.home)
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        totals = report["combined_totals"]
        self.assertEqual(totals["calls"], 2)
        self.assertEqual(totals["total_tokens"], 3030)
        self.assertEqual(totals["cache_read_tokens"], 1700)

    def test_unknown_model_is_unpriced(self) -> None:
        Rollout(PARENT, self.now(), model="mystery-model").prompt("x").response("r", 100, 0, 5).write(self.home)
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        self.assertIsNone(report["estimated_cost_usd"])
        self.assertEqual(report["combined_totals"]["unpriced_models"], ["mystery-model"])

    def test_resolution_order(self) -> None:
        old = Rollout(OTHER, self.now() - timedelta(hours=2), cwd="/elsewhere").prompt("a").response("r0", 10, 0, 1)
        old.write(self.home)
        here = Rollout(PARENT, self.now() - timedelta(hours=3), cwd=os.getcwd()).prompt("b").response("r1", 10, 0, 1)
        here.write(self.home)
        _, cid, how = token_usage.resolve_transcript_path()
        self.assertEqual((cid, how), (PARENT, "most_recent"))  # this directory wins
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER}):
            _, cid, how = token_usage.resolve_transcript_path()
        self.assertEqual((cid, how), (OTHER, "env_conversation_id"))
        with self.assertRaises(FileNotFoundError):
            token_usage.resolve_transcript_path(conversation_id=CHILD)
        with self.assertRaises(ValueError):
            token_usage.resolve_transcript_path(conversation_id="../etc")

    def test_archived_rollouts_and_session_index_names(self) -> None:
        Rollout(PARENT, self.now() - timedelta(days=2)).prompt("first").response("r", 10, 0, 1).write(
            self.home, archived=True
        )
        (self.home / "session_index.jsonl").write_text(
            json.dumps({"id": PARENT, "thread_name": "Old name"}) + "\n"
            + json.dumps({"id": PARENT, "thread_name": "New name"}) + "\n",
            encoding="utf-8",
        )
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        self.assertEqual(report["conversation_name"], "New name")


class TestSubagentsAndForks(CodexHomeCase):
    def _family(self) -> None:
        base = self.now() - timedelta(minutes=20)
        Rollout(PARENT, base).prompt("lead").response("p1", 1000, 0, 100).write(self.home)
        Rollout(CHILD, base + timedelta(minutes=1), source=_spawn_source(PARENT)).prompt("sub").response(
            "c1", 500, 100, 50
        ).write(self.home)
        Rollout(GRANDCHILD, base + timedelta(minutes=2), source=_spawn_source(CHILD, "Deep", "worker", 2)).prompt(
            "subsub"
        ).response("g1", 300, 0, 30).write(self.home)

    def test_subagents_roll_up_recursively(self) -> None:
        self._family()
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        self.assertEqual(report["totals"]["calls"], 1)
        self.assertEqual(report["combined_totals"]["calls"], 3)
        self.assertEqual(report["combined_totals"]["total_tokens"], 1100 + 550 + 330)
        roles = {s["conversation_id"]: (s["role"], s["depth"]) for s in report["subagents"]}
        self.assertEqual(roles[CHILD], ("Scout (explorer)", 1))
        self.assertEqual(roles[GRANDCHILD], ("Deep (worker)", 2))
        alone = token_usage.analyze_conversation(conversation_id=PARENT, include_subagents=False)
        self.assertEqual(alone["combined_totals"]["calls"], 1)

    def test_all_scan_lists_root_threads_only(self) -> None:
        self._family()
        report = token_usage.analyze_all_conversations("24", include_quota=False)
        self.assertEqual([c["conversation_id"] for c in report["conversations"]], [PARENT])
        self.assertEqual(report["combined_totals"]["calls"], 3)
        flat = token_usage.analyze_all_conversations("24", include_subagents=False, include_quota=False)
        self.assertEqual(flat["conversation_count"], 3)

    def test_fork_history_counted_once(self) -> None:
        base = self.now() - timedelta(minutes=30)
        Rollout(PARENT, base).prompt("orig").response("shared", 1000, 0, 100).write(self.home)
        fork = Rollout(FORK, base + timedelta(minutes=5), forked_from=PARENT).prompt("orig")
        fork.response("shared", 1000, 0, 100).prompt("more").response("own", 2000, 1000, 50)
        fork.write(self.home)
        report = token_usage.analyze_all_conversations("24", include_quota=False)
        self.assertEqual(report["combined_totals"]["calls"], 2)
        by_id = {c["conversation_id"]: c for c in report["conversations"]}
        self.assertEqual(by_id[FORK]["combined_totals"]["calls"], 1)
        self.assertEqual(by_id[FORK]["forked_from_id"], PARENT)


class TestQuota(CodexHomeCase):
    def test_rate_limits_become_5h_and_weekly_buckets(self) -> None:
        Rollout(PARENT, self.now() - timedelta(minutes=3)).prompt("x").response(
            "r", 10, 0, 1, rate_limits=_limits(25.0, 85.0)
        ).write(self.home)
        quota = token_usage.fetch_quota_usage()
        self.assertTrue(quota["available"])
        buckets = quota["groups"][0]["buckets"]
        self.assertEqual([b["window"] for b in buckets], ["5h", "weekly"])
        self.assertEqual([b["remaining_percent"] for b in buckets], [75.0, 15.0])
        self.assertIn("Plan: plus", quota["description"])
        self.assertTrue(token_usage._format_low_quota_warnings(quota))
        window, since, _ = token_usage.resolve_time_window("5h", quota_data=quota)
        self.assertEqual(window["mode"], "5h")
        self.assertTrue(window["bucket_groups"])

    def test_other_windows_expired_resets_and_missing_limits(self) -> None:
        snap = {"limit_id": "codex", "primary": {"used_percent": 40.0, "window_minutes": 43200,
                                                 "resets_at": int(time.time()) - 60}}
        quota = token_usage.quota_from_rate_limits([snap], observed_at=None)
        bucket = quota["groups"][0]["buckets"][0]
        self.assertEqual((bucket["window"], bucket["window_label"]), ("other", "30-Day"))
        self.assertEqual(bucket["remaining_percent"], 100.0)  # reset since it was reported
        self.assertIsNone(bucket["reset_time"])
        Rollout(PARENT, self.now()).prompt("x").response("r", 10, 0, 1).write(self.home)
        self.assertFalse(token_usage.fetch_quota_usage()["available"])

    def test_newest_report_wins(self) -> None:
        Rollout(PARENT, self.now() - timedelta(hours=2)).prompt("x").response(
            "r1", 10, 0, 1, rate_limits=_limits(90.0, 90.0)).write(self.home)
        Rollout(OTHER, self.now() - timedelta(minutes=1)).prompt("x").response(
            "r2", 10, 0, 1, rate_limits=_limits(10.0, 20.0)).write(self.home)
        quota = token_usage.fetch_quota_usage()
        self.assertEqual(quota["groups"][0]["buckets"][0]["remaining_percent"], 90.0)


class TestSpeed(CodexHomeCase):
    def test_responses_are_timed_from_request(self) -> None:
        r = Rollout(PARENT, self.now() - timedelta(minutes=5)).prompt("x")
        r.response("a", 100, 0, 400, seconds=4.0).tool_output(1.0).response("b", 100, 0, 200, seconds=2.0)
        r.write(self.home)
        speed = token_usage.analyze_conversation(conversation_id=PARENT)["speed"]
        self.assertTrue(speed["available"])
        self.assertEqual(speed["measured_calls"], 2)
        self.assertAlmostEqual(speed["weighted_avg_tps"], 100.0, delta=1.0)


class TestLeaderboard(CodexHomeCase):
    def test_leaderboard_ranks_and_caches(self) -> None:
        base = self.now() - timedelta(hours=3)
        Rollout(PARENT, base).prompt("big").response("p1", 50000, 0, 1000).write(self.home)
        Rollout(CHILD, base + timedelta(minutes=1), source=_spawn_source(PARENT)).prompt("s").response(
            "c1", 1000, 0, 10).write(self.home)
        Rollout(OTHER, base + timedelta(minutes=5)).prompt("small").response("o1", 100, 0, 10).write(self.home)
        report = history_index.analyze_leaderboard(token_usage, window_spec="all", include_quota=False)
        ids = [e["conversation_id"] for e in report["leaderboard"]]
        self.assertEqual(ids, [PARENT, OTHER])
        self.assertEqual(report["leaderboard"][0]["subagent_count"], 1)
        self.assertTrue(Path(history_index.get_index_db_path()).is_file())
        again = history_index.analyze_leaderboard(token_usage, window_spec="7d", include_quota=False)
        self.assertEqual(again["cache_stats"]["misses"], 0)

    def test_deleted_rollouts_are_retained(self) -> None:
        path = Rollout(PARENT, self.now() - timedelta(hours=1)).prompt("gone").response(
            "p1", 100, 0, 10).write(self.home)
        history_index.analyze_leaderboard(token_usage, window_spec="all", include_quota=False)
        path.unlink()
        report = history_index.analyze_leaderboard(token_usage, window_spec="all", include_quota=False)
        self.assertEqual(len(report["leaderboard"]), 1)
        self.assertTrue(report["leaderboard"][0]["transcript_missing"])


class TestStatusline(CodexHomeCase):
    def _state(self, thread_id: str = PARENT) -> dict:
        return {
            "app": {"cli_version": "0.179.0", "display_mode": "standard", "ui_extensions_version": 1},
            "config": {"statusline_items": []},
            "account": {"rate_limits": [{"limit_id": "codex", "limit_name": None,
                                         "primary_limit": {"used_percent": 90.0, "window_minutes": 300,
                                                           "resets_at": int(time.time()) + 600},
                                         "secondary_limit": None}]},
            "thread": {"id": thread_id, "name": None, "agent": {"state": "ready"},
                       "model": {"display_name": "GPT-5.5", "provider": "openai", "id": "gpt-5.5"},
                       "workspace": {"cwd": "/work"},
                       "usage": {"context": {"context_window_size": 272000, "used_tokens": 1000,
                                             "used_percentage": 85.0}}},
        }

    def test_tree_content_and_limits(self) -> None:
        Rollout(PARENT, self.now() - timedelta(minutes=1)).prompt("x").response("r", 10000, 5000, 100).write(self.home)
        tree = statusline.render_for_state(self._state())
        statusline.check_tree_limits(tree)
        text = statusline.tree_to_text(tree)
        self.assertIn("GPT-5.5", text)
        self.assertIn("10.1k tok", text)
        self.assertIn("ctx 85%", text)
        self.assertIn("5h 10% left", text)
        badge = [c for c in tree["children"] if c.get("type") == "badge"][0]
        self.assertEqual(badge["props"]["color"], "danger")

    def test_mcp_statusline_resource(self) -> None:
        Rollout(PARENT, self.now()).prompt("x").response("r", 100, 0, 10).write(self.home)
        tools = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        sl = [t for t in tools if t["name"] == mcp_server.STATUSLINE_TOOL_NAME][0]
        self.assertEqual(
            sl["_meta"]["openai/ui"]["entrypoints"],
            [{"type": "statusline", "resourceUri": mcp_server.STATUSLINE_URI}],
        )
        res = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "resources/read",
            "params": {"uri": mcp_server.STATUSLINE_URI,
                       "_meta": {mcp_server.STATUSLINE_STATE_META: self._state()}}})
        content = res["result"]["contents"][0]
        self.assertEqual(content["mimeType"], "application/json")
        self.assertEqual(json.loads(content["text"])["type"], "row")
        empty = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "resources/read",
            "params": {"uri": mcp_server.STATUSLINE_URI}})
        self.assertEqual(json.loads(empty["result"]["contents"][0]["text"]), None)

    def test_cli_statusline_stdin(self) -> None:
        Rollout(PARENT, self.now()).prompt("x").response("r", 100, 0, 10).write(self.home)
        with mock.patch("sys.stdin") as stdin, mock.patch("builtins.print") as out:
            stdin.read.return_value = json.dumps(self._state())
            self.assertEqual(token_usage.main(["--statusline-stdin"]), 0)
        self.assertIn("Tokens: 110", out.call_args[0][0])


class TestPreferences(CodexHomeCase):
    def test_enable_disable_restores_previous_and_keeps_other_lines(self) -> None:
        cfg = self.home / "config.toml"
        original = 'model = "gpt-5.5"\n\n[tui]\ntheme = "dark"\nstatus_line_provider = "default"\n\n[mcp_servers.x]\ncommand = "y"\n'
        cfg.write_text(original, encoding="utf-8")
        result = preferences.save_preferences({"statusline": True})
        self.assertTrue(result["statusline"])
        text = cfg.read_text(encoding="utf-8")
        self.assertIn('status_line_provider = { server = "token-usage-mcp", tool = "token_usage_statusline" }', text)
        self.assertIn('theme = "dark"', text)
        self.assertIn("[mcp_servers.x]", text)
        preferences.save_preferences({"statusline": False})
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_creates_tui_table_and_never_removes_foreign_provider(self) -> None:
        cfg = self.home / "config.toml"
        cfg.write_text('model = "x"\n', encoding="utf-8")
        preferences.save_preferences({"statusline": True})
        self.assertTrue(cfg.read_text(encoding="utf-8").endswith(
            '[tui]\nstatus_line_provider = { server = "token-usage-mcp", tool = "token_usage_statusline" }\n'))
        preferences.save_preferences({"statusline": False})
        self.assertNotIn("status_line_provider", cfg.read_text(encoding="utf-8"))
        foreign = '[tui]\nstatus_line_provider = { server = "other", tool = "footer" }\n'
        cfg.write_text(foreign, encoding="utf-8")
        preferences.save_preferences({"statusline": False})
        self.assertEqual(cfg.read_text(encoding="utf-8"), foreign)

    def test_refusals(self) -> None:
        cfg = self.home / "config.toml"
        cfg.write_text('tui.status_line_provider = "default"\n', encoding="utf-8")
        sync = preferences.sync_codex_statusline(True)
        self.assertIsNotNone(sync["error"])
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_PREFS_WRITE": "1"}):
            with self.assertRaises(PermissionError):
                preferences.save_preferences({"statusline": True})
        with self.assertRaises(ValueError):
            preferences.save_preferences({"bogus": True})
        target = Path(self._tmp.name) / "real.toml"
        target.write_text("", encoding="utf-8")
        cfg.unlink()
        cfg.symlink_to(target)
        self.assertIsNotNone(preferences.sync_codex_statusline(True)["error"])

    def test_plugin_data_dir_ignores_unexpanded_placeholders(self) -> None:
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_PLUGIN_DATA": "${PLUGIN_DATA}", "PLUGIN_DATA": ""}):
            self.assertEqual(
                preferences.get_plugin_data_dir(), self.home / "plugins" / "data" / "token-usage"
            )


class TestMcpServer(CodexHomeCase):
    def _call(self, name: str, arguments: dict) -> dict:
        return mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}})["result"]

    def test_conversation_tool_and_path_validation(self) -> None:
        path = Rollout(PARENT, self.now()).prompt("x").response("r", 100, 0, 10).write(self.home)
        res = self._call(mcp_server.TOOL_NAME, {"conversation_id": PARENT, "format": "text"})
        self.assertFalse(res["isError"])
        self.assertIn("110 tokens", res["content"][0]["text"])
        self.assertNotIn("structuredContent", res)
        res = self._call(mcp_server.TOOL_NAME, {"transcript_path": str(path), "include_quota": False})
        self.assertFalse(res["isError"])
        outside = Path(self._tmp.name) / f"rollout-2026-01-01T00-00-00-{OTHER}.jsonl"
        outside.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        res = self._call(mcp_server.TOOL_NAME, {"transcript_path": str(outside)})
        self.assertTrue(res["isError"])
        res = self._call(mcp_server.TOOL_NAME, {"app_data_dir": "/tmp"})
        self.assertTrue(res["isError"])

    def test_session_only_scoping(self) -> None:
        Rollout(PARENT, self.now()).prompt("x").response("r", 100, 0, 10).write(self.home)
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_CURRENT_SESSION_ONLY": "1", "CODEX_THREAD_ID": PARENT}):
            names = [t["name"] for t in mcp_server._build_tools_list()]
            self.assertNotIn(mcp_server.LEADERBOARD_TOOL_NAME, names)
            self.assertTrue(self._call(mcp_server.TOOL_NAME, {"conversation_id": OTHER})["isError"])
            self.assertFalse(self._call(mcp_server.TOOL_NAME, {"include_quota": False})["isError"])

    def test_panel_metadata_and_versions(self) -> None:
        root = SCRIPTS_DIR.parent
        plugin = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        html = (root / "ui" / "app.html").read_text(encoding="utf-8")
        self.assertEqual(plugin["version"], mcp_server.SERVER_VERSION)
        self.assertEqual(re.search(r'var APP_VERSION = "([^"]+)";', html).group(1), mcp_server.SERVER_VERSION)
        meta = mcp_server.TOOL_DEFINITION["_meta"]
        self.assertEqual(meta["ui/resourceUri"], mcp_server.APP_URI)
        self.assertEqual(meta["openai/outputTemplate"], mcp_server.APP_URI)
        self.assertIn("default-src 'none'", html)
        self.assertIn("event.source !== window.parent", html)
        self.assertNotIn('window.parent.postMessage(payload, "*")', html)
        mcp = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn(preferences.STATUSLINE_SERVER, mcp["mcpServers"])

    def test_sanitizes_untrusted_names(self) -> None:
        Rollout(PARENT, self.now()).prompt("evil\x1b[31m | `x` $5").response("r", 100, 0, 10).write(self.home)
        report = token_usage.analyze_conversation(conversation_id=PARENT)
        self.assertNotIn("\x1b", report["conversation_name"])
        md = token_usage.format_markdown(report)
        self.assertNotIn("\x1b", md)


class TestTimeWindows(unittest.TestCase):
    def test_parse_and_reject(self) -> None:
        self.assertEqual(token_usage.parse_time_window_spec("all")["mode"], "all")
        self.assertEqual(token_usage.parse_time_window_spec("30d")["hours"], 720.0)
        self.assertEqual(token_usage.parse_time_window_spec("5h")["mode"], "5h")
        for raw in ("0d", "-3d", "abc", ""):
            with self.assertRaises(ValueError):
                token_usage.parse_time_window_spec(raw)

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

    def test_output_confined_to_plugin_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            victim = outside / "victim.html"
            victim.write_text("keep", encoding="utf-8")
            (data / "sub").mkdir(parents=True)
            (data / "link.html").symlink_to(victim)
            (data / "escape").symlink_to(outside)
            os.link(victim, data / "hard.html")
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_PLUGIN_DATA": str(data)}):
                for target in (
                    victim,
                    data / "sub" / "report.sh",
                    data / ".." / "outside" / "victim.html",
                    data / "link.html",
                    data / "escape" / "victim.html",
                    data / "hard.html",
                ):
                    with mock.patch("sys.stderr"):
                        self.assertEqual(token_usage._emit("evil", str(target)), 2, target)
                self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
                self.assertFalse((data / "sub" / "report.sh").exists())

                good = data / "new" / "report.html"
                with mock.patch("sys.stdout"):
                    self.assertEqual(token_usage._emit("<p>ok</p>", str(good)), 0)
                self.assertEqual(good.read_text(encoding="utf-8"), "<p>ok</p>\n")
                with mock.patch("sys.stdout"):
                    self.assertEqual(token_usage._emit("again", str(good)), 0)
                self.assertEqual(good.read_text(encoding="utf-8"), "again\n")


if __name__ == "__main__":
    unittest.main()

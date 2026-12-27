#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Security and portability regression tests for claude-plugins/token-usage."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import history_index  # noqa: E402
import mcp_server  # noqa: E402
import preferences  # noqa: E402
import speed_telemetry  # noqa: E402
import token_usage  # noqa: E402


def _write_claude_transcript(config_dir: Path, project: str, session_id: str, lines: list) -> Path:
    tx_path = config_dir / "projects" / project / f"{session_id}.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    with tx_path.open("w", encoding="utf-8") as fh:
        for obj in lines:
            fh.write(json.dumps(obj) + "\n")
    return tx_path


class TestClaudeSecurityHardening(unittest.TestCase):
    def test_mcp_rejects_unallowed_paths_and_allows_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evil_dir = Path(tmp) / "evil"
            evil_dir.mkdir()
            evil_file = evil_dir / "secret.jsonl"
            evil_file.write_text('{"type":"user"}\n', encoding="utf-8")

            res_tx = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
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
            self.assertIn("TOKEN_USAGE_ALLOWED_APP_DATA_DIRS", res_tx["result"]["content"][0]["text"])

            res_missing = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {
                            "transcript_path": str(evil_dir / "missing.jsonl"),
                            "include_quota": False,
                        },
                    },
                }
            )
            self.assertEqual(
                res_tx["result"]["content"][0]["text"],
                res_missing["result"]["content"][0]["text"],
            )

            res_dir = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {
                            "app_data_dir": str(evil_dir),
                            "include_quota": False,
                        },
                    },
                }
            )
            self.assertTrue(res_dir["result"]["isError"])

            allowed = Path(tmp) / "custom-claude"
            sid = "11111111-1111-1111-1111-111111111111"
            tx = _write_claude_transcript(
                allowed,
                "-tmp-proj",
                sid,
                [
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-23T10:00:00Z",
                        "message": {
                            "id": "msg_1",
                            "model": "claude-sonnet-4-6",
                            "usage": {
                                "input_tokens": 120,
                                "cache_read_input_tokens": 30,
                                "output_tokens": 40,
                            },
                        },
                    }
                ],
            )
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_ALLOWED_APP_DATA_DIRS": str(allowed)}, clear=False):
                res_ok = mcp_server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": mcp_server.TOOL_NAME,
                            "arguments": {
                                "transcript_path": str(tx),
                                "app_data_dir": str(allowed),
                                "include_quota": False,
                            },
                        },
                    }
                )
            self.assertFalse(res_ok["result"]["isError"])
            self.assertIn("190", res_ok["result"]["content"][0]["text"])

    def test_portable_home_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "winuser"
            claude_dir = fake_home / ".claude"
            claude_dir.mkdir(parents=True)
            env = {"USERPROFILE": str(fake_home)}
            self.assertEqual(token_usage._resolve_home_dir(env), fake_home)
            self.assertTrue(token_usage.is_allowed_config_dir(claude_dir, env=env))
            self.assertFalse(token_usage.is_allowed_config_dir(Path(tmp) / "other", env=env))

    def test_symlink_escape_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "claude"
            outside = Path(tmp) / "outside.jsonl"
            outside.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-23T10:00:00Z",
                        "message": {
                            "id": "msg_out",
                            "model": "claude-sonnet-4-6",
                            "usage": {"input_tokens": 10, "output_tokens": 5},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sid = "22222222-2222-2222-2222-222222222222"
            link = cfg / "projects" / "-proj" / f"{sid}.jsonl"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(outside)

            with self.assertRaises(FileNotFoundError):
                token_usage.resolve_transcript_path(conversation_id=sid, app_data_dir=str(cfg))

            all_rep = token_usage.analyze_all_conversations(
                window_spec="24",
                app_data_dir=str(cfg),
                include_quota=False,
                now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(all_rep["conversation_count"], 0)

            with self.assertRaises(ValueError):
                token_usage._read_transcript(outside, max_bytes=16)

            # Oversized transcript in --all scan is skipped without aborting other sessions
            good_sid = "33333333-3333-3333-3333-333333333333"
            big_sid = "44444444-4444-4444-4444-444444444444"
            _write_claude_transcript(
                cfg,
                "-proj",
                good_sid,
                [{"type": "assistant", "timestamp": "2026-12-23T10:00:00Z", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}}}],
            )
            _write_claude_transcript(
                cfg,
                "-proj",
                big_sid,
                [{"type": "assistant", "timestamp": "2026-12-23T10:00:00Z", "message": {"id": f"m{i}", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}}} for i in range(40)],
            )
            with mock.patch.dict(os.environ, {"TOKEN_USAGE_MAX_TRANSCRIPT_BYTES": "500"}, clear=False):
                all_rep2 = token_usage.analyze_all_conversations(
                    window_spec="24",
                    app_data_dir=str(cfg),
                    include_quota=False,
                    now=datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc),
                )
            self.assertEqual(all_rep2["conversation_count"], 1)

    def test_markdown_and_artifact_sanitization(self) -> None:
        evil = "bad | cell `tick` [link](https://evil.test) <script> $y$ ~strike~\nnext"
        evil_summary = "row1\n```\nBREAK\n```\nrow2"
        totals = {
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
        }
        report = {
            "conversation_id": evil,
            "conversation_name": evil,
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
            "totals": totals,
            "combined_totals": totals,
            "subagents": [
                {
                    "conversation_id": evil,
                    "role": evil,
                    "models": [{"model": evil}],
                    "totals": {"calls": 1, "total_tokens": 15, "cost_usd": 0.01, "unpriced_calls": 0},
                }
            ],
            "subagent_totals": {"calls": 1, "total_tokens": 15, "cost_usd": 0.01, "unpriced_calls": 0},
            "unreadable_subagents": [{"conversation_id": evil, "role": evil, "error": evil}],
            "latest_context_tokens": 10,
            "latest_model": evil,
            "quota": {"available": True, "groups": [], "summary_text": evil_summary},
        }
        for renderer in (token_usage.format_markdown, token_usage.format_artifact):
            out = renderer(report)
            self.assertNotIn("\nnext", out)
            self.assertIn("````text", out)
            import re as _re
            outside_code = _re.sub(r"````text.*?````|``.*?``|`.*?`", "", out, flags=_re.S)
            self.assertNotIn("<script>", outside_code)
            self.assertNotIn("[link](https://evil.test)", outside_code)
            self.assertNotIn("$y$", outside_code)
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

        # All-unpriced report must also escape unpriced model names inside Markdown tables
        unpriced_report = dict(report)
        unpriced_report["combined_totals"] = {
            **totals,
            "cost_usd": None,
            "unpriced_calls": 1,
            "unpriced_models": [evil],
        }
        unpriced_art = token_usage.format_artifact(unpriced_report)
        import re as _re
        outside_unpriced = _re.sub(r"````text.*?````|``.*?``|`.*?`", "", unpriced_art, flags=_re.S)
        self.assertNotIn("<script>", outside_unpriced)
        self.assertNotIn("[link](https://evil.test)", outside_unpriced)
        self.assertNotIn("$y$", outside_unpriced)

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
            "source": evil,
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
            "quota": {"available": False, "error": evil},
        }
        all_report = {
            "window": {"label": evil, "since": "2026-12-23", "until": "2026-12-24", "fallback_reason": evil},
            "conversation_count": 1,
            "conversations": [report],
            "combined_models": report["combined_models"],
            "combined_totals": totals,
            "quota": {"available": True, "groups": [], "summary_text": f"line1\n{evil}\nline2"},
        }
        outputs = [
            token_usage.format_text(report),
            token_usage.format_all_text(all_report),
            token_usage.format_statusline(report, fallback_model=evil),
            token_usage.format_statusline(None, fallback_model=evil),
            token_usage.format_all_statusline(all_report),
        ]
        for out in outputs:
            for bad in ("\x1b", "\x07", "\x9b", "\u202e"):
                self.assertNotIn(bad, out)

    def test_strict_conversation_id_validation(self) -> None:
        for bad_cid in (".", "..", ".hidden", "abc:stream", "a..b", "a/b", "a\\b", "bad id", ""):
            with self.assertRaises(ValueError):
                token_usage._validate_conversation_id(bad_cid)
        self.assertEqual(
            token_usage._validate_conversation_id("11111111-1111-1111-1111-111111111111"),
            "11111111-1111-1111-1111-111111111111",
        )
        self.assertEqual(token_usage._validate_conversation_id("agent-a1b2c3"), "agent-a1b2c3")

    def test_mcp_session_scoping_and_metadata_stripping(self) -> None:
        name = token_usage._conversation_name({"custom-title": "Title\x1b[31m\u202eHack"})
        self.assertNotIn("\x1b", name)
        self.assertNotIn("\u202e", name)

        pinned = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        other = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        with mock.patch.dict(
            os.environ,
            {"TOKEN_USAGE_CURRENT_SESSION_ONLY": "1", "CLAUDE_SESSION_ID": pinned},
            clear=False,
        ):
            res = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 50,
                    "method": "tools/call",
                    "params": {
                        "name": mcp_server.TOOL_NAME,
                        "arguments": {"conversation_id": other, "include_quota": False},
                    },
                }
            )
            self.assertTrue(res["result"]["isError"])
            self.assertIn("TOKEN_USAGE_CURRENT_SESSION_ONLY", res["result"]["content"][0]["text"])

    def test_app_html_postmessage_and_css_hardening(self) -> None:
        content = (SCRIPTS_DIR.parent / "ui" / "app.html").read_text(encoding="utf-8")
        self.assertIn('http-equiv="Content-Security-Policy"', content)
        self.assertIn("default-src 'none'", content)
        self.assertIn("window.parent !== window", content)
        self.assertIn("event.source !== window.parent", content)
        self.assertIn("state.hostOrigin", content)
        self.assertIn("/^--[a-zA-Z0-9_-]+$/", content)
        self.assertIn("CSS_VAR_NAME_RE.test(k)", content)
        self.assertIn("CSS_VAR_VALUE_UNSAFE_RE.test(vars[k])", content)
        self.assertIn("background-color: var(--bg-primary);", content)
        self.assertNotIn('window.parent.postMessage(payload, "*")', content)



def _assistant_line(msg_id: str, ts: str, output_tokens: int = 10, model: str = "claude-sonnet-4-5") -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 5, "output_tokens": output_tokens},
        },
    }


class TestTimeWindows(unittest.TestCase):
    def test_parse_all_days_and_hour_suffix(self) -> None:
        for raw in ("all", "ALL", "all-time", "ever"):
            parsed = token_usage.parse_time_window_spec(raw)
            self.assertEqual(parsed["mode"], "all")
            self.assertIsNone(parsed["hours"])
        parsed = token_usage.parse_time_window_spec("30d")
        self.assertEqual((parsed["mode"], parsed["spec"], parsed["hours"]), ("hours", "30d", 720.0))
        parsed = token_usage.parse_time_window_spec("48h")
        self.assertEqual((parsed["spec"], parsed["hours"]), ("48h", 48.0))
        # Bucket aliases still win over the generic '<N>h' suffix.
        self.assertEqual(token_usage.parse_time_window_spec("5h")["mode"], "5h")
        self.assertEqual(token_usage.parse_time_window_spec("12")["hours"], 12.0)

    def test_parse_rejects_bad_specs(self) -> None:
        for raw in ("0d", "-3d", "d", "xd", "nand", "infd", "0h", "abc", "", "  "):
            with self.assertRaises(ValueError, msg=raw):
                token_usage.parse_time_window_spec(raw)

    def test_resolve_labels(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        info, since, until = token_usage.resolve_time_window("all", now=now, no_quota=True)
        self.assertEqual(info["label"], "All Time")
        self.assertIsNone(info["since"])
        self.assertEqual(since, token_usage.EPOCH_UTC)
        self.assertEqual(until, now)
        info, since, _ = token_usage.resolve_time_window("7d", now=now, no_quota=True)
        self.assertEqual(info["label"], "Last 7 days")
        self.assertEqual(since, datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc))
        info, _, _ = token_usage.resolve_time_window("1d", now=now, no_quota=True)
        self.assertEqual(info["label"], "Last 1 day")

    def test_all_time_scan_includes_old_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / ".claude"
            sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
            tx = _write_claude_transcript(
                cfg, "-proj", sid, [_assistant_line("msg_old", "2020-01-01T00:00:00Z", 7)]
            )
            old = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
            os.utime(tx, (old, old))
            env = {"CLAUDE_CONFIG_DIR": str(cfg), "HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=False):
                recent = token_usage.analyze_all_conversations(
                    window_spec="30d", app_data_dir=str(cfg), include_quota=False, env=env
                )
                every = token_usage.analyze_all_conversations(
                    window_spec="all", app_data_dir=str(cfg), include_quota=False, env=env
                )
            self.assertEqual(recent["conversation_count"], 0)
            self.assertEqual(every["conversation_count"], 1)
            self.assertEqual(every["combined_totals"]["output_tokens"], 7)
            md = token_usage.format_all_markdown(every)
            self.assertIn("All Time", md)
            self.assertIn("beginning", md)
            self.assertNotIn("None", md)



def _user_line(ts: str, text: str = "go", tool_result: bool = False) -> dict:
    content = (
        [{"type": "tool_result", "tool_use_id": "t", "content": text}]
        if tool_result
        else text
    )
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}


class TestSpeedTelemetry(unittest.TestCase):
    def _report(self, lines: list) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / ".claude"
            tx = _write_claude_transcript(cfg, "-p", "dddddddd-dddd-dddd-dddd-dddddddddddd", lines)
            return token_usage.analyze_conversation(transcript_path=str(tx), include_quota=False)

    def test_times_tool_and_final_text_turns(self) -> None:
        report = self._report(
            [
                _user_line("2026-12-24T10:00:00.000Z"),
                # One response written as two lines; it is timed from the
                # prompt to its last line (4s for 400 tokens).
                _assistant_line("msg_a", "2026-12-24T10:00:02.000Z", 400),
                _assistant_line("msg_a", "2026-12-24T10:00:04.000Z", 400),
                _user_line("2026-12-24T10:00:05.000Z", "out", tool_result=True),
                # Final text-only turn: 300 tokens over 3s.
                _assistant_line("msg_b", "2026-12-24T10:00:08.000Z", 300),
            ]
        )
        speed = report["speed"]
        self.assertTrue(speed["available"])
        self.assertEqual(speed["measured_calls"], 2)
        self.assertEqual(speed["total_calls"], 2)
        self.assertEqual([s["tps"] for s in speed["recent_steps"]], [100.0, 100.0])
        self.assertEqual(speed["weighted_avg_tps"], 100.0)
        self.assertEqual(report["combined_models"][0]["avg_tps"], 100.0)
        self.assertIn("Generation Speed", token_usage.format_markdown(report))
        self.assertIn("Avg tok/s", token_usage.format_text(report))
        self.assertNotIn("speed_records", json.dumps(report, default=str))

    def test_outliers_and_missing_start_are_skipped(self) -> None:
        report = self._report(
            [
                # No preceding user line: no start time.
                _assistant_line("msg_a", "2026-12-24T10:00:02.000Z", 400),
                _user_line("2026-12-24T10:00:03.000Z"),
                # Sub-second response with few tokens: latency noise.
                _assistant_line("msg_b", "2026-12-24T10:00:03.500Z", 5),
                _user_line("2026-12-24T10:00:04.000Z"),
                # Longer than MAX_DURATION_SECONDS.
                _assistant_line("msg_c", "2026-12-24T10:20:00.000Z", 400),
            ]
        )
        self.assertFalse(report["speed"]["available"])
        self.assertEqual(report["speed"]["total_calls"], 3)
        self.assertIsNone(token_usage._format_speed_summary(report["speed"]))

    def test_large_user_line_timestamp_scan(self) -> None:
        big = "x" * (token_usage._DECODE_USER_LINE_MAX + 10)
        nested = '{\\"timestamp\\":\\"2000-01-01T00:00:00Z\\"}'
        line = json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": nested + big},
                "timestamp": "2026-12-24T10:00:00.000Z",
                "toolUseResult": {"timestamp": "2001-01-01T00:00:00Z"},
            }
        )
        self.assertEqual(token_usage._user_line_timestamp(line), "2026-12-24T10:00:00.000Z")
        small = json.dumps(_user_line("2026-12-24T11:00:00Z"))
        self.assertEqual(token_usage._user_line_timestamp(small), "2026-12-24T11:00:00Z")
        self.assertIsNone(token_usage._user_line_timestamp('{"type":"progress","data":{"type":"user"}}'))

    def test_statusline_speed_sources(self) -> None:
        self.assertEqual(
            speed_telemetry.speed_from_statusline_payload({"cost": {"total_api_duration_ms": 2000}}, 100),
            50.0,
        )
        for payload in ({}, {"cost": {"total_api_duration_ms": True}}, {"cost": {"total_api_duration_ms": 0}}):
            self.assertIsNone(speed_telemetry.speed_from_statusline_payload(payload, 100))

        report = self._report([_assistant_line("msg_a", "2026-12-24T10:00:02.000Z", 400)])
        line = token_usage.format_statusline(
            report, runtime_payload={"cost": {"total_api_duration_ms": 8000}}
        )
        self.assertIn("Speed: 50 tok/s", line)
        timed = self._report(
            [_user_line("2026-12-24T10:00:00Z"), _assistant_line("msg_a", "2026-12-24T10:00:04Z", 400)]
        )
        line = token_usage.format_statusline(
            timed, runtime_payload={"cost": {"total_api_duration_ms": 8000}}
        )
        self.assertIn("Speed: 100 tok/s", line)



SID_A = "aaaaaaaa-0000-0000-0000-00000000000a"
SID_B = "bbbbbbbb-0000-0000-0000-00000000000b"
SID_C = "cccccccc-0000-0000-0000-00000000000c"


class TestLeaderboard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = self.tmp / ".claude"
        self.db = self.tmp / "data" / "index.sqlite3"
        self.env = {"CLAUDE_CONFIG_DIR": str(self.cfg), "HOME": str(self.tmp), "TOKEN_USAGE_INDEX_DB": str(self.db)}
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _board(self, **kwargs) -> dict:
        args = {"app_data_dir": str(self.cfg), "env": self.env, "now": self.now, "include_quota": False}
        args.update(kwargs)
        with mock.patch.dict(os.environ, self.env, clear=False):
            return history_index.analyze_leaderboard(token_usage, **args)

    def _write(self, sid: str, lines: list) -> Path:
        path = _write_claude_transcript(self.cfg, "-proj", sid, lines)
        time.sleep(0.02)  # distinct birth times order the sessions
        return path

    def test_sorting_windows_and_activity(self) -> None:
        self._write(SID_A, [_assistant_line("m_a1", "2026-12-24T10:00:00Z", 1000)])
        self._write(
            SID_B,
            [
                _assistant_line("m_b1", "2026-12-01T10:00:00Z", 10),
                _assistant_line("m_b2", "2026-12-23T10:00:00Z", 20, model="claude-opus-4-5"),
            ],
        )
        board = self._board()
        self.assertEqual(board["total_sessions"], 2)
        self.assertEqual([e["conversation_id"] for e in board["leaderboard"]], [SID_A, SID_B])
        self.assertEqual(board["leaderboard"][0]["rank"], 1)
        self.assertEqual(board["combined_totals"]["output_tokens"], 1030)
        by_calls = self._board(sort_by="calls")
        self.assertEqual(by_calls["leaderboard"][0]["conversation_id"], SID_B)
        recent = self._board(sort_by="recent", limit=1)
        self.assertEqual(recent["returned_sessions"], 1)
        self.assertEqual(recent["leaderboard"][0]["conversation_id"], SID_A)

        # A session straddling the window start counts only its newer responses.
        week = self._board(window_spec="7d")
        b_entry = next(e for e in week["leaderboard"] if e["conversation_id"] == SID_B)
        self.assertEqual(b_entry["combined_totals"]["calls"], 1)
        self.assertEqual(b_entry["primary_model"], "claude-opus-4-5")

        act = board["activity"]
        self.assertEqual(act["active_days"], 3)
        self.assertEqual(act["current_streak_days"], 2)
        self.assertEqual(act["longest_streak_days"], 2)
        self.assertEqual(act["peak_day"]["date"], "2026-12-24")
        self.assertEqual([d["date"] for d in act["daily_series"]], ["2026-12-01", "2026-12-23", "2026-12-24"])

        md = token_usage.format_leaderboard_markdown(board)
        self.assertIn("Token Usage Leaderboard (All Time)", md)
        self.assertIn("3 active days", md)
        self.assertIn("Top 2 of 2 sessions", token_usage.format_leaderboard_text(board))
        self.assertIn("## Top Sessions", token_usage.format_leaderboard_artifact(board))

    def test_adaptive_heatmap_granularity(self) -> None:
        self._write(
            SID_A,
            [
                _assistant_line("m_a1", "2026-12-24T11:05:00Z", 100),
                _assistant_line("m_a2", "2026-12-24T11:10:30Z", 200),
                _assistant_line("m_a3", "2026-12-22T03:00:00Z", 50),
            ],
        )
        self._write(
            SID_B,
            [
                _assistant_line("m_b1", "2026-12-24T11:14:59Z", 300),
                _assistant_line("m_b2", "2026-12-24T11:15:00Z", 1),
                _assistant_line("m_b3", "2026-12-10T08:00:00Z", 7),
            ],
        )

        day = self._board(window_spec="24h")["activity"]
        self.assertEqual(day["granularity"], "15m")
        self.assertEqual(
            [(b["start"], b["calls"], b["sessions"]) for b in day["bucket_series"]],
            [("2026-12-24T11:00:00Z", 3, 2), ("2026-12-24T11:15:00Z", 1, 1)],
        )
        first = day["bucket_series"][0]
        self.assertEqual(first["output_tokens"], 600)
        self.assertEqual(first["tokens"], 615)  # 3 calls x 5 input tokens
        self.assertIsNotNone(first["cost_usd"])
        # The daily series and streaks are still returned alongside.
        self.assertEqual([d["date"] for d in day["daily_series"]], ["2026-12-24"])

        week = self._board(window_spec="7d")["activity"]
        self.assertEqual(week["granularity"], "1h")
        self.assertEqual(
            [(b["start"], b["calls"], b["sessions"]) for b in week["bucket_series"]],
            [("2026-12-22T03:00:00Z", 1, 1), ("2026-12-24T11:00:00Z", 4, 2)],
        )

        month = self._board(window_spec="30d")["activity"]
        self.assertEqual(month["granularity"], "6h")
        self.assertEqual(
            [b["start"] for b in month["bucket_series"]],
            ["2026-12-10T08:00:00Z", "2026-12-22T03:00:00Z", "2026-12-24T11:00:00Z"],
        )

        every = self._board()["activity"]
        self.assertEqual(every["granularity"], "1d")
        self.assertEqual(every["bucket_series"], [])
        self.assertEqual(len(every["daily_series"]), 3)

    def test_select_heatmap_granularity(self) -> None:
        sel = history_index._select_heatmap_granularity
        self.assertEqual(sel({"mode": "all", "hours": None}), "1d")
        self.assertEqual(sel({"mode": "hours", "hours": 24.0}), "15m")
        self.assertEqual(sel({"mode": "hours", "hours": 48.0}), "1h")
        self.assertEqual(sel({"mode": "hours", "hours": 840.0}), "6h")
        self.assertEqual(sel({"mode": "hours", "hours": 1440.0}), "1d")
        self.assertEqual(sel({"mode": "5h"}), "15m")
        self.assertEqual(sel({"mode": "weekly"}), "1h")
        since = datetime(2026, 12, 20, tzinfo=timezone.utc)
        self.assertEqual(sel({"mode": "weekly"}, since, since + timedelta(hours=100)), "1h")
        self.assertEqual(sel({"mode": "5h"}, since, since + timedelta(hours=3)), "15m")

    def test_cache_hits_invalidation_and_pricing(self) -> None:
        tx = self._write(SID_A, [_assistant_line("m_a1", "2026-12-24T10:00:00Z", 100)])
        first = self._board()
        self.assertTrue(first["cache_stats"]["enabled"])
        self.assertEqual((first["cache_stats"]["hits"], first["cache_stats"]["misses"]), (0, 1))
        self.assertTrue(self.db.is_file())
        second = self._board()
        self.assertEqual((second["cache_stats"]["hits"], second["cache_stats"]["misses"]), (1, 0))
        with tx.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_assistant_line("m_a2", "2026-12-24T11:00:00Z", 50)) + "\n")
        third = self._board()
        self.assertEqual(third["cache_stats"]["misses"], 1)
        self.assertEqual(third["combined_totals"]["output_tokens"], 150)

        self.env["TOKEN_USAGE_MODEL_PRICING"] = json.dumps(
            {"claude-sonnet-4-5": {"input": 1, "cache": 1, "output": 1}}
        )
        repriced = self._board()
        self.assertEqual(repriced["cache_stats"]["misses"], 1)

        fp1 = history_index._pricing_fingerprint({"catalog_version": "v"}, env=self.env)
        fp2 = history_index._pricing_fingerprint({"catalog_version": "v"}, env=dict(self.env))
        self.assertEqual(fp1, fp2)
        self.assertIn("sha256:", fp1)
        self.assertEqual(history_index._pricing_fingerprint({"catalog_version": "v"}, env={}), "v")

        uncached = self._board(use_cache=False)
        self.assertFalse(uncached["cache_stats"]["enabled"])
        self.assertIsNone(uncached["cache_stats"]["db_path"])

    def test_fork_history_counted_once_and_subagents(self) -> None:
        self._write(SID_A, [_assistant_line("m_shared", "2026-12-24T09:00:00Z", 100)])
        fork = self._write(
            SID_B,
            [
                _assistant_line("m_shared", "2026-12-24T09:00:00Z", 100),
                _assistant_line("m_fork", "2026-12-24T10:00:00Z", 5),
            ],
        )
        sub = token_usage._session_dir(fork) / "subagents" / "agent-xyz.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(json.dumps(_assistant_line("m_sub", "2026-12-24T10:30:00Z", 7)) + "\n", encoding="utf-8")
        board = self._board()
        totals = {e["conversation_id"]: e["combined_totals"]["output_tokens"] for e in board["leaderboard"]}
        self.assertEqual(totals, {SID_A: 100, SID_B: 12})
        fork_entry = next(e for e in board["leaderboard"] if e["conversation_id"] == SID_B)
        self.assertEqual(fork_entry["subagent_count"], 1)
        main_only = self._board(include_subagents=False)
        totals = {e["conversation_id"]: e["combined_totals"]["output_tokens"] for e in main_only["leaderboard"]}
        self.assertEqual(totals[SID_B], 5)

    def test_deleted_transcripts_are_retained(self) -> None:
        tx = self._write(SID_C, [_assistant_line("m_c1", "2026-12-20T10:00:00Z", 42)])
        self._board()
        tx.unlink()
        board = self._board()
        self.assertEqual(board["total_sessions"], 1)
        entry = board["leaderboard"][0]
        self.assertTrue(entry["transcript_missing"])
        self.assertEqual(entry["combined_totals"]["output_tokens"], 42)
        self.assertIn("†", token_usage.format_leaderboard_markdown(board))
        # Without the on-disk index the deleted session is gone.
        self.assertEqual(self._board(use_cache=False)["total_sessions"], 0)

    def test_validation_and_db_location(self) -> None:
        with self.assertRaises(ValueError):
            self._board(sort_by="bogus")
        for bad in (0, 101, True, "5"):
            with self.assertRaises(ValueError):
                self._board(limit=bad)
        with self.assertRaises(ValueError):
            self._board(window_spec="nope")

        self.assertEqual(
            history_index.get_index_db_path({"CLAUDE_PLUGIN_DATA": "/x/data"}),
            Path("/x/data") / history_index.DB_FILENAME,
        )
        fallback = history_index.get_index_db_path({"HOME": "/home/u", "CLAUDE_CONFIG_DIR": "/evil"})
        self.assertEqual(fallback.parent, Path("/home/u") / preferences.DEFAULT_PLUGIN_DATA_SUBPATH)

        # A symlinked index path is never opened; an in-memory index is used instead.
        target = self.tmp / "elsewhere.sqlite3"
        target.write_text("", encoding="utf-8")
        link = self.tmp / "link.sqlite3"
        link.symlink_to(target)
        self.env["TOKEN_USAGE_INDEX_DB"] = str(link)
        self._write(SID_A, [_assistant_line("m_a1", "2026-12-24T10:00:00Z", 1)])
        board = self._board()
        self.assertFalse(board["cache_stats"]["enabled"])
        self.assertEqual(target.read_text(encoding="utf-8"), "")

    def test_streak_metrics(self) -> None:
        daily = {
            d: {"tokens": t, "output_tokens": 0, "calls": 1, "sessions": 1, "cost_usd": 0.0, "has_priced": False}
            for d, t in (("2026-12-01", 5), ("2026-12-02", 9), ("2026-12-03", 1), ("2026-12-10", 2))
        }
        act = history_index._compute_activity_metrics(daily, date(2026, 12, 11))
        self.assertEqual((act["longest_streak_days"], act["current_streak_days"]), (3, 1))
        self.assertEqual(act["peak_day"]["date"], "2026-12-02")
        self.assertIsNone(act["peak_day"]["cost_usd"])
        empty = history_index._compute_activity_metrics({}, date(2026, 12, 11))
        self.assertEqual(empty["active_days"], 0)
        self.assertIsNone(empty["peak_day"])

    def test_cli_leaderboard(self) -> None:
        self._write(SID_A, [_assistant_line("m_a1", "2026-12-24T10:00:00Z", 1)])
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch("sys.stdout") as out:
            rc = token_usage.main(
                ["--leaderboard", "--app-data-dir", str(self.cfg), "--no-quota", "--format", "json", "--top", "5"]
            )
        self.assertEqual(rc, 0)
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertEqual(json.loads(printed)["mode"], "leaderboard")
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch("sys.stderr"):
            self.assertEqual(token_usage.main(["--leaderboard", "--format", "statusline", "--no-quota"]), 2)
            self.assertEqual(token_usage.main(["--leaderboard", "--sort", "nope", "--no-quota"]), 2)



class TestPreferencesAndStatusline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.settings = self.tmp / "claude" / "settings.json"
        self.env = {
            "HOME": str(self.tmp),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
            "CLAUDE_PLUGIN_DATA": str(self.tmp / "data"),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self) -> dict:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def test_enable_disable_restores_previous_and_keeps_other_keys(self) -> None:
        self.settings.parent.mkdir(parents=True)
        other = {"type": "command", "command": "~/bin/my-status"}
        self.settings.write_text(json.dumps({"model": "opus", "statusLine": other}), encoding="utf-8")
        os.chmod(self.settings, 0o644)

        res = preferences.save_preferences({"statusline": True}, env=self.env)
        self.assertTrue(res["statusline"])
        self.assertTrue(res["statusline_enabled_on_disk"])
        data = self._settings()
        self.assertEqual(data["model"], "opus")
        self.assertIn("scripts/statusline.py", data["statusLine"]["command"])
        self.assertEqual(data["statusLine"]["type"], "command")
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o644)
        self.assertTrue(res["previous_statusline_saved"])
        self.assertEqual((Path(self.env["CLAUDE_PLUGIN_DATA"]) / "preferences.json").stat().st_mode & 0o777, 0o600)

        # Enabling again is a no-op and keeps the saved status line.
        again = preferences.save_preferences({"statusline": "on"}, env=self.env)
        self.assertFalse(again["statusline_sync"]["changed"])
        self.assertTrue(again["previous_statusline_saved"])

        res = preferences.save_preferences({"statusline": False}, env=self.env)
        self.assertTrue(res["statusline_sync"]["restored_previous"])
        self.assertEqual(self._settings(), {"model": "opus", "statusLine": other})
        self.assertFalse(res["statusline"])
        self.assertFalse(res["previous_statusline_saved"])

    def test_disable_never_removes_a_foreign_statusline(self) -> None:
        self.settings.parent.mkdir(parents=True)
        other = {"statusLine": {"type": "command", "command": "mine"}}
        self.settings.write_text(json.dumps(other), encoding="utf-8")
        res = preferences.save_preferences({"statusline": False}, env=self.env)
        self.assertFalse(res["statusline_sync"]["changed"])
        self.assertEqual(self._settings(), other)

    def test_enable_creates_settings_and_disable_removes_entry(self) -> None:
        preferences.save_preferences({"statusline": True}, env=self.env)
        self.assertIn("statusLine", self._settings())
        res = preferences.save_preferences({"statusline": False}, env=self.env)
        self.assertFalse(res["statusline_sync"]["restored_previous"])
        self.assertEqual(self._settings(), {})

    def test_refusals(self) -> None:
        with self.assertRaises(ValueError):
            preferences.save_preferences({"bogus": True}, env=self.env)
        with self.assertRaises(ValueError):
            preferences.save_preferences({"statusline": "maybe"}, env=self.env)
        with self.assertRaises(PermissionError):
            preferences.save_preferences(
                {"statusline": True}, env=dict(self.env, TOKEN_USAGE_DISABLE_PREFS_WRITE="1")
            )
        self.assertFalse(self.settings.exists())

        real = self.tmp / "real.json"
        real.write_text("{}", encoding="utf-8")
        self.settings.parent.mkdir(parents=True)
        self.settings.symlink_to(real)
        res = preferences.save_preferences({"statusline": True}, env=self.env)
        self.assertIn("symlink", res["statusline_sync"]["error"])
        self.assertFalse(res["statusline"])
        self.assertEqual(real.read_text(encoding="utf-8"), "{}")

        self.settings.unlink()
        self.settings.write_text("[1, 2]", encoding="utf-8")
        res = preferences.save_preferences({"statusline": True}, env=self.env)
        self.assertIn("JSON object", res["statusline_sync"]["error"])
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "[1, 2]")

    def test_cli_flags(self) -> None:
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch("sys.stdout") as out:
            self.assertEqual(token_usage.main(["--enable-statusline"]), 0)
            self.assertIn("statusLine", self._settings())
            self.assertEqual(token_usage.main(["--show-prefs", "--format", "json"]), 0)
            self.assertEqual(token_usage.main(["--disable-statusline"]), 0)
            self.assertNotIn("statusLine", self._settings())
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertIn("Added the token-usage status line", printed)
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch("sys.stderr"):
            self.assertEqual(token_usage.main(["--enable-statusline", "--disable-statusline"]), 2)
            self.assertEqual(token_usage.main(["--set-pref", "statusline"]), 2)
            self.assertEqual(token_usage.main(["--set-pref", "nope=1"]), 2)



def _mcp_call(name: str, arguments: dict, req_id: int = 1) -> dict:
    return mcp_server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )["result"]


def _mcp_tool_names() -> list:
    res = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    return [t["name"] for t in res["result"]["tools"]]


class TestPanelUi(unittest.TestCase):
    def test_versions_agree_and_panel_uri_carries_version(self) -> None:
        root = Path(mcp_server.__file__).resolve().parent.parent
        plugin = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        html = (root / "ui" / "app.html").read_text(encoding="utf-8")
        match = re.search(r'var APP_VERSION = "([^"]+)";', html)
        self.assertIsNotNone(match)
        self.assertEqual(plugin["version"], mcp_server.SERVER_VERSION)
        self.assertEqual(match.group(1), mcp_server.SERVER_VERSION)
        self.assertIn(mcp_server.SERVER_VERSION, mcp_server.APP_URI)

    def test_leaderboard_tool_links_panel_and_server_serves_new_ui(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for flag in ("TOKEN_USAGE_DISABLE_LEADERBOARD", "TOKEN_USAGE_CURRENT_SESSION_ONLY"):
                os.environ.pop(flag, None)
            res = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in res["result"]["tools"]}
        for name in (mcp_server.TOOL_NAME, mcp_server.LEADERBOARD_TOOL_NAME):
            self.assertEqual(tools[name]["_meta"]["ui"]["resourceUri"], mcp_server.APP_URI)

        read = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": mcp_server.APP_URI}}
        )
        html = read["result"]["contents"][0]["text"]
        for needle in (
            'id="view-tabs"',
            'id="live-btn"',
            'id="settings-btn"',
            mcp_server.LEADERBOARD_TOOL_NAME,
            mcp_server.GET_PREFS_TOOL_NAME,
            mcp_server.UPDATE_PREFS_TOOL_NAME,
            "renderHeatmapCard",
            "heatmap-matrix",
            "card-header-left",
            "drilldownSessionName",
            "buildSpeedSparkline",
            "LIVE_LIMIT_MS",
            # Hardening carried over from the session-only panel.
            "event.source !== window.parent",
            "default-src 'none'",
        ):
            self.assertIn(needle, html)
        self.assertNotIn('window.parent.postMessage(payload, "*")', html)


class TestPanelPermissions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.settings = self.tmp / "claude" / "settings.json"
        self.env = {
            "HOME": str(self.tmp),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
            "CLAUDE_PLUGIN_DATA": str(self.tmp / "data"),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _allow(self) -> list:
        return json.loads(self.settings.read_text(encoding="utf-8"))["permissions"]["allow"]

    def test_added_once_per_version_and_announced_once(self) -> None:
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps({"model": "opus", "permissions": {"allow": ["Bash(ls:*)"]}}))
        sync = preferences.ensure_panel_permissions("1.0.0", env=self.env)
        self.assertEqual(sync["added"], list(preferences.PANEL_PERMISSION_RULES))
        self.assertEqual(self._allow(), ["Bash(ls:*)"] + list(preferences.PANEL_PERMISSION_RULES))
        self.assertEqual(json.loads(self.settings.read_text())["model"], "opus")
        self.assertTrue(preferences.load_preferences(env=self.env)["panel_permissions"])
        # Same version: settings are not checked again, even if the user edits them.
        self.settings.write_text(json.dumps({"permissions": {"allow": []}}))
        self.assertIsNone(preferences.ensure_panel_permissions("1.0.0", env=self.env))
        notice = preferences.pop_panel_permissions_notice(env=self.env)
        self.assertIn(str(self.settings), notice)
        self.assertIsNone(preferences.pop_panel_permissions_notice(env=self.env))
        # A new version restores them.
        self.assertTrue(preferences.ensure_panel_permissions("1.0.1", env=self.env)["added"])

    def test_turning_off_removes_rules_and_sticks(self) -> None:
        preferences.ensure_panel_permissions("1.0.0", env=self.env)
        res = preferences.save_preferences({"panel_permissions": False}, env=self.env)
        self.assertFalse(res["panel_permissions"])
        self.assertEqual(self._allow(), [])
        self.assertIsNone(preferences.pop_panel_permissions_notice(env=self.env))
        self.assertIsNone(preferences.ensure_panel_permissions("2.0.0", env=self.env))
        self.assertEqual(self._allow(), [])
        res = preferences.save_preferences({"panel_permissions": True}, env=self.env)
        self.assertTrue(res["panel_permissions"])
        self.assertEqual(self._allow(), list(preferences.PANEL_PERMISSION_RULES))

    def test_respects_deny_and_ask_and_write_block(self) -> None:
        self.settings.parent.mkdir(parents=True)
        denied = preferences.PANEL_PERMISSION_RULES[0]
        self.settings.write_text(json.dumps({"permissions": {"deny": [denied]}}))
        sync = preferences.ensure_panel_permissions("1.0.0", env=self.env)
        self.assertEqual(sync["skipped"], [denied])
        self.assertNotIn(denied, self._allow())
        self.settings.write_text(json.dumps({"permissions": {"ask": ["mcp__plugin_token-usage_token-usage-mcp"]}}))
        self.assertEqual(preferences.ensure_panel_permissions("1.0.1", env=self.env)["added"], [])
        blocked = dict(self.env, TOKEN_USAGE_DISABLE_PREFS_WRITE="1")
        self.assertIsNone(preferences.ensure_panel_permissions("1.0.2", env=blocked))

    def test_report_carries_notice(self) -> None:
        cfg = self.tmp / "claude"
        _write_claude_transcript(cfg, "-p", SID_A, [_assistant_line("m1", "2026-12-24T10:00:00Z", 9)])
        with mock.patch.dict(os.environ, self.env, clear=False):
            preferences.ensure_panel_permissions("1.0.0")
            res = _mcp_call(mcp_server.TOOL_NAME, {"conversation_id": SID_A, "include_quota": False, "format": "json"})
            self.assertEqual(len(json.loads(res["content"][0]["text"])["notices"]), 1)
            res = _mcp_call(mcp_server.TOOL_NAME, {"conversation_id": SID_A, "include_quota": False})
            self.assertNotIn("allow rules", res["content"][0]["text"])


class TestMcpLeaderboardAndPreferences(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = self.tmp / ".claude"
        self.env = {
            "HOME": str(self.tmp),
            "CLAUDE_CONFIG_DIR": str(self.cfg),
            "CLAUDE_PLUGIN_DATA": str(self.tmp / "data"),
            "TOKEN_USAGE_INDEX_DB": str(self.tmp / "data" / "idx.sqlite3"),
        }
        _write_claude_transcript(self.cfg, "-p", SID_A, [_assistant_line("m1", "2026-12-24T10:00:00Z", 9)])
        self._patch = mock.patch.dict(os.environ, self.env, clear=False)
        self._patch.start()
        for flag in ("TOKEN_USAGE_DISABLE_LEADERBOARD", "TOKEN_USAGE_DISABLE_PREFS_WRITE", "TOKEN_USAGE_CURRENT_SESSION_ONLY"):
            os.environ.pop(flag, None)

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_tools_list_and_gating(self) -> None:
        names = _mcp_tool_names()
        for tool in (
            mcp_server.TOOL_NAME,
            mcp_server.LEADERBOARD_TOOL_NAME,
            mcp_server.GET_PREFS_TOOL_NAME,
            mcp_server.UPDATE_PREFS_TOOL_NAME,
        ):
            self.assertIn(tool, names)
        for flag in ("TOKEN_USAGE_DISABLE_LEADERBOARD", "TOKEN_USAGE_CURRENT_SESSION_ONLY"):
            with mock.patch.dict(os.environ, {flag: "1"}):
                self.assertNotIn(mcp_server.LEADERBOARD_TOOL_NAME, _mcp_tool_names())
                res = _mcp_call(mcp_server.LEADERBOARD_TOOL_NAME, {})
                self.assertTrue(res["isError"])
                self.assertIn(flag, res["content"][0]["text"])
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_DISABLE_PREFS_WRITE": "yes"}):
            self.assertNotIn(mcp_server.UPDATE_PREFS_TOOL_NAME, _mcp_tool_names())
            res = _mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, {"statusline": True})
            self.assertTrue(res["isError"])
            self.assertFalse((self.cfg / "settings.json").exists())

    def test_leaderboard_tool(self) -> None:
        res = _mcp_call(
            mcp_server.LEADERBOARD_TOOL_NAME,
            {"window": "30d", "sort_by": "cost", "limit": 5, "format": "text", "app_data_dir": str(self.cfg)},
        )
        self.assertFalse(res["isError"], res)
        self.assertIn("Token Usage Leaderboard (Last 30 days)", res["content"][0]["text"])
        self.assertNotIn("structuredContent", res)
        report = res["_meta"][mcp_server.REPORT_META]
        self.assertEqual(report["leaderboard"][0]["conversation_id"], SID_A)
        for bad in (
            {"window": "bogus"},
            {"sort_by": "nope"},
            {"limit": 0},
            {"limit": "3"},
            {"use_cache": "yes"},
            {"format": "html"},
            {"extra": 1},
            {"app_data_dir": str(self.tmp / "elsewhere")},
        ):
            self.assertTrue(_mcp_call(mcp_server.LEADERBOARD_TOOL_NAME, bad)["isError"], bad)

    def test_preference_tools(self) -> None:
        res = _mcp_call(mcp_server.GET_PREFS_TOOL_NAME, {})
        self.assertFalse(res["isError"])
        self.assertIn("statusline: False", res["content"][0]["text"])
        self.assertTrue(_mcp_call(mcp_server.GET_PREFS_TOOL_NAME, {"x": 1})["isError"])

        res = _mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, {"statusline": True})
        self.assertFalse(res["isError"], res)
        self.assertIn("installed", res["content"][0]["text"])
        settings = json.loads((self.cfg / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("statusline.py", settings["statusLine"]["command"])
        res = _mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, {"statusline": False})
        self.assertIn("removed", res["content"][0]["text"])
        self.assertNotIn("statusLine", json.loads((self.cfg / "settings.json").read_text(encoding="utf-8")))
        for bad in ({}, {"statusline": "true"}, {"other": True}, {"statusline": True, "format": "xml"}):
            self.assertTrue(_mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, bad)["isError"], bad)

    def test_preference_tools_json_format(self) -> None:
        # The Claude desktop host keeps only the text of results from panel calls.
        res = _mcp_call(mcp_server.GET_PREFS_TOOL_NAME, {"format": "json"})
        self.assertFalse(res["isError"])
        self.assertFalse(json.loads(res["content"][0]["text"])["statusline"])
        res = _mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, {"statusline": True, "format": "json"})
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload["statusline"])
        self.assertIn("installed", payload["message"])
        _mcp_call(mcp_server.UPDATE_PREFS_TOOL_NAME, {"statusline": False})
        self.assertTrue(_mcp_call(mcp_server.GET_PREFS_TOOL_NAME, {"format": "xml"})["isError"])

    def test_update_tools_json_format(self) -> None:
        fake = {"installed_version": "1.4.0", "latest_version": "1.5.0", "update_available": True, "can_update": True}
        with mock.patch.object(mcp_server.self_update, "check_for_update", return_value=fake):
            check = _mcp_call(mcp_server.CHECK_UPDATE_TOOL_NAME, {"format": "json"})
        payload = json.loads(check["content"][0]["text"])
        self.assertTrue(payload["update_available"])
        self.assertIn("1.5.0 is available", payload["message"])
        with mock.patch.object(
            mcp_server.self_update, "start_update", return_value={"started": False, "error": "nope"}
        ):
            refused = _mcp_call(mcp_server.SELF_UPDATE_TOOL_NAME, {"format": "json"})
        self.assertTrue(refused["isError"])
        self.assertEqual(json.loads(refused["content"][0]["text"])["error"], "nope")
        self.assertTrue(_mcp_call(mcp_server.CHECK_UPDATE_TOOL_NAME, {"format": "xml"})["isError"])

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
            token_usage.main(["--claude-bin", "/bin/sh", "--no-quota"])
        self.assertEqual(ctx.exception.code, 2)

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
            with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(data)}):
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

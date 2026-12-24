#!/usr/bin/env python3
"""Security and portability regression tests for claude-plugins/token-usage."""

from __future__ import annotations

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

import mcp_server  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()

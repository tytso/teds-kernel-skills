#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for scripts/cost_attribution.py (shared by every plugin variant)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cost_attribution as ca  # noqa: E402

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
# $/token: input 3e-6, cache write 3.75e-6, cache read 0.3e-6, output 15e-6.
RATES = {"input": 3e-6, "write": 3.75e-6, "read": 0.3e-6, "output": 15e-6}


def row(
    seconds: float,
    *,
    inp: int = 10,
    read: int = 0,
    write: int = 0,
    out: int = 100,
    model: str = "m",
    emitted: Optional[List[Dict[str, Any]]] = None,
    fed: Optional[List[Dict[str, Any]]] = None,
    turn: Optional[int] = 1,
    agent: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    costs = {
        "input_cost_usd": inp * RATES["input"],
        "cache_write_cost_usd": write * RATES["write"],
        "cache_read_cost_usd": read * RATES["read"],
        "output_cost_usd": out * RATES["output"],
    }
    costs["cost_usd"] = sum(costs.values())
    r = {
        "when": T0 + timedelta(seconds=seconds),
        "model": model,
        "agent": agent,
        "input_tokens": inp,
        "cache_read_tokens": read,
        "cache_creation_tokens": write,
        "output_tokens": out,
        "thinking_tokens": 0,
        "emitted": emitted or [],
        "fed": fed or [],
        "turn": turn,
        **costs,
    }
    r.update(extra)
    return r


def steady(n: int, start: float = 0.0, prefix: int = 20_000, step: float = 10.0) -> List[Dict[str, Any]]:
    """n ordinary calls with a warm cache."""
    return [row(start + i * step, read=prefix + i * 200, write=200, out=200) for i in range(n)]


def bucket(bd: Dict[str, Any], name: str) -> Dict[str, Any]:
    for b in bd["buckets"]:
        if b["name"] == name:
            return b
    raise AssertionError(f"no bucket {name!r} in {[b['name'] for b in bd['buckets']]}")


class TestAttribution(unittest.TestCase):
    def test_buckets_add_up_to_total(self) -> None:
        rows = [
            row(0, write=5000, out=300, fed=[{"kind": "prompt", "chars": 400}],
                emitted=[{"id": "a", "name": "Read", "hint": "x.py"}]),
            row(5, read=5000, write=8000, out=200, fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 30_000}],
                emitted=[{"id": "b", "name": "Bash", "hint": "pytest"}, {"id": "c", "name": "Grep"}]),
            row(9, read=13000, write=2000, out=500,
                fed=[{"kind": "tool_result", "tool_use_id": "b", "chars": 4000},
                     {"kind": "tool_result", "tool_use_id": "c", "chars": 2000}]),
        ]
        bd = ca.build_breakdown(rows, cache_ttl_seconds=300)
        total = sum(r["cost_usd"] for r in rows)
        self.assertAlmostEqual(bd["total_cost_usd"], total, places=6)
        self.assertAlmostEqual(sum(b["cost_usd"] for b in bd["buckets"]), total, places=5)
        self.assertAlmostEqual(bd["attributed_cost_usd"], total, places=5)
        self.assertEqual(bucket(bd, "Read")["calls"], 1)
        self.assertEqual(bucket(bd, "Bash")["calls"], 1)

    def test_fresh_input_split_by_characters(self) -> None:
        rows = [
            row(0, write=4000, out=0, emitted=[{"id": "a", "name": "Read"}, {"id": "b", "name": "Grep"}]),
            row(1, read=4000, write=1000, out=0,
                fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 3000},
                     {"kind": "tool_result", "tool_use_id": "b", "chars": 1000}]),
        ]
        bd = ca.build_breakdown(rows)
        read, grep = bucket(bd, "Read"), bucket(bd, "Grep")
        self.assertEqual(read["result_tokens"], 750)
        self.assertEqual(grep["result_tokens"], 250)
        self.assertAlmostEqual(read["fresh_cost_usd"], 3 * grep["fresh_cost_usd"], places=5)

    def test_estimates_scaled_down_to_measured_tokens(self) -> None:
        rows = [
            row(0, write=4000, out=0, emitted=[{"id": "a", "name": "Read"}]),
            row(1, read=4000, write=100, inp=0, out=0, fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 4000}]),
        ]
        bd = ca.build_breakdown(rows)
        self.assertEqual(bucket(bd, "Read")["result_tokens"], 100)

    def test_carry_reads_follow_large_result(self) -> None:
        rows = [row(0, write=2000, out=0, emitted=[{"id": "a", "name": "Read"}])]
        rows.append(row(1, read=2000, write=40_000, out=0, fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 160_000}]))
        rows += [row(2 + i, read=42_000, write=100, out=50) for i in range(5)]
        bd = ca.build_breakdown(rows)
        read = bucket(bd, "Read")
        self.assertGreater(read["carry_cost_usd"], bucket(bd, ca.SYSTEM)["carry_cost_usd"])

    def test_compaction_clears_ledger(self) -> None:
        rows = [row(0, write=2000, out=0, emitted=[{"id": "a", "name": "Read"}]),
                row(1, read=2000, write=40_000, out=0, fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 160_000}]),
                row(2, read=42_000, out=2000, kind="compaction")]
        before = ca.build_breakdown(rows)
        rows += [row(3 + i, read=3000, write=100, out=50, reset_context=(i == 0)) for i in range(4)]
        after = ca.build_breakdown(rows)
        self.assertAlmostEqual(bucket(before, "Read")["carry_cost_usd"], bucket(after, "Read")["carry_cost_usd"], places=9)
        self.assertGreater(bucket(after, ca.COMPACTION)["cost_usd"], 0)

    def test_reset_context_does_not_carry_prev_output(self) -> None:
        rows = [
            row(0, write=2000, out=5000, emitted=[{"id": "a", "name": "Write"}]),
            row(1, read=0, write=10_000, out=50, reset_context=True),
            row(2, read=10_000, write=100, out=50),
        ]
        bd = ca.build_breakdown(rows)
        write = bucket(bd, "Write")
        self.assertEqual(write["fresh_cost_usd"], 0.0)
        self.assertEqual(write["carry_cost_usd"], 0.0)

    def test_output_split_across_called_tools(self) -> None:
        rows = [row(0, out=1000, emitted=[{"id": "a", "name": "Edit"}, {"id": "b", "name": "Write"}])]
        bd = ca.build_breakdown(rows)
        self.assertAlmostEqual(bucket(bd, "Edit")["output_cost_usd"], bucket(bd, "Write")["output_cost_usd"])
        rows = [row(0, out=1000)]
        self.assertGreater(bucket(ca.build_breakdown(rows), ca.OUTPUT)["output_cost_usd"], 0)

    def test_unpriced_rows_are_counted_but_cost_nothing(self) -> None:
        r = row(0, write=1000)
        for k in ("input_cost_usd", "cache_write_cost_usd", "cache_read_cost_usd", "output_cost_usd", "cost_usd"):
            r[k] = None
        bd = ca.build_breakdown([r])
        self.assertEqual(bd["unpriced_calls"], 1)
        self.assertEqual(bd["total_cost_usd"], 0)


class TestSpikes(unittest.TestCase):
    def test_cache_expired_after_idle_gap(self) -> None:
        rows = steady(6)
        rows[-1]["turn_end"] = T0 + timedelta(seconds=60)
        rows.append(
            row(
                60 + 430,
                read=0,
                write=21_400,
                out=200,
                turn_start=T0 + timedelta(seconds=60 + 420),
                turn_end=T0 + timedelta(seconds=60 + 430),
            )
        )
        bd = ca.build_breakdown(rows, cache_ttl_seconds=300)
        self.assertEqual(len(bd["spikes"]), 1)
        spike = bd["spikes"][0]
        self.assertEqual(spike["kind"], "cache_expired")
        self.assertIn("Likely cache expiry: idle 7m > 5m TTL", spike["cause"])
        self.assertEqual(spike["gap_seconds"], 420.0)
        self.assertFalse(spike["gap_is_upper_bound"])
        self.assertGreater(bucket(bd, ca.REBUILD)["cost_usd"], 0)

    def test_long_generation_is_not_cache_expiry(self) -> None:
        rows = steady(6)
        rows[-1]["turn_end"] = T0 + timedelta(seconds=60)
        # Request started 0s after prev ended, but generation took 420s (> 300s TTL).
        rows.append(
            row(
                60 + 420,
                read=0,
                write=21_400,
                out=200,
                turn_start=T0 + timedelta(seconds=60),
                turn_end=T0 + timedelta(seconds=60 + 420),
            )
        )
        spike = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike["kind"], "cache_miss")
        self.assertEqual(spike["gap_seconds"], 0.0)
        self.assertIn("possible prefix change", spike["cause"])

    def test_response_only_rows_never_fabricate_idle_gap(self) -> None:
        rows = steady(6)
        # No turn_start / turn_end: response-only rows must yield gap_seconds=None.
        rows.append(row(60 + 600, read=0, write=21_400, out=200))
        spike = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike["kind"], "cache_miss")
        self.assertIsNone(spike["gap_seconds"])

    def test_ttl_boundary_and_one_hour_ttl_from_row(self) -> None:
        rows = steady(6)
        rows[-1]["turn_end"] = T0 + timedelta(seconds=60)
        # Exact TTL boundary (300s == 300s) is NOT expired.
        rows.append(
            row(
                60 + 305,
                read=0,
                write=21_400,
                out=200,
                turn_start=T0 + timedelta(seconds=60 + 300),
                turn_end=T0 + timedelta(seconds=60 + 305),
            )
        )
        spike_eq = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike_eq["kind"], "cache_miss")
        self.assertEqual(spike_eq["gap_seconds"], 300.0)

        # Previous-row 1-hour TTL overrides 5-min default.
        rows = steady(6)
        rows[-1]["cache_ttl_seconds"] = 3600
        rows[-1]["turn_end"] = T0 + timedelta(seconds=60)
        rows.append(
            row(
                60 + 430,
                read=0,
                write=21_400,
                out=200,
                turn_start=T0 + timedelta(seconds=60 + 420),
                turn_end=T0 + timedelta(seconds=60 + 430),
            )
        )
        spike = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike["kind"], "cache_miss")
        self.assertIn("possible prefix change", spike["cause"])

    def test_no_ttl_reports_idle_minutes_and_unknown_ttl(self) -> None:
        rows = steady(6)
        rows[-1]["turn_end"] = T0 + timedelta(seconds=60)
        rows.append(
            row(
                60 + 610,
                inp=21_400,
                read=0,
                out=200,
                turn_start=T0 + timedelta(seconds=60 + 600),
                turn_end=T0 + timedelta(seconds=60 + 610),
            )
        )
        spike = ca.build_breakdown(rows, cache_ttl_seconds=None)["spikes"][0]
        self.assertEqual(spike["kind"], "cache_miss")
        self.assertIn("Cache miss after 10m idle (possible expiry; cache TTL unknown)", spike["cause"])
        self.assertEqual(spike["gap_seconds"], 600.0)

    def test_upper_bound_token_scaled_allowance(self) -> None:
        # Large output (10,000 tokens -> 400s allowance) prevents false expiry on 500s upper bound (<= 300 + 400).
        rows = steady(6)
        rows.append(
            row(
                60 + 500,
                read=0,
                write=21_400,
                out=200,
                gap_is_upper_bound=True,
                idle_gap_upper_bound_seconds=500.0,
                allowance_output_tokens=10_000,
            )
        )
        spike_safe = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike_safe["kind"], "cache_miss")
        self.assertTrue(spike_safe["gap_is_upper_bound"])

        # Same 500s upper bound with small output (allowance 120s -> threshold 420s) DOES classify as possible expiry.
        rows[-1]["allowance_output_tokens"] = 500
        spike_exp = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike_exp["kind"], "cache_expired")
        self.assertIn("Possible cache expiry: up to 8m idle", spike_exp["cause"])
        self.assertTrue(spike_exp["gap_is_upper_bound"])

    def test_overlapping_invalid_background_and_timezone_timing(self) -> None:
        # Overlapping/negative gap -> gap_seconds is None.
        rows = steady(6)
        rows[-1]["turn_end"] = T0 + timedelta(seconds=100)
        rows.append(
            row(
                110,
                read=0,
                write=21_400,
                out=200,
                turn_start=T0 + timedelta(seconds=90),
                turn_end=T0 + timedelta(seconds=110),
            )
        )
        spike_neg = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertIsNone(spike_neg["gap_seconds"])

        # Background spike always has gap_seconds=None.
        rows_bg = steady(6)
        rows_bg[-1]["turn_end"] = T0 + timedelta(seconds=60)
        rows_bg.append(
            row(
                60 + 600,
                inp=21_400,
                read=0,
                out=200,
                kind="background",
                turn_start=T0 + timedelta(seconds=60 + 500),
                turn_end=T0 + timedelta(seconds=60 + 600),
            )
        )
        spike_bg = ca.build_breakdown(rows_bg, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike_bg["kind"], "background")
        self.assertIsNone(spike_bg["gap_seconds"])

        # Different timezone offsets compute the exact UTC difference.
        rows_tz = steady(6)
        rows_tz[-1]["turn_end"] = "2026-12-01T12:01:00Z"
        rows_tz.append(
            row(
                60 + 430,
                read=0,
                write=21_400,
                out=200,
                turn_start="2026-12-01T14:08:00+02:00",  # 12:08:00Z -> 420s after 12:01:00Z
                turn_end="2026-12-01T14:08:10+02:00",
            )
        )
        spike_tz = ca.build_breakdown(rows_tz, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike_tz["kind"], "cache_expired")
        self.assertEqual(spike_tz["gap_seconds"], 420.0)

    def test_model_switch(self) -> None:
        rows = steady(6)
        rows.append(row(70, read=0, write=21_400, out=200, model="other"))
        spike = ca.build_breakdown(rows, cache_ttl_seconds=300)["spikes"][0]
        self.assertEqual(spike["kind"], "model_switch")
        self.assertIn("from m", spike["cause"])

    def test_large_tool_result(self) -> None:
        rows = steady(5)
        rows.append(row(55, read=21_000, write=200, out=50, emitted=[{"id": "r", "name": "Read", "hint": "big.py"}]))
        rows.append(row(60, read=21_250, write=45_000, out=200, fed=[{"kind": "tool_result", "tool_use_id": "r", "chars": 180_000}]))
        # Default safe projection omits tool hints from spike cause and hint field.
        safe_spike = ca.build_breakdown(rows)["spikes"][0]
        self.assertEqual(safe_spike["kind"], "large_result")
        self.assertIn("Read ~45.0k tokens", safe_spike["cause"])
        self.assertNotIn("big.py", safe_spike["cause"])
        self.assertIsNone(safe_spike["hint"])
        # Opt-in include_hints=True includes safe hints.
        detailed_spike = ca.build_breakdown(rows, include_hints=True)["spikes"][0]
        self.assertIn("Read big.py ~45.0k tokens", detailed_spike["cause"])
        self.assertEqual(detailed_spike["hint"], "big.py")

    def test_long_output(self) -> None:
        rows = steady(6)
        rows.append(row(70, read=21_400, write=200, out=8000, emitted=[{"id": "w", "name": "Write", "hint": "new.py"}]))
        safe_spike = ca.build_breakdown(rows)["spikes"][0]
        self.assertEqual(safe_spike["kind"], "large_output")
        self.assertIn("8.0k output tokens", safe_spike["cause"])
        self.assertIn("calling Write", safe_spike["cause"])
        self.assertNotIn("new.py", safe_spike["cause"])
        detailed_spike = ca.build_breakdown(rows, include_hints=True)["spikes"][0]
        self.assertIn("Write new.py", detailed_spike["cause"])

    def test_large_input_omits_hints_by_default(self) -> None:
        rows = steady(5)
        rows.append(row(55, read=21_000, write=200, out=50, emitted=[{"id": "a", "name": "Read", "hint": "secret.py"}]))
        rows.append(row(60, read=21_250, write=25_000, out=200, fed=[
            {"kind": "tool_result", "tool_use_id": "a", "chars": 20_000},
            {"kind": "user_prompt", "chars": 40_000},
        ]))
        safe_spike = ca.build_breakdown(rows)["spikes"][0]
        self.assertEqual(safe_spike["kind"], "large_input")
        self.assertNotIn("secret.py", safe_spike["cause"])
        self.assertIsNone(safe_spike["hint"])

    def test_baseline_needs_history_and_floor(self) -> None:
        rows = [row(0, write=20_000), row(1, write=500)]
        self.assertEqual(ca.build_breakdown(rows)["spikes"], [])
        tiny = [row(i, out=10) for i in range(5)] + [row(6, out=60)]
        self.assertEqual(ca.build_breakdown(tiny)["spikes"], [])

    def test_spikes_ranked_and_limited(self) -> None:
        rows = steady(6)
        rows.append(row(70, read=21_400, write=200, out=4000))
        rows += steady(3, start=80)
        rows.append(row(120, read=21_400, write=200, out=9000))
        bd = ca.build_breakdown(rows, top_spikes=1)
        self.assertEqual(len(bd["spikes"]), 1)
        self.assertEqual(bd["spike_candidates"], 2)
        self.assertIn("9.0k", bd["spikes"][0]["cause"])

    def test_subagent_baseline_is_separate(self) -> None:
        rows = steady(6)
        rows += [row(100 + i, read=1000, write=50, out=20, agent="sub", turn=None) for i in range(4)]
        rows.append(row(110, read=1000, write=21_000, out=200, agent="sub", turn=None, agent_label="helper"))
        bd = ca.build_breakdown(rows)
        self.assertEqual(len(bd["spikes"]), 1)
        self.assertEqual(bd["spikes"][0]["agent"], "sub")
        self.assertIn("(subagent: helper)", "\n".join(ca.format_markdown(bd)))
        self.assertEqual(bd["spikes"][0]["kind"], "large_input")


class TestTurns(unittest.TestCase):
    def test_turn_grouping_and_subagent_assignment(self) -> None:
        rows = [
            row(0, write=2000, turn=1, prompt_preview="first", emitted=[{"id": "a", "name": "Agent"}]),
            row(5, write=500, agent="s1", turn=None),
            row(6, write=500, agent="s1", turn=None),
            row(10, read=2000, write=200, turn=1, fed=[{"kind": "tool_result", "tool_use_id": "a", "chars": 800}]),
            row(100, read=2200, write=300, out=3000, turn=2, prompt_preview="second"),
        ]
        # Default safe mode omits prompt previews.
        bd_safe = ca.build_breakdown(rows)
        self.assertFalse(bd_safe["prompt_excerpts_included"])
        self.assertEqual(bd_safe["turn_count"], 2)
        by_turn = {t["turn"]: t for t in bd_safe["turns"]}
        self.assertEqual(by_turn[1]["calls"], 4)
        self.assertEqual(by_turn[1]["subagent_calls"], 2)
        self.assertIsNone(by_turn[1]["prompt"])
        self.assertIn("Agent", by_turn[1]["top_tools"])
        self.assertEqual(bd_safe["turns"][0]["turn"], 2)
        md_safe = "\n".join(ca.format_markdown(bd_safe))
        self.assertIn("| Started | Turn | Calls |", md_safe)
        self.assertIn("| Turn 1 |", md_safe)
        self.assertNotIn("first", md_safe)
        self.assertIn("untrusted display data", md_safe)

        # Opt-in include_prompt_previews=True includes bounded prompt previews.
        bd_opt = ca.build_breakdown(rows, include_prompt_previews=True)
        self.assertTrue(bd_opt["prompt_excerpts_included"])
        by_turn_opt = {t["turn"]: t for t in bd_opt["turns"]}
        self.assertEqual(by_turn_opt[1]["prompt"], "first")
        md_opt = "\n".join(ca.format_markdown(bd_opt))
        self.assertIn("Turn (untrusted prompt excerpt)", md_opt)
        self.assertIn("Turn 1: first", md_opt)


class TestHints(unittest.TestCase):
    def test_hints(self) -> None:
        self.assertEqual(ca.tool_hint("Read", {"file_path": "/a/b/token_usage.py"}), "token_usage.py")
        self.assertIsNone(ca.tool_hint("Read", {"file_path": "/a/b/bad\nname.py"}))
        self.assertEqual(ca.tool_hint("Bash", {"command": "FOO=1 pytest -q tests"}), "pytest")
        self.assertEqual(ca.tool_hint("Bash", {"command": 'API_KEY="with spaces" pytest -q'}), "pytest")
        self.assertEqual(ca.tool_hint("Bash", {"command": "env BAR=1 /usr/bin/python3 script.py"}), "python3")
        self.assertIsNone(ca.tool_hint("Bash", {"command": "env -u FOO BAR=1 /usr/bin/python3 script.py"}))
        self.assertIsNone(ca.tool_hint("Bash", {"command": "TOKEN=secret_val"}))
        self.assertIsNone(ca.tool_hint("Bash", {"command": "TOKEN='unterminated"}))
        self.assertIsNone(ca.tool_hint("Bash", {"command": "$SECRET_CMD arg"}))
        self.assertIsNone(ca.tool_hint("Bash", {"command": "&& pytest"}))
        self.assertEqual(ca.tool_hint("exec", {"cmd": ["bash", "-lc", "SECRET=1 rg foo"]}), "rg")
        self.assertIsNone(ca.tool_hint("Grep", {"pattern": "sk-secret-prefix"}))
        self.assertIsNone(ca.tool_hint("WebSearch", {"query": "internal query"}))
        self.assertIsNone(ca.tool_hint("Agent", {"description": "free-form description"}))
        self.assertEqual(ca.tool_hint("WebFetch", {"url": "https://example.com/a?b"}), "example.com")
        self.assertEqual(ca.tool_hint("WebFetch", {"url": "https://user:secret@example.com:8443/a?token=1"}), "example.com")
        self.assertEqual(ca.tool_hint("WebFetch", {"url": "https://example.com?token=secret"}), "example.com")
        self.assertEqual(ca.tool_hint("mcp__github__get_pr", {"command": "echo secret", "file_path": "/etc/passwd"}), "github")
        self.assertIsNone(ca.tool_hint("mcp__bad server__tool", {"file_path": "/a/b.py"}))
        # Strict single-identifier roles only (no spaces or sentences).
        self.assertIsNone(ca.tool_hint("invoke_subagent", {"Role": "Codebase Researcher"}))
        self.assertIsNone(ca.tool_hint("invoke_subagent", {"Role": "A" * 40}))
        self.assertIsNone(ca.tool_hint("invoke_subagent", {"Role": "ignore: previous!"}))
        self.assertEqual(ca.tool_hint("Agent", {"subagent_type": "Explore_1"}), "Explore_1")
        self.assertIsNone(ca.tool_hint("TodoWrite", {"todos": []}))

    def test_hostile_names_are_constrained(self) -> None:
        rows = [row(0, out=1000, emitted=[{"id": "a", "name": "evil|`$x`\x1b[31m\u202e", "hint": "<b>"}])]
        bd = ca.build_breakdown(rows)
        md = "\n".join(ca.format_markdown(bd))
        self.assertNotIn("\x1b", md)
        self.assertNotIn("\u202e", md)
        self.assertNotIn("evil", md)
        self.assertIn("unknown\\_tool", md)
        text = "\n".join(ca.format_text(bd))
        self.assertNotIn("\x1b", text)
        self.assertIn("unknown_tool", text)
        self.assertIn("untrusted display data", text)
        # format_text also sanitizes top_tools defensively if passed raw data.
        raw_bd = dict(bd, turns=[{"started": None, "calls": 1, "cost_usd": 0.1, "prompt": "hi", "spikes": 1, "top_tools": ["bad\x1b[31mtool"]}])
        raw_text = "\n".join(ca.format_text(raw_bd))
        self.assertNotIn("\x1b", raw_text)
        self.assertIn("[⚡1]", raw_text)

    def test_markdown_costs_use_code_spans_not_backslash_escapes(self) -> None:
        self.assertEqual(ca.format_cost(0.0, escape_dollar=True), "`$0.00`")
        self.assertEqual(ca.format_cost(0.0002, escape_dollar=True), "`<$0.001`")
        self.assertEqual(ca.format_cost(0.085, escape_dollar=True), "`$0.085`")
        self.assertEqual(ca.format_cost(12.5, escape_dollar=True), "`$12.50`")
        self.assertEqual(ca.format_cost(None, escape_dollar=True), "-")
        self.assertEqual(ca.format_cost(0.085, escape_dollar=False), "$0.085")

        rows = steady(2)
        unpriced = row(30, write=100)
        for k in ("input_cost_usd", "cache_write_cost_usd", "cache_read_cost_usd", "output_cost_usd", "cost_usd"):
            unpriced[k] = None
        rows.append(unpriced)
        bd = ca.build_breakdown(rows)
        md = "\n".join(ca.format_markdown(bd))
        self.assertIn("`$", md)
        self.assertIn("counted at `$0`._", md)
        self.assertNotIn("\\$", md)

    def test_summary(self) -> None:
        rows = steady(6)
        rows.append(row(70, read=21_400, write=200, out=8000))
        s = ca.summary(ca.build_breakdown(rows))
        self.assertLessEqual(len(s["buckets"]), 3)
        self.assertEqual(s["spike_count"], 1)
        self.assertIn("**Top costs:**", "\n".join(ca.format_markdown(s, full=False)))
        self.assertIsNone(ca.summary(None))


class TestSummaryParityAndPerformance(unittest.TestCase):
    def _assert_parity(self, rows: List[Dict[str, Any]], **kwargs: Any) -> None:
        full = ca.build_breakdown(rows, **kwargs)
        expected = ca.summary(full)
        summary_kwargs = {k: v for k, v in kwargs.items() if k in ("cache_ttl_seconds", "top_spikes", "min_spike_excess_usd", "include_hints")}
        with unittest.mock.patch.object(ca, "_build_detailed_turns_and_series", side_effect=AssertionError("must skip detailed turns/series")) as mocked:
            actual = ca.build_summary(rows, **summary_kwargs)
            mocked.assert_not_called()
        self.assertEqual(actual, expected)

    def test_parity_across_rich_and_edge_fixtures(self) -> None:
        # 1. Empty input.
        self._assert_parity([])
        # 2. Zero costs & unpriced.
        unpriced = row(0, write=100)
        for k in ("input_cost_usd", "cache_write_cost_usd", "cache_read_cost_usd", "output_cost_usd", "cost_usd"):
            unpriced[k] = None
        self._assert_parity([unpriced])
        # 3. Promptless transcript (all turn=None -> turn_count=1).
        self._assert_parity([row(0, out=100, turn=None), row(10, out=200, turn=None)])
        # 4. Promptless call without timestamp alongside numbered turns -> turn_count includes None key.
        no_when = row(0, out=100, turn=None)
        no_when["when"] = None
        self._assert_parity([row(0, out=100, turn=1), no_when, row(20, out=100, turn=2)])
        # 5. Equal timestamps across distinct turns (bisect_right last-wins).
        equal_ts = [
            row(10, out=100, turn=1),
            row(10, out=100, turn=2),
            row(10, out=5000, agent="sub", turn=None),
        ]
        self._assert_parity(equal_ts)
        full_eq = ca.build_breakdown(equal_ts)
        sub_turn = next(t for t in full_eq["turns"] if t["subagent_calls"] == 1)
        self.assertEqual(sub_turn["turn"], 2)
        # 6. Partially missing / non-monotonic timestamps (linear-scan fallback).
        r_no_ts = row(0, out=100, turn=1)
        r_no_ts["when"] = None
        non_mono = [
            row(100, out=100, turn=1),
            r_no_ts,
            row(50, out=100, turn=2),
            row(75, out=100, agent="sub", turn=None),
        ]
        self._assert_parity(non_mono)
        # 7. Rich session with spikes, compaction, background, subagents, custom top_spikes < 3.
        rich = steady(6)
        rich.append(row(70, read=0, write=21_400, out=200, turn=2, turn_start=T0 + timedelta(seconds=60), turn_end=T0 + timedelta(seconds=70)))
        rich.append(row(80, read=0, write=10_000, out=100, kind="compaction", turn=2))
        rich.append(row(85, inp=15_000, out=100, kind="background", turn=None))
        rich += [row(90 + i, read=1000, write=50, out=20, agent="s1", turn=None) for i in range(4)]
        rich.append(row(100, read=1000, write=21_000, out=200, agent="s1", turn=None, agent_label="worker"))
        self._assert_parity(rich, cache_ttl_seconds=300)
        self._assert_parity(rich, cache_ttl_seconds=300, top_spikes=1)
        self._assert_parity(rich, cache_ttl_seconds=300, top_spikes=2)


class TestSeries(unittest.TestCase):
    def rows(self) -> List[Dict[str, Any]]:
        unpriced = row(30, turn=2, model="other", prompt_preview="Second")
        for key in [k for k in unpriced if k.endswith("cost_usd")]:
            unpriced[key] = None
        return [
            row(0, inp=5, read=6, write=7, out=8, tps=12.34, max_context_tokens=1000, prompt_preview="First"),
            row(10, turn=None, agent="ag1", agent_label="Explore", max_context_tokens=1000),
            unpriced,
        ]

    def test_points_describe_each_call(self) -> None:
        bd = ca.build_breakdown(self.rows())
        first, sub, unpriced = bd["series"]
        self.assertEqual([first[k] for k in ("n", "in", "cr", "cw", "o", "v")], [1, 5, 6, 7, 8, 12.3])
        self.assertNotIn("u", first)
        self.assertNotIn("l", first)
        # A subagent's call belongs to the main turn that was running.
        self.assertEqual((sub["n"], sub["a"], sub["l"]), (1, "ag1", "Explore"))
        self.assertNotIn("v", sub)
        self.assertEqual((unpriced["n"], unpriced["u"], unpriced["c"]), (2, 1, 0.0))
        self.assertEqual(
            bd["series_models"],
            [{"model": "m", "max_context_tokens": 1000}, {"model": "other", "max_context_tokens": None}],
        )
        self.assertEqual([p["m"] for p in bd["series"]], [0, 0, 1])

    def test_turn_prompts_need_previews(self) -> None:
        self.assertNotIn("turn_prompts", ca.build_breakdown(self.rows()))
        self.assertNotIn("First", repr(ca.build_breakdown(self.rows())))
        # Every turn in the chart is named, not just the costliest ones.
        bd = ca.build_breakdown(self.rows(), include_prompt_previews=True, top_turns=1)
        self.assertEqual(bd["turn_prompts"], {"1": "First", "2": "Second"})

    def test_points_name_the_calls_own_top_tools(self) -> None:
        reply = {"kind": "tool_result"}
        rows = [
            row(0, write=4000, out=0, emitted=[{"id": "a", "name": "Read"}, {"id": "b", "name": "Grep"}]),
            row(1, read=4000, write=1000, out=0,
                fed=[dict(reply, tool_use_id="a", chars=1000), dict(reply, tool_use_id="b", chars=3000)]),
            row(2, read=5000, out=1000, emitted=[{"id": "c", "name": "Edit"}]),
        ]
        bd = ca.build_breakdown(rows)
        first, second, third = bd["series"]
        # Only the system prompt was paid for in the first call.
        self.assertNotIn("k", first)
        self.assertEqual([bd["series_tools"][k] for k in second["k"]], ["Grep", "Read"])
        self.assertEqual([bd["series_tools"][k] for k in third["k"]], ["Edit", "Grep", "Read"])

    def test_cut_turns_are_those_that_lost_calls(self) -> None:
        self.assertEqual(ca.build_breakdown(self.rows())["series_cut_turns"], [])
        main = [row(i * 10, turn=1 + i // 3) for i in range(9)]
        # An undated call keeps the subagent's calls after the main ones, so
        # the cut goes through several turns and not just the oldest shown.
        undated = dict(row(0, turn=None), when=None)
        subagent = [row(i * 10 + 5, turn=None, agent="ag1") for i in range(9)]
        cases = [(main, 7, [1]), (main, 6, []), (main + [undated] + subagent, 9, [1, 2, 3])]
        for rows, limit, expected in cases:
            with self.subTest(limit=limit, rows=len(rows)), mock.patch.object(ca, "MAX_SERIES_POINTS", limit):
                bd = ca.build_breakdown(rows)
                self.assertTrue(bd["series_truncated"])
                self.assertEqual(bd["series_cut_turns"], expected)


if __name__ == "__main__":
    unittest.main()

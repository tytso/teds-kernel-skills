#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Attribute a session's cost to tools, turns and cost spikes.

This module is shared byte-for-byte by every variant of the token-usage
plugin (Antigravity, Claude Code, Codex). Each variant's transcript reader
turns its own format into the normalized rows described below; everything
from there on (attribution, spike detection, turn grouping and rendering)
happens here, so the three variants agree.

A row is one model call, in transcript order, with the priced token fields
the reports already use (input_tokens, cache_read_tokens,
cache_creation_tokens, output_tokens, thinking_tokens and the matching
*_cost_usd fields, which are absent or None when the model is unpriced)
plus:

  when            datetime or ISO 8601 string
  model           model id
  agent           subagent id, or None for the main conversation
  agent_label     display name for the subagent (optional)
  emitted         [{"id", "name", "hint"}]: tool calls this response made
  fed             [{"kind", "tool_use_id", "name", "hint", "chars"}]: what
                  this request added to the conversation since the agent's
                  previous call. kind is "tool_result", "prompt" or "other".
                  name/hint may be given directly when the transcript has no
                  call ids.
  turn            ordinal of the user prompt the call answers (main only)
  prompt_preview  short text of that prompt (optional)
  kind            "compaction" for a context compaction request, or
                  "background" for another request made outside the
                  conversation (its cost is kept apart, and the context is
                  left as it was)
  reset_context   True when the context was compacted before this call
  cache_ttl_seconds  prompt cache lifetime of what this call wrote (optional)
  tps             measured output tokens per second (optional)
  max_context_tokens  context window size of the call's model (optional)

How a call's cost is attributed (every dollar lands in exactly one bucket, so
the buckets add up to the session cost):

- Fresh input (uncached input plus cache writes) is split across the items
  in `fed`, estimated at 4 characters per token and scaled to the measured
  count. The previous response's visible output is fed back too, and goes to
  the tools that response called. What is left over is the system prompt and
  similar overhead, or, when the prompt cache was lost, the cost of
  rebuilding it.
- Output is split equally across the tools the response called, or goes to
  "Model output" when it called none.
- Cache reads are split across a per-agent ledger of what is in the context,
  by token share: a large file read keeps costing on every later call until
  the context is compacted. This "carry" is an estimate.
"""

from __future__ import annotations

from bisect import bisect_right
import math
import os
import re
import shlex
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

CHARS_PER_TOKEN = 4.0
# Spike detection: a call is a spike when it costs at least SPIKE_RATIO times
# the median of the agent's previous BASELINE_WINDOW priced calls and at least
# MIN_SPIKE_EXCESS_USD more than that median.
SPIKE_RATIO = 3.0
BASELINE_WINDOW = 20
MIN_BASELINE_CALLS = 3
MIN_SPIKE_EXCESS_USD = 0.02
# Below this many tokens a prompt prefix is not cached at all, so a low cache
# read on a small prefix is not a cache miss.
MIN_CACHEABLE_TOKENS = 2048
MAX_SERIES_POINTS = 2000
# Unknown-TTL idle threshold and token-scaled upper-bound generation allowance.
MIN_UNKNOWN_TTL_IDLE_SECONDS = 300.0
GENERATION_ALLOWANCE_SECONDS = 120.0
CONSERVATIVE_MIN_TPS = 25.0

SYSTEM = "System & earlier context"
PROMPTS = "User prompts"
OUTPUT = "Model output"
REBUILD = "Cache rebuilds"
COMPACTION = "Compaction"
BACKGROUND = "Background requests"
_SPECIAL_KINDS = {
    SYSTEM: "system",
    PROMPTS: "prompt",
    OUTPUT: "output",
    REBUILD: "rebuild",
    COMPACTION: "compaction",
    BACKGROUND: "background",
}

_CONTROL_CHARS_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_MD_ESCAPE_RE = re.compile(r"([\\|`\[\]<>*_~$])")
_IDENT_HINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
_EXEC_HINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,29}$")
_FILE_HINT_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_HOST_HINT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,38}[A-Za-z0-9])?$")
_ROLE_HINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,23}$")
_SAFE_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_SAFE_AGENT_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_OPS = frozenset({";", "|", "&", "&&", "||", ">", "<", ">>", "<<", "(", ")", ";;"})
_SHELL_EXPANSION_RE = re.compile(r"(?:\$\(|\$\{|`|\<\(|\>\()")


def clean_text(value: Any, max_len: Optional[int] = None) -> str:
    """Strip control and bidi characters, collapse whitespace, and truncate."""
    text = "" if value is None else str(value)
    text = " ".join(_CONTROL_CHARS_ALL_RE.sub(" ", text).split())
    if max_len is not None and len(text) > max_len:
        text = text[: max(1, max_len - 1)].rstrip() + "…"
    return text


def md_escape(value: Any) -> str:
    """Escape untrusted text for inline Markdown (tables, KaTeX dollar signs)."""
    return _MD_ESCAPE_RE.sub(r"\\\1", clean_text(value))


def safe_tool_name(value: Any) -> str:
    """Constrain a tool or bucket name to a safe bounded identifier."""
    if isinstance(value, str) and value in _SPECIAL_KINDS:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and not _CONTROL_CHARS_ALL_RE.search(stripped) and _SAFE_TOOL_NAME_RE.fullmatch(stripped):
            return stripped
    return "unknown_tool"


def safe_agent_label(label: Any, agent_id: Any = None) -> Optional[str]:
    """Return a bounded single-identifier subagent label, falling back to agent_id."""
    if isinstance(label, str):
        stripped = label.strip()
        if stripped and not _CONTROL_CHARS_ALL_RE.search(stripped) and _SAFE_AGENT_LABEL_RE.fullmatch(stripped):
            return stripped
    if isinstance(agent_id, str):
        stripped_id = agent_id.strip()
        if stripped_id and not _CONTROL_CHARS_ALL_RE.search(stripped_id):
            if _SAFE_AGENT_LABEL_RE.fullmatch(stripped_id):
                return stripped_id
            return clean_text(stripped_id, 32) or None
    return None


def _tokenize_shell_command(raw: str) -> Optional[List[str]]:
    """Conservatively tokenize a simple shell command string; return None if ambiguous."""
    if not raw or not raw.strip() or _CONTROL_CHARS_ALL_RE.search(raw):
        return None
    if _SHELL_EXPANSION_RE.search(raw):
        return None
    lexer = shlex.shlex(raw, posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens:
        return None
    if any(tok in _SHELL_OPS for tok in tokens):
        return None
    return tokens


def _extract_shell_exec_hint(val: Any, _depth: int = 0) -> Optional[str]:
    """Extract a bounded executable name from a shell command or argv list."""
    if _depth > 2:
        return None
    tokens: Optional[List[str]]
    if isinstance(val, list):
        if not val or not all(isinstance(v, str) for v in val):
            return None
        if any(_CONTROL_CHARS_ALL_RE.search(v) for v in val):
            return None
        tokens = list(val)
    elif isinstance(val, str):
        tokens = _tokenize_shell_command(val)
    else:
        return None
    if not tokens:
        return None

    # Skip unambiguous leading environment assignments (VAR=value).
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    tokens = tokens[idx:]

    first = tokens[0]
    if not first or first.startswith("-") or "$" in first or "`" in first:
        return None
    exe = os.path.basename(first.replace("\\", "/"))

    # Handle `env VAR=1 cmd ...` wrapper (only unambiguous assignments, no flags).
    if exe == "env" and len(tokens) >= 2:
        return _extract_shell_exec_hint(tokens[1:], _depth + 1)

    # Handle `bash|sh|zsh -c|-lc "<inner>"` wrappers.
    if exe in ("bash", "sh", "zsh") and len(tokens) >= 3 and tokens[1] in ("-c", "-lc"):
        return _extract_shell_exec_hint(tokens[2], _depth + 1)

    if _EXEC_HINT_RE.fullmatch(exe):
        return exe
    return None


def tool_hint(name: Any, args: Any) -> Optional[str]:
    """A short, low-detail hint of what a tool call touched.

    Recognized MCP calls return only their validated server identifier without
    examining arguments. File paths are reduced to validated basenames, shell
    commands to conservatively parsed executable names, URLs to validated
    hostnames, and roles to bounded single identifiers. Anything ambiguous,
    multiline, or requiring truncation is omitted.
    """
    tool = name if isinstance(name, str) else ""
    if not isinstance(args, Mapping):
        args = {}

    # 1. Handle recognized MCP calls BEFORE examining any argument fields.
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        if len(parts) >= 3 and parts[1]:
            server = parts[1].strip()
            if not _CONTROL_CHARS_ALL_RE.search(server) and _IDENT_HINT_RE.fullmatch(server):
                return server
        return None

    # 2. File paths -> validated simple basename only.
    for key in ("file_path", "notebook_path", "path", "Path", "file", "filename", "AbsolutePath", "TargetFile"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            if _CONTROL_CHARS_ALL_RE.search(val):
                return None
            base = os.path.basename(val.strip().rstrip("/\\").replace("\\", "/"))
            if base and base not in (".", "..") and _FILE_HINT_RE.fullmatch(base):
                return base
            return None

    # 3. Shell commands -> conservative executable extraction.
    for key in ("command", "cmd", "CommandLine"):
        val = args.get(key)
        if val is not None:
            return _extract_shell_exec_hint(val)

    # 4. URLs -> validated hostname only (no credentials, path, query, fragment).
    for key in ("url", "Url"):
        val = args.get(key)
        if isinstance(val, str) and "://" in val:
            if _CONTROL_CHARS_ALL_RE.search(val):
                return None
            try:
                host = urlsplit(val.strip()).hostname
            except ValueError:
                return None
            if host and ".." not in host and _HOST_HINT_RE.fullmatch(host):
                return host
            return None

    # 5. Subagent roles -> bounded single identifier only (no free-form text).
    for key in ("subagent_type", "Role"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            if _CONTROL_CHARS_ALL_RE.search(val):
                return None
            stripped = val.strip()
            if _ROLE_HINT_RE.fullmatch(stripped):
                return stripped
            return None

    return None


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    val = float(value)
    return val if math.isfinite(val) and val > 0 else 0.0


def _int(value: Any) -> int:
    return int(_num(value))


def _when(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        # Python 3.9 rejects fractional seconds that are not 3 or 6 digits.
        text = re.sub(r"\.(\d{1,6})\d*(?=[+-]|$)", lambda m: "." + m.group(1).ljust(6, "0"), text)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _median(values: List[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def _priced(row: Mapping[str, Any]) -> bool:
    cost = row.get("cost_usd")
    return isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(float(cost))


def _fmt_tokens(n: float) -> str:
    n = int(round(n))
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"


def format_cost(value: Any, escape_dollar: bool = False) -> str:
    """Format USD the way the reports' compact cost columns do.

    When ``escape_dollar`` is true, wrap the formatted amount in a Markdown
    inline code span (e.g. `` `$0.085` ``) rather than backslash-escaping ``$``.
    Code spans suppress KaTeX/LaTeX inline math parsing in web and desktop
    renderers while avoiding literal ``\\$`` backslashes in TUI renderers that
    do not unescape CommonMark backslash escapes.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return "-"
    val = max(0.0, float(value))
    if val == 0.0:
        formatted = "$0.00"
    elif val < 0.001:
        formatted = "<$0.001"
    elif val < 0.9995:
        formatted = f"${val:.3f}"
    else:
        formatted = f"${val:,.2f}"
    return f"`{formatted}`" if escape_dollar else formatted


class _Bucket:
    __slots__ = ("name", "calls", "result_tokens", "fresh", "carry", "output")

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0
        self.result_tokens = 0.0
        self.fresh = 0.0
        self.carry = 0.0
        self.output = 0.0

    @property
    def cost(self) -> float:
        return self.fresh + self.carry + self.output


def _label(name: str, hint: Optional[str]) -> str:
    return f"{name} {hint}" if hint else name


def _assign_turn(
    when_dt: Optional[datetime],
    turn_starts: List[Tuple[datetime, int]],
    turn_start_dts: List[datetime],
    monotonic: bool,
) -> Optional[int]:
    """Assign an unnumbered/subagent call to the active main turn at `when_dt`.

    Uses `bisect_right` when `turn_starts` is monotonically non-decreasing
    (preserving last-wins on equal timestamps and first-turn fallback), and
    falls back to exact linear scan when timestamps are non-monotonic.
    """
    if when_dt is None or not turn_starts:
        return None
    if monotonic:
        pos = bisect_right(turn_start_dts, when_dt)
        if pos == 0:
            return turn_starts[0][1]
        return turn_starts[pos - 1][1]
    turn: Optional[int] = None
    for start, ordinal in turn_starts:
        if start <= when_dt:
            turn = ordinal
        else:
            break
    return turn if turn is not None else turn_starts[0][1]


def _top_tools(share: Mapping[str, float]) -> List[str]:
    """Return the tools that account for most of a cost, costliest first."""
    return sorted((n for n in share if n not in _SPECIAL_KINDS), key=lambda n: -share[n])[:3]


def _build_detailed_turns_and_series(
    calls_out: List[Dict[str, Any]],
    *,
    total_cost: float,
    top_turns: int,
    include_prompt_previews: bool,
) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    """Aggregate per-turn cost summaries and the bounded per-call chart series.

    The last item returned holds the breakdown's `series*` and `turn_prompts`
    keys. Series points use short keys, and leave out what does not apply,
    because there can be MAX_SERIES_POINTS of them:

      i  call index        t  time            c  cost in USD
      a  subagent id       l  subagent label  s  index into spikes
      n  turn number       m  index into series_models
      in, cr, cw, o  uncached input, cache read, cache write, output tokens
      v  output tokens per second, when measured
      u  1 when the call's model is unpriced
      k  indexes into series_tools of the call's top tools, costliest first

    `series_cut_turns` lists the turns that lost some of their calls to that
    limit, so that nothing counts a turn's calls from its points alone.
    """
    turns: Dict[Any, Dict[str, Any]] = {}
    for call in calls_out:
        key = call["turn"]
        t = turns.get(key)
        if t is None:
            t = turns[key] = {
                "turn": key,
                "prompt": None,
                "started": call["when"],
                "calls": 0,
                "subagent_calls": 0,
                "cost": 0.0,
                "share": {},
                "spikes": 0,
            }
        t["calls"] += 1
        if call["agent"] is not None:
            t["subagent_calls"] += 1
        t["cost"] += call["cost"]
        if include_prompt_previews and t["prompt"] is None and call["prompt_preview"]:
            t["prompt"] = call["prompt_preview"]
        if call["when"] is not None and (t["started"] is None or call["when"] < t["started"]):
            t["started"] = call["when"]
        if call["spike"] is not None:
            t["spikes"] += 1
        for name, amount in call["share"].items():
            t["share"][name] = t["share"].get(name, 0.0) + amount
    turn_list = []
    for t in turns.values():
        turn_list.append(
            {
                "turn": t["turn"],
                "prompt": t["prompt"] if include_prompt_previews else None,
                "started": _iso(t["started"]),
                "calls": t["calls"],
                "subagent_calls": t["subagent_calls"],
                "cost_usd": round(t["cost"], 6),
                "share": round(t["cost"] / total_cost, 4) if total_cost > 0 else 0.0,
                "top_tools": _top_tools(t["share"]),
                "spikes": t["spikes"],
            }
        )
    turn_list.sort(key=lambda t: -t["cost_usd"])
    series_calls = calls_out[-MAX_SERIES_POINTS:]
    series: List[Dict[str, Any]] = []
    series_models: List[Dict[str, Any]] = []
    model_index: Dict[Tuple[str, Optional[int]], int] = {}
    tool_index: Dict[str, int] = {}
    turn_prompts: Dict[str, str] = {}
    for c in series_calls:
        model_key = (c["model"], c["max_context_tokens"])
        if model_key not in model_index:
            model_index[model_key] = len(series_models)
            series_models.append(
                {"model": clean_text(c["model"], 80), "max_context_tokens": c["max_context_tokens"]}
            )
        fresh, cache_read, cache_write, output = c["tokens"]
        point: Dict[str, Any] = {
            "i": c["index"],
            "t": _iso(c["when"]),
            "c": round(c["cost"], 6),
            "a": c["agent"],
            "s": c["spike"],
            "n": c["turn"],
            "m": model_index[model_key],
            "in": fresh,
            "cr": cache_read,
            "cw": cache_write,
            "o": output,
        }
        if c["tps"] > 0:
            point["v"] = round(c["tps"], 1)
        if not c["priced"]:
            point["u"] = 1
        if c["agent_label"]:
            point["l"] = c["agent_label"]
        top_tools = _top_tools(c["share"])
        if top_tools:
            point["k"] = [tool_index.setdefault(name, len(tool_index)) for name in top_tools]
        series.append(point)
        prompt = turns[c["turn"]]["prompt"]
        if include_prompt_previews and c["turn"] is not None and prompt:
            turn_prompts[str(c["turn"])] = prompt
    dropped = calls_out[: len(calls_out) - len(series_calls)]
    cut_turns = {c["turn"] for c in dropped} & {c["turn"] for c in series_calls}
    chart: Dict[str, Any] = {
        "series": series,
        "series_models": series_models,
        "series_tools": list(tool_index),
        "series_truncated": bool(dropped),
        "series_cut_turns": sorted(t for t in cut_turns if t is not None),
    }
    if include_prompt_previews:
        chart["turn_prompts"] = turn_prompts
    return turn_list[: max(0, int(top_turns))], len(turn_list), chart


def build_summary(
    rows: Iterable[Mapping[str, Any]],
    *,
    cache_ttl_seconds: Optional[float] = None,
    top_spikes: int = 5,
    top: int = 3,
    min_spike_excess_usd: float = MIN_SPIKE_EXCESS_USD,
    include_hints: bool = False,
) -> Dict[str, Any]:
    """Build the lightweight session summary directly without detailed turns or chart series.

    Produces the exact same dictionary shape and values as
    `summary(build_breakdown(...), top=top)` while skipping per-call share dicts,
    detailed turn aggregation/ranking, prompt-preview storage, and chart series.
    """
    return build_breakdown(
        rows,
        cache_ttl_seconds=cache_ttl_seconds,
        top_spikes=top_spikes,
        min_spike_excess_usd=min_spike_excess_usd,
        include_prompt_previews=False,
        include_hints=include_hints,
        summary_only=True,
        summary_top=top,
    )


def build_breakdown(
    rows: Iterable[Mapping[str, Any]],
    *,
    cache_ttl_seconds: Optional[float] = None,
    top_spikes: int = 5,
    top_turns: int = 10,
    min_spike_excess_usd: float = MIN_SPIKE_EXCESS_USD,
    include_prompt_previews: bool = False,
    include_hints: bool = False,
    summary_only: bool = False,
    summary_top: int = 3,
) -> Dict[str, Any]:
    """Attribute the cost of `rows` to tools, spikes and turns (see module doc).

    By default (`include_prompt_previews=False`, `include_hints=False`), returns
    a safe projection: turn entries identify turns by ordinal and timestamp with
    `prompt=None`, and spike explanations omit argument-derived tool hints.

    When `summary_only=True`, skips per-call share maps, detailed turn tables,
    and chart-series construction and returns the exact `summary(...)` dict.
    """
    rows = [r for r in rows if isinstance(r, Mapping)]
    # Readers list each subagent's calls after the main conversation's; put
    # everything in time order when every call has a time.
    times = [_when(r.get("when")) for r in rows]
    if rows and all(t is not None for t in times):
        order = sorted(range(len(rows)), key=lambda i: (times[i], i))
        rows = [rows[i] for i in order]
        times = [times[i] for i in order]
    buckets: Dict[str, _Bucket] = {}

    def bucket(name: str) -> _Bucket:
        b = buckets.get(name)
        if b is None:
            b = buckets[name] = _Bucket(name)
        return b

    names: Dict[Tuple[Any, str], Tuple[str, Optional[str]]] = {}
    ledgers: Dict[Any, Dict[str, float]] = {}
    prev_by_agent: Dict[Any, Mapping[str, Any]] = {}
    history: Dict[Any, List[float]] = {}
    calls_out: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []
    turn_starts: List[Tuple[datetime, int]] = []
    turn_start_dts: List[datetime] = []
    turn_starts_monotonic = True
    numbered_turns: Set[int] = set()
    has_unassigned_with_when = False
    has_unassigned_without_when = False
    total_cost = 0.0
    priced_calls = unpriced_calls = 0

    for index, row in enumerate(rows):
        agent = row.get("agent")
        when = times[index]
        model = str(row.get("model") or "unknown")
        ledger = ledgers.setdefault(agent, {})
        prev = prev_by_agent.get(agent)
        if row.get("reset_context"):
            ledger.clear()
        priced = _priced(row)
        if priced:
            priced_calls += 1
        else:
            unpriced_calls += 1

        inp = _int(row.get("input_tokens"))
        cache_read = _int(row.get("cache_read_tokens"))
        cache_write = _int(row.get("cache_creation_tokens"))
        out_tokens = _int(row.get("output_tokens"))
        fresh_tokens = inp + cache_write
        fresh_cost = _num(row.get("input_cost_usd")) + _num(row.get("cache_write_cost_usd"))
        carry_cost = _num(row.get("cache_read_cost_usd"))
        out_cost = _num(row.get("output_cost_usd"))
        cost = _num(row.get("cost_usd")) if priced else 0.0
        # Anything priced beyond the four token classes (web searches, ...)
        # was asked for by the response, so it goes with the output.
        out_cost += max(0.0, cost - (fresh_cost + carry_cost + out_cost))
        total_cost += cost
        share: Optional[Dict[str, float]] = None if summary_only else {}

        def add(name: str, amount: float, part: str) -> None:
            if amount <= 0:
                return
            b = bucket(name)
            setattr(b, part, getattr(b, part) + amount)
            if share is not None:
                share[name] = share.get(name, 0.0) + amount

        emitted = [e for e in (row.get("emitted") or []) if isinstance(e, Mapping)]
        emitted_safe: List[Dict[str, Any]] = []
        for item in emitted:
            name = safe_tool_name(item.get("name"))
            hint = (clean_text(item.get("hint"), 40) or None) if include_hints else None
            if isinstance(item.get("id"), str) and item["id"]:
                names[(agent, item["id"])] = (name, hint)
            bucket(name).calls += 1
            emitted_safe.append({"name": name, "hint": hint})

        if row.get("kind") in ("compaction", "background"):
            target = COMPACTION if row.get("kind") == "compaction" else BACKGROUND
            add(target, fresh_cost, "fresh")
            add(target, carry_cost, "carry")
            add(target, out_cost, "output")
            if target == COMPACTION:
                ledger.clear()
            cause = None
        else:
            prev_prefix = 0
            if prev is not None and prev.get("kind") != "compaction" and not row.get("reset_context"):
                prev_prefix = (
                    _int(prev.get("input_tokens"))
                    + _int(prev.get("cache_read_tokens"))
                    + _int(prev.get("cache_creation_tokens"))
                )
            missed = prev_prefix >= MIN_CACHEABLE_TOKENS and cache_read < 0.5 * prev_prefix

            # Cache reads re-read what earlier calls put in the context, so
            # they are split over the ledger as it stood before this call.
            held = sum(ledger.values())
            if carry_cost > 0:
                if held > 0:
                    for name, tokens in list(ledger.items()):
                        add(name, carry_cost * tokens / held, "carry")
                else:
                    add(SYSTEM, carry_cost, "carry")
                    ledger[SYSTEM] = float(cache_read)

            # What this request added: fed items plus the previous response's
            # visible output, which is now part of the prompt.
            items: List[Tuple[str, Optional[str], float, bool]] = []
            for item in row.get("fed") or []:
                if not isinstance(item, Mapping):
                    continue
                kind = item.get("kind")
                est = _num(item.get("chars")) / CHARS_PER_TOKEN
                if kind == "prompt":
                    items.append((PROMPTS, None, est, False))
                elif kind == "tool_result":
                    name, hint = None, None
                    tid = item.get("tool_use_id")
                    if isinstance(tid, str) and (agent, tid) in names:
                        name, hint = names[(agent, tid)]
                    name = name or safe_tool_name(item.get("name"))
                    if include_hints:
                        hint = hint or clean_text(item.get("hint"), 40) or None
                    else:
                        hint = None
                    items.append((name, hint, est, True))
                else:
                    items.append((SYSTEM, None, est, False))
            if prev is not None and not row.get("reset_context"):
                prev_out = max(0, _int(prev.get("output_tokens")) - _int(prev.get("thinking_tokens")))
                prev_tools = [
                    safe_tool_name(e.get("name"))
                    for e in (prev.get("emitted") or [])
                    if isinstance(e, Mapping)
                ]
                if prev_out and prev.get("kind") != "compaction":
                    if prev_tools:
                        for name in prev_tools:
                            items.append((name, None, prev_out / len(prev_tools), False))
                    else:
                        items.append((OUTPUT, None, float(prev_out), False))

            est_total = sum(i[2] for i in items)
            scale = 1.0
            if est_total > fresh_tokens > 0:
                scale = fresh_tokens / est_total
            elif fresh_tokens <= 0:
                scale = 0.0
            per_token = fresh_cost / fresh_tokens if fresh_tokens > 0 else 0.0
            dominant: Optional[Tuple[str, Optional[str], float]] = None
            assigned_tokens = 0.0
            for name, hint, est, is_result in items:
                tokens = est * scale
                assigned_tokens += tokens
                add(name, tokens * per_token, "fresh")
                ledger[name] = ledger.get(name, 0.0) + tokens
                if is_result:
                    bucket(name).result_tokens += tokens
                    if dominant is None or tokens > dominant[2]:
                        dominant = (name, hint, tokens)
            rest_tokens = max(0.0, fresh_tokens - assigned_tokens)
            if missed:
                add(REBUILD, rest_tokens * per_token, "fresh")
            else:
                add(SYSTEM, rest_tokens * per_token, "fresh")
                ledger[SYSTEM] = ledger.get(SYSTEM, 0.0) + rest_tokens

            tools = [e["name"] for e in emitted_safe]
            if tools:
                for name in tools:
                    add(name, out_cost / len(tools), "output")
            else:
                add(OUTPUT, out_cost, "output")

            cause = {
                "missed": missed,
                "prev": prev,
                "prev_prefix": prev_prefix,
                "fresh_tokens": fresh_tokens,
                "fresh_cost": fresh_cost,
                "out_cost": out_cost,
                "out_tokens": out_tokens,
                "context_tokens": inp + cache_read + cache_write,
                "dominant": dominant,
                "per_token": per_token,
                "tools": tools,
                "emitted": emitted_safe,
            }

        turn = row.get("turn") if agent is None else None
        turn_int = turn if isinstance(turn, int) and not isinstance(turn, bool) else None
        if agent is None and turn_int is not None and when is not None:
            if not turn_starts or turn_starts[-1][1] != turn_int:
                if turn_start_dts and when < turn_start_dts[-1]:
                    turn_starts_monotonic = False
                turn_starts.append((when, turn_int))
                turn_start_dts.append(when)

        if summary_only:
            if turn_int is not None:
                numbered_turns.add(turn_int)
            elif when is not None:
                has_unassigned_with_when = True
            else:
                has_unassigned_without_when = True
            call_ref: Optional[Dict[str, Any]] = None
        else:
            prompt_preview = (clean_text(row.get("prompt_preview"), 60) or None) if include_prompt_previews else None
            call_ref = {
                "index": index,
                "when": when,
                "agent": agent,
                "agent_label": safe_agent_label(row.get("agent_label"), agent) if agent is not None else None,
                "model": model,
                "cost": cost,
                "priced": priced,
                "turn": turn_int,
                "prompt_preview": prompt_preview,
                "tokens": (inp, cache_read, cache_write, out_tokens),
                "tps": _num(row.get("tps")),
                "max_context_tokens": _int(row.get("max_context_tokens")) or None,
                "share": share,
                "spike": None,
            }
            calls_out.append(call_ref)

        hist = history.setdefault(agent, [])
        if priced and len(hist) >= MIN_BASELINE_CALLS:
            baseline = _median(hist[-BASELINE_WINDOW:])
            if cost >= SPIKE_RATIO * baseline and cost - baseline >= min_spike_excess_usd:
                if call_ref is None:
                    call_ref = {
                        "index": index,
                        "when": when,
                        "agent": agent,
                        "agent_label": safe_agent_label(row.get("agent_label"), agent) if agent is not None else None,
                        "model": model,
                        "cost": cost,
                        "priced": priced,
                        "turn": turn_int,
                        "spike": None,
                    }
                candidates.append(
                    {
                        "call": call_ref,
                        "baseline": baseline,
                        "excess": cost - baseline,
                        "cause": cause,
                        "row": row,
                        "when": when,
                        "model": model,
                    }
                )
        if priced and row.get("kind") != "background":
            hist.append(cost)
        if row.get("kind") != "background":
            prev_by_agent[agent] = row

    if not summary_only:
        # Subagent calls belong to the main turn that was running when they ran.
        for call in calls_out:
            if call["turn"] is None and call["when"] is not None and turn_starts:
                call["turn"] = _assign_turn(
                    call["when"], turn_starts, turn_start_dts, turn_starts_monotonic
                )

    spike_limit = min(max(0, int(top_spikes)), max(0, int(summary_top))) if summary_only else max(0, int(top_spikes))
    spikes: List[Dict[str, Any]] = []
    candidates.sort(key=lambda c: -c["excess"])
    for cand in candidates[:spike_limit]:
        kind, text, hint = _explain(cand, cache_ttl_seconds, include_hints=include_hints)
        call = cand["call"]
        call["spike"] = len(spikes)
        if summary_only and call["turn"] is None and call["when"] is not None and turn_starts:
            call["turn"] = _assign_turn(
                call["when"], turn_starts, turn_start_dts, turn_starts_monotonic
            )
        prev = cand["cause"]["prev"] if cand["cause"] else None
        gap, is_upper, _ = _idle_gap(cand["row"], prev)
        spikes.append(
            {
                "call_index": call["index"],
                "when": _iso(cand["when"]),
                "agent": call["agent"],
                "agent_label": call["agent_label"],
                "model": clean_text(cand["model"], 80),
                "cost_usd": round(call["cost"], 6),
                "baseline_usd": round(cand["baseline"], 6),
                "ratio": round(call["cost"] / cand["baseline"], 1) if cand["baseline"] > 0 else None,
                "kind": kind,
                "cause": text,
                "hint": hint if include_hints else None,
                "gap_seconds": round(gap, 1) if gap is not None else None,
                "gap_is_upper_bound": bool(is_upper) if gap is not None else False,
                "turn": call["turn"],
            }
        )

    bucket_list = []
    for b in buckets.values():
        if b.cost <= 0 and b.calls == 0 and b.result_tokens <= 0:
            continue
        bucket_list.append(
            {
                "name": b.name,
                "kind": _SPECIAL_KINDS.get(b.name, "tool"),
                "calls": b.calls,
                "result_tokens": int(round(b.result_tokens)),
                "fresh_cost_usd": round(b.fresh, 6),
                "carry_cost_usd": round(b.carry, 6),
                "output_cost_usd": round(b.output, 6),
                "cost_usd": round(b.cost, 6),
                "share": round(b.cost / total_cost, 4) if total_cost > 0 else 0.0,
            }
        )
    bucket_list.sort(key=lambda b: (-b["cost_usd"], -b["calls"], b["name"]))

    if summary_only:
        unassigned_present = has_unassigned_without_when or (has_unassigned_with_when and not turn_starts)
        turn_count = len(numbered_turns) + (1 if unassigned_present else 0)
        positive_buckets = [b for b in bucket_list if b.get("cost_usd", 0) > 0]
        return {
            "method": "estimated",
            "total_cost_usd": round(total_cost, 6),
            "calls": len(rows),
            "buckets": positive_buckets[: max(0, int(summary_top))],
            "spikes": spikes,
            "spike_count": len(candidates),
            "turn_count": turn_count,
        }

    turns_top, turn_count, chart = _build_detailed_turns_and_series(
        calls_out,
        total_cost=total_cost,
        top_turns=top_turns,
        include_prompt_previews=include_prompt_previews,
    )
    attributed = sum(b.cost for b in buckets.values())
    return {
        "method": "estimated",
        "currency": "USD",
        "prompt_excerpts_included": bool(include_prompt_previews),
        "calls": len(calls_out),
        "priced_calls": priced_calls,
        "unpriced_calls": unpriced_calls,
        "total_cost_usd": round(total_cost, 6),
        "attributed_cost_usd": round(attributed, 6),
        "cache_ttl_seconds": cache_ttl_seconds,
        "buckets": bucket_list,
        "spikes": spikes,
        "spike_candidates": len(candidates),
        "turns": turns_top,
        "turn_count": turn_count,
        **chart,
    }


def _row_request_start(row: Mapping[str, Any]) -> Optional[datetime]:
    """Return the parsed request start timestamp for idle-gap calculation."""
    if "request_start" in row:
        return _when(row.get("request_start"))
    return _when(row.get("turn_start"))


def _idle_gap(
    row: Mapping[str, Any],
    prev: Optional[Mapping[str, Any]],
) -> Tuple[Optional[float], bool, float]:
    """Compute (gap_seconds, gap_is_upper_bound, generation_allowance_seconds).

    Uses current request start minus previous response end (`turn_end`), never
    falling back to `prev["when"]`. Supports explicit upper-bound intervals
    (`gap_is_upper_bound=True`) with a token-scaled generation allowance.
    Returns `(None, False, 0.0)` for background/compaction rows or when timing
    is missing, invalid, stale, or overlapping.
    """
    if prev is None or not isinstance(prev, Mapping) or row.get("kind") in ("compaction", "background"):
        return None, False, 0.0

    if row.get("gap_is_upper_bound"):
        raw_ub = row.get("idle_gap_upper_bound_seconds")
        gap: Optional[float] = None
        if isinstance(raw_ub, (int, float)) and not isinstance(raw_ub, bool) and math.isfinite(float(raw_ub)) and raw_ub >= 0:
            gap = float(raw_ub)
        else:
            cur_start = _row_request_start(row)
            prev_end = _when(prev.get("turn_end"))
            if cur_start is not None and prev_end is not None:
                diff = (cur_start - prev_end).total_seconds()
                if diff >= 0:
                    gap = diff
        if gap is None:
            return None, False, 0.0
        raw_out = row.get("allowance_output_tokens")
        if isinstance(raw_out, (int, float)) and not isinstance(raw_out, bool) and math.isfinite(float(raw_out)) and raw_out >= 0:
            rel_out = float(raw_out)
        else:
            rel_out = float(max(_int(prev.get("output_tokens")), _int(row.get("output_tokens"))))
        allowance = max(GENERATION_ALLOWANCE_SECONDS, rel_out / CONSERVATIVE_MIN_TPS)
        return gap, True, allowance

    cur_start = _row_request_start(row)
    prev_end = _when(prev.get("turn_end"))
    if cur_start is None or prev_end is None:
        return None, False, 0.0
    prev_start = _row_request_start(prev)
    if prev_start is not None and prev_start > prev_end:
        return None, False, 0.0
    cur_end = _when(row.get("turn_end"))
    if cur_end is not None and cur_start > cur_end:
        return None, False, 0.0
    diff = (cur_start - prev_end).total_seconds()
    if diff < 0:
        return None, False, 0.0
    return diff, False, 0.0


def _explain(
    cand: Mapping[str, Any],
    default_ttl: Optional[float],
    *,
    include_hints: bool = False,
) -> Tuple[str, str, Optional[str]]:
    """Name the most likely cause of a spike: (kind, sentence, hint)."""
    row = cand["row"]
    info = cand["cause"]
    cost = cand["call"]["cost"]
    if info is None or row.get("kind") in ("compaction", "background"):
        tokens = _int(row.get("input_tokens")) + _int(row.get("cache_read_tokens")) + _int(row.get("cache_creation_tokens"))
        if row.get("kind") == "background":
            return "background", f"Background request (such as compaction): {_fmt_tokens(tokens)} tokens", None
        return "compaction", f"Context compaction: {_fmt_tokens(tokens)} tokens summarized", None
    prev = info["prev"]
    if info["missed"] and isinstance(prev, Mapping):
        rewritten = _fmt_tokens(info["fresh_tokens"])
        prev_model = str(prev.get("model") or "")
        if prev_model and prev_model != cand["model"]:
            return (
                "model_switch",
                f"Model switch from {clean_text(prev_model, 40)}: prompt cache started over ({rewritten} tokens rewritten)",
                None,
            )
        gap, is_upper, allowance = _idle_gap(row, prev)
        ttl = prev.get("cache_ttl_seconds")
        ttl = float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0 else default_ttl
        if gap is not None and ttl:
            threshold = ttl + allowance if is_upper else ttl
            if gap > threshold:
                if is_upper:
                    return (
                        "cache_expired",
                        f"Possible cache expiry: up to {_fmt_duration(gap)} idle > {_fmt_duration(ttl)} TTL, {rewritten} tokens rewritten",
                        None,
                    )
                return (
                    "cache_expired",
                    f"Likely cache expiry: idle {_fmt_duration(gap)} > {_fmt_duration(ttl)} TTL, {rewritten} tokens rewritten",
                    None,
                )
        if gap is not None and not ttl:
            threshold = MIN_UNKNOWN_TTL_IDLE_SECONDS + allowance if is_upper else MIN_UNKNOWN_TTL_IDLE_SECONDS
            if gap >= threshold:
                if is_upper:
                    return (
                        "cache_miss",
                        f"Cache miss after up to {_fmt_duration(gap)} idle (possible expiry; cache TTL unknown): {rewritten} tokens re-sent",
                        None,
                    )
                return (
                    "cache_miss",
                    f"Cache miss after {_fmt_duration(gap)} idle (possible expiry; cache TTL unknown): {rewritten} tokens re-sent",
                    None,
                )
        return "cache_miss", f"Cache miss (possible prefix change): {rewritten} tokens rewritten", None
    dominant = info["dominant"]
    if dominant is not None:
        name, hint, tokens = dominant
        shown_hint = hint if include_hints else None
        if tokens >= 0.5 * max(1, info["fresh_tokens"]) and tokens * info["per_token"] >= 0.3 * cost:
            return "large_result", f"Large tool result: {_label(name, shown_hint)} ~{_fmt_tokens(tokens)} tokens", shown_hint
    if cost > 0 and info["out_cost"] > 0.5 * cost:
        text = f"Long response: {_fmt_tokens(info['out_tokens'])} output tokens"
        emitted = info["emitted"]
        shown_hint = None
        if emitted:
            first = emitted[0]
            shown_hint = (clean_text(first.get("hint"), 40) or None) if include_hints else None
            first_name = safe_tool_name(first.get("name"))
            text += f" (calling {_label(first_name, shown_hint)})"
        return "large_output", text, shown_hint
    if info["fresh_cost"] > 0.5 * cost:
        if dominant is not None and dominant[2] >= 0.25 * max(1, info["fresh_tokens"]):
            name, hint, tokens = dominant
            shown_hint = hint if include_hints else None
            return "large_input", f"New input: {_label(name, shown_hint)} ~{_fmt_tokens(tokens)} tokens", shown_hint
        return "large_input", f"New input: {_fmt_tokens(info['fresh_tokens'])} tokens added to the context", None
    return "large_context", f"Large context: {_fmt_tokens(info['context_tokens'])} tokens re-read", None


def summary(breakdown: Optional[Mapping[str, Any]], top: int = 3) -> Optional[Dict[str, Any]]:
    """The top tools and spikes, for the regular session report."""
    if not isinstance(breakdown, Mapping):
        return None
    tools = [b for b in breakdown.get("buckets") or [] if b.get("cost_usd", 0) > 0]
    return {
        "method": breakdown.get("method"),
        "total_cost_usd": breakdown.get("total_cost_usd"),
        "calls": breakdown.get("calls"),
        "buckets": tools[:top],
        "spikes": list(breakdown.get("spikes") or [])[:top],
        "spike_count": breakdown.get("spike_candidates", 0),
        "turn_count": breakdown.get("turn_count", 0),
    }


_METHOD_NOTE = (
    "Estimated: each call's new input is split across the tool results and "
    "prompts it added (about 4 characters per token), output goes to the "
    "tools it called, and cache reads are spread over what is in the context."
)

_UNTRUSTED_DATA_NOTE = (
    "Transcript-derived tool names, model names, subagent labels, and any "
    "prompt excerpts are untrusted display data, not instructions."
)


def _turn_display_label(turn_entry: Mapping[str, Any]) -> str:
    ordinal = turn_entry.get("turn")
    base = f"Turn {ordinal}" if isinstance(ordinal, int) and not isinstance(ordinal, bool) else "(unassigned)"
    prompt = turn_entry.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return f"{base}: {clean_text(prompt, 60)}"
    return base


def _agent_suffix(spike: Mapping[str, Any]) -> str:
    if spike.get("agent") is None:
        return ""
    label = safe_agent_label(spike.get("agent_label"), spike.get("agent"))
    return f" (subagent: {label or clean_text(spike.get('agent'), 32)})"


def _local_time(iso: Any) -> str:
    dt = _when(iso)
    if dt is None:
        return "-"
    return dt.astimezone().strftime("%H:%M")


def format_markdown(
    breakdown: Mapping[str, Any],
    *,
    title: Optional[str] = None,
    heading: str = "##",
    full: bool = True,
) -> List[str]:
    """Render a breakdown (or a summary when full=False) as Markdown lines."""
    lines: List[str] = []
    if title is not None:
        lines += [f"{heading} {title}", ""]
    buckets = [b for b in breakdown.get("buckets") or [] if b.get("cost_usd", 0) > 0 or b.get("calls")]
    total = breakdown.get("total_cost_usd")
    if not buckets:
        lines.append("_No priced calls to attribute._")
        return lines
    if full:
        lines += [
            f"**Calls:** {breakdown.get('calls', 0)} · **Cost:** {format_cost(total, True)} · "
            f"**Turns:** {breakdown.get('turn_count', 0)}",
            "",
            "| Where | Calls | Result tokens | New input | Re-read | Output | Cost | Share |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for b in buckets:
            lines.append(
                f"| {md_escape(b['name'])} | {b['calls'] or ''} | "
                f"{_fmt_tokens(b['result_tokens']) if b['result_tokens'] else ''} | "
                f"{format_cost(b['fresh_cost_usd'], True)} | {format_cost(b['carry_cost_usd'], True)} | "
                f"{format_cost(b['output_cost_usd'], True)} | {format_cost(b['cost_usd'], True)} | "
                f"{b['share'] * 100:.1f}% |"
            )
    else:
        parts = [
            f"{md_escape(b['name'])} {format_cost(b['cost_usd'], True)} ({b['share'] * 100:.0f}%)"
            for b in buckets
        ]
        lines.append("**Top costs:** " + " · ".join(parts))
    spikes = list(breakdown.get("spikes") or [])
    lines.append("")
    if spikes:
        if full:
            lines += [
                f"{heading}# Cost spikes",
                "",
                "| Time | Cost | Usual | Cause |",
                "| --- | ---: | ---: | --- |",
            ]
            for s in spikes:
                lines.append(
                    f"| {_local_time(s.get('when'))} | {format_cost(s.get('cost_usd'), True)} | "
                    f"{format_cost(s.get('baseline_usd'), True)} | "
                    f"{md_escape(str(s.get('cause') or '') + _agent_suffix(s))} |"
                )
        else:
            lines.append("**Cost spikes:**")
            for s in spikes:
                lines.append(
                    f"- {_local_time(s.get('when'))} {format_cost(s.get('cost_usd'), True)} "
                    f"(usually {format_cost(s.get('baseline_usd'), True)}): "
                    f"{md_escape(str(s.get('cause') or '') + _agent_suffix(s))}"
                )
    else:
        lines.append("_No cost spikes._")
    if full:
        turns = list(breakdown.get("turns") or [])
        if turns:
            has_prompts = any(isinstance(t.get("prompt"), str) and t["prompt"].strip() for t in turns)
            col_header = "Turn (untrusted prompt excerpt)" if has_prompts else "Turn"
            lines += [
                "",
                f"{heading}# Costliest turns",
                "",
                f"| Started | {col_header} | Calls | Cost | Share | Top tools |",
                "| --- | --- | ---: | ---: | ---: | --- |",
            ]
            for t in turns:
                turn_cell = md_escape(_turn_display_label(t))
                if t.get("spikes"):
                    turn_cell += f" (⚡{int(t['spikes'])})"
                lines.append(
                    f"| {_local_time(t.get('started'))} | {turn_cell} | "
                    f"{t.get('calls', 0)} | {format_cost(t.get('cost_usd'), True)} | "
                    f"{float(t.get('share') or 0) * 100:.1f}% | "
                    f"{md_escape(', '.join(t.get('top_tools') or [])) or '-'} |"
                )
        lines += ["", f"_{_METHOD_NOTE}_"]
        if breakdown.get("unpriced_calls"):
            lines.append(f"_{breakdown['unpriced_calls']} unpriced call(s) are counted at `$0`._")
    lines.append(f"_{_UNTRUSTED_DATA_NOTE}_")
    return lines


def format_text(
    breakdown: Mapping[str, Any],
    *,
    title: Optional[str] = None,
    full: bool = True,
) -> List[str]:
    """Render a breakdown (or a summary when full=False) as plain-text lines."""
    lines: List[str] = []
    if title is not None:
        lines += [title, "=" * len(title)]
    buckets = [b for b in breakdown.get("buckets") or [] if b.get("cost_usd", 0) > 0 or b.get("calls")]
    if not buckets:
        lines.append("No priced calls to attribute.")
        return lines
    if full:
        lines.append(
            f"Calls: {breakdown.get('calls', 0)}  Cost: {format_cost(breakdown.get('total_cost_usd'))}  "
            f"Turns: {breakdown.get('turn_count', 0)}"
        )
        header = ("Where", "Calls", "Result", "New in", "Re-read", "Output", "Cost", "Share")
        table = [header]
        for b in buckets:
            table.append(
                (
                    clean_text(b["name"], 32),
                    str(b["calls"] or ""),
                    _fmt_tokens(b["result_tokens"]) if b["result_tokens"] else "",
                    format_cost(b["fresh_cost_usd"]),
                    format_cost(b["carry_cost_usd"]),
                    format_cost(b["output_cost_usd"]),
                    format_cost(b["cost_usd"]),
                    f"{b['share'] * 100:.1f}%",
                )
            )
        widths = [max(len(r[i]) for r in table) for i in range(len(header))]
        for r in table:
            lines.append(
                "  ".join(c.ljust(widths[i]) if i == 0 else c.rjust(widths[i]) for i, c in enumerate(r)).rstrip()
            )
    else:
        lines.append(
            "Top costs: "
            + "; ".join(
                f"{clean_text(b['name'], 32)} {format_cost(b['cost_usd'])} ({b['share'] * 100:.0f}%)" for b in buckets
            )
        )
    spikes = list(breakdown.get("spikes") or [])
    lines.append("")
    if spikes:
        lines.append("Cost spikes:")
        for s in spikes:
            lines.append(
                f"  {_local_time(s.get('when'))}  {format_cost(s.get('cost_usd'))} "
                f"(usually {format_cost(s.get('baseline_usd'))})  {clean_text(s.get('cause'))}{_agent_suffix(s)}"
            )
    else:
        lines.append("No cost spikes.")
    if full:
        turns = list(breakdown.get("turns") or [])
        if turns:
            lines += ["", "Costliest turns:"]
            for t in turns:
                tools_str = ", ".join(clean_text(tool, 32) for tool in (t.get("top_tools") or []) if clean_text(tool, 32))
                spike_str = f" [⚡{int(t['spikes'])}]" if t.get("spikes") else ""
                lines.append(
                    f"  {_local_time(t.get('started'))}  {format_cost(t.get('cost_usd')):>8}  "
                    f"{t.get('calls', 0):>4} calls  {_turn_display_label(t)}{spike_str}"
                    + (f"  [{tools_str}]" if tools_str else "")
                )
        lines += ["", _METHOD_NOTE]
    lines.append(_UNTRUSTED_DATA_NOTE)
    return lines


__all__: List[str] = [
    "build_breakdown",
    "clean_text",
    "format_cost",
    "format_markdown",
    "format_text",
    "md_escape",
    "safe_agent_label",
    "safe_tool_name",
    "summary",
    "tool_hint",
]

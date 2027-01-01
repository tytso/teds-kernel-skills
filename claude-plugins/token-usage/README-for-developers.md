# Token Usage Plugin for Claude Code — Developer Guide

Technical reference, architecture overview, MCP tool schemas, environment
variables, and local development workflows for the Claude Code **Token Usage**
plugin. For end-user installation and usage instructions, see
[README.md](README.md).

This is the Claude counterpart of
[`agy-plugins/token-usage`](https://github.com/tytso/agy-token-usage); see
[Differences from the Antigravity plugin](#differences-from-the-antigravity-plugin).

## Repositories & Distribution

- **Primary development repository**:
  [https://github.com/tytso/teds-kernel-skills](https://github.com/tytso/teds-kernel-skills)
  (under `claude-plugins/token-usage/`).
- **Published standalone mirror**:
  [https://github.com/tytso/claude-token-usage](https://github.com/tytso/claude-token-usage),
  kept in sync via `git subtree split` (`.github/workflows/mirror-token-usage.yaml`).
  The mirror contains only this plugin and doubles as its marketplace
  (`.claude-plugin/marketplace.json`, marketplace name `teds-token-usage`), so
  users can install with `/plugin marketplace add` and `/plugin install`.

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues)
and pull requests to [https://github.com/tytso/teds-kernel-skills/pulls](https://github.com/tytso/teds-kernel-skills/pulls).

## Architecture & File Layout

Zero external runtime dependencies: pure Python 3 standard library (Python
3.9+) and a single-file vanilla HTML/CSS/JS MCP App (no `npm` or `pip`
packages required).

- `.claude-plugin/plugin.json` — Plugin manifest and metadata.
- `.claude-plugin/marketplace.json` — One-plugin marketplace definition.
- `skills/token-usage/SKILL.md` — `/token-usage` skill instructions and host
  routing (desktop panel vs. Markdown in chat vs. published artifact).
- `ui/app.html` — Self-contained HTML/CSS/JS MCP App served as
  `ui://token-usage/app-<version>.html` (`text/html;profile=mcp-app`). Includes
  a **Subagents** toggle, an on-demand **Refresh** button, and an **Expand**
  button when the host supports full screen. When the host lets the panel call
  tools, it also shows:
  - **Session | Breakdown | Leaderboard** tabs. The leaderboard has window, sort and size
    filters, Active Days / Streak / Peak Day cards and an activity heatmap
    whose grain follows the window: 15-minute slots for 24h, hourly for 7d,
    6-hour blocks for 30d, and daily for All Time. The sort menu sits on the
    Top Sessions card; click a row to drill into that conversation.
  - a **Gen Speed** card with a sparkline of recent responses.
  - an opt-in **Live** toggle. It refreshes the session every 5 seconds
    without quota checks, and stops after 10 minutes or on the first error.
  - a **⚙** popover that turns the plugin's status line on or off.
- `scripts/mcp_server.py` — Local stdio MCP server. Reads local transcripts,
  runs `claude -p /usage` for quota and caches the results in memory for 30
  seconds, serves the MCP App resource, and exposes usage, leaderboard,
  preference and update tools.
- `scripts/token_usage.py` — Core transcript parser, token/cost/context
  accounting, quota query wrapper, formatters (`text`, `markdown`, `artifact`,
  `html`, `json`, `statusline`), and standalone CLI.
- `scripts/history_index.py` — Incremental local SQLite index for fast warm
  cross-session leaderboard scans and unified rollup exports (see
  [Leaderboard history index](#leaderboard-history-index)).
- `scripts/unified_rollup.py` — Shared Format 1 cross-profile / cross-harness
  SQLite rollup writer, hardened reader, sticky 500k cold-archive rollover, and
  aggregator. Shared byte-for-byte across all three variants.
- `scripts/token_usage_admin.py` — Standalone interactive terminal wizard and
  admin CLI (`enable-unified`, `disable-unified`, `set-label`, `set-host`,
  `export-rollup`, `list-rollups`, `delete-rollup`, `print-rollup-env`,
  `prepare-uninstall`, `install-cli`).
- `scripts/cost_attribution.py` — Cost breakdown engine: splits a session's
  per-call cost across tools and finds the calls and turns where cost spiked.
  Shared byte-for-byte with the other variants.
- `scripts/speed_telemetry.py` — Generation speed (tok/s) from transcript
  timestamps.
- `scripts/preferences.py` — Persists plugin preferences in
  `preferences.json` and manages the `statusLine` entry in
  `~/.claude/settings.json` (backing up and restoring any previous entry).
- `scripts/statusline.py` — Lightweight Claude Code status-line command. Never
  runs `/usage` on refresh.
- `scripts/model_catalog.json` — Bundled USD-per-1M-tokens pricing catalog and
  per-model maximum context window limits.
- `tests/test_token_usage.py` — Unit tests.
- `tests/test_cost_attribution.py` — Tests for the breakdown engine (shared).
- `tests/test_unified_rollup.py` — Tests for Format 1 rollups, archival,
  hardening, and concurrency (shared).

## Accounting & Rendering Details

- **Exact Claude token accounting**: `input_tokens` (uncached),
  `cache_read_input_tokens`, and `cache_creation_input_tokens` are disjoint
  counts: `total = input + cache_read + cache_write + output`. Thinking tokens
  are shown for reference without double-counting. Claude Code repeats a
  response's usage on every transcript line it writes for it; each response is
  counted once. Compaction requests are included.
- **Cost breakdown** (`get_token_usage_breakdown`, `--breakdown`): Computed
  live from one session's transcript; nothing extra is stored. The reader
  records, for each priced call, the tool calls the response made and the
  content its request added (tool results, prompts, the previous response),
  sized from its text. `cost_attribution.py` splits each call's uncached input
  and cache-write cost across that content (scaled to the measured tokens), its
  output cost across the tools it called, and its cache-read cost across what is
  still in the context, so the buckets add up to the total. A spike is a call
  costing at least 3× the median of the previous 20 calls of the same agent and
  at least $0.02 more; its cause is the first of compaction, cache miss (model
  switch, idle gap over the 5-minute cache TTL, or 1 hour when the call
  wrote 1-hour cache, or invalidation), large tool result, long response,
  new input or large context. Hints are short: a file basename, the first word
  of a command, a URL hostname, an MCP server name, or a safe subagent role
  identifier.
- **Pricing**: Per-call, per-model, subagent, and combined USD cost, including
  separate 5-minute and 1-hour cache write rates, prompt-size price tiers, fast
  mode, US-only inference, web searches, and time-phased rates. A pricing entry
  without cache write rates uses Claude's standard multipliers (1.25x input for
  5-minute writes, 2x for 1-hour writes). Unknown/unpriced models are never
  assigned placeholder rates; partial cost totals are suffixed with `+`.
- **KaTeX safety**: In Markdown output, formatted dollar amounts are wrapped in
  inline code spans (e.g. `` `$0.085` ``) instead of backslash-escaped `\$`,
  suppressing KaTeX math parsing in web/desktop renderers without showing a
  literal backslash in terminal UIs.
- **Context window limit resolution**: Resolved in precedence order from
  `--max-context-tokens`, live status line input,
  `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model table. Renders a
  fill bar and a `>= 80%` `/compact` warning.
- **Auto-compact limit**: The fill bar and warning go by the size at which
  Claude Code compacts, reported in `context_window` as
  `auto_compact_limit_tokens`, `auto_compact_limit_source` and
  `auto_compact_used_percent`; `context_window_used_percent` is still a share of
  the model's window. The status line uses the percentage Claude Code sends
  (v2.1.336 or later). Everything else estimates the limit from
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, then user settings, then the default; see
  `resolve_auto_compact_limit()` for what that can miss. The panel's per-call
  detail still shows a share of the model's window.
- **Generation speed**: Each response is timed from the request that started
  it to its last transcript line, so the rate includes time to first token,
  and final text-only replies are measured too. Reports per-model and session
  average, latest, and peak. The status line shows the same average, or falls
  back to the session's `cost.total_api_duration_ms` when no response could be
  timed.
- **Quota**: Runs Claude Code's own `/usage` command non-interactively
  (`claude -p /usage`) and parses its text, including model-specific weekly
  limits. `/usage` makes no model call, so it costs no tokens, and the plugin
  never reads credentials. Set `TOKEN_USAGE_CLAUDE_BIN` if `claude` is not on
  `PATH`. There is no command-line option for this: the skill pre-approves
  running the script, so one would let an injected prompt run any program.
- **Subagent aggregation**: Reads the subagent transcripts Claude Code stores
  with the session, including nested ones, and rolls them into combined totals
  with a main-vs-subagent table. Missing or unreadable transcripts are reported
  under **Inaccessible Subagents** without failing the report.
- **Forked sessions**: A forked session's own report includes the history it
  inherited. `--all` and the leaderboard count shared history once.
- **Artifacts**: `/token-usage artifact` writes the UI as a standalone HTML
  snapshot (`--format html`) and publishes it with Claude Code's `Artifact`
  tool when available. `--format artifact` produces a Markdown dashboard with a
  summary table, Unicode quota progress bars, and low-quota `[!WARNING]`
  alerts.

## MCP Server Reference (`token-usage-mcp`)

The plugin registers a local stdio MCP server. It reads local transcripts and
writes only its own history index and, when asked, the status line entry in
your settings. Only two things leave this computer: quota checks run
`claude -p /usage`, which asks Anthropic for the plan limits, and
`check_token_usage_plugin_update` fetches a manifest from GitHub (see below).
The panel calls the latter whenever ⚙ Preferences is open.

### Tools

- **`get_conversation_token_usage`**
  - `conversation_id` *(string, optional)*: Target session ID.
  - `transcript_path` *(string, optional)*: Explicit `<session-id>.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override the Claude config directory.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query 5-hour/weekly quota via
    `claude -p /usage` (cached for 30 seconds).
  - `force_refresh_quota` *(boolean, default `false`)*: Bypass the 30s cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Text output format (`"artifact"` renders the Markdown dashboard).

- **`get_token_usage_breakdown`** *(read-only)*: Per-tool cost, cost spikes
  and costliest turns for one session. Takes `conversation_id`,
  `transcript_path`, `app_data_dir`, `include_subagents`, `top` (1–50 spikes
  and turns; default 5 spikes, 10 turns) and `format` (`"markdown"` |
  `"artifact"` | `"text"` | `"json"`). The JSON report's `breakdown` holds
  `buckets`, `spikes`, `turns` and a per-call `series` (capped at 2000 points).
  Each `series` point has the call's turn, tokens, cost and speed under short
  keys, which `_build_detailed_turns_and_series` in `cost_attribution.py`
  documents; `series_models` holds each model's name and context window size,
  `series_tools` the tool names, and `series_cut_turns` the turns that lost
  calls to the cap.

- **`get_token_usage_leaderboard`**
  - `window` *(string, default `"all"`)*: `"all"`, `"<N>d"` (`"7d"`, `"30d"`),
    hours (`"48"` or `"48h"`), or a rolling quota bucket (`"5h"`, `"weekly"`,
    `"bucket:<dur>"`, or `"<N>-hour"`).
  - `scope` *(`"harness"` | `"unified"`, default `"harness"`)*: `"harness"` for
    this Claude Code profile only; `"unified"` to combine opted-in local
    profiles and harnesses (requires `unified_rollup` opt-in and cannot be
    combined with an explicit `app_data_dir`).
  - `sort_by` *(`"tokens"` | `"cost"` | `"output"` | `"calls"` | `"cache_savings"` | `"speed"` | `"recent"`, default `"tokens"`)*
  - `limit` *(integer `1..100`, default `10`)*
  - `app_data_dir`, `include_subagents` *(default `true`; passing `false` with
    `scope="unified"` is rejected with an error, and the panel UI locks the
    toggle on)*, `include_quota` *(default `false`)*, `force_refresh_quota`,
    `use_cache` *(default `true`)*, and `format` *(as above)*.

- **`get_token_usage_preferences`** / **`update_token_usage_preferences`**
  *(`statusline`, `prompt_titles`, `dismiss_update_reminder`: boolean; `format`:
  `text` or `json`)*: Inspect or change the plugin's preferences, or snooze the
  in-panel update alert banner for 24 hours in MCP server memory.
  `get_token_usage_preferences` also returns `admin_commands`, `host_config`,
  `unified_rollup`, `profile_label`, and `rollup_dir`. The update tool installs
  or removes the status line. The skill does not pre-approve it, so Claude Code
  asks before it runs.

- **`update_token_usage_security`** *(`prompt_excerpt_policy`: object;
  `panel_permissions`, `detailed_panel_permissions`, `unified_rollup`: boolean;
  `profile_label`: string; `delete_stale_source`: `{harness, source_id}`;
  `format`: `text` or `json`)*: Turn prompt excerpts, panel allow rules, and
  unified rollup on or off, set a profile label, or evict a non-own peer rollup
  stale > 7 days. The skill does not pre-approve it either.

The leaderboard response includes Active Days / Streak / Peak Day figures, a
daily series and, for windows up to 35 days, a `bucket_series` in 15-minute,
hourly or 6-hour buckets (`activity.granularity` says which).

The full report is returned as `structuredContent` only to hosts that
advertise MCP Apps support, because Claude Code shows the model
`structuredContent` in place of the formatted text. On non-JSON responses
(`format != "json"`), it is also attached in `_meta["token-usage/report"]`;
when `format="json"` is requested, the tool returns compact JSON text only to
avoid duplicating the payload.

### Server environment controls

- `TOKEN_USAGE_DISABLE_LEADERBOARD=1` hides the leaderboard tool and makes
  `--leaderboard` fail.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1` limits the MCP tools, both command-line
  scripts and the status line to the session in `CLAUDE_CODE_SESSION_ID`, and
  turns off the leaderboard and `--all`. If requests for the current session
  are refused after switching sessions, restart Claude Code.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` hides both settings tools and blocks
  preference and security-setting writes.
- `TOKEN_USAGE_DISABLE_SELF_UPDATE=1` hides `update_token_usage_plugin` and the
  panel's Update button (the version check still works).
- `TOKEN_USAGE_UPDATE_REPO` / `TOKEN_USAGE_UPDATE_REF` change the GitHub
  repository (`owner/name`) and branch the version check reads (default
  `tytso/claude-token-usage` / `main`). The update itself always comes from the
  marketplace you installed from.
- `TOKEN_USAGE_UPDATE_STATE_DIR` moves the update status and log.
- `TOKEN_USAGE_CLAUDE_BIN` points the updater at a specific CLI binary.

- **`check_token_usage_plugin_update`** *(read-only, network)*
  - Fetches `.claude-plugin/plugin.json` from `raw.githubusercontent.com/tytso/claude-token-usage/main`
    and compares its `version` with the installed one (cached for a day;
    `force: true` bypasses the cache). Also reports `can_update` /
    `cannot_update_reason` and `last_update`, the status of the latest update run.
  - Publish an update by bumping `version` in `.claude-plugin/plugin.json`,
    `PLUGIN_VERSION` in `scripts/preferences.py` (which `SERVER_VERSION` in
    `scripts/mcp_server.py` imports), and `APP_VERSION` in `ui/app.html`: only
    a higher version is offered as an update.

- **`update_token_usage_plugin`** *(destructive)*
  - Starts a detached helper (staged into a private workspace alongside
    `release_manifest.py`, `signature_verify.py`, `trust_state.py`, and
    `_vendor/` and run with `python -I -B`) that verifies the dual-signed
    `token-usage-release.json` envelope and deterministic
    `/releases/download/v<ver>/claude-token-usage-<ver>.zip` archive locally,
    stages the verified files into a versioned subdirectory of a private
    per-profile `teds-token-usage` local marketplace, transitions from any
    remote marketplace with `--keep-data` so `CLAUDE_PLUGIN_DATA` survives, and
    activates offline using the scope `claude plugin list --json` reports. It
    refuses to run unless that listing matches the active `installPath` or
    `readFromFolder`. Claude Code must be restarted to load the new version.
  - Progress is in `$CLAUDE_PLUGIN_DATA/update/status.json`; command output in
    `update.log` and monotonic trust state in `release-trust.json` there.
  - `scripts/self_update.py` is shared byte-for-byte with the Antigravity and
    Codex variants (`tests/test_self_update.py` checks this in the monorepo);
    everything host-specific is in its `HOSTS` table.

### UI Resource

- `ui://token-usage/app-<version>.html` (`text/html;profile=mcp-app`) — Set
  `TOKEN_USAGE_APP_HTML` to point at an alternate file during UI development.
  The URI carries the plugin version because the Claude desktop app caches a
  panel by URI: bump the version when the panel changes, or restart the app to
  see edits made during development.

## CLI Reference (`scripts/token_usage.py`)

```bash
# Uses CLAUDE_CODE_SESSION_ID, else the most recent session (this project first)
python3 scripts/token_usage.py

# Output formats (default: text)
python3 scripts/token_usage.py --format markdown
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Self-contained HTML snapshot. --output only writes under reports/ in the
# plugin data directory ($CLAUDE_PLUGIN_DATA); redirect stdout to write
# anywhere else.
python3 scripts/token_usage.py --format html > token_usage.html

# A specific session, or a different Claude config directory
python3 scripts/token_usage.py --conversation-id <session-id>
python3 scripts/token_usage.py --app-data-dir /path/to/.claude

# Skip quota lookup or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# Override active model max context window size or pricing catalog
python3 scripts/token_usage.py --max-context-tokens 200000
python3 scripts/token_usage.py --pricing-file /path/to/pricing-catalog.json

# Multi-conversation windows (default 24h, custom hours/days, all time, or quota buckets)
python3 scripts/token_usage.py --all
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 30d
python3 scripts/token_usage.py --all all
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly
python3 scripts/token_usage.py --all --hours 5h --format markdown

# Cost breakdown: per-tool cost, spikes and costliest turns (N = spikes/turns)
python3 scripts/token_usage.py --conversation-id <session-id> --breakdown
python3 scripts/token_usage.py --breakdown 10 --format markdown

# Cross-session leaderboard (add --unified for cross-harness / multi-profile)
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --unified --all 30d
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d
python3 scripts/token_usage.py --leaderboard --format markdown --no-quota

# Standalone admin CLI & interactive wizard (Unified, host.json, uninstall)
python3 scripts/token_usage_admin.py
python3 scripts/token_usage_admin.py enable-unified --label "Work"
python3 scripts/token_usage_admin.py list-rollups
python3 scripts/token_usage_admin.py print-rollup-env
python3 scripts/token_usage_admin.py prepare-uninstall --yes

# Preferences and the Claude Code status line
python3 scripts/token_usage.py --show-prefs
python3 scripts/token_usage.py --enable-statusline
python3 scripts/token_usage.py --disable-statusline
```

`--session-id` and `--config-dir` are accepted as aliases for
`--conversation-id` and `--app-data-dir`.

### Status line details

A plugin cannot install a status line by itself, so `--enable-statusline` (or
`update_token_usage_preferences(statusline=true)`) adds a `statusLine` entry
to `~/.claude/settings.json` (`$CLAUDE_CONFIG_DIR/settings.json` when that is
set) and keeps every other setting. If a status line was already configured,
the plugin saves it in its `preferences.json`, and disabling restores it.
Disabling never removes a status line the plugin did not add.
`settings.json` is rewritten with 2-space indentation. Set
`TOKEN_USAGE_DISABLE_PREFS_WRITE=1` to block these writes.

### Panel permission rules

Claude Desktop prompts, with only "Allow once", for every tool call the panel
makes. A plugin cannot declare allow rules, so the user can opt in to having
the MCP server add them to `permissions.allow` in `settings.json`. Starting or
updating the plugin never adds rules.

- `update_token_usage_security(panel_permissions=true)`, or
  `scripts/detailed_report.py --enable-panel-permissions`, adds rules for
  `get_conversation_token_usage`, `get_token_usage_breakdown`,
  `get_token_usage_leaderboard` (which also covers `scope="unified"` reads of
  opted-in local peer rollups once `unified_rollup` is enabled),
  `get_token_usage_preferences` and `check_token_usage_plugin_update`.
- `detailed_panel_permissions=true`, or `--enable-detailed-panel-permissions`,
  adds one for `get_detailed_token_breakdown`. It is refused unless
  `prompt_excerpt_policy` is enabled.

Rules the user lists under `deny` or `ask` are skipped. `preferences.json`
records which rules the plugin added, and turning a setting off removes only
those. Changes take a lock in the plugin data directory because Claude Code may
start several servers at once. `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` blocks them.

Versions 1.3.x added the read-only rules at startup. `ensure_panel_permissions()`
removes them once, unless the user has since opted in, and the next conversation
report carries a one-time notice (`notices` in the JSON, a closing line in
text).

Manual entry (when testing from a checkout, point to your checkout's
`scripts/statusline.py`):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /path/to/claude-plugins/token-usage/scripts/statusline.py"
  }
}
```

## Which Conversations Are Included

`--all` covers sessions that ran on this computer, for the current user, and
labels each with where it ran:

| Session | Included | Transcript location |
| --- | --- | --- |
| Terminal, `claude -p`, IDE extensions | Yes | `~/.claude/projects/` |
| Desktop app, local Code sessions | Yes | `~/.claude/projects/` |
| `claude remote-control` / Remote Control sessions running on this computer | Yes | `~/.claude/projects/` |
| Desktop app, Cowork sessions that keep a local transcript (if any still do) | Yes | `<app data>/Claude/local-agent-mode-sessions/<account>/<org>/local_<id>/.claude/projects/` |
| Desktop app or claude.ai, Cowork and Code sessions in Anthropic's cloud, even when working on a local folder | No | Not on this computer |
| Desktop app or claude.ai, Chat conversations | No | Not on this computer |
| SSH and other remote-host sessions | No | On the remote host; run the script there |

`<app data>` is `~/Library/Application Support` on macOS, `%APPDATA%` on
Windows, and `~/.config` on Linux.

Cowork sessions run in virtual machines, never directly on the host. Picking a
local folder for a Cowork session decides which files it can reach, not where
it runs. A session that works on a local folder is typically split across two
VMs:

- **The agent runs in a cloud VM.** The agent loop runs in a VM in Anthropic's
  cloud, which makes every model call and keeps the transcript. So all of the
  session's tokens are spent there, and none of them are recorded on this
  computer.
- **Commands run in a local VM.** The desktop app runs a small Linux VM on this
  computer (its image is in `<app data>/Claude/vm_bundles/`). The VM mounts the
  folders you picked and runs the shell commands the cloud agent sends it, as
  one-off processes. It makes no model calls, so it uses no tokens. The desktop
  app also copies files the session delivers back into your folder.

The desktop app's logs (`~/Library/Logs/Claude/main.log` on macOS) record each
command the local VM runs as a `[remote-bash]` line. While the local VM is
still downloading, the cloud agent may work on copies of your files that it
uploaded instead.

Such sessions are not in the token totals. `--all` also scans the `local_<id>`
directories above, for Cowork sessions whose transcript is kept on this
computer, but a session that runs as described here leaves none.

Chat conversations (the Chat tab of the desktop app, and claude.ai) run and are
stored on Anthropic's servers. The desktop app keeps only a small browser cache
of them, with no token counts.

Passing `--app-data-dir` limits the scan to that one directory.

## Leaderboard History Index

The leaderboard keeps a local SQLite index of each session's counted responses
(token counts, cost, model, timestamp and generation time, plus the session
title and where it ran; no message text). Its location is chosen as follows:

1. `TOKEN_USAGE_INDEX_DB`, if set.
2. Otherwise `history_index.sqlite3` in the plugin's data directory
   (`${CLAUDE_PLUGIN_DATA}`).
3. When `${CLAUDE_PLUGIN_DATA}` is unset, as when running the script directly,
   the same file under `~/.claude/plugins/data/token-usage-teds-token-usage/`.

The index is never written inside a directory passed with `--app-data-dir`.
The directory is created with mode `0700` and the database with mode `0600`.

- Only sessions whose files changed are re-read on a warm scan.
- Each response is counted once, for the oldest session holding it, so a
  forked session's inherited history is not counted twice. `--all` uses the
  same rule.
- A session whose transcript is later deleted (by `cleanupPeriodDays` or by
  hand) stays in the index and is marked with `†`. To forget all history,
  delete the database file.
- `--no-cache` builds the leaderboard in memory from the transcripts on disk.

## Unified Cross-Profile & Cross-Harness Roll-up

- **Profile isolation**: When `CLAUDE_CONFIG_DIR` points to a non-default
  directory, preferences, `host.json`, `history_index.sqlite3`, and
  `allowed_config_roots()` are strictly isolated to that profile (default
  `~/.claude` and Cowork directories are excluded).
- **Per-profile `host.json`**: CLI-only overrides (`cli_bin`,
  `disable_self_update`, `model_catalog`) stored at `<state_dir>/host.json`
  (`0600` in `0700` dir; managed via `scripts/token_usage_admin.py set-host`).
  Precedence: explicit user env var > `host.json` > host-injected env
  (`CLAUDE_CODE_EXECPATH`) / default. Validation is per key so one
  stale path does not drop valid sibling overrides; symlinks, non-`0600` files,
  or unparseable JSON are ignored fail-closed.
- **Format 1 SQLite rollup (`scripts/unified_rollup.py`)**: Stored as
  `<harness>.<source_id>.sqlite3` (`0600` in `0700` dir, `journal_mode = OFF`,
  zero WAL/SHM sidecars) where `source_id = sha256(host_id || canonical_root)[:16]`.
  Contains exactly two `WITHOUT ROWID` tables: `meta` (`format_version`,
  `harness`, `source_id`, `plugin_version`, `generated_at`, `verified_at`,
  `source_watermark`, `source_seq`, `first_activity`, `last_activity`,
  `pricing_catalog_version` — `"custom"` when custom — `pricing_fingerprint`,
  optional `profile_label`/`host_label`, and `archived_*` scalars once archival
  occurs) and `buckets` (per-session 15-minute UTC timing, randomized opaque
  `session_num`, total tokens, output tokens, call counts, priced call counts,
  and USD cost; never prompts, titles, paths, model names, or real UUIDs).
- **Sticky 500k cold archive rollover**: Active files cap at 500,000 rows;
  older days roll into
  `archive/<harness>.<source_id>.<YYYYMMDD>_<YYYYMMDD>.sqlite3` and stay
  reflected in sticky `archived_*` totals until `disable-unified` /
  `delete-rollup` removes both active and archive files (note: a session active
  both before and after `archived_before` is counted once in `archived_sessions`
  and once in active buckets).
- **Freshness & background refresh**: The own profile is read live; peer files
  track `verified_at` (stale `> 1h` for short windows `<= 24h`, `> 24h` for
  longer windows; non-own peers stale `> 7d` can be evicted via
  `delete_stale_source`). The MCP server spawns short-lived
  `python3 -I scripts/token_usage_admin.py --export-rollup --background`
  children (startup 4s, jittered 15–18m, detached EOF) while foreground
  leaderboard reads fall back to committed WAL snapshots if `.index_refresh.lock`
  is busy.
- **Sharing `TOKEN_USAGE_ROLLUP_DIR` & V2 `rsync` rules**: Use
  `scripts/token_usage_admin.py print-rollup-env` (or monorepo
  `common-plugins/scripts/sync-rollup-env.sh`, read-only by default, `--apply`
  for systemd `environment.d` / macOS `launchctl`). When syncing rollups across
  hosts via `rsync`, exclude `.host_id`, `.*.lock`, `.*.tmp*`, `archive/`, and
  `remotes/`, and **never pass `--inplace`**.

## Environment Variables & Overrides

- `TOKEN_USAGE_ROLLUP_DIR`: Explicit absolute path for the shared unified
  rollup directory (`0700`).
- `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP=1`: Disables unified rollup reads and
  exports completely.

- `CLAUDE_CODE_SESSION_ID`: Current session, auto-detected when run inside
  Claude Code.
- `CLAUDE_CONFIG_DIR`: Claude config directory (default `~/.claude`).
- `CLAUDE_PLUGIN_DATA`: Plugin data directory for `preferences.json` and the
  history index.
- `TOKEN_USAGE_INDEX_DB`: Explicit history index database path.
- `TOKEN_USAGE_CLAUDE_BIN`: Path to the `claude` binary used for `/usage`.
- `TOKEN_USAGE_APP_HTML`: Alternate HTML file served for the UI resource.
- `TOKEN_USAGE_DISABLE_LEADERBOARD`, `TOKEN_USAGE_CURRENT_SESSION_ONLY`,
  `TOKEN_USAGE_DISABLE_PREFS_WRITE`: See
  [Server environment controls](#server-environment-controls).
- `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`: JSON object mapping model IDs or
  prefixes to positive integers (e.g. `{"my-model": 512000}`) to override
  built-in context window limits.
- `TOKEN_USAGE_MODEL_CATALOG` / `TOKEN_USAGE_PRICING_FILE`: Path to a JSON pricing catalog overriding or
  extending `scripts/model_catalog.json` (can also be passed via
  `--model-catalog` / `--pricing-file`).
- `TOKEN_USAGE_MODEL_PRICING`: JSON object mapping model IDs or prefixes to
  `{"input": ..., "cache": ..., "output": ..., "cache_write": ...,
  "cache_write_1h": ...}` rates (USD per 1M tokens). Precedence:
  `TOKEN_USAGE_MODEL_PRICING` > `--pricing-file` > `TOKEN_USAGE_PRICING_FILE` >
  bundled catalog.

Bundled rates come from the
[Claude pricing page](https://platform.claude.com/docs/en/about-claude/pricing),
except Claude 3.x rates, which come from the Antigravity plugin's catalog.

## Differences from the Antigravity Plugin

- **No automatic side pane**: Claude has no equivalent of Antigravity's
  `aux_pane` entrypoint, which opens the panel beside the chat. In the Claude
  desktop app the panel appears in the conversation, and the user moves it to
  another pane.
- **Artifacts are opt-in**: A Claude Code artifact is a page hosted on
  claude.ai rather than a local file, so one is published only when asked for.
- **Default cache write rates**: A pricing entry without cache write rates uses
  Claude's standard multipliers instead of the plain input rate.
- **No Gemini/GPT rates or placeholder model IDs** in the bundled catalog.
- **No precision speed hooks**: Antigravity's optional Tier 2 hooks are not
  ported. Claude Code transcripts time every response, so speed comes from
  them, with the status line payload's API duration as a fallback. There is no
  in-flight timer.
- **No sidebar entrypoints**: Claude has no host entrypoint API, so there is no
  `aux_pane` / `global` entrypoint and no sidebar preference.
- **Leaderboards are kept across transcript cleanup**: The history index keeps
  sessions whose transcripts Claude Code has deleted, marked `†`.

## Compatibility Notes

- Claude Code's transcript format and `/usage` text are internal and can
  change between releases. This version was checked against Claude Code
  2.1.357.
- Claude Code deletes terminal transcripts after 30 days by default
  (`cleanupPeriodDays`). Desktop app transcripts are kept unless
  `desktopSessionCleanupPeriodDays` is set.

## Local Development, Validation & Testing

### Installing from a Local Checkout

Use an absolute path:

```bash
claude plugin marketplace add /path/to/claude-plugins/token-usage
```

```bash
claude plugin install token-usage@teds-token-usage
```

When installed from a local path, the plugin runs in place from its source
directory, so keep that directory where it is (and its volume mounted).
Changes to it take effect the next time the plugin is loaded (`/reload-plugins`
in the CLI, or a new Code session in the desktop app).

### Trying It Without Installing

To load the plugin for a single CLI session:

```bash
claude --plugin-dir /path/to/claude-plugins/token-usage
```

### Validating & Running Tests

Validate the manifests and layout:

```bash
claude plugin validate --strict /path/to/claude-plugins/token-usage
```

Run the unit test suite from `claude-plugins/token-usage/`:

```bash
python3 -m unittest discover -s tests
```

# Token Usage Plugin for Antigravity — Developer Guide

Technical reference, architecture overview, MCP tool schemas, environment
variables, and local development workflows for the Antigravity **Token Usage**
plugin. For end-user installation and usage instructions, see
[README.md](README.md).

## Repositories & Distribution

- **Primary development repository**:
  [https://github.com/tytso/teds-kernel-skills](https://github.com/tytso/teds-kernel-skills)
  (under `agy-plugins/token-usage/`).
- **Published standalone mirror**:
  [https://github.com/tytso/agy-token-usage](https://github.com/tytso/agy-token-usage),
  kept in sync via `git subtree split` (`.github/workflows/mirror-token-usage.yaml`)
  so users can install the plugin directly with `agy plugin install`.

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues)
and pull requests to [https://github.com/tytso/teds-kernel-skills/pulls](https://github.com/tytso/teds-kernel-skills/pulls).

## Architecture & File Layout

Zero external runtime dependencies: pure Python 3 standard library (Python
3.9+) and a single-file vanilla HTML/CSS/JS MCP App (no `npm` or `pip`
packages required).

- `plugin.json` — Plugin manifest, metadata, and suggested prompts.
- `mcp_config.json` — Local stdio MCP server registration (`token-usage-mcp`).
- `hooks.json` — Optional `PreInvocation` / `Stop` hooks (disabled by default;
  toggled via preferences).
- `skills/token-usage/SKILL.md` — `/token-usage` skill instructions and host
  routing (App side panel vs. Artifacts fallback vs. plain Markdown).
- `ui/app.html` — Self-contained HTML/CSS/JS MCP App served as
  `ui://token-usage/app.html` (`text/html;profile=mcp-app`) with an `aux_pane`
  entrypoint (**Session | Breakdown | Leaderboard** switcher) and a toggleable `global`
  left-sidebar entrypoint. Includes a **Subagents** toggle, an opt-in **Live**
  watch toggle (no background polling by default), on-demand **Refresh**, and a
  **⚙** Preferences popover.
- `scripts/mcp_server.py` — Local stdio MCP server. Reads local transcripts,
  runs `agy usage --json` for quota and caches the results in memory for 30
  seconds, serves the MCP App resource, and exposes usage, leaderboard,
  preference and update tools.
- `scripts/token_usage.py` — Core transcript parser, token/cost/context
  accounting, quota query wrapper, formatters (`markdown`, `artifact`, `json`,
  `text`, `statusline`), and standalone CLI.
- `scripts/history_index.py` — Incremental local SQLite index stored in
  `$PLUGIN_DATA` (or `~/.gemini/config/`) enabling sub-50ms warm cross-session
  leaderboard scans, Active Days / Streak / Peak Day KPIs, and daily activity
  heatmap data.
- `scripts/cost_attribution.py` — Cost breakdown engine: splits a session's
  per-call cost across tools and finds the calls and turns where cost spiked.
  Shared byte-for-byte with the other variants.
- `scripts/speed_telemetry.py` & `scripts/telemetry_hook.py` — 3-tier
  progressive generation speed (tok/s) pipeline:
  1. **Tier 1 (passive, default, zero overhead)**: Estimates effective tok/s
     from transcript step timestamps on tool-calling turns (works retroactively
     across all existing sessions).
  2. **Tier 2 (opt-in via `hooks.json`, disabled by default)**: Millisecond-accurate
     `PreInvocation` + `Stop` timing with exact `step_index` join, final
     text-turn coverage, and live in-flight elapsed timer. Enabled via the
     **⚙** Preferences popover or `--set-pref precision_speed_hooks=true`.
  3. **Tier 3**: Opportunistically reads host `statusLine` streaming speed
     fields when present and pairs with the opt-in **Live** watch toggle in the
     side panel.
- `scripts/preferences.py` — Persists plugin preferences in
  `$PLUGIN_DATA/preferences.json`, synchronizes `hooks.json` when
  `precision_speed_hooks` changes, and manages `~/.gemini/antigravity-cli/settings.json`
  for `agy_statusline` (backing up and restoring any previous `statusLine`
  entry).
- `scripts/statusline.py` — Lightweight `agy` TUI status-line provider. Reads
  `context_window.context_window_size` from stdin when provided and never
  invokes `agy usage --json` on status-line refresh ticks.
- `scripts/model_catalog.json` — Bundled USD-per-1M-tokens pricing catalog
  (supporting time-phased rates, billing channels, and placeholder ID
  resolution) and per-model maximum context window limits.
- `tests/test_token_usage.py` — Unit tests.
- `tests/test_cost_attribution.py` — Tests for the breakdown engine (shared).

## Accounting & Rendering Details

- **Exact Antigravity token accounting**: `input_tokens` (uncached) and
  `cache_read_tokens` are disjoint counts:
  `total = input + cache_read + cache_write + output`. `thinking_tokens` are
  already included in `output_tokens` and displayed for reference without
  double-counting.
- **Cost breakdown** (`get_token_usage_breakdown`, `--breakdown`): Computed
  live from one conversation's transcript; nothing extra is stored. The reader
  records, for each priced call, the tool calls the response made and the
  content its request added (tool results, prompts, the previous response),
  sized from its text. `cost_attribution.py` splits each call's uncached input
  and cache-write cost across that content (scaled to the measured tokens), its
  output cost across the tools it called, and its cache-read cost across what is
  still in the context, so the buckets add up to the total. A spike is a call
  costing at least 3× the median of the previous 20 calls of the same agent and
  at least $0.02 more; its cause is the first of compaction, cache miss (model
  switch, idle gap—agy logs no cache TTL, so no TTL is claimed—or invalidation),
  large tool result, long response, new input or large context. Hints are short:
  a file basename, the first word of a command, a URL hostname, an MCP server
  name, or a safe subagent role identifier. Agy subagents are read from their
  own transcripts, and `CHECKPOINT` compaction steps reset the context ledger.
- **Pricing & KaTeX safety**: Unknown/unpriced models are never assigned
  placeholder rates; partial cost totals are suffixed with `+`. In Markdown and
  Artifacts output, literal `$` is escaped as `\$` for KaTeX safety.
- **Context window limit resolution**: Resolved in precedence order from
  `--max-context-tokens`, live `statusLine` stdin telemetry,
  `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model catalog. Renders a
  fill bar and a `>= 80%` `/compact` warning in the Artifacts dashboard and
  side panel.
- **Subagent aggregation**: Discovers `invoke_subagent` and `run_workflow`
  child conversations, falling back to `transcript_full.jsonl` when
  `transcript.jsonl` entries are truncated. Unreadable child transcripts (e.g.,
  blocked by sandbox permissions) are reported under **Inaccessible Subagents**
  without failing the report.
- **Artifacts-tab fallback (`format: "artifact"`)**: Because Remote Control
  (`antigravity.google.com`) and headless `agy` daemons do not mount `ui://`
  MCP App iframes, `format: "artifact"` produces GitHub Flavored Markdown with
  summary tables, Unicode quota progress bars, and low-quota `[!WARNING]`
  alerts written to `<Artifact Directory Path>/token_usage.md`.

## MCP Server Reference (`token-usage-mcp`)

The local stdio server exposes seven tools and one UI resource:

### Tools

- **`get_conversation_token_usage`**
  - `conversation_id` *(string, optional)*: Target conversation UUID.
  - `transcript_path` *(string, optional)*: Explicit `transcript.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override Antigravity app data root.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query 5-hour/weekly quota via
    `agy usage --json` (cached in-memory for 30s).
  - `force_refresh_quota` *(boolean, default `false`)*: Bypass the 30s quota
    cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Output format.

- **`get_token_usage_breakdown`** *(read-only)*: Per-tool cost, cost spikes
  and costliest turns for one conversation. Takes `conversation_id`,
  `transcript_path`, `app_data_dir`, `include_subagents`, `top` (1–50 spikes
  and turns; default 5 spikes, 10 turns) and `format` (`"markdown"` |
  `"artifact"` | `"text"` | `"json"`). The JSON report's `breakdown` holds
  `buckets`, `spikes`, `turns` and a per-call `series` (capped at 2000 points).
  In the Antigravity App it opens the side panel (`aux_pane`) on the Breakdown
  tab.
- **`get_token_usage_leaderboard`**
  - `window` *(string, default `"all"`)*: `"all"`, `"<N>d"` (`"7d"`, `"30d"`,
    `"90d"`), `"24h"`, `"5h"`, `"weekly"`, or positive hours.
  - `sort_by` *(`"tokens"` | `"cost"` | `"output"` | `"calls"` | `"cache_savings"` | `"recent"`, default `"tokens"`)*:
    Ranking metric.
  - `limit` *(integer `1..100`, default `10`)*: Top-N sessions to return.
  - `include_subagents` *(boolean, default `true`)*: Roll subagents into their
    parent session.
  - `include_quota` *(boolean, default `false`)*: Include rolling quota summary.
  - `use_cache` *(boolean, default `true`)*: Use the incremental SQLite index
    cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Output format.

- **`get_token_usage_preferences`** / **`update_token_usage_preferences`**
  - Available to both chat/agent callers and the App UI for reading and
    updating `show_sidebar_entrypoint`, `precision_speed_hooks`, and
    `agy_statusline`.

- **`check_token_usage_plugin_update`** *(read-only, network)*
  - Fetches `plugin.json` from `raw.githubusercontent.com/tytso/agy-token-usage/main`
    and compares its `version` with the installed one (cached for a day;
    `force: true` bypasses the cache). Also reports `can_update` /
    `cannot_update_reason` and `last_update`, the status of the latest update run.
  - Publish an update by bumping `version` in `plugin.json` (and
    `SERVER_VERSION` in `scripts/mcp_server.py`): only a higher version is
    offered as an update.

- **`update_token_usage_plugin`** *(destructive; hidden when
  `TOKEN_USAGE_DISABLE_SELF_UPDATE=1`)*
  - Starts a detached helper (a private copy of `scripts/self_update.py`) that
    downloads the `main` tarball from `codeload.github.com`, extracts it while
    rejecting links and `..` paths, runs `agy plugin validate --strict`, backs
    up the installed copy, then runs `agy plugin uninstall token-usage` and
    `agy plugin install <new copy>`. If the install fails it reinstalls the
    backup. It refuses to run unless the server is running from the copy that
    `agy plugin list --json` reports, so a workspace-discovered development
    checkout is never touched.
  - Progress is in `~/.gemini/config/token-usage-update/status.json`; output in
    `update.log` there. If `ANTIGRAVITY_CSRF_TOKEN` is in the environment, the
    helper asks the local language server to reload the MCP server afterwards.
  - `scripts/self_update.py` is written to be shared unchanged by the Claude
    Code and Codex variants: everything host-specific is in its `HOSTS` table.

### UI Resource

- `ui://token-usage/app.html` (`text/html;profile=mcp-app`) — Set
  `TOKEN_USAGE_APP_HTML` to point at an alternate file during UI development.

## CLI Reference (`scripts/token_usage.py`)

```bash
# Auto-detects ANTIGRAVITY_CONVERSATION_ID / ANTIGRAVITY_APP_DATA_DIR and queries quota
python3 scripts/token_usage.py

# Output formats
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format text
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Skip quota lookup or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# Override active model max context window size or pricing catalog
python3 scripts/token_usage.py --max-context-tokens 256000
python3 scripts/token_usage.py --pricing-file /path/to/pricing-catalog.json

# Multi-conversation windows (default 24h, custom hours/days, or quota buckets)
python3 scripts/token_usage.py --all
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 30d
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly
python3 scripts/token_usage.py --all --hours 5h --format text

# Cost breakdown: per-tool cost, spikes and costliest turns (N = spikes/turns)
python3 scripts/token_usage.py --breakdown
python3 scripts/token_usage.py --breakdown 10 --format markdown

# Historical cross-session leaderboard
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d
python3 scripts/token_usage.py --leaderboard --format artifact --no-quota

# Inspect or toggle preferences ($PLUGIN_DATA/preferences.json)
python3 scripts/token_usage.py --show-prefs
python3 scripts/token_usage.py --set-pref show_sidebar_entrypoint=false
python3 scripts/token_usage.py --set-pref precision_speed_hooks=true
python3 scripts/token_usage.py --set-pref agy_statusline=true

# Manage agy TUI live status line in ~/.gemini/antigravity-cli/settings.json
python3 scripts/token_usage.py --enable-statusline
python3 scripts/token_usage.py --disable-statusline
```

Manual `statusLine` entry in `~/.gemini/antigravity-cli/settings.json` (when
testing from a workspace checkout, point to your checkout's `scripts/statusline.py`):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /path/to/token-usage/scripts/statusline.py",
    "enabled": true
  }
}
```

## Environment Variables & Overrides

- `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_APP_DATA_DIR`: Auto-detected by
  `scripts/token_usage.py` when run inside Antigravity.
- `PLUGIN_DATA`: Base directory for `preferences.json` and the SQLite history
  index (falls back to `~/.gemini/config/`).
- `TOKEN_USAGE_HIDE_SIDEBAR=1`: Hides the `global` left-sidebar leaderboard
  entrypoint (equivalent to `show_sidebar_entrypoint=false`).
- `TOKEN_USAGE_DISABLE_LEADERBOARD=1`: Hides the leaderboard tool and makes
  `--leaderboard` fail.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1`: Limits the MCP tools, both command-line
  scripts and the status line to the conversation in
  `ANTIGRAVITY_CONVERSATION_ID`, and turns off the leaderboard and `--all`.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1`: Hides both settings tools and blocks
  preference and security-setting writes.
- `TOKEN_USAGE_DISABLE_SELF_UPDATE=1`: Hides `update_token_usage_plugin` and the
  Update button (the version check still works).
- `TOKEN_USAGE_UPDATE_REPO` / `TOKEN_USAGE_UPDATE_REF`: Update from another
  GitHub repository (`owner/name`) or branch/tag instead of
  `tytso/agy-token-usage` / `main`, e.g. to test a release before publishing it.
  The panel's Update button then asks for confirmation, naming the source,
  instead of updating in one click.
- `TOKEN_USAGE_UPDATE_STATE_DIR`: Where the update status and log are kept
  (default `~/.gemini/config/token-usage-update`).
- `TOKEN_USAGE_APP_HTML`: Path to an alternate HTML file served for
  `ui://token-usage/app.html` during UI development.
- `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`: JSON object mapping model IDs or prefixes
  to positive integers (e.g. `{"my-model": 512000}`) to override built-in
  context window limits.
- `TOKEN_USAGE_MODEL_CATALOG` / `TOKEN_USAGE_PRICING_FILE`: Path to a JSON
  catalog overriding or extending `scripts/model_catalog.json` (can also be
  passed via `--model-catalog` / `--pricing-file`).
- `TOKEN_USAGE_BILLING_CHANNEL`: Selects an alternate billing channel (e.g.
  `anthropic_direct`, `openai_direct`) when defined in the catalog.
- `TOKEN_USAGE_MODEL_PRICING`: JSON object mapping model IDs or prefixes to
  `{"input": ..., "cache": ..., "output": ..., "cache_write": ...}` rates
  (USD per 1M tokens). Precedence:
  `TOKEN_USAGE_MODEL_PRICING` > `--pricing-file` > `TOKEN_USAGE_PRICING_FILE` >
  bundled `scripts/model_catalog.json`.

## Local Development, Reloading, Validation & Testing

### Installing from a Local Checkout

Workspace discovery is enabled in `teds-kernel-skills` via `.agents/plugins.json`.
To install or update the global copy (`~/.gemini/config/plugins/token-usage`)
from a local checkout:

```bash
agy plugin install /path/to/token-usage
```

*(If already installed, run `agy plugin uninstall token-usage` first.)*

### Reloading the Running MCP Server

After editing `scripts/mcp_server.py` or `ui/app.html`, restart
`token-usage_token-usage-mcp` from **MCP Servers** settings, restart
Antigravity, or ask the running language server to refresh just this server:

```bash
curl -sf -H "Content-Type: application/json" \
  -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" \
  -d '{"serverName": "token-usage_token-usage-mcp"}' \
  "http://${ANTIGRAVITY_LS_ADDRESS:-localhost:5387}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
```

### Validating & Running Tests

Validate the plugin manifest and layout:

```bash
agy plugin validate --strict /path/to/token-usage
```

Run the unit test suite from `agy-plugins/token-usage/`:

```bash
python3 -m unittest discover -s tests
```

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
- `scripts/history_index.py` — Incremental local SQLite index
  (`history_index_v3.sqlite3`) stored in the unified default state directory
  `~/.gemini/config/token-usage/` (or isolated `$PLUGIN_DATA` for alternate
  profiles) enabling sub-50ms warm cross-session leaderboard scans, Active Days
  / Streak / Peak Day KPIs, daily/sub-day heatmaps, and unified rollup exports.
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
  `~/.gemini/config/token-usage/preferences.json` (or `$PLUGIN_DATA/preferences.json`
  for isolated alternate profiles), synchronizes `hooks.json` when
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
- `tests/test_unified_rollup.py` — Tests for Format 1 rollups, archival,
  hardening, and concurrency (shared).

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
  Artifacts output, formatted dollar amounts are wrapped in inline code spans
  (e.g. `` `$0.085` ``) instead of backslash-escaped `\$`, which suppresses
  KaTeX math parsing in web/desktop renderers without showing a literal
  backslash in terminal UIs.
- **Context window limit resolution**: Resolved in precedence order from
  `--max-context-tokens`, live `statusLine` stdin telemetry,
  `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model catalog. Renders a
  fill bar and a `>= 80%` `/compact` warning in the Artifacts dashboard and
  side panel.
- **Auto-compact limit**: The fill bar and warning go by the size at which
  Antigravity compacts, when it is known, reported in `context_window` as
  `auto_compact_limit_tokens`, `auto_compact_limit_source` and
  `auto_compact_used_percent`; `context_window_used_percent` is still a share of
  the model's window. The status line uses the percentage `agy` sends.
  Everything else knows the limit only from `AGY_CLI_AUTO_COMPACT_OVERRIDE`. The
  panel's per-call detail still shows a share of the model's window.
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

The local stdio server exposes nine tools and one UI resource:

### Tools

- **`get_conversation_token_usage`**
  - `conversation_id` *(string, optional)*: Target conversation UUID.
  - `transcript_path` *(string, optional)*: Explicit `transcript.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override Antigravity app data root.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query rolling quota via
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
  Each `series` point has the call's turn, tokens, cost and speed under short
  keys, which `_build_detailed_turns_and_series` in `cost_attribution.py`
  documents; `series_models` holds each model's name and context window size,
  `series_tools` the tool names, and `series_cut_turns` the turns that lost
  calls to the cap.
  In the Antigravity App it opens the side panel (`aux_pane`) on the Breakdown
  tab.
- **`get_detailed_token_breakdown`** *(read-only, opt-in)*: Same inputs as
  `get_token_usage_breakdown`, adding bounded (up to 60-char) user-prompt
  excerpts alongside turn numbers and timestamps. Requires prior opt-in in
  `prompt_excerpt_policy` via `update_token_usage_security` (or the panel's
  consent flow) for the target conversation and root.
- **`get_token_usage_leaderboard`**
  - `window` *(string, default `"all"`)*: `"all"`, `"<N>d"` (`"7d"`, `"30d"`,
    `"90d"`), positive hours (`"24h"`), or a rolling quota bucket (`"5h"`,
    `"weekly"`, `"bucket:<dur>"` such as `"bucket:20h"`, or `"<N>-hour"`).
  - `scope` *(`"harness"` | `"unified"`, default `"harness"`)*: `"harness"` for
    this Antigravity profile only; `"unified"` to combine opted-in local
    profiles and harnesses (requires `unified_rollup` opt-in and cannot be
    combined with an explicit `app_data_dir`).
  - `sort_by` *(`"tokens"` | `"cost"` | `"output"` | `"calls"` | `"cache_savings"` | `"recent"`, default `"tokens"`)*:
    Ranking metric.
  - `limit` *(integer `1..100`, default `10`)*: Top-N sessions to return.
  - `include_subagents` *(boolean, default `true`)*: Roll subagents into their
    parent session (must be `true` in Unified mode; passing `false` with
    `scope="unified"` is rejected with an error, and the panel UI locks the
    toggle on).
  - `include_quota` *(boolean, default `false`)*: Include rolling quota summary.
  - `use_cache` *(boolean, default `true`)*: Use the incremental SQLite index
    cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Output format.

- **`get_token_usage_preferences`** / **`update_token_usage_preferences`**
  - Available to both chat/agent callers and the App UI for reading and
    updating `show_sidebar_entrypoint`, `precision_speed_hooks`, and
    `agy_statusline`, as well as `dismiss_update_reminder` (boolean; snoozes
    the in-panel update alert banner for 24 hours in MCP server memory).
    `get_token_usage_preferences` also returns `admin_commands` (pre-resolved
    terminal commands), `host_config`, `unified_rollup`, `profile_label`, and
    `rollup_dir`.

- **`update_token_usage_security`**
  - Manages `prompt_excerpt_policy`, `unified_rollup` (boolean; disabling
    deletes active and archived rollup files), `profile_label` (1–32 safe ASCII
    chars or `""` to clear), and `delete_stale_source`
    (`{"harness", "source_id"}`, strictly limited to non-own available peers
    stale > 7 days).

- **`check_token_usage_plugin_update`** *(read-only, network)*
  - Fetches `plugin.json` from `raw.githubusercontent.com/tytso/agy-token-usage/main`
    and compares its `version` with the installed one (cached for a day;
    `force: true` bypasses the cache). Also reports `can_update` /
    `cannot_update_reason` and `last_update`, the status of the latest update run.
  - Publish an update by bumping `version` in `plugin.json`, `PLUGIN_VERSION`
    in `scripts/preferences.py` (which `SERVER_VERSION` in
    `scripts/mcp_server.py` imports), and `APP_VERSION` in `ui/app.html`: only
    a higher version is offered as an update.

- **`update_token_usage_plugin`** *(destructive; hidden when
  `TOKEN_USAGE_DISABLE_SELF_UPDATE=1`)*
  - Starts a detached helper (staged into a private workspace alongside
    `release_manifest.py`, `signature_verify.py`, `trust_state.py`, and
    `_vendor/` and run with `python -I -B`) that fetches the dual-signed
    `token-usage-release.json` envelope and deterministic
    `/releases/download/v<ver>/agy-token-usage-<ver>.zip` archive, verifies
    both Ed25519 and ML-DSA-65 signatures (plus any cumulative key-transition
    chain) and the archive SHA-256 locally, runs `agy plugin validate --strict`,
    backs up the installed copy, then runs `agy plugin uninstall token-usage`
    and `agy plugin install <new copy>`. If the install or confirmation fails it
    restores the backup. It refuses to run unless the server is running from the
    copy that `agy plugin list --json` reports, so a workspace-discovered
    development checkout is never touched.
  - Progress is in `~/.gemini/config/token-usage-update/status.json`; output in
    `update.log` and monotonic trust state in `release-trust.json` there. If
    `ANTIGRAVITY_CSRF_TOKEN` is in the environment, the helper asks the local
    language server to reload the MCP server afterwards.
  - `scripts/self_update.py` is shared byte-for-byte with the Claude Code and
    Codex variants: everything host-specific is in its `HOSTS` table.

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

# Historical cross-session leaderboard (add --unified for cross-harness totals)
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --unified --all 30d
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d
python3 scripts/token_usage.py --leaderboard --format artifact --no-quota

# Standalone admin CLI & interactive wizard (Unified, host.json, uninstall)
python3 scripts/token_usage_admin.py
python3 scripts/token_usage_admin.py enable-unified --label "Work"
python3 scripts/token_usage_admin.py list-rollups
python3 scripts/token_usage_admin.py print-rollup-env
python3 scripts/token_usage_admin.py prepare-uninstall --yes

# Inspect or toggle preferences (~/.gemini/config/token-usage/preferences.json or $PLUGIN_DATA/preferences.json)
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

## Unified Cross-Profile & Cross-Harness Roll-up

### Default Antigravity Profile vs Isolated Alternate Profiles

- **Default Antigravity profile**: Desktop (`~/.gemini/antigravity`), CLI
  (`~/.gemini/antigravity-cli`), and IDE (`~/.gemini/antigravity-ide`) share a
  single state directory (`~/.gemini/config/token-usage/`) holding one
  `preferences.json`, one `host.json`, and one `history_index_v3.sqlite3`,
  exporting a single `Antigravity` rollup row without double-counting. On first
  read from a 1.5.0 install, legacy per-surface preferences are migrated once
  fail-closed (ignoring symlinks/corrupt files).
- **Alternate profiles**: Setting `PLUGIN_DATA` to a custom root outside the
  built-in default surfaces creates a strictly isolated profile with its own
  `preferences.json`, `host.json`, `history_index_v3.sqlite3`, disjoint
  `allowed_app_data_roots()`, and its own rollup file.

### Per-Profile `host.json` Overrides

CLI-only per-profile configuration stored at `<state_dir>/host.json` (`0600` in
a `0700` directory; never written by MCP tools). Managed via
`scripts/token_usage_admin.py set-host`. Supported keys: `cli_bin`,
`cli_settings_path`, `disable_quota`, `disable_self_update`, and
`model_catalog`. Precedence is explicit user env var > `host.json` >
host-injected env (`ANTIGRAVITY_AGENTAPI_EXE`) / default.
Validation is per key so one stale path does not drop valid sibling overrides;
symlinks, non-`0600` files, unknown/invalid keys, or unparseable JSON are
ignored fail-closed with a warning.

### Format 1 Rollup Schema, Archival, Freshness & Multi-Host Sync

- **Location & identity**: Default rollup dir is
  `${XDG_DATA_HOME:-~/.local/share}/token-usage/rollups` (Linux),
  `~/Library/Application Support/token-usage/rollups` (macOS), or
  `%LOCALAPPDATA%\token-usage\rollups` (Windows), overridable via
  `TOKEN_USAGE_ROLLUP_DIR` (absolute path required; relative paths are rejected).
  Active files are named `<harness>.<source_id>.sqlite3` (`0600` in `0700` dir)
  where `source_id = sha256(host_id || canonical_root)[:16]`.
- **Schema (`format_version = "1"`)**: `journal_mode = OFF` (zero WAL/SHM
  sidecars) with exactly two `WITHOUT ROWID` tables (`meta` and `buckets`):
  - `meta(k TEXT PRIMARY KEY, v TEXT)`: stores `format_version`, `harness`,
    `source_id`, `plugin_version`, `generated_at`, `verified_at`,
    `source_watermark`, `source_seq`, `first_activity`, `last_activity`,
    `pricing_catalog_version` (`"custom"` when any custom catalog or override
    is active), `pricing_fingerprint` (`"custom|sha256:<hex>"` when custom),
    optional `profile_label` / `host_label`, and `archived_before` +
    `archived_*` totals once archival occurs.
  - `buckets(bucket TEXT, session_num INTEGER, total_tokens INTEGER, output_tokens INTEGER, calls INTEGER, priced_calls INTEGER, cost_usd REAL)`
  - Privacy: contains per-session 15-minute UTC timing, opaque randomized
    `session_num`, token counts, output tokens, call counts, priced call counts,
    USD cost, `first_activity`/`last_activity`, `plugin_version`,
    `pricing_catalog_version` (`"custom"` when custom), and optional
    `profile_label`; never prompts, titles, paths, model names, or real session
    UUIDs.
- **Sticky 500k cold archive rollover**: Active files are capped at 500,000
  rows. When an export exceeds the limit, rows older than the cutoff day roll
  into `archive/<harness>.<source_id>.<YYYYMMDD>_<YYYYMMDD>.sqlite3`, `meta`
  records `archived_before` and sticky `archived_*` totals, and future exports
  skip pre-cutoff rows (note: a session active both before and after
  `archived_before` is counted once in `archived_sessions` and once in active
  buckets). `disable-unified` / `delete-rollup` removes both active and
  archived files.
- **Freshness & background refresh**: The own profile is always read live; peer
  files show `verified_at` freshness (marked stale after `> 1h` for short
  windows `<= 24h`, or `> 24h` for longer windows; non-own peers stale `> 7d`
  may be evicted via `delete_stale_source`). The MCP server spawns
  short-lived `python3 -I scripts/token_usage_admin.py --export-rollup --background`
  children (startup 4s, jittered 15–18m, and detached EOF export) while
  foreground reads fall back to committed WAL snapshots if the index lock is
  busy.
- **Sharing `TOKEN_USAGE_ROLLUP_DIR` with desktop apps**: Run
  `scripts/token_usage_admin.py print-rollup-env` (or the monorepo helper
  `common-plugins/scripts/sync-rollup-env.sh` — read-only by default,
  `--apply` for systemd `environment.d` / macOS `launchctl`).
- **Multi-host sync (`rsync` rules)**: When syncing rollup files into a
  `remotes/` directory on another host, exclude `.host_id`, `.*.lock`,
  `.*.tmp*`, `archive/`, and `remotes/`, and **never use `--inplace`** (so
  readers always observe atomic full-file replacement).

## Environment Variables & Overrides

- `TOKEN_USAGE_ROLLUP_DIR`: Explicit absolute path for the shared unified
  rollup directory (`0700`).
- `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP=1`: Disables all unified rollup reads and
  exports.

- `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_APP_DATA_DIR`: Auto-detected by
  `scripts/token_usage.py` when run inside Antigravity.
- `PLUGIN_DATA`: Base directory for isolated alternate profiles'
  `preferences.json`, `host.json`, and SQLite history index (the default
  Antigravity profile uses `~/.gemini/config/token-usage/`).
- `TOKEN_USAGE_HIDE_SIDEBAR=1`: Hides the `global` left-sidebar leaderboard
  entrypoint (equivalent to `show_sidebar_entrypoint=false`).
- `TOKEN_USAGE_DISABLE_LEADERBOARD=1`: Hides the leaderboard tool and makes
  `--leaderboard` fail.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1`: Limits the MCP tools, both command-line
  scripts and the status line to the conversation in
  `ANTIGRAVITY_CONVERSATION_ID`, and turns off the leaderboard and `--all`.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1`: Hides both settings tools and blocks
  preference and security-setting writes.
- `TOKEN_USAGE_DISABLE_QUOTA=1`: Skips `agy usage --json` quota lookups (can
  also be set per profile in `host.json` as `"disable_quota": true`).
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

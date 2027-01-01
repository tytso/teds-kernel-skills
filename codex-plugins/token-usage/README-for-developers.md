# Token Usage Plugin for Codex — Developer Guide

Technical reference, architecture overview, MCP tool schemas, environment
variables, and local development workflows for the Codex **Token Usage**
plugin. For end-user installation and usage instructions, see
[README.md](README.md).

This is the Codex counterpart of
[`agy-plugins/token-usage`](https://github.com/tytso/agy-token-usage) and
[`claude-plugins/token-usage`](https://github.com/tytso/claude-token-usage);
see [Differences from the Antigravity plugin](#differences-from-the-antigravity-plugin).

## Repositories & Distribution

- **Primary development repository**:
  [https://github.com/tytso/teds-kernel-skills](https://github.com/tytso/teds-kernel-skills)
  (under `codex-plugins/token-usage/`).
- **Published standalone mirror**:
  [https://github.com/tytso/codex-token-usage](https://github.com/tytso/codex-token-usage),
  kept in sync via `git subtree split` (`.github/workflows/mirror-token-usage.yaml`).
  The mirror contains only this plugin and doubles as its marketplace
  (`.agents/plugins/marketplace.json`, marketplace name `teds-token-usage`).

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues)
and pull requests to [https://github.com/tytso/teds-kernel-skills/pulls](https://github.com/tytso/teds-kernel-skills/pulls).

## Architecture & File Layout

Zero external runtime dependencies: Python 3.9+ standard library and a
single-file vanilla HTML/CSS/JS panel.

- `.codex-plugin/plugin.json` — Plugin manifest, interface metadata, and
  default prompts.
- `.agents/plugins/marketplace.json` — One-plugin marketplace definition.
- `.mcp.json` — Local stdio MCP server registration (`token-usage-mcp`),
  passing `${PLUGIN_ROOT}` / `${PLUGIN_DATA}` as `TOKEN_USAGE_PLUGIN_ROOT` /
  `TOKEN_USAGE_PLUGIN_DATA`.
- `skills/token-usage/SKILL.md` — `$token-usage` skill instructions.
- `ui/app.html` — The same Session | Breakdown | Leaderboard MCP App as the Claude plugin,
  served as `ui://token-usage/app-<version>.html` with the Live toggle,
  heatmap and ⚙ status line switch.
- `scripts/mcp_server.py` — Local stdio MCP server and Codex TUI statusline
  provider. Its only network call is the GitHub version check.
- `scripts/token_usage.py` — Rollout parser, token/cost/context accounting,
  plan-limit reader, formatters (`text`, `markdown`, `artifact`, `html`,
  `json`, `statusline`), and standalone CLI.
- `scripts/history_index.py` — Incremental local SQLite index for fast warm
  leaderboard scans and unified rollup exports.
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
- `scripts/speed_telemetry.py` — Generation speed (tok/s) from rollout
  timestamps.
- `scripts/preferences.py` — Persists preferences and manages the
  `status_line_provider` entry in `config.toml`.
- `scripts/statusline.py` — Renders the status line for a snapshot, as Codex
  would.
- `scripts/model_catalog.json` — Bundled OpenAI rates (USD per 1M tokens) and
  model context limits.
- `tests/test_token_usage.py` — Unit tests.
- `tests/test_cost_attribution.py` — Tests for the breakdown engine (shared).
- `tests/test_unified_rollup.py` — Tests for Format 1 rollups, archival,
  hardening, and concurrency (shared).

## Accounting & Rendering Details

- **Exact Codex token accounting**: Counts each `token_usage_record` Codex
  writes once, by response ID. OpenAI counts cached tokens inside input and
  reasoning tokens inside output, so the report shows uncached input as
  `input − cached − cache writes` and totals as `input + output`, which matches
  the thread total Codex itself reports. Rollouts from Codex versions that did
  not write these records fall back to the `token_count` events.
- **Cost breakdown** (`get_token_usage_breakdown`, `--breakdown`): Computed
  live from one thread's transcript; nothing extra is stored. The reader
  records, for each priced call, the tool calls the response made and the
  content its request added (tool results, prompts, the previous response),
  sized from its text. `cost_attribution.py` splits each call's uncached input
  and cache-write cost across that content (scaled to the measured tokens), its
  output cost across the tools it called, and its cache-read cost across what is
  still in the context, so the buckets add up to the total. A spike is a call
  costing at least 3× the median of the previous 20 calls of the same agent and
  at least $0.02 more; its cause is the first of compaction, cache miss (model
  switch, idle gap (Codex logs no cache TTL, so no TTL is claimed), or invalidation), large tool result, long response,
  new input or large context. Hints are short: a file basename, the first word
  of a command, a URL hostname, an MCP server name, or a safe subagent role
  identifier.
- **Pricing & KaTeX safety**: Prices each response with
  `scripts/model_catalog.json`, reports savings from cached input, and marks
  partial totals with `+` when a model is unpriced (unknown models are never
  given placeholder prices). Cache writes default to the input rate. Priority /
  fast service tiers are priced at standard rates. In Markdown output,
  formatted dollar amounts are wrapped in inline code spans (e.g.
  `` `$0.085` ``) instead of backslash-escaped `\$`, suppressing KaTeX math
  parsing in web/desktop renderers without showing a literal backslash in
  terminal UIs.
- **Context window**: Reports the context used by the latest response against
  the model's usable window, both as Codex records them, with a `>= 80%`
  warning. `TOKEN_USAGE_MODEL_CONTEXT_LIMITS` applies only to rollouts that do
  not record a limit.
- **Plan limits**: Codex writes the account's rate limits into its rollouts
  after every response, so the plugin reads them from the newest rollout on
  this computer: no network call, CLI subprocess or credentials. Other windows
  (for example a 30-day free-plan window) are shown with their own length. A
  window whose reset time has passed is shown as reset. The report says when
  Codex last reported the limits, the plan type and any credits. Results are
  cached in the MCP server for 30 seconds.
- **Generation speed**: Times every response from the request that started it
  (the prompt, a tool's output, or the previous response) to the record Codex
  writes when it completes, using the millisecond timestamps on every rollout
  line. Reports per-model and session averages, latest and peak.
- **Subagent aggregation**: Finds the subagent threads a thread spawned
  (including nested ones) from their rollouts' parent links, and Codex's
  thread database when a link is missing, and rolls them into combined totals
  with a main-vs-subagent table.
- **Status line**: The MCP server is a Codex TUI statusline provider. Codex
  refreshes it about once a second; the plugin re-reads the rollout only when
  it changed, and uses the live limit values Codex passes it.

## MCP Server Reference (`token-usage-mcp`)

The plugin registers a local stdio MCP server. It reads local rollouts and
writes only its own preferences and
[history index](#leaderboard-history-index) and, when asked, the status line
entry in `config.toml`. Its only network call is
`check_token_usage_plugin_update`, which fetches a manifest from GitHub (see
below); the panel calls it whenever ⚙ Preferences is open.

### Tools

- **`get_conversation_token_usage`**
  - `conversation_id` *(string, optional)*: Codex thread ID (`$CODEX_THREAD_ID`).
  - `transcript_path` *(string, optional)*: A `rollout-*.jsonl` path under
    `sessions/` or `archived_sessions/`.
  - `app_data_dir` *(string, optional)*: Override the Codex home.
  - `include_subagents` *(boolean, default `true`)*
  - `include_quota` *(boolean, default `true`)*: Plan limits (cached for 30 s).
  - `force_refresh_quota` *(boolean, default `false`)*
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`)*
- **`get_token_usage_breakdown`** *(read-only)*: Per-tool cost, cost spikes
  and costliest turns for one thread
  (code-mode `exec` calls are named after the inner tool). Takes `conversation_id`,
  `transcript_path`, `app_data_dir`, `include_subagents`, `top` (1–50 spikes
  and turns; default 5 spikes, 10 turns) and `format` (`"markdown"` |
  `"artifact"` | `"text"` | `"json"`). The JSON report's `breakdown` holds
  `buckets`, `spikes`, `turns` and a per-call `series` (capped at 2000 points).
  Each `series` point has the call's turn, tokens, cost and speed under short
  keys, which `_build_detailed_turns_and_series` in `cost_attribution.py`
  documents; `series_models` holds each model's name and context window size,
  `series_tools` the tool names, and `series_cut_turns` the turns that lost
  calls to the cap.
- **`get_token_usage_leaderboard`**: `window` (`"all"`, `"<N>d"`, hours,
  `"5h"`, `"weekly"`, `"bucket:<dur>"`, `"<N>-hour"`), `scope` (`"harness"` default, or `"unified"` when opted
  in without an explicit `app_data_dir`), `sort_by` (`tokens`, `cost`, `output`,
  `calls`, `cache_savings`, `speed`, `recent`), `limit` (1–100), `app_data_dir`,
  `include_subagents` (must be `true` in Unified mode; passing `false` with
  `scope="unified"` is rejected with an error, and the panel UI locks the
  toggle on), `include_quota`,
  `force_refresh_quota`, `use_cache`, `format`.
- **`get_token_usage_preferences`** / **`update_token_usage_preferences`**
  *(`statusline`, `prompt_titles`, `dismiss_update_reminder`: boolean)*
  (`get_token_usage_preferences` also returns `admin_commands`, `host_config`,
  `unified_rollup`, `profile_label`, and `rollup_dir`; `dismiss_update_reminder`
  snoozes the in-panel update alert banner for 24 hours in MCP server memory).
- **`update_token_usage_security`**: `prompt_excerpt_policy`, `unified_rollup`
  (boolean; disabling removes active and archived rollup files), `profile_label`
  (1–32 safe ASCII chars or `""` to clear), and `delete_stale_source`
  (`{harness, source_id}` for non-own available peers stale > 7 days).
- **`token_usage_statusline`**: The statusline entrypoint
  (`_meta["openai/ui"].entrypoints`), whose resource is
  `ui://token-usage/statusline`.

- **`check_token_usage_plugin_update`** *(read-only, network)*
  - Fetches `.codex-plugin/plugin.json` from `raw.githubusercontent.com/tytso/codex-token-usage/main`
    and compares its `version` with the installed one (cached for a day;
    `force: true` bypasses the cache). Also reports `can_update` /
    `cannot_update_reason` and `last_update`, the status of the latest update run.
  - Publish an update by bumping `version` in `.codex-plugin/plugin.json`,
    `PLUGIN_VERSION` in `scripts/preferences.py` (which `SERVER_VERSION` in
    `scripts/mcp_server.py` imports), and `APP_VERSION` in `ui/app.html`: only
    a higher version is offered as an update.

- **`update_token_usage_plugin`** *(destructive)*
  - Starts a detached helper (staged into a private workspace alongside
    `release_manifest.py`, `signature_verify.py`, `trust_state.py`, and
    `_vendor/` and run with `python -I -B`) that verifies the dual-signed
    `token-usage-release.json` envelope and deterministic
    `/releases/download/v<ver>/codex-token-usage-<ver>.zip` archive locally,
    stages the verified files into a private per-profile `teds-token-usage`
    local marketplace, and installs into Codex's cache offline. It refuses to
    run unless `codex plugin list` reports the plugin installed and the server
    is running from `$CODEX_HOME/plugins/cache/teds-token-usage/token-usage/…`.
    `.mcp.json` passes `PATH` through so the server can find `codex`. A new
    Codex session loads the new version.
  - Progress is in `$TOKEN_USAGE_PLUGIN_DATA/update/status.json`; command output
    in `update.log` and monotonic trust state in `release-trust.json` there.
  - `scripts/self_update.py` is shared byte-for-byte with the Antigravity and
    Claude Code variants (`tests/test_self_update.py` checks this in the
    monorepo); everything host-specific is in its `HOSTS` table.

### UI Resources

- `ui://token-usage/app-<version>.html` — The MCP Apps panel, served with both
  `ui/resourceUri` and `openai/outputTemplate` metadata. It appears only in
  hosts that render MCP Apps (in Codex this is still behind the in-development
  `enable_mcp_apps` feature). Set `TOKEN_USAGE_APP_HTML` to serve an alternate
  file during UI development.
- `ui://token-usage/statusline` — The statusline provider resource.

### Server environment controls

- `TOKEN_USAGE_DISABLE_LEADERBOARD=1` hides the leaderboard tool and makes
  `--leaderboard` fail.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1` limits the MCP tools and both
  command-line scripts to the thread in `CODEX_THREAD_ID`, and turns off the
  leaderboard and `--all`.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` hides both settings tools and blocks
  preference and security-setting writes.
- `TOKEN_USAGE_DISABLE_SELF_UPDATE=1` hides `update_token_usage_plugin` and the
  panel's Update button (the version check still works).
- `TOKEN_USAGE_UPDATE_REPO` / `TOKEN_USAGE_UPDATE_REF` change the GitHub
  repository (`owner/name`) and branch the version check reads (default
  `tytso/codex-token-usage` / `main`). The update itself always comes from the
  marketplace you installed from.
- `TOKEN_USAGE_UPDATE_STATE_DIR` moves the update status and log.
- `TOKEN_USAGE_CODEX_BIN` points the updater at a specific CLI binary.
- `TOKEN_USAGE_STATUSLINE_SERVER` overrides the server name written into
  `config.toml` (default `token-usage-mcp`).

## CLI Reference (`scripts/token_usage.py`)

```bash
# Uses CODEX_THREAD_ID, else the newest thread started in this directory
python3 scripts/token_usage.py

# Output formats (default: text)
python3 scripts/token_usage.py --format markdown
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline
# --output only writes under reports/ in the plugin data directory;
# redirect stdout to write anywhere else.
python3 scripts/token_usage.py --format html > token_usage.html

# A specific thread, or another Codex home
python3 scripts/token_usage.py --thread-id <thread-id>
python3 scripts/token_usage.py --codex-home /path/to/.codex

# Skip plan limits or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# All threads active in the last 24 hours (default), 48 hours, 30 days, all time,
# or the current 5-hour / weekly window
python3 scripts/token_usage.py --all
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 30d
python3 scripts/token_usage.py --all all
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly

# Cost breakdown: per-tool cost, spikes and costliest turns (N = spikes/turns)
python3 scripts/token_usage.py --breakdown
python3 scripts/token_usage.py --breakdown 10 --format markdown

# Leaderboard (add --unified for cross-harness / multi-profile totals)
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --unified --all 30d
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d

# Standalone admin CLI & interactive wizard (Unified, host.json, uninstall)
python3 scripts/token_usage_admin.py
python3 scripts/token_usage_admin.py enable-unified --label "Work"
python3 scripts/token_usage_admin.py list-rollups
python3 scripts/token_usage_admin.py print-rollup-env
python3 scripts/token_usage_admin.py prepare-uninstall --yes

# Preferences and the status line provider
python3 scripts/token_usage.py --show-prefs
python3 scripts/token_usage.py --enable-statusline
python3 scripts/token_usage.py --disable-statusline

# Render the status line for a snapshot, as Codex would
echo '{"thread":{"id":"<thread-id>"}}' | python3 scripts/statusline.py --json
```

`--conversation-id`, `--session-id` and `--thread-id` are aliases, as are
`--app-data-dir`, `--codex-home` and `--config-dir`.

### Status line configuration details

`--enable-statusline` and `update_token_usage_preferences(statusline=true)`
set `status_line_provider = { server = "token-usage-mcp", tool =
"token_usage_statusline" }` in the `[tui]` table of `~/.codex/config.toml`
(`$CODEX_HOME/config.toml` when that is set). They change no other line,
refuse to edit a file that is a symlink or that sets the provider in another
form, check that the result still parses as TOML, and save any provider they
replace so disabling restores it. Disabling never removes a provider the
plugin did not select. Set `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` to block these
writes.

## Which Threads Are Included

Every thread whose rollout is in `$CODEX_HOME/sessions/` or
`$CODEX_HOME/archived_sessions/` on this computer: the Codex CLI and TUI,
`codex exec`, the IDE extension, the Codex desktop app, and other app-server
clients. Codex cloud tasks run on OpenAI's servers and leave no rollout here,
so they are not counted, although they draw on the same plan limits. Threads on
remote hosts (SSH, `--remote`) are counted on the host whose Codex home holds
their rollouts.

## Leaderboard History Index

The leaderboard keeps a local SQLite index of each thread's counted responses
(token counts, cost, model, timestamp and generation time, plus the thread
name and where it ran; no message text). Its location:

1. `TOKEN_USAGE_INDEX_DB`, if set.
2. Otherwise `history_index.sqlite3` in the plugin data directory Codex passes
   to the server (`${PLUGIN_DATA}`).
3. Otherwise `$CODEX_HOME/plugins/data/token-usage/`.

The directory is created with mode `0700` and the database with mode `0600`.
Each response is counted once, for the oldest thread holding it, so a forked
thread's inherited history is not counted twice. A thread whose rollout is
later deleted stays in the index and is marked `†`. `--no-cache` builds the
leaderboard in memory.

## Unified Cross-Profile & Cross-Harness Roll-up

- **Profile isolation**: When `CODEX_HOME` points to a non-default directory,
  preferences, `host.json`, `history_index.sqlite3`, and `allowed_config_roots()`
  are strictly isolated to that profile (default `~/.codex` is excluded).
- **Per-profile `host.json`**: CLI-only overrides (`cli_bin`,
  `disable_self_update`, `model_catalog`) stored at `<state_dir>/host.json`
  (`0600` in `0700` dir; managed via `scripts/token_usage_admin.py set-host`).
  Precedence: `env var > host.json > default`. Validation is per key so one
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
  and USD cost; never prompts, titles, paths, model names, or real thread
  UUIDs).
- **Sticky 500k cold archive rollover**: Active files cap at 500,000 rows;
  older days roll into
  `archive/<harness>.<source_id>.<YYYYMMDD>_<YYYYMMDD>.sqlite3` and stay
  reflected in sticky `archived_*` totals until `disable-unified` /
  `delete-rollup` removes both active and archive files (note: a thread active
  both before and after `archived_before` is counted once in `archived_sessions`
  and once in active buckets).
- **Freshness & background refresh**: The own profile is read live; peer files
  track `verified_at` (stale `> 1h` for short windows `<= 24h`, `> 24h` for
  longer windows; non-own peers stale `> 7d` can be evicted via
  `delete_stale_source`). The MCP server spawns short-lived
  `python3 -I scripts/token_usage_admin.py --export-rollup --background`
  children (startup 4s, jittered 15–18m, detached EOF) while foreground
  leaderboard reads fall back to committed WAL snapshots if `.index_refresh.lock`
  is busy and the 1 Hz TUI statusline remains completely non-blocking.
- **Sharing `TOKEN_USAGE_ROLLUP_DIR` & V2 `rsync` rules**: `.mcp.json` forwards
  `TOKEN_USAGE_ROLLUP_DIR`, `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP`,
  `XDG_DATA_HOME`, `LOCALAPPDATA`, `USERPROFILE`, `HOMEDRIVE`, `HOMEPATH`,
  `CODEX_BIN`, `TOKEN_USAGE_INDEX_DB`, `TOKEN_USAGE_MODEL_PRICING`,
  `TOKEN_USAGE_MODEL_CATALOG`, and `TOKEN_USAGE_PRICING_FILE` (explicitly
  excluding `TOKEN_USAGE_APP_HTML`). Use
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

- `CODEX_THREAD_ID`: Current thread, auto-detected when run inside Codex.
- `CODEX_HOME`: Codex home directory (default `~/.codex`).
- `PLUGIN_DATA` (passed to the server as `TOKEN_USAGE_PLUGIN_DATA`): Plugin
  data directory for preferences and the history index.
- `TOKEN_USAGE_INDEX_DB`: Explicit history index database path.
- `TOKEN_USAGE_APP_HTML`: Alternate HTML file served for the panel.
- `TOKEN_USAGE_DISABLE_LEADERBOARD`, `TOKEN_USAGE_CURRENT_SESSION_ONLY`,
  `TOKEN_USAGE_DISABLE_PREFS_WRITE`, `TOKEN_USAGE_STATUSLINE_SERVER`: See
  [Server environment controls](#server-environment-controls).
- `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`: JSON object mapping model IDs or
  prefixes to positive integers, to override context limits for rollouts that
  do not record one.
- `TOKEN_USAGE_MODEL_CATALOG` / `TOKEN_USAGE_PRICING_FILE`: Path to a JSON
  pricing catalog (can also be passed via `--model-catalog` /
  `--pricing-file`).
- `TOKEN_USAGE_MODEL_PRICING`: JSON object mapping model IDs or prefixes to
  `{"input": ..., "cache": ..., "output": ..., "cache_write": ...}` rates (USD
  per 1M tokens). Precedence: `TOKEN_USAGE_MODEL_PRICING` > `--pricing-file` >
  `TOKEN_USAGE_PRICING_FILE` > bundled catalog.

## Differences from the Antigravity Plugin

- **Status line through MCP**: Codex has no command status line. The plugin's
  MCP server is a statusline provider instead, selected in `/statusline` or by
  `--enable-statusline`, which edits `config.toml` rather than a JSON settings
  file.
- **No side pane or sidebar entrypoints**: Codex has no `aux_pane` / `global`
  entrypoint API, so there is no sidebar preference. The MCP Apps panel
  appears only in hosts that render MCP Apps.
- **No artifact publishing**: Codex has no Artifacts pane or tool, so the
  dashboard is an HTML file (`--format html`), and `--format artifact` is a
  Markdown dashboard.
- **Plan limits from rollouts**: Read from the `rate_limits` Codex records,
  instead of running `agy usage --json`.
- **No precision speed hooks**: Codex timestamps every rollout line to the
  millisecond and records each response's completion, so the transcript timing
  is already exact; the optional Tier 2 hooks are not ported, and there is no
  in-flight timer.
- **OpenAI rates only** in the bundled catalog, taken from the Antigravity
  plugin's catalog.

## Compatibility Notes

- Codex's rollout format, statusline protocol and config keys are internal and
  can change between releases. This version was checked against Codex CLI
  0.179.0.

## Local Development, Validation & Testing

### Installing from a Local Checkout

```bash
codex plugin marketplace add /path/to/codex-plugins/token-usage
```

```bash
codex plugin add token-usage@teds-token-usage
```

Codex copies the plugin into `$CODEX_HOME/plugins/cache/`, so rerun
`codex plugin add` after changing the checkout, then start a new Codex
session.

### Running Tests

Run the unit test suite from `codex-plugins/token-usage/`:

```bash
python3 -m unittest discover -s tests
```

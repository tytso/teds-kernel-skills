# Token Usage Plugin for Antigravity

Displays the total number of tokens consumed, estimated API-equivalent USD
cost (with cache savings), every model used in the current Antigravity
conversation (including spawned subagents), and the remaining 5-hour and weekly
rolling account quota — in chat, as an interactive **side panel** (`aux_pane`)
in the Antigravity App, and as a pinned **Artifacts-tab side-panel dashboard**
(`token_usage.md`) on `antigravity.google.com` Remote Control / headless `agy`.

## Features

- **Interactive side panel & full-page leaderboard (MCP App)**: Serves a
  self-contained HTML/CSS/JS UI (`ui://token-usage/app.html`,
  `text/html;profile=mcp-app`) from `scripts/mcp_server.py` with an `aux_pane`
  entrypoint (**Session | Leaderboard** tab switcher) and a toggleable `global`
  left-sidebar entrypoint for the full-page Historical Leaderboard. Includes a
  **Subagents** toggle, an opt-in **Live** watch toggle (no background polling
  by default), on-demand **Refresh**, and a **⚙** Preferences popover.
- **Historical cross-session leaderboards**: Ranks all past conversations
  across `all` (all-time), `<N>d` (`7d`, `30d`, `90d`), `24h`, `5h`, or
  `weekly` windows by `tokens`, `cost`, `output`, `calls`, `cache_savings`, or
  `recent`, using an incremental local SQLite index (`scripts/history_index.py`)
  for sub-50ms warm scans. Includes Active Days / Streak / Peak Day KPIs, a
  vanilla CSS Grid daily activity heatmap, and click-to-inspect session
  drill-down.
- **Generation speed telemetry (tok/s)**: Tracks per-step, per-model, and
  session-level effective generation speed (`scripts/speed_telemetry.py`) with
  a 3-tier progressive pipeline:
  1. **Passive Tier 1 (default, zero overhead)**: Estimates effective tok/s
     from transcript step timestamps on tool-calling turns (works retroactively
     across all existing sessions).
  2. **Opt-in Tier 2 (`hooks.json`, disabled by default)**: Enables
     millisecond-accurate `PreInvocation` + `Stop` timing (exact `step_index`
     join, final text-turn coverage, and live in-flight elapsed timer) via the
     **⚙** Preferences popover or `--set-pref precision_speed_hooks=true`.
  3. **Tier 3**: Opportunistically reads host `statusLine` streaming speed
     fields when present and offers an opt-in **Live** watch toggle in the side
     panel.
- **Easy preferences & mobile PWA sidebar toggle**: Persistent preferences
  (`$PLUGIN_DATA/preferences.json`) let you hide the left-sidebar `global`
  leaderboard icon (`show_sidebar_entrypoint=false` or
  `TOKEN_USAGE_HIDE_SIDEBAR=1`) to preserve sidebar space on mobile PWA screens
  while keeping the Leaderboard tab in `aux_pane`, and toggle precision speed
  hooks (`precision_speed_hooks=true`) with automatic `hooks.json` sync.
- **Artifacts-tab side-panel fallback**: Supports `format: "artifact"` (rich
  GitHub Flavored Markdown with summary table, Unicode quota progress bars, and
  low-quota `[!WARNING]` alerts) written to
  `<Artifact Directory Path>/token_usage.md` so Remote Control
  (`antigravity.google.com`) and headless `agy` users get a persistent side
  panel in the **Artifacts** tab.
- **Per-model breakdown**: Lists every model identifier invoked in the
  conversation along with call count, uncached input tokens, cache read tokens,
  optional cache write tokens, output tokens, total tokens, cache hit rate, and
  estimated API-equivalent USD cost.
- **API-equivalent cost & cache savings**: Computes per-step, per-model,
  subagent, and combined USD cost (supporting time-phased rates and placeholder
  ID resolution) using the bundled `scripts/model_catalog.json` (USD per 1M
  tokens and model context limits). Reports estimated cache read savings and marks partial totals with
  `+` when any model is unpriced (unknown models are never given placeholder
  prices). Escapes `$` as `\$` in Markdown/Artifacts output for KaTeX safety.
- **Exact Antigravity token accounting**: Treats `input_tokens` (uncached) and
  `cache_read_tokens` as disjoint counts (`total = input + cache_read + cache_write + output`),
  with optional `thinking_tokens` shown for reference without double-counting.
- **Context window size & model limit**: Reports the latest main-conversation
  context window size alongside the active model's maximum context capacity and
  percentage used (from `--max-context-tokens`, live `statusLine` stdin
  telemetry, `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model table),
  with a fill bar and `>= 80%` `/compact` warning in the Artifacts dashboard
  and side panel.
- **5-hour & weekly rolling quota**: Queries the official `agy usage --json`
  command (cached in-memory for 30s inside the MCP server) and renders
  remaining percentages, progress bars, and reset countdowns.
- **Subagent aggregation**: Discovers `invoke_subagent` / `run_workflow` child
  conversations (including truncated log fallback via `transcript_full.jsonl`)
  and rolls them into combined totals while showing a main-vs-subagent table.
- **Zero dependencies**: Pure Python 3 standard library (Python 3.9+) and a
  single-file vanilla HTML/CSS/JS MCP App (no `npm` or `pip` packages required).

## Usage

### 1. Slash command / Skill & Side Panel

Invoke `/token-usage` in chat, or ask naturally:

> Show the total tokens, models consumed, and remaining quota for this conversation.

- **Antigravity App**: Opens or updates the **Token Usage** tab in the
  auxiliary side pane (`aux_pane`) and writes/updates `token_usage.md` in the
  **Artifacts** pane.
- **Remote Control (`antigravity.google.com`) & Headless `agy`**: Because
  headless CLI daemons do not mount `ui://` MCP App iframes, `/token-usage`
  writes/updates `<Artifact Directory Path>/token_usage.md` as a user-facing
  artifact in the right-hand **Artifacts** side pane and replies in chat with
  a compact 1-line headline + link to `token_usage.md`. Re-running
  `/token-usage` refreshes the artifact in place.
- **Antigravity CLI (TUI) / IDE extensions**: Non-UI hosts display the Markdown
  report directly in chat when no Artifacts pane is active.

### 2. MCP Tool (`token-usage-mcp`)

The plugin registers a local stdio MCP server (no network calls; reads local
transcripts and maintains a local SQLite history index in `$PLUGIN_DATA` or
`~/.gemini/config/`, plus optional `preferences.json` / `hooks.json` toggles via
app-only UI tools) exposing:

- `get_conversation_token_usage`
  - `conversation_id` *(string, optional)*: Target conversation UUID.
  - `transcript_path` *(string, optional)*: Explicit `transcript.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override Antigravity app data root.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query 5-hour/weekly quota via
    `agy usage --json` (cached for 30 seconds).
  - `force_refresh_quota` *(boolean, default `false`)*: Bypass the 30s cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Text output format (`"artifact"` renders the dashboard with Unicode quota
    progress bars and alerts for the Artifacts side pane).

- `get_token_usage_leaderboard`
  - `window` *(string, default `"all"`)*: `"all"`, `"<N>d"` (`"7d"`, `"30d"`), `"5h"`, `"weekly"`, or positive hours.
  - `sort_by` *(`"tokens"` | `"cost"` | `"output"` | `"calls"` | `"cache_savings"` | `"recent"`, default `"tokens"`)*: Ranking metric.
  - `limit` *(integer `1..100`, default `10`)*: Top-N sessions to return.
  - `include_subagents` *(boolean, default `true`)*: Roll subagents into their parent session.
  - `include_quota` *(boolean, default `false`)*: Include rolling quota summary.
  - `use_cache` *(boolean, default `true`)*: Use incremental SQLite index cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*: Text output format.

And preference tools (`get_token_usage_preferences`,
`update_token_usage_preferences`, available to both chat/agent and the App UI)
for inspecting and updating `show_sidebar_entrypoint`, `precision_speed_hooks`,
and `agy_statusline`, plus the UI resource:

- `ui://token-usage/app.html` (`text/html;profile=mcp-app`) — set
  `TOKEN_USAGE_APP_HTML` to point at an alternate file during UI development.

### 3. Standalone CLI

```bash
# Auto-detects ANTIGRAVITY_CONVERSATION_ID / ANTIGRAVITY_APP_DATA_DIR and queries quota
python3 scripts/token_usage.py

# Artifacts dashboard, plain text, JSON, or single-line status format
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format text
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Skip quota lookup or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# Override the active model's maximum context window size (tokens)
python3 scripts/token_usage.py --max-context-tokens 256000

# Override bundled USD-per-1M-tokens rates with a custom pricing catalog
python3 scripts/token_usage.py --pricing-file /path/to/pricing-catalog.json

# All conversations active in the last 24 hours (default)
python3 scripts/token_usage.py --all

# Custom hour window, or current 5-hour / weekly rolling quota bucket
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 30d
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly
python3 scripts/token_usage.py --all --hours 5h --format text

# Historical cross-session leaderboard (all-time or windowed)
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d
python3 scripts/token_usage.py --leaderboard --format artifact --no-quota

# Inspect or toggle plugin preferences (persisted in $PLUGIN_DATA/preferences.json)
python3 scripts/token_usage.py --show-prefs
python3 scripts/token_usage.py --set-pref show_sidebar_entrypoint=false
python3 scripts/token_usage.py --set-pref precision_speed_hooks=true
python3 scripts/token_usage.py --set-pref agy_statusline=true

# Enable or disable the agy TUI live status line in ~/.gemini/antigravity-cli/settings.json
python3 scripts/token_usage.py --enable-statusline
python3 scripts/token_usage.py --disable-statusline
```

### 4. Optional `agy` CLI Live Status Line

Display live token, estimated cost (`Cost: $0.45`), context window
(`Ctx: <used>/<max> (<pct>%)`), and model usage in the `agy` terminal status
bar (does **not** invoke `agy usage --json` on status-line refresh ticks; reads
`context_window.context_window_size` from stdin when provided).

You can enable it in any of three ways:

1. **In chat (agent / MCP tool):** Ask the agent:
   > Enable the token-usage status line
   The agent calls `update_token_usage_preferences(agy_statusline=true)`, which
   resolves the installed `scripts/statusline.py` path automatically and updates
   `~/.gemini/antigravity-cli/settings.json` (preserving any previous
   `statusLine` entry so asking to disable it restores what you had before).
   If an `agy` TUI session is already open, run `/statusline on` or restart
   `agy` to reload `settings.json`.

2. **In-TUI slash command (takes effect immediately):**
   ```text
   /statusline ~/.gemini/config/plugins/token-usage/scripts/statusline.py
   ```

3. **Standalone CLI flag (or manual `settings.json` edit):**
   ```bash
   python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage.py --enable-statusline
   # To disable and restore any previous statusLine:
   python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage.py --disable-statusline
   ```

   Or add manually to `~/.gemini/antigravity-cli/settings.json`:

   ```json
   {
     "statusLine": {
       "type": "command",
       "command": "python3 ~/.gemini/config/plugins/token-usage/scripts/statusline.py",
       "enabled": true
     }
   }
   ```

*(The `~/.gemini/config/plugins/token-usage/...` path applies when installed globally via `agy plugin install` on macOS/Linux. On Windows, use `%USERPROFILE%\.gemini\config\plugins\token-usage\scripts\statusline.py`; if running directly from a workspace checkout via `.agents/plugins.json`, point to your checkout path instead — or use option 1 / `--enable-statusline`, which resolves the installed path automatically.)*

## Account-Plan Quota Notes

- **Personal Google AI Pro / Ultra**: Shows both **5-hour** and **weekly**
  rolling quota buckets and reset countdowns per model group.
- **Personal Free / Google AI Plus**: Shows the weekly bucket only.
- **Google Workspace (Team Standard / Premium / PAYG)**: Consumer 5h/weekly
  buckets do not apply; displays the returned quota summary text instead.
- **BYOK (Gemini API key) / GCP PAYG / offline / sandboxed**: Degrades cleanly
  with a short **Quota unavailable** notice while still showing all token and
  model statistics.

## Installation, Reloading & Validation

Workspace discovery is enabled in this repository via `.agents/plugins.json`.
To install or update the global copy across all workspaces (`~/.gemini/config/plugins/token-usage`):

```bash
agy plugin install /path/to/token-usage
```
*(If `agy` reports it is already installed, run `agy plugin uninstall token-usage` first, then `agy plugin install /path/to/token-usage`.)*

If `token-usage_token-usage-mcp` was already running from an earlier version,
restart it from **MCP Servers** settings (or restart Antigravity) so the host
picks up `v1.3.0` (cost tracking, `format: "artifact"`, `resources`, and the
`aux_pane` entrypoint). You can also ask the running language server to restart
just this server:

```bash
curl -sf -H "Content-Type: application/json" \
  -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" \
  -d '{"serverName": "token-usage_token-usage-mcp"}' \
  "http://${ANTIGRAVITY_LS_ADDRESS:-localhost:5387}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
```

To validate the plugin manifest and layout:

```bash
agy plugin validate --strict /path/to/token-usage
```

## Notes

- The primary repository where this plugin is developed is 
  at https://github.com/tytso/teds-kernel-skills.   It is mirrored
  to https://github.com/tytso/agy-token-usage as a standalone
  repository containing only this plugin to make it easier for
  people to install using the `agy plugin install' command.
- Counts reflect completed steps written to `transcript.jsonl`; the currently
  in-flight assistant response is recorded after the turn finishes.
- Inaccessible subagent transcripts (e.g., restricted by sandbox permissions)
  are listed under **Inaccessible Subagents** without failing the report.
- Set `TOKEN_USAGE_MODEL_CONTEXT_LIMITS` to a JSON object mapping model IDs or
  prefixes to positive integers (e.g., `{"my-model": 512000}`) to override
  built-in context window limits.
- Set `TOKEN_USAGE_MODEL_CATALOG` or `TOKEN_USAGE_PRICING_FILE` to a JSON
  catalog path (or pass `--model-catalog` / `--pricing-file`) to override or
  extend `scripts/model_catalog.json`. Set `TOKEN_USAGE_BILLING_CHANNEL` to
  select an alternate billing channel (e.g. `anthropic_direct`, `openai_direct`)
  when defined in the catalog.
- Set `TOKEN_USAGE_MODEL_PRICING` to a JSON object mapping model IDs or prefixes
  to `{"input": ..., "cache": ..., "output": ..., "cache_write": ...}` rates
  (USD per 1M tokens) to override catalog rates (`TOKEN_USAGE_MODEL_PRICING` >
  `--pricing-file` > `TOKEN_USAGE_PRICING_FILE` > bundled catalog).
- Costs are API-equivalent USD estimates derived from token counts and do not
  represent subscription quota drawdowns. Thinking tokens are included in
  `output_tokens` and are never double-counted.

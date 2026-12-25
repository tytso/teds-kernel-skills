# Token Usage Plugin for Codex

Displays the total number of tokens consumed, estimated API-equivalent USD
cost (with cache savings), every model used in the current Codex thread
(including the subagent threads it spawned), generation speed, and the
remaining 5-hour and weekly plan limits — in chat, in the **Codex TUI status
line**, as an interactive panel in hosts that render MCP Apps, and as an HTML
dashboard.

This is the Codex counterpart of
[`agy-plugins/token-usage`](https://github.com/tytso/agy-token-usage) and
[`claude-plugins/token-usage`](https://github.com/tytso/claude-token-usage);
see [Differences from the Antigravity plugin](#differences-from-the-antigravity-plugin).

## Features

- **Status line provider**: The plugin's MCP server is a Codex TUI statusline
  provider. Once selected, the footer shows the model, thread tokens, estimated
  cost, context use, generation speed, and the 5-hour / weekly limits as
  colored badges (green, yellow below 50% left, red below 20%). Codex refreshes
  it about once a second; the plugin re-reads the rollout only when it changed.
- **Per-model breakdown**: Lists every model the thread used, with call count,
  uncached input, cache read, cache write, output, reasoning, total tokens,
  cache hit rate, generation speed, and estimated cost.
- **Exact Codex token accounting**: Counts each `token_usage_record` Codex
  writes once, by response ID. OpenAI counts cached tokens inside input and
  reasoning tokens inside output, so the report shows uncached input as
  `input − cached − cache writes` and totals as `input + output`, which matches
  the thread total Codex itself reports. Rollouts from Codex versions that did
  not write these records fall back to the `token_count` events.
- **API-equivalent cost & cache savings**: Prices each response with the bundled
  `scripts/model_catalog.json` (OpenAI rates, USD per 1M tokens, and model context limits), reports the
  savings from cached input, and marks partial totals with `+` when a model is
  unpriced (unknown models are never given placeholder prices).
- **Context window**: Reports the context used by the latest response against
  the model's usable window, both as Codex records them, with a `>= 80%`
  warning.
- **5-hour & weekly plan limits**: Codex writes the account's rate limits into
  its rollouts after every response, so the plugin reads them from the newest
  rollout on this computer: no network call, CLI subprocess or credentials.
  Other windows (for example a 30-day free-plan window) are shown with their
  own length. A window whose reset time has passed is shown as reset. The
  report says when Codex last reported the limits, the plan type and any credits.
- **Subagent aggregation**: Finds the subagent threads a thread spawned
  (including nested ones) from their rollouts' parent links, and Codex's thread
  database when a link is missing, and rolls them into combined totals with a
  main-vs-subagent table.
- **Cross-thread leaderboard**: Ranks local threads over `all` time, `<N>d`,
  a number of hours, `5h` or `weekly` by `tokens`, `cost`, `output`, `calls`,
  `cache_savings`, `speed`, or `recent`, with Active Days / Streak / Peak Day
  figures and an activity heatmap. An incremental SQLite index keeps warm scans
  fast and keeps the totals of threads whose rollouts were deleted.
- **Generation speed (tok/s)**: Times every response from the request that
  started it (the prompt, a tool's output, or the previous response) to the
  record Codex writes when it completes, using the millisecond timestamps on
  every rollout line. Reports per-model and session averages, latest and peak.
- **Interactive panel (MCP App)**: Serves the same Session | Leaderboard panel
  as the Claude plugin (`ui://token-usage/app-<version>.html`), with the Live
  toggle, heatmap and ⚙ status line switch, to hosts that render MCP Apps.
- **HTML dashboard**: `--format html` writes the panel as a standalone page.
- **Zero dependencies**: Python 3.9+ standard library and a single-file vanilla
  HTML/CSS/JS panel.

## Installation

Add the repository as a marketplace, then install the plugin from it:

```bash
codex plugin marketplace add tytso/codex-token-usage
codex plugin add token-usage@teds-token-usage
```

Start a new Codex session to load it. `codex plugin list` shows the plugin and
`codex mcp list` shows its `token-usage-mcp` server.

### Install from a local checkout

```bash
codex plugin marketplace add /path/to/codex-plugins/token-usage
codex plugin add token-usage@teds-token-usage
```

Codex copies the plugin into `$CODEX_HOME/plugins/cache/`, so rerun
`codex plugin add` after changing the checkout.

### Uninstall

```bash
codex plugin remove token-usage@teds-token-usage
codex plugin marketplace remove teds-token-usage
```

If you enabled the status line, run `token_usage.py --disable-statusline`
first (or choose **Default status line** in `/statusline`). The plugin's data
directory (`~/.codex/plugins/data/token-usage/`, holding its preferences and
history index) is not removed; delete it by hand if you like.

## Usage

### 1. Skill

Invoke `$token-usage` (or `/token-usage`) in chat, or ask naturally:

> Show the total tokens, models, cost and remaining limits for this thread.

Ask for the leaderboard, a dashboard, usage over the last day or week, or to
turn the status line on or off, and the skill uses the matching tool or
command.

### 2. Status line

Codex uses a statusline provider once you select it. Either:

1. **In the TUI**: open `/statusline`, choose **Choose a status line
   provider**, and select **Token usage**. Codex saves the choice.
2. **In chat**: ask Codex to "enable the token-usage status line". It calls
   `update_token_usage_preferences(statusline=true)`.
3. **From a terminal**:
   ```bash
   python3 /path/to/codex-plugins/token-usage/scripts/token_usage.py --enable-statusline
   ```
   `--disable-statusline` restores the previous provider and `--show-prefs`
   shows the current state.

Options 2 and 3 set `status_line_provider = { server = "token-usage-mcp",
tool = "token_usage_statusline" }` in the `[tui]` table of
`~/.codex/config.toml` (`$CODEX_HOME/config.toml` when that is set). They
change no other line, refuse to edit a file that is a symlink or that sets the
provider in another form, check that the result still parses as TOML, and save
any provider they replace so disabling restores it. Disabling never removes a
provider the plugin did not select. Set `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` to
block these writes.

### 3. MCP tools (`token-usage-mcp`)

The plugin registers a local stdio MCP server. It makes no network calls; it
reads local rollouts and writes only its own preferences and
[history index](#leaderboard-history-index) and, when asked, the status line
entry in `config.toml`.

- `get_conversation_token_usage`
  - `conversation_id` *(string, optional)*: Codex thread ID (`$CODEX_THREAD_ID`).
  - `transcript_path` *(string, optional)*: A `rollout-*.jsonl` path under
    `sessions/` or `archived_sessions/`.
  - `app_data_dir` *(string, optional)*: Override the Codex home.
  - `include_subagents` *(boolean, default `true`)*
  - `include_quota` *(boolean, default `true`)*: Plan limits (cached for 30 s).
  - `force_refresh_quota` *(boolean, default `false`)*
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`)*
- `get_token_usage_leaderboard`: `window`, `sort_by`, `limit` (1–100),
  `app_data_dir`, `include_subagents`, `include_quota`, `force_refresh_quota`,
  `use_cache`, `format`.
- `get_token_usage_preferences` / `update_token_usage_preferences`
  *(`statusline`: boolean)*.
- `token_usage_statusline`: the statusline entrypoint
  (`_meta["openai/ui"].entrypoints`), whose resource is
  `ui://token-usage/statusline`.

Environment controls for the server:

- `TOKEN_USAGE_DISABLE_LEADERBOARD=1` hides the leaderboard tool.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1` limits the conversation tool to the
  thread in `CODEX_THREAD_ID` and hides the leaderboard.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` hides the update tool and blocks writes.
- `TOKEN_USAGE_STATUSLINE_SERVER` overrides the server name written into
  `config.toml` (default `token-usage-mcp`).

### 4. Standalone CLI

```bash
# Uses CODEX_THREAD_ID, else the newest thread started in this directory
python3 scripts/token_usage.py

# Markdown, Markdown dashboard, JSON, one-line status, or an HTML page
python3 scripts/token_usage.py --format markdown
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline
python3 scripts/token_usage.py --format html --output token_usage.html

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

# Leaderboard
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d

# Render the status line for a snapshot, as Codex would
echo '{"thread":{"id":"<thread-id>"}}' | python3 scripts/statusline.py --json
```

`--conversation-id`, `--session-id` and `--thread-id` are aliases, as are
`--app-data-dir`, `--codex-home` and `--config-dir`.

## Which threads are included

Every thread whose rollout is in `$CODEX_HOME/sessions/` or
`$CODEX_HOME/archived_sessions/` on this computer: the Codex CLI and TUI,
`codex exec`, the IDE extension, the Codex desktop app, and other app-server
clients. Codex cloud tasks run on OpenAI's servers and leave no rollout here,
so they are not counted, although they draw on the same plan limits. Threads on
remote hosts (SSH, `--remote`) are counted on the host whose Codex home holds
their rollouts.

## Leaderboard history index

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

## Account-Plan Notes

- **ChatGPT plans**: Show the windows Codex reports — typically 5-hour and
  weekly, or a single longer window on some plans — with reset countdowns,
  plus the plan type and credits.
- **API key / other providers / no model call yet**: Degrades cleanly with a
  **Quota unavailable** notice while still showing all token statistics.
- Limits are as fresh as the newest model response on this computer; the
  status line uses the live values Codex passes it.

## Differences from the Antigravity plugin

- **Status line through MCP**: Codex has no command status line. The plugin's
  MCP server is a statusline provider instead, selected in `/statusline` or by
  `--enable-statusline`, which edits `config.toml` rather than a JSON settings
  file.
- **No side pane or sidebar entrypoints**: Codex has no `aux_pane` / `global`
  entrypoint API, so there is no sidebar preference. The MCP Apps panel is
  served with both `ui/resourceUri` and `openai/outputTemplate` metadata and
  appears only in hosts that render MCP Apps (in Codex this is still behind
  the in-development `enable_mcp_apps` feature).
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
  plugin's catalog. Cache writes default to the input rate. Priority / fast
  service tiers are priced at standard rates.

## Notes

- The primary repository where this plugin is developed is at
  https://github.com/tytso/teds-kernel-skills. It is mirrored to
  https://github.com/tytso/codex-token-usage as a standalone repository
  containing only this plugin, which doubles as its marketplace.
- Counts reflect completed responses written to the rollout; the in-flight
  response is recorded once it completes.
- Codex's rollout format, statusline protocol and config keys are internal and
  can change between releases. This version was checked against Codex CLI
  0.179.0.
- Set `TOKEN_USAGE_MODEL_CONTEXT_LIMITS` to a JSON object mapping model IDs or
  prefixes to positive integers to override context limits for rollouts that
  do not record one.
- Set `TOKEN_USAGE_PRICING_FILE` (or pass `--pricing-file`) to a JSON pricing
  catalog, or `TOKEN_USAGE_MODEL_PRICING` to a JSON object mapping model IDs or
  prefixes to `{"input": ..., "cache": ..., "output": ..., "cache_write": ...}`
  rates (USD per 1M tokens), to override the bundled rates
  (`TOKEN_USAGE_MODEL_PRICING` > `--pricing-file` > `TOKEN_USAGE_PRICING_FILE`
  > bundled catalog).
- Costs are API-equivalent USD estimates derived from token counts and do not
  represent subscription limit drawdowns. Reasoning tokens are included in
  output and never double-counted.

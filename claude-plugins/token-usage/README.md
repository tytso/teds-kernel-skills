# Token Usage Plugin for Claude Code

Displays the total number of tokens consumed, estimated API-equivalent USD
cost (with cache savings), every model used in the current Claude Code
conversation (including spawned subagents), and the remaining 5-hour and weekly
rolling account quota — in chat, as an interactive **panel** in the Claude
desktop app (and other hosts that render MCP Apps), as an optional **dashboard artifact**, and in the status line.

This is the Claude counterpart of [`agy-plugins/token-usage`](https://github.com/tytso/agy-token-usage);
see [Differences from the Antigravity plugin](#differences-from-the-antigravity-plugin).

## Features

- **Interactive panel (MCP App)**: Serves a self-contained HTML/CSS/JS UI
  (`ui://token-usage/app-<version>.html`, `text/html;profile=mcp-app`) from
  `scripts/mcp_server.py`. Includes a **Subagents** toggle, an on-demand
  **Refresh** button, and an **Expand** button when the host supports full
  screen. When the host lets the panel call tools, it also shows:
  - **Session | Leaderboard** tabs. The leaderboard has window, sort and size
    filters, Active Days / Streak / Peak Day cards and an activity heatmap whose
    grain follows the window: 15-minute slots for 24h, hourly for 7d, 6-hour
    blocks for 30d, and daily for All Time. The sort menu sits on the Top
    Sessions card; click a row to drill into that conversation.
  - a **Gen Speed** card with a sparkline of recent responses.
  - an opt-in **Live** toggle. It refreshes the session every 5 seconds without
    quota checks, and stops after 10 minutes or on the first error.
  - a **⚙** popover that turns the plugin's status line on or off.
- **Dashboard artifact**: `/token-usage artifact` writes the same UI as a
  standalone HTML snapshot and publishes it with Claude Code's `Artifact` tool
  when available (private to you until you share it). `--format artifact`
  produces a Markdown dashboard with a summary table, Unicode quota progress
  bars, and low-quota `[!WARNING]` alerts. `/token-usage leaderboard artifact`
  publishes the leaderboard, heatmap included, the same way, which gives Remote
  Control users on the web a dashboard without the panel.
- **Per-model breakdown**: Lists every model identifier invoked in the
  conversation along with call count, uncached input tokens, cache read tokens,
  cache write tokens, output tokens, total tokens, cache hit rate, and estimated
  API-equivalent USD cost.
- **API-equivalent cost & cache savings**: Computes per-call, per-model,
  subagent, and combined USD cost using the bundled
  `scripts/model_catalog.json` (USD per 1M tokens and model context limits), including separate 5-minute
  and 1-hour cache write rates, prompt-size price tiers, fast mode, US-only
  inference, web searches, and time-phased rates. Marks partial totals with `+`
  when any call is unpriced (unknown models are never given placeholder prices).
  Escapes `$` as `\$` in Markdown output for KaTeX safety.
- **Exact Claude token accounting**: Treats `input_tokens` (uncached),
  `cache_read_input_tokens`, and `cache_creation_input_tokens` as disjoint counts
  (`total = input + cache_read + cache_write + output`), with thinking tokens
  shown for reference without double-counting. Claude Code repeats a response's
  usage on every transcript line it writes for it; each response is counted once.
  Compaction requests are included.
- **Context window size & model limit**: Reports the latest main-conversation
  context window size alongside the active model's maximum context capacity and
  percentage used (from `--max-context-tokens`, live status line input,
  `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model table), with a fill
  bar and `>= 80%` `/compact` warning in the Markdown dashboard.
- **Cross-session leaderboard**: Ranks local sessions over `all` time, `<N>d`
  (`7d`, `30d`), a number of hours, `5h`, or `weekly` by `tokens`, `cost`,
  `output`, `calls`, `cache_savings`, `speed`, or `recent`. It includes Active
  Days / Streak / Peak Day figures, a daily series and, for windows up to 35 days,
  a `bucket_series` in 15-minute, hourly or 6-hour buckets (`activity.granularity`
  says which). An incremental SQLite index
  (`scripts/history_index.py`) keeps warm scans fast, so only sessions whose
  files changed are re-read. It also keeps the totals of sessions whose
  transcripts Claude Code has since deleted, so the all-time view keeps them.
- **Generation speed (tok/s)**: Reports the effective output speed for each
  model and for the whole session (average, latest, peak), using the timestamps
  Claude Code writes on every transcript line
  (`scripts/speed_telemetry.py`). Each response is timed from the request that
  started it to its last line, so the rate includes time to first token, and
  final text-only replies are measured too. The status line shows the same
  average, or falls back to the session's `cost.total_api_duration_ms` when no
  response could be timed.
- **5-hour & weekly rolling quota**: Runs Claude Code's own `/usage` command
  non-interactively (cached in-memory for 30s inside the MCP server) and renders
  remaining percentages, progress bars, and reset countdowns, including any
  model-specific weekly limits. `/usage` makes no model call, so it costs no
  tokens, and the plugin never reads your credentials.
- **Subagent aggregation**: Reads the subagent transcripts Claude Code stores
  with the session, including nested ones, and rolls them into combined totals
  while showing a main-vs-subagent table.
- **Zero dependencies**: Pure Python 3 standard library (Python 3.9+) and a
  single-file vanilla HTML/CSS/JS MCP App (no `npm` or `pip` packages required).

## Installation

Claude Code does not install a plugin from a raw URL. Add the repository as a
marketplace first, then install the plugin from it. Inside a Claude Code session:

```text
/plugin marketplace add tytso/claude-token-usage
/plugin install token-usage@teds-token-usage
```

Or from a terminal:

```bash
claude plugin marketplace add tytso/claude-token-usage
claude plugin install token-usage@teds-token-usage
```

These commands install the plugin for the `claude` CLI and for local Code
sessions in the Claude desktop app, which share the same `~/.claude` settings
(the repository doubles as a one-plugin marketplace).

To load the plugin:

- **CLI**: Restart Claude Code, or run `/reload-plugins`.
- **Desktop app**: Start a new Code session. If `/token-usage` is not listed, quit
  and reopen the app.

Run `claude plugin list` to check the installation. The installation covers only
sessions that run on this computer, not cloud or SSH sessions.

### Install from a local checkout

To install from a local checkout instead (using an absolute path):

```bash
claude plugin marketplace add /path/to/claude-plugins/token-usage
claude plugin install token-usage@teds-token-usage
```

When installed from a local path, the plugin runs in place from its source
directory, so keep that directory where it is (and its volume mounted). Changes
to it take effect the next time the plugin is loaded.

### Try it without installing

To load the plugin for a single CLI session:

```bash
claude --plugin-dir /path/to/claude-plugins/token-usage
```

### Uninstall

To uninstall the plugin and remove its marketplace, for both the CLI and the
desktop app:

```bash
claude plugin uninstall token-usage@teds-token-usage
claude plugin marketplace remove teds-token-usage
```

Sessions that are already open may keep the plugin loaded until they are
restarted. Uninstalling also deletes the plugin's data directory, including saved
dashboard HTML files; pass `--keep-data` to `uninstall` to keep it. The plugin
source directory is not deleted. If you added the optional
[status line](#4-optional-live-status-line), run `token_usage.py --disable-statusline`
before uninstalling. That removes it and restores any status line it replaced,
which is saved in the data directory. Otherwise remove its `statusLine` entry
from `~/.claude/settings.json` by hand.

### Validate

To validate the manifests and layout:

```bash
claude plugin validate --strict /path/to/claude-plugins/token-usage
```

## Usage

### 1. Slash command / Skill

Invoke `/token-usage` in chat, or ask naturally:

> Show the total tokens, models consumed, and remaining quota for this conversation.

- **Terminal, IDE extensions, and Remote Control**: Displays the Markdown report
  in chat. A terminal cannot display the panel; use the status line for
  at-a-glance numbers and `/token-usage leaderboard artifact` for a dashboard.
- **Claude desktop app (Code sessions)**: Shows the interactive **Token Usage**
  panel inline in the conversation. To keep it visible beside the chat, click the
  panel's button for showing it in another pane; the app does not do this
  automatically.
- **Other hosts that render MCP Apps**: Shows the panel where the host places it.

`/token-usage artifact` writes and publishes the dashboard; re-running it updates
the same page. `/token-usage leaderboard 30d cost` ranks recent sessions, and
`/token-usage statusline on` installs the status line. `/token-usage all 5h` (or a number of hours, a number of days such as `30d`,
`weekly`, or `all` for all time) reports
on every recent conversation.

If another command already uses the short name, use `/token-usage:token-usage`.

### 2. MCP Tool (`token-usage-mcp`)

The plugin registers a local stdio MCP server. It makes no network calls. It
reads local transcripts and writes only its own
[history index](#leaderboard-history-index) and, when asked, the status line
entry in your settings. It exposes:

- `get_conversation_token_usage`
  - `conversation_id` *(string, optional)*: Target session ID.
  - `transcript_path` *(string, optional)*: Explicit `<session-id>.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override the Claude config directory.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query 5-hour/weekly quota via
    `claude -p /usage` (cached for 30 seconds).
  - `force_refresh_quota` *(boolean, default `false`)*: Bypass the 30s cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Text output format (`"artifact"` renders the Markdown dashboard).

- `get_token_usage_leaderboard`
  - `window` *(string, default `"all"`)*: `"all"`, `"<N>d"` (`"7d"`, `"30d"`),
    hours (`"48"` or `"48h"`), `"5h"`, or `"weekly"`.
  - `sort_by` *(`"tokens"` | `"cost"` | `"output"` | `"calls"` | `"cache_savings"` | `"speed"` | `"recent"`, default `"tokens"`)*
  - `limit` *(integer `1..100`, default `10`)*
  - `app_data_dir`, `include_subagents` *(default `true`)*, `include_quota`
    *(default `false`)*, `force_refresh_quota`, `use_cache` *(default `true`)*,
    and `format` *(as above)*.

- `get_token_usage_preferences` and `update_token_usage_preferences`
  *(`statusline`: boolean)*: inspect or change the plugin's preferences. The
  update tool installs or removes the status line. The skill does not
  pre-approve it, so Claude Code asks before it runs.

Environment controls for the server:

- `TOKEN_USAGE_DISABLE_LEADERBOARD=1` hides the leaderboard tool.
- `TOKEN_USAGE_CURRENT_SESSION_ONLY=1` limits the conversation tool to the
  current session and hides the leaderboard.
- `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` hides the update tool and blocks preference
  writes.

And the UI resource:

- `ui://token-usage/app-<version>.html` (`text/html;profile=mcp-app`) — set
  `TOKEN_USAGE_APP_HTML` to point at an alternate file during UI development.
  The URI carries the plugin version because the Claude desktop app caches a
  panel by URI: bump the version when the panel changes, or restart the app to
  see edits made during development.

The full report is returned as `structuredContent` only to hosts that advertise
MCP Apps support, because Claude Code shows the model `structuredContent` in
place of the formatted text. It is always available in
`_meta["token-usage/report"]`.

### 3. Standalone CLI

```bash
# Uses CLAUDE_CODE_SESSION_ID, else the most recent session (this project first)
python3 scripts/token_usage.py

# Markdown, Markdown dashboard, JSON, or single-line status format
python3 scripts/token_usage.py --format markdown
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Self-contained HTML snapshot
python3 scripts/token_usage.py --format html --output token_usage.html

# A specific session, or a different Claude config directory
python3 scripts/token_usage.py --conversation-id <session-id>
python3 scripts/token_usage.py --app-data-dir /path/to/.claude

# Skip quota lookup or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# Override the active model's maximum context window size (tokens)
python3 scripts/token_usage.py --max-context-tokens 200000

# Override bundled USD-per-1M-tokens rates with a custom pricing catalog
python3 scripts/token_usage.py --pricing-file /path/to/pricing-catalog.json

# All conversations active in the last 24 hours (default)
python3 scripts/token_usage.py --all

# Custom hour window, or current 5-hour / weekly rolling quota bucket
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 30d
python3 scripts/token_usage.py --all all
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly
python3 scripts/token_usage.py --all --hours 5h --format markdown

# Cross-session leaderboard (all time by default, or any --all window)
python3 scripts/token_usage.py --leaderboard
python3 scripts/token_usage.py --leaderboard --top 20 --sort cost --all 30d
python3 scripts/token_usage.py --leaderboard --format markdown --no-quota
```

`--session-id` and `--config-dir` are accepted as aliases for
`--conversation-id` and `--app-data-dir`.

### 4. Optional Live Status Line

Display live token, estimated cost (`Cost: $0.45`), context window
(`Ctx: <used>/<max> (<pct>%)`), generation speed (`Speed: 95 tok/s`), and model
usage in the Claude Code status line
(does **not** run `/usage` on refresh). A plugin cannot install a status line
by itself, so the plugin can add one to your Claude Code settings when you ask.
Use any of these:

1. **From a terminal**:
   ```bash
   python3 /path/to/claude-plugins/token-usage/scripts/token_usage.py --enable-statusline
   ```
   `--disable-statusline` removes it again and `--show-prefs` shows the current
   state.
2. **In chat**: ask Claude to "enable the token-usage status line" (or run
   `/token-usage statusline on`). Claude Code asks you to approve the change.
3. **By hand**: add the entry shown below to `~/.claude/settings.json`.

Enabling adds a `statusLine` entry to `~/.claude/settings.json`
(`$CLAUDE_CONFIG_DIR/settings.json` when that is set) and keeps every other
setting. If you already had a status line, the plugin saves it in its
`preferences.json`, and disabling restores it. Disabling never removes a status
line the plugin did not add. `settings.json` is rewritten with 2-space
indentation. Set `TOKEN_USAGE_DISABLE_PREFS_WRITE=1` to block these writes.

The manual entry:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /path/to/claude-plugins/token-usage/scripts/statusline.py"
  }
}
```

## Which conversations are included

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

`<app data>` is `~/Library/Application Support` on macOS, `%APPDATA%` on Windows,
and `~/.config` on Linux.

Cowork sessions run in virtual machines, never directly on the host. Picking a
local folder for a Cowork session decides which files it can reach, not where it
runs. A session that works on a local folder is typically split across two VMs:

- **The agent runs in a cloud VM.** The agent loop runs in a VM in Anthropic's
  cloud, which makes every model call and keeps the transcript. So all of the
  session's tokens are spent there, and none of them are recorded on this computer.
- **Commands run in a local VM.** The desktop app runs a small Linux VM on this
  computer (its image is in `<app data>/Claude/vm_bundles/`). The VM mounts the
  folders you picked and runs the shell commands the cloud agent sends it, as
  one-off processes. It makes no model calls, so it uses no tokens. The desktop
  app also copies files the session delivers back into your folder.

The desktop app's logs (`~/Library/Logs/Claude/main.log` on macOS) record each command
the local VM runs as a `[remote-bash]` line. While the local VM is still downloading,
the cloud agent may work on copies of your files that it uploaded instead.

Such sessions are not in the token totals. `--all` also scans the `local_<id>`
directories above, for Cowork sessions whose transcript is kept on this computer,
but a session that runs as described here leaves none.

Chat conversations (the Chat tab of the desktop app, and claude.ai) are not
included either. They run and are stored on Anthropic's servers. The desktop app
keeps only a small browser cache of them, with no token counts.

The token totals leave out cloud sessions and Chat conversations, but the quota
percentages include them because quota is per account.

Passing `--app-data-dir` limits the scan to that one directory.

## Leaderboard history index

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

- Each response is counted once, for the oldest session holding it, so a
  forked session's inherited history is not counted twice. `--all` uses the
  same rule.
- A session whose transcript is later deleted (by `cleanupPeriodDays` or by
  hand) stays in the index and is marked with `†`. To forget all history,
  delete the database file.
- `--no-cache` builds the leaderboard in memory from the transcripts on disk.

## Account-Plan Quota Notes

- **Claude subscription plans**: Shows the **5-hour** and **weekly** buckets
  that `/usage` reports, with reset countdowns, plus model-specific weekly
  buckets when present.
- **API key / Amazon Bedrock / Google Cloud / Microsoft Foundry / offline /
  sandboxed**: Degrades cleanly with a short **Quota unavailable** notice while
  still showing all token and model statistics.
- The quota shown is for the account the `claude` CLI is signed in to. Set
  `TOKEN_USAGE_CLAUDE_BIN` (or pass `--claude-bin`) if `claude` is not on `PATH`.

## Differences from the Antigravity plugin

- **No automatic side pane**: Claude has no equivalent of Antigravity's `aux_pane`
  entrypoint, which opens the panel beside the chat. In the Claude desktop app the
  panel appears in the conversation, and you move it to another pane yourself.
- **Artifacts are opt-in**: A Claude Code artifact is a page hosted on claude.ai
  rather than a local file, so one is published only when you ask for it.
- **Default cache write rates**: A pricing entry without cache write rates uses
  Claude's standard multipliers (1.25x input for 5-minute writes, 2x for 1-hour
  writes) instead of the plain input rate.
- **No Gemini/GPT rates or placeholder model IDs** in the bundled catalog.
- **No precision speed hooks**: Antigravity's optional Tier 2 hooks are not
  ported. Claude Code transcripts time every response, so speed comes from them,
  with the status line payload's API duration as a fallback. There is no
  in-flight timer.
- **No sidebar entrypoints**: Claude has no host entrypoint API, so there is no
  `aux_pane` / `global` entrypoint and no sidebar preference.
- **Leaderboards are kept across transcript cleanup**: The history index keeps
  sessions whose transcripts Claude Code has deleted, marked `†`.

## Notes

- The primary repository where this plugin is developed is at
  https://github.com/tytso/teds-kernel-skills. It is mirrored to
  https://github.com/tytso/claude-token-usage as a standalone repository
  containing only this plugin, which doubles as its marketplace, to make it
  easier to install using `/plugin marketplace add` and `/plugin install`.
- Counts reflect completed responses written to the session transcript; the
  currently in-flight response is recorded after the turn finishes.
- Claude Code's transcript format and `/usage` text are internal and can change
  between releases. This version was checked against Claude Code 2.1.357.
- Small background requests that Claude Code does not record in the transcript,
  such as session title generation, are not counted, so `/usage` can report
  slightly more.
- Claude Code deletes terminal transcripts after 30 days by default
  (`cleanupPeriodDays`), which limits how far back `--all` can look. Desktop app
  transcripts are kept unless `desktopSessionCleanupPeriodDays` is set.
- A forked session's own report includes the history it inherited. `--all`
  counts shared history once.
- Subagent transcripts that are missing or unreadable are listed under
  **Inaccessible Subagents** without failing the report.
- Set `TOKEN_USAGE_MODEL_CONTEXT_LIMITS` to a JSON object mapping model IDs or
  prefixes to positive integers (e.g., `{"my-model": 512000}`) to override
  built-in context window limits.
- Set `TOKEN_USAGE_PRICING_FILE` to a JSON pricing catalog path (or pass
  `--model-catalog` / `--pricing-file`) to override or extend `scripts/model_catalog.json`.
- Set `TOKEN_USAGE_MODEL_PRICING` to a JSON object mapping model IDs or prefixes
  to `{"input": ..., "cache": ..., "output": ..., "cache_write": ...,
  "cache_write_1h": ...}` rates (USD per 1M tokens) to override catalog rates
  (`TOKEN_USAGE_MODEL_PRICING` > `--pricing-file` > `TOKEN_USAGE_PRICING_FILE` >
  bundled catalog).
- Costs are API-equivalent USD estimates derived from token counts and do not
  represent subscription quota drawdowns. Thinking tokens are included in
  `output_tokens` and are never double-counted.
- Bundled rates come from the
  [Claude pricing page](https://platform.claude.com/docs/en/about-claude/pricing),
  except Claude 3.x rates, which come from the Antigravity plugin's catalog.

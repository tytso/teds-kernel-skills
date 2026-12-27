# Token Usage Plugin for Antigravity

See how many tokens you have used, what your session / conversation
would cost at API rates (and how much prompt caching saved you), how
fast models are generating, which models and subagents were called, how
full your context window is, and how much of your 5-hour and weekly
quota remains — right inside Antigravity.

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues).

## Features

- **Interactive side panel & leaderboard**: Open a dedicated **Token Usage**
  side panel with **Session**, **Breakdown** and **Leaderboard** tabs, or jump straight to the
  full-page Historical Leaderboard from the left sidebar. Toggle subagents on
  or off, refresh on demand, or turn on optional live updates while a turn is
  running.
- **Session token & cost breakdown**: View uncached input, cached input,
  output, and total tokens for every model used in a conversation (including
  spawned subagents), along with call counts, cache hit rate, estimated
  API-equivalent USD cost, and estimated cache savings.
- **Where the cost went**: See which tools (Read, Bash, Grep, each MCP
  server) cost the most, which calls made the cost jump (a large file read, a
  cache that expired after an idle gap, a model switch, a compaction) and
  which turns were the most expensive, for the current conversation or any
  conversation on the leaderboard. Open it from the **Breakdown** tab or by asking in chat. The per-tool split is an estimate:
  tool results are sized from their text.
- **Context window usage**: Track your current conversation's context window
  size against the active model's maximum capacity with a visual fill bar, plus
  a warning at 80% or higher so you know when to run `/compact`.
- **Generation speed (tok/s)**: See effective generation speed per step, per
  model, and across the session. Works retroactively on past conversations with
  zero overhead, and includes an optional high-precision timing mode in
  Preferences for exact per-turn speed and a live in-flight timer.
- **Historical leaderboards & activity heatmap**: Rank your past conversations
  across all time, 7/30/90 days, 24 hours, or your current 5-hour / weekly
  quota window by tokens, cost, output, calls, cache savings, or recency.
  Includes Active Days, Streak, and Peak Day stats, a daily activity heatmap,
  and click-to-inspect drill-down for any session.
- **5-hour & weekly rolling quota**: Check remaining quota percentages,
  progress bars, and reset countdowns directly alongside your usage stats.
- **Works across all Antigravity surfaces**:
  - **Antigravity App**: Interactive side panel and left-sidebar leaderboard,
    plus a pinned `token_usage.md` dashboard in the **Artifacts** tab.
  - **Remote Control (`antigravity.google.com`) & Headless `agy`**: Pinned
    `token_usage.md` dashboard in the **Artifacts** tab with a compact 1-line
    summary in chat.
  - **CLI (TUI) & IDE extensions**: Clean Markdown report in chat, plus an
    optional live status bar in the `agy` terminal TUI.
- **Customizable preferences**: Adjust settings from the **⚙** Preferences menu
  in the side panel (or by asking in chat), including hiding the left-sidebar
  icon to save space on mobile screens while keeping the Leaderboard tab in the
  side panel.
- **Zero extra dependencies**: Uses standard Python 3 (3.9+) only — nothing
  extra to install.

## Installation

Install the published plugin from
[https://github.com/tytso/agy-token-usage](https://github.com/tytso/agy-token-usage)
using the `agy` CLI:

```bash
agy plugin install https://github.com/tytso/agy-token-usage
```

### Updating

Open the **⚙** Preferences popover in the side panel. The **Plugin Updates** row
shows your installed version and checks GitHub for a newer one; click
**Update to vX.Y.Z** to install it. You can also ask in chat:

> Check whether there is a newer version of the token-usage plugin, and update it.

The update downloads the new version from GitHub, checks it with
`agy plugin validate --strict`, then reinstalls the plugin. If the install
fails, the previous version is put back. The download is not signed, so an
update trusts the plugin's GitHub repository. Your preferences are kept. Progress
and errors are written to `~/.gemini/config/token-usage-update/update.log`.

To update by hand instead, uninstall the old version and reinstall:

```bash
agy plugin uninstall token-usage
agy plugin install https://github.com/tytso/agy-token-usage
```

After updating, restart Antigravity (or restart `token-usage_token-usage-mcp`
under **MCP Servers** settings) so the new version is loaded.

## Usage

### 1. In Chat & Side Panel

Run `/token-usage` in chat, or ask in plain language:

> Show the total tokens, models consumed, and remaining quota for this conversation.

> Show my all-time token usage leaderboard and heaviest conversations.

> Which tools cost the most in this conversation, and why did the cost jump?

- In the **Antigravity App**, this opens or updates the **Token Usage** side
  panel and updates `token_usage.md` in the **Artifacts** tab.
- On **Remote Control (`antigravity.google.com`)** and **headless `agy`**, this
  creates or refreshes `token_usage.md` in the right-hand **Artifacts** pane
  and replies with a compact summary line and link in chat. Re-running
  `/token-usage` refreshes the dashboard in place.
- In the **CLI (TUI)** or **IDE extensions** without an Artifacts pane, the
  Markdown report is shown directly in chat.

### 2. Preferences

Open the **⚙** Preferences popover in the side panel — or simply ask the agent
in chat — to check for plugin updates (see [Updating](#updating)) or configure:

- **Sidebar leaderboard icon**: Hide the left-sidebar icon on narrow or mobile
  PWA screens while keeping the **Leaderboard** tab accessible in the side
  panel.
- **High-precision generation speed**: Turn on millisecond-accurate timing for
  every turn (including final text responses) and a live in-flight timer.
- **`agy` terminal status line**: Enable or disable the live status bar in the
  `agy` TUI.

### 3. Optional `agy` Terminal Live Status Line

Show live token count, estimated cost (`Cost: $0.45`), context window usage
(`Ctx: <used>/<max> (<pct>%)`), and active model in the `agy` terminal status
bar.

Enable it in any of three ways:

1. **In chat (easiest)**: Ask the agent:
   > Enable the token-usage status line

   Your previous status line setting is preserved, so asking to disable it
   later restores what you had before. If an `agy` TUI session is already open,
   run `/statusline on` or restart `agy` to pick up the change.
2. **Inside an open `agy` TUI session (takes effect immediately)**:
   ```text
   /statusline ~/.gemini/config/plugins/token-usage/scripts/statusline.py
   ```
3. **From a terminal**:
   ```bash
   python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage.py --enable-statusline
   # To disable and restore any previous status line:
   python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage.py --disable-statusline
   ```
   *(On Windows, replace `~/.gemini/...` with `%USERPROFILE%\.gemini\...`.)*

### 4. Command-Line Reports

You can also run reports directly from your terminal using the Python
script `token_usage.py`. You can run it directly with:

```bash
python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage.py
```

However, on Linux and macOS, if you have a directory in your `PATH` (such as
`/usr/local/bin` or `~/.local/bin`), it is more convenient to create a symbolic
link to the `token_usage.py` script. For example, if `~/bin` is already in your
`PATH`, you can do the following so you can run the command without specifying
the full pathname each time:

```bash
ln -s ~/.gemini/config/plugins/token-usage/scripts/token_usage.py ~/bin
```

Without any arguments, `token_usage.py` displays information about the most
recent/current conversation. To see information for all recent conversations,
use the `--all` option. By default, `--all` prints conversations from the past
24 hours, or you can specify a time period such as `--all 5h` or `--all weekly`
to determine when the current 5-hour or weekly quota bucket began and report
only the turns recorded within that bucket. (If a conversation started before
the current quota bucket, only the turns within the bucket are counted.) If
Antigravity does not enforce a 5-hour quota limit (such as on the Free and Plus
tiers), then `token_usage.py --all 5h` displays conversations from the trailing
5 hours.

The `token_usage.py` script can also generate a leaderboard similar to what is
available in the side panel. For example, the following generates the top 20
conversations by cost over the last 30 days:

```bash
token_usage.py --leaderboard --top 20 --sort cost --all 30d
```

To see which tools cost the most and where the cost jumped in the current
conversation, use `--breakdown` (add a number to list more spikes and turns):

```bash
token_usage.py --breakdown --format markdown
```

There are more options and functionality supported by `token_usage.py`. To see
the complete list, use the `--help` option. For example, if you want the report
in an alternate format (including Markdown), or if you want to enable or
disable the token-usage status line, all of this can be done with the
appropriate command-line options.

## Account-Plan Quota Notes

- **Personal Google AI Pro / Ultra**: Shows both **5-hour** and **weekly**
  rolling quota buckets and reset countdowns per model group.
- **Personal Free / Google AI Plus**: Shows the **weekly** bucket only.
- **Google Workspace (Team Standard / Premium / PAYG)**: Consumer 5h/weekly
  buckets do not apply; displays the returned quota summary text instead.
- **BYOK (Gemini API key) / GCP PAYG / offline / sandboxed**: Degrades cleanly
  with a short **Quota unavailable** notice while still showing all token,
  cost, speed, and model statistics.

## Good to Know

- **Completed turns**: Token counts reflect completed turns; the currently
  streaming response is included as soon as the turn finishes.
- **Cost breakdown**: The model provider reports tokens per request, not per
  tool, so the breakdown estimates each tool's share. It sizes the content a
  request added (tool results, prompts, the previous response) from its text,
  scales those sizes to the request's measured new tokens, and splits each
  later request's cache-read cost across what is still in the context. The
  per-tool costs add up to the session's estimated cost.
- **Estimated costs**: USD figures are API-equivalent estimates derived from
  token counts and do not represent subscription quota drawdowns. If any model
  does not have published pricing, totals are marked with `+` rather than
  guessing a price.
- **Thinking tokens**: Shown for reference where available and never
  double-counted in totals.
- **Inaccessible subagents**: If a subagent's logs cannot be read (for example
  due to sandbox permissions), it is listed under **Inaccessible Subagents**
  without failing the rest of the report.
- **Restricting the plugin**: Set these environment variables to `1` before
  starting Antigravity:
  - `TOKEN_USAGE_CURRENT_SESSION_ONLY` reports only on the current conversation.
  - `TOKEN_USAGE_DISABLE_PREFS_WRITE` stops the plugin, and anything that
    asks it to, from changing its preferences or security settings.
  - `TOKEN_USAGE_DISABLE_SELF_UPDATE` turns off updates from within the plugin.
- **Privacy**: Token counts, costs and the leaderboard are computed locally
  from files on this computer, and the plugin never reads your credentials.
  Two features reach beyond this computer:
  - **Quota**: The plugin runs `agy usage --json`, which asks Google for your
    remaining quota using Antigravity's own sign-in.
  - **Updates**: Opening ⚙ Preferences, or asking whether an update is
    available, fetches the plugin's published `plugin.json` from GitHub
    (`raw.githubusercontent.com`), the first time Antigravity is
    started, and then at most once a day.  The request sends no usage
    data. Installing an update downloads the new version from GitHub.

---

For tips on how to be more efficient at managing token usage and the
context window, see [TIPS.md](TIPS.md).

If you are interested in the plugin's architecture, MCP tool schemas, environment
variables, or contributing, see [README-for-developers.md](README-for-developers.md).


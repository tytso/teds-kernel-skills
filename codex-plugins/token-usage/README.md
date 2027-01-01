# Token Usage Plugin for Codex

See how many tokens you have used, what your thread would cost at API
rates (and how much prompt caching saved you), how fast models are
generating, which models and subagent threads were called, how full
your context window is, and how much of your 5-hour and weekly plan
limits remain — right inside Codex.

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues).

## Features

- **Live status line**: Show the model, thread tokens, estimated cost, context
  use, generation speed, and your 5-hour / weekly limits in the Codex TUI
  footer, as colored badges (green, yellow below 50% left, red below 20%).
- **Thread token & cost breakdown**: View uncached input, cached input,
  output, reasoning, and total tokens for every model used in a thread
  (including the subagent threads it spawned), along with call counts, cache
  hit rate, estimated API-equivalent USD cost, and estimated cache savings.
- **Where the cost went**: See which tools (Read, Bash, Grep, each MCP
  server) cost the most, which calls made the cost jump (a large file read, a
  cache that expired after an idle gap, a model switch, a compaction) and
  which turns were the most expensive, for the current thread or any
  thread on the leaderboard. Ask in chat, or open the panel's **Breakdown**
  tab where Codex shows the panel. The per-tool split is an estimate: tool
  results are sized from their text.
  In the panel, hover over a bar in the **Cost per Call** chart to see its
  turn and tokens, or click it for that call's cost, context use, speed,
  cache hit rate and top tools.
- **Context window usage**: Track your current thread's context use against
  the model's usable window, with a warning at 80% or higher so you know when
  to run `/compact`.
- **Generation speed (tok/s)**: See effective generation speed per model and
  across the thread (average, latest, and peak). Works retroactively on past
  threads with zero overhead.
- **Historical leaderboards & activity heatmap**: Rank your past threads
  across all time, any number of days or hours, or your current 5-hour /
  weekly window by tokens, cost, output, calls, cache savings, speed, or
  recency. Includes Active Days, Streak, and Peak Day stats and an activity
  heatmap. Threads whose rollouts were deleted stay on the leaderboard.
- **Optional unified cross-harness & multi-profile leaderboard**: Opt in to
  combine token totals, estimated USD cost, daily/sub-day activity heatmaps,
  and an 8-week ISO trend across Codex, Antigravity, Claude Code, and multiple
  local profiles — without sharing prompts, titles, or file paths.
- **5-hour & weekly plan limits**: Check remaining percentages, progress bars,
  and reset countdowns, plus your plan type and any credits, directly
  alongside your usage stats. Checking limits costs no tokens and makes no
  network call.
- **Dashboards**: Get the report in chat, as a Markdown dashboard, or as a
  standalone HTML page. Hosts that render MCP Apps also get an interactive
  **Session | Breakdown | Leaderboard** panel.
- **Self update**: When a new version of the plugin is available you can
  easily upgrade to the latest version.  The update is digitally signed
  using post-quantum cryptography.
- **Zero extra dependencies**: Uses standard Python 3 (3.9+) only — nothing
  extra to install.

## Installation

Requires Python 3.9+ (`python3 --version`; on Windows ensure `python3` runs a
real Python 3.9+ interpreter rather than the Microsoft Store alias stub) and
the `codex` CLI.

### Quick install from GitHub

Add the published plugin at
[https://github.com/tytso/codex-token-usage](https://github.com/tytso/codex-token-usage)
as a marketplace, then install the plugin from it:

```bash
codex plugin marketplace add tytso/codex-token-usage
codex plugin add token-usage@teds-token-usage
```

> **Trust note:** Quick install accepts whatever the repository serves when you
> run the command, and Codex can refresh remote marketplaces independently.
> Once a verified self-update runs (or if you use the reviewed local install
> below), `teds-token-usage` points to a private local directory.

### Reviewed local install from a saved `.zip` archive

To inspect the exact files before installing (see also
[https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html)):

1. Download a release archive (`codex-token-usage-<version>.zip`) from GitHub
   Releases or `https://thunk.org/token-usage/` into a private folder outside
   any project, and record its SHA-256 (`shasum -a 256`, `sha256sum`, or
   PowerShell `Get-FileHash -Algorithm SHA256`).
2. Extract a review copy, verify it contains no symbolic links or junctions
   (`find . -type l` on macOS/Linux; `Get-ChildItem -Recurse -Force | Where-Object LinkType`
   in PowerShell), and inspect hidden files including `.codex-plugin/plugin.json`,
   `.agents/plugins/marketplace.json`, and `.mcp.json`.
3. Re-verify the `.zip` SHA-256 and extract to a private directory containing
   `.agents` (`ls -la` / `Get-ChildItem -Force`). Inspect existing
   registrations first:

```bash
codex plugin marketplace list --json
codex plugin list --marketplace teds-token-usage --json
```

   Stop if a conflicting `teds-token-usage` marketplace already exists (only
   remove or replace it deliberately). Next, register the reviewed local
   directory:

```bash
codex plugin marketplace add "FULL_PATH"
```

   Verify that `teds-token-usage` points to `"FULL_PATH"` before installing:

```bash
codex plugin marketplace list --json
```

   Stop unless `teds-token-usage` resolves to `"FULL_PATH"`. Finally, install
   the plugin from that verified local marketplace:

```bash
codex plugin add token-usage@teds-token-usage
```

To review every
future change yourself, disable self-updates (`TOKEN_USAGE_DISABLE_SELF_UPDATE=1`
or `token_usage_admin.py set-host --disable-self-update true`).

Start a new Codex session to load it. `codex plugin list --marketplace teds-token-usage --json`
shows the plugin and `codex mcp list` shows its `token-usage-mcp` server.

### Updating

In hosts that show the interactive panel, opening the panel runs a cached
(once-per-day) GitHub check and displays a dismissible update banner when a
newer dual-signed release is available (dismissing hides the reminder for 24
hours in the MCP server's memory). You can also open **⚙** Preferences: the
**Plugin Updates** row shows your installed version and checks GitHub for a
newer dual-signed release. Click **Compare thunk.org** to compare GitHub
against `https://thunk.org/token-usage/token-usage-release.json` on demand, or
click **Update to vX.Y.Z** to install a verified release. You can also ask in
chat:

> Check whether there is a newer version of the token-usage plugin, and update it.

Self-updates verify **both** Ed25519 and ML-DSA-65 signatures and the `.zip`
archive SHA-256 in a detached helper, then stage the verified files locally
into a private per-profile `teds-token-usage` marketplace and install into
Codex's cache without performing a second remote download. Output is written to
`~/.codex/plugins/data/token-usage/update/update.log`.

Then start a new Codex session so the new version is loaded.

### Migration & Manual Key Recovery

- **Upgrading from an older unsigned version (`< 1.7.0`):** Older versions do
  not contain the Ed25519 + ML-DSA-65 verifiers or pinned public keys, so an
  unsigned update cannot establish cryptographic trust. Starting with `1.7.0`,
  all three plugin variants share unified version numbers and `v{version}`
  release tags. Inspect existing registrations
  (`codex plugin marketplace list --json`) before replacing `teds-token-usage`
  deliberately using the reviewed local `.zip` steps above (or quick install);
  your profile data (`~/.codex/plugins/data/token-usage/`, including
  preferences and `history_index.sqlite3`) and unified rollups are preserved.
  When the first verified self-update runs, it automatically transitions
  `teds-token-usage` from the remote GitHub marketplace to a private
  per-profile local marketplace. Start a new Codex session afterward.
- **Manual recovery after unrecoverable signing-key loss:** If a signing key is
  lost and backups cannot restore it, automatic self-updates stop rather than
  falling back to a single signature or accepting an unchained mirror key.
  Download the replacement archive and verify its SHA-256 directly from
  [https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html),
  inspect the current registration (`codex plugin marketplace list --json`),
  deliberately remove the old marketplace
  (`codex plugin marketplace remove teds-token-usage`), add your verified local
  directory (`codex plugin marketplace add "FULL_PATH"`), verify it with
  `codex plugin marketplace list --json`, reinstall
  (`codex plugin add token-usage@teds-token-usage`), and start a new Codex
  session. The recovered package carries a higher `bootstrap_generation`,
  offline-enrolling the replacement keys on startup while preserving
  preferences, history, unified rollups, and the monotonic
  `highest_release_sequence` floor (older `bootstrap_generation` packages are
  permanently rejected and cannot resume authority). If the website is
  unreachable or the checksum fails, stop and keep your current installation
  working—never downgrade or bypass verification.

### Uninstalling

Before uninstalling, run `prepare-uninstall` so your previous status line
provider is restored in `config.toml` and any exported unified rollup files are
deleted cleanly:

```bash
python3 ~/.codex/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage_admin.py prepare-uninstall --yes
codex plugin remove token-usage@teds-token-usage
codex plugin marketplace remove teds-token-usage
```

You can also ask Codex to *"uninstall token-usage"* to print the exact cleanup
command for your profile, or open **⚙ Preferences → Terminal wizard &
uninstall** in the panel. The plugin's data directory
(`~/.codex/plugins/data/token-usage/`, holding its preferences and leaderboard
history) is not removed automatically; pass `--remove-state` to
`prepare-uninstall` or delete it by hand if you like.

## Usage

### 1. In Chat

Run `$token-usage` (or `/token-usage`) in chat, or ask in plain language:

> Show the total tokens, models, cost and remaining limits for this thread.

> Show my all-time token usage leaderboard and heaviest threads.

> Which tools cost the most in this thread, and why did the cost jump?

You can also ask for usage over the last day or week (or the current 5-hour
window), a dashboard, or to turn the status line on or off, and the skill does
the rest.

### 2. Live Status Line

Turn on the status line in any of these ways:

1. **In the TUI**: open `/statusline`, choose **Choose a status line
   provider**, and select **Token usage**. Codex saves the choice.
2. **In chat (easiest)**: Ask Codex:
   > Enable the token-usage status line
3. **From a terminal**:
   ```bash
   python3 ~/.codex/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py --enable-statusline
   ```

Options 2 and 3 update `~/.codex/config.toml` for you without touching any
other setting. Your previous status line provider is preserved, so disabling
it later (by asking in chat, or with `--disable-statusline`) restores what you
had before.

### 2b. Unified Cross-Harness Leaderboard & Admin CLI

By default, every Codex profile stays strictly local and never writes to the
shared rollup directory. To combine usage across Codex, Antigravity, Claude
Code, or multiple `CODEX_HOME` profiles:

1. **Opt in** in each profile you want to include — from **⚙ Preferences**
   (**Unified leaderboard**), by asking Codex (*"Enable unified token-usage
   rollup"*), or from a terminal:
   ```bash
   python3 ~/.codex/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage_admin.py enable-unified
   ```
2. **View combined totals** using the **This harness / Unified** toggle on the
   Leaderboard tab (which also works locally inside offline `--format html`
   snapshots), by asking in chat (*"Show my unified token usage across all
   agents"*), or on the CLI:
   ```bash
   token_usage.py --leaderboard --unified --all 30d
   ```
3. **Interactive admin wizard & optional `token-usage-ctl` wrapper**: Run
   `token_usage_admin.py` with no arguments for a guided menu covering Unified
   opt-in, profile labels, per-profile `host.json` overrides (`cli_bin`,
   `disable_self_update`, `model_catalog`), `TOKEN_USAGE_ROLLUP_DIR` setup
   (`print-rollup-env`), `prepare-uninstall`, and installing an optional
   `token-usage-ctl` launcher in `~/.local/bin` (with a self-contained cleanup
   fallback if the plugin directory was already removed).
4. **Opt out at any time**: Turning **Unified leaderboard** off (or running
   `token_usage_admin.py disable-unified`) immediately deletes this profile's
   active and archived rollup files.

**Separate profiles** (for example, work and personal): `CODEX_HOME` must
be an absolute path such as `~/.codex-work`. If it is not, the plugin reports
an error rather than reading or changing your default profile.

**What Unified rollup shares**: Each opted-in profile writes only a private
(`0600`) SQLite file in a private (`0700`) rollup directory containing a
`buckets` table (per-session 15-minute UTC timing, randomized opaque
`session_num`, total tokens, output tokens, call counts, priced call counts,
and estimated USD cost) and a `meta` table (`plugin_version`,
`pricing_catalog_version` — recorded as `"custom"` when a custom catalog or
pricing override is active — `first_activity`/`last_activity`, optional
user-set `profile_label`, freshness timestamps, and sticky `archived_*` totals
if over 500k rows roll over). It never writes prompts, thread titles, workspace
paths, model names, or real thread UUIDs. Note that per-session
`(bucket, session_num)` rows do reveal when each thread was active and its
per-15-minute token volume and cost to other opted-in profiles reading the same
rollup directory.

### 3. Command-Line Reports

You can also run reports directly from your terminal using the Python
script `token_usage.py`, which is installed under a directory named for the
plugin version:

```bash
python3 ~/.codex/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py
```

On Linux and macOS, if you have a directory in your `PATH` (such as
`/usr/local/bin` or `~/.local/bin`), it is more convenient to create a symbolic
link to the `token_usage.py` script. For example, if `~/bin` is already in your
`PATH`:

```bash
ln -sf ~/.codex/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py ~/bin
```

Because the path includes the version, re-create the link after updating the
plugin.

Without any arguments, `token_usage.py` displays information about the
current thread (or, outside Codex, the newest thread started in the current
directory). To see information for all recent threads, use the `--all`
option. By default, `--all` prints threads from the past 24 hours, or you can
specify a time period such as `--all 48`, `--all 30d`, `--all 5h` or
`--all weekly`. The `5h` and `weekly` windows start when your current 5-hour
or weekly limit window began and report only the turns recorded within that
window. (If a thread started before the current window, only the turns within
the window are counted.)

The `token_usage.py` script can also generate a leaderboard. For example, the
following generates the top 20 threads by cost over the last 30 days:

```bash
token_usage.py --leaderboard --top 20 --sort cost --all 30d
```

To see which tools cost the most and where the cost jumped in the current
thread, use `--breakdown` (add a number to list more spikes and turns):

```bash
token_usage.py --breakdown --format markdown
```

There are more options and functionality supported by `token_usage.py`. To see
the complete list, use the `--help` option. For example, if you want the report
in an alternate format (including Markdown, JSON, or a standalone HTML
dashboard via `--format html > token_usage.html`), or if you want to
enable or disable the token-usage status line, all of this can be done with
the appropriate command-line options.

## Which Threads Are Included

Every thread recorded on **this computer**: the Codex CLI and TUI, `codex
exec`, the IDE extension, the Codex desktop app, and other app-server clients.

Not included: Codex cloud tasks (they run on OpenAI's servers and leave no
record here), although they draw on the same plan limits. Threads on remote
hosts (SSH, `--remote`) are counted on that host — run the script there.

## Account-Plan Notes

- **ChatGPT plans**: Show the windows Codex reports — typically 5-hour and
  weekly, or a single longer window on some plans — with reset countdowns,
  plus the plan type and credits.
- **API key / other providers / no model call yet**: Degrades cleanly with a
  **Quota unavailable** notice while still showing all token, cost, speed, and
  model statistics.
- Limits are as fresh as the newest model response on this computer; the
  status line uses the live values Codex passes it.

## Good to Know

- **Completed turns**: Token counts reflect completed responses; the currently
  streaming response is included as soon as it finishes.
- **Cost breakdown**: The model provider reports tokens per request, not per
  tool, so the breakdown estimates each tool's share. It sizes the content a
  request added (tool results, prompts, the previous response) from its text,
  scales those sizes to the request's measured new tokens, and splits each
  later request's cache-read cost across what is still in the context. The
  per-tool costs add up to the thread's estimated cost.
- **Estimated costs**: USD figures are API-equivalent estimates derived from
  token counts and do not represent subscription limit drawdowns. If any model
  does not have published pricing, totals are marked with `+` rather than
  guessing a price.
- **Reasoning tokens**: Shown for reference and never double-counted in
  totals.
- **Prompts as titles**: A thread without a title is listed by its first
  prompt. To show `(untitled)` instead, ask Codex to turn off the
  token-usage `prompt_titles` preference.
- **Restricting the plugin**: Set these environment variables to `1` before
  starting Codex:
  - `TOKEN_USAGE_CURRENT_SESSION_ONLY` reports only on the current thread.
    It also refuses changes that would share more later: turning Unified on,
    changing the profile label, and enabling prompt excerpts for anything but
    the current thread. Turning Unified or excerpts off always works, and
    turning Unified off still deletes this profile's rollup files.
  - `TOKEN_USAGE_DISABLE_LEADERBOARD` turns off the leaderboard, turning
    Unified on, and changing the profile label.
  - `TOKEN_USAGE_DISABLE_PREFS_WRITE` stops the plugin, and anything that
    asks it to, from changing its preferences or security settings.
  - `TOKEN_USAGE_DISABLE_SELF_UPDATE` turns off updates from within the plugin.
  - `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP` disables unified rollup reads and
    exports completely.
- **Privacy**: Token counts, costs, the leaderboard and plan limits are all read
  from files on this computer, and the plugin never reads your credentials. The
  one exception is updates: opening ⚙ Preferences, or asking whether an update
  is available, fetches the plugin's published `plugin.json` from GitHub
  (`raw.githubusercontent.com`), the first time Codex is started, and
  then at most once a day.  The request sends no usage data.  Installing
  an update runs `codex plugin` commands, which download from the
  marketplace you installed from.

---

For tips on how to be more efficient at managing token usage and the
context window, see [TIPS.md](TIPS.md).

If you are interested in the plugin's architecture, MCP tool schemas, environment
variables, or contributing, see [README-for-developers.md](README-for-developers.md).

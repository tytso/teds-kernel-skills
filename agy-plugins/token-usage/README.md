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
  In the panel, hover over a bar in the **Cost per Call** chart to see its
  turn and tokens, or click it for that call's cost, context use, speed,
  cache hit rate and top tools.
- **Context window usage**: Track your current conversation's context window
  size with a visual fill bar, plus a warning at 80% or higher so you know when
  to run `/compact`. The status line measures usage against the size at which
  Antigravity compacts automatically. Reports and the panel can do so only when
  `AGY_CLI_AUTO_COMPACT_OVERRIDE` is set; otherwise they use the model's maximum
  and say that the limit is unknown.
- **Generation speed (tok/s)**: See effective generation speed per step, per
  model, and across the session. Works retroactively on past conversations with
  zero overhead, and includes an optional high-precision timing mode in
  Preferences for exact per-turn speed and a live in-flight timer.
- **Historical leaderboards & activity heatmap**: Rank your past conversations
  across all time, 7/30/90 days, 24 hours, or your current 5-hour / weekly
  quota window by tokens, cost, output, calls, cache savings, or recency.
  Includes Active Days, Streak, and Peak Day stats, a daily activity heatmap,
  and click-to-inspect drill-down for any session.
- **Optional unified cross-harness & multi-profile leaderboard**: Opt in to
  combine token totals, estimated USD cost, daily/sub-day activity heatmaps,
  and an 8-week ISO trend across Antigravity, Claude Code, Codex, and multiple
  local profiles — without sharing prompts, titles, or file paths.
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
- **Self update**: When a new version of the plugin is available you can
  easily upgrade to the latest version.  The update is digitally signed
  using post-quantum cryptography.
- **Zero extra dependencies**: Uses standard Python 3 (3.9+) only — nothing
  extra to install.

## Installation

Requires Python 3.9+ (`python3 --version`; on Windows ensure `python3` runs a
real Python 3.9+ interpreter rather than the Microsoft Store alias stub) and
the `agy` CLI.

### Quick install from GitHub

Install the published plugin from
[https://github.com/tytso/agy-token-usage](https://github.com/tytso/agy-token-usage)
using the `agy` CLI:

```bash
agy plugin install https://github.com/tytso/agy-token-usage
```

> **Trust note:** Quick install accepts whatever the repository serves when you
> run the command. Subsequent self-updates from a trusted installation require
> both Ed25519 and ML-DSA-65 signatures.

### Reviewed local install from a saved `.zip` archive

If you prefer to inspect the exact files before installing (see also
[https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html)):

1. Download a release archive (`agy-token-usage-<version>.zip`) from GitHub
   Releases or `https://thunk.org/token-usage/` into a private folder outside
   any project, and record its SHA-256 (`shasum -a 256`, `sha256sum`, or
   PowerShell `Get-FileHash -Algorithm SHA256`).
2. Extract a review copy, verify it contains no symbolic links or junctions
   (`find . -type l` on macOS/Linux; `Get-ChildItem -Recurse -Force | Where-Object LinkType`
   in PowerShell), and inspect all files including `plugin.json`,
   `mcp_config.json`, and `hooks.json`.
3. Re-verify the `.zip` SHA-256 and extract to a clean directory containing
   `plugin.json`. Inspect any existing install first:

```bash
agy plugin list --json
```

   Stop if an unexpected `token-usage` installation is already present. Next,
   validate the extracted directory:

```bash
agy plugin validate --strict "FULL_PATH"
```

   Stop if validation reports any error. Finally, install locally from the
   reviewed directory:

```bash
agy plugin install "FULL_PATH"
```

To review every future change yourself instead of using self-updates, disable
plugin self-updates with `TOKEN_USAGE_DISABLE_SELF_UPDATE=1` or
`token_usage_admin.py set-host --disable-self-update true`.

### Updating

Opening the Token Usage panel runs a cached (once-per-day) GitHub check and
shows a dismissible update banner if a newer dual-signed release is available
(dismissing hides the reminder for 24 hours in the MCP server's memory). You
can also open the **⚙** Preferences popover in the side panel: the **Plugin
Updates** row shows your installed version and checks GitHub for a newer
dual-signed release; click **Compare thunk.org** to compare GitHub against
`https://thunk.org/token-usage/token-usage-release.json` on demand, or click
**Update to vX.Y.Z** to install a verified release. You can also ask in chat:

> Check whether there is a newer version of the token-usage plugin, and update it.

Self-updates require **both** valid Ed25519 and ML-DSA-65 signatures over the
release manifest and a matching `.zip` archive SHA-256 before validating with
`agy plugin validate --strict` and reinstalling locally (restoring the previous
version if the install fails). Your preferences are kept. Progress and errors
are written to `~/.gemini/config/token-usage/update/update.log` (or
`~/.gemini/config/token-usage-update/update.log` for legacy or direct CLI runs).

After updating, restart Antigravity (or restart `token-usage_token-usage-mcp`
under **MCP Servers** settings) so the new version is loaded.

### Migration & Manual Key Recovery

- **Upgrading from an older unsigned version (`< 1.7.0`):** Older versions do
  not contain the Ed25519 + ML-DSA-65 verifiers or pinned public keys, so an
  unsigned update cannot establish cryptographic trust. Starting with `1.7.0`,
  all three plugin variants share unified version numbers and `v{version}`
  release tags. Inspect any existing install (`agy plugin list --json`) before
  performing a fresh reviewed `.zip` install (or quick install) using the steps
  above; your preferences (`~/.gemini/config/token-usage/`) and unified rollups
  are preserved. Restart `token-usage_token-usage-mcp` (or Antigravity) afterward.
- **Manual recovery after unrecoverable signing-key loss:** If a signing key is
  lost and backups cannot restore it, automatic self-updates stop rather than
  falling back to a single signature or accepting an unchained mirror key.
  Download the replacement archive and verify its SHA-256 directly from
  [https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html),
  uninstall the old copy (`agy plugin uninstall token-usage`), install the
  verified local directory (`agy plugin install "FULL_PATH"`), and restart
  Antigravity. The recovered package carries a higher `bootstrap_generation`,
  offline-enrolling the replacement keys on startup while preserving
  preferences, unified rollups, and the monotonic `highest_release_sequence`
  floor (older `bootstrap_generation` packages are permanently rejected and
  cannot resume authority). If the website is unreachable or the checksum fails,
  stop and keep your current installation working—never downgrade or bypass
  verification.

### Uninstalling

Before uninstalling, run `prepare-uninstall` so your previous `agy` status line
is restored, optional speed hooks are disabled, and any exported unified rollup
files are deleted cleanly:

```bash
python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage_admin.py prepare-uninstall --yes
agy plugin uninstall token-usage
```

You can also ask the agent to *"uninstall token-usage"* to print the exact
cleanup command for your profile, or open **⚙ Preferences → Terminal wizard &
uninstall** in the side panel.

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
- **Unified leaderboard (opt-in)**: Combine usage across opted-in Antigravity,
  Claude Code, and Codex profiles on this computer, and set an optional
  **Profile label** (1–32 ASCII characters) when running multiple profiles.
- **Terminal wizard & uninstall**: Copy ready-to-run commands for the
  interactive terminal admin wizard (`scripts/token_usage_admin.py`) or
  `prepare-uninstall`.

### 2b. Unified Cross-Harness Leaderboard & Admin CLI

By default, every plugin profile stays strictly local and never writes to the
shared rollup directory. To see combined totals across Antigravity, Claude Code,
Codex, or separate profiles:

1. **Opt in** in each profile you want to include — either from **⚙ Preferences**
   (**Unified leaderboard**), by asking in chat (*"Enable unified token-usage
   rollup"*), or from a terminal:
   ```bash
   python3 ~/.gemini/config/plugins/token-usage/scripts/token_usage_admin.py enable-unified
   ```
2. **View combined totals** via the **This harness / Unified** toggle on the
   Leaderboard tab, by asking in chat (*"Show my unified token usage across all
   agents"*), or on the CLI:
   ```bash
   token_usage.py --leaderboard --unified --all 30d
   ```
3. **Interactive admin wizard & optional `token-usage-ctl` wrapper**: Run
   `token_usage_admin.py` with no arguments for a guided menu covering Unified
   opt-in, profile labels, per-profile `host.json` overrides (`cli_bin`,
   `cli_settings_path`, `disable_quota`, `disable_self_update`,
   `model_catalog`), `TOKEN_USAGE_ROLLUP_DIR` environment setup
   (`print-rollup-env`), `prepare-uninstall`, and installing an optional
   `token-usage-ctl` launcher in `~/.local/bin` (which even includes a
   self-contained cleanup fallback if the plugin directory was already removed).
4. **Opt out at any time**: Turning **Unified leaderboard** off (or running
   `token_usage_admin.py disable-unified`) immediately deletes this profile's
   active and archived rollup files.

**Separate profiles** (for example, work and personal): `ANTIGRAVITY_APP_DATA_DIR` must
be an absolute path such as `~/.gemini/jetski`. If it is not, the plugin reports
an error rather than reading or changing your default profile. An alternate
profile also leaves the shared `hooks.json` and the default profile's status
line alone; to use the status line there, name that profile's settings file with
`token_usage_admin.py set-host --cli-settings-path <path>`.

**What Unified rollup shares**: Each opted-in profile exports only a private
(`0600`) SQLite file in a private (`0700`) rollup directory containing a
`buckets` table (per-session 15-minute UTC timing, randomized opaque
`session_num`, total tokens, output tokens, call counts, priced call counts,
and estimated USD cost) and a `meta` table (`plugin_version`,
`pricing_catalog_version` — recorded as `"custom"` when a custom catalog or
pricing override is active — `first_activity`/`last_activity`, optional
user-set `profile_label`, freshness timestamps, and sticky `archived_*` totals
if over 500k rows roll over). It never writes prompts, conversation titles,
workspace paths, model names, or real session UUIDs. Note that per-session
`(bucket, session_num)` rows do reveal when each session was active and its
per-15-minute token volume and cost to other opted-in profiles reading the same
rollup directory.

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
24 hours, or you can specify a rolling quota bucket such as `--all 5h`,
`--all weekly`, `--all bucket:20h`, or `--all 20-hour` to determine when the
current quota bucket began and report only the turns recorded within that
bucket. (Bare `<N>h` specs other than `5h`, such as `--all 20h` or `--all 24h`,
always mean the trailing N hours.) If a conversation started before the current
quota bucket, only the turns within the bucket are counted. If Antigravity does
not enforce that rolling quota limit (such as `5h` on the Free and Plus tiers),
`token_usage.py` falls back to the trailing duration and prints a window note.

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
- **Other rolling bucket durations** (e.g. **20-hour**, **4-hour**, or
  multi-day limits reported by `agy usage --json`): Automatically normalized,
  sorted by duration, and exposed as Leaderboard quota-bucket filter pills.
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
    It also refuses changes that would share more later: turning Unified on,
    changing the profile label, and enabling prompt excerpts for anything but
    the current conversation. Turning Unified or excerpts off always works, and
    turning Unified off still deletes this profile's rollup files.
  - `TOKEN_USAGE_DISABLE_LEADERBOARD` turns off the leaderboard, turning
    Unified on, and changing the profile label.
  - `TOKEN_USAGE_DISABLE_PREFS_WRITE` stops the plugin, and anything that
    asks it to, from changing its preferences or security settings.
  - `TOKEN_USAGE_DISABLE_QUOTA` skips `agy usage --json` quota lookups.
  - `TOKEN_USAGE_DISABLE_SELF_UPDATE` turns off updates from within the plugin.
  - `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP` disables unified rollup reads and
    exports completely.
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


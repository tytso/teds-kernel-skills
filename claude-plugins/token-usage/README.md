# Token Usage Plugin for Claude Code

See how many tokens you have used, what your session / conversation
would cost at API rates (and how much prompt caching saved you), how
fast models are generating, which models and subagents were called, how
full your context window is, and how much of your 5-hour and weekly
quota remains — right inside Claude Code.

Please send bug reports to [https://github.com/tytso/teds-kernel-skills/issues](https://github.com/tytso/teds-kernel-skills/issues).

## Features

- **Interactive panel & leaderboard**: In the Claude desktop app, open a
  **Token Usage** panel with **Session**, **Breakdown** and **Leaderboard**
  tabs. Toggle
  subagents on or off, refresh on demand, expand it to full screen, or turn on
  optional live updates while a turn is running.
- **Session token & cost breakdown**: View uncached input, cache read, cache
  write, output, and total tokens for every model used in a conversation
  (including spawned subagents), along with call counts, cache hit rate,
  estimated API-equivalent USD cost, and estimated cache savings.
- **Where the cost went**: See which tools (Read, Bash, Grep, each MCP
  server) cost the most, which calls made the cost jump (a large file read, a
  cache that expired after an idle gap, a model switch, a compaction) and
  which turns were the most expensive, for the current conversation or any
  conversation on the leaderboard. Open it from the panel's **Breakdown** tab or with `/token-usage breakdown`. The per-tool split is an estimate:
  tool results are sized from their text.
  In the panel, hover over a bar in the **Cost per Call** chart to see its
  turn and tokens, or click it for that call's cost, context use, speed,
  cache hit rate and top tools.
- **Context window usage**: Track your current conversation's context window
  size with a visual fill bar, plus a warning at 80% or higher so you know when
  to run `/compact`. Usage is measured against the size at which Claude Code
  compacts automatically (about 400K tokens by default on current 1M-token
  models), or the model's maximum if auto-compaction is off.
- **Generation speed (tok/s)**: See effective generation speed per model and
  across the session (average, latest, and peak), including final text-only
  replies. Works retroactively on past conversations with zero overhead.
- **Historical leaderboards & activity heatmap**: Rank your past conversations
  across all time, 7/30 days, any number of hours, or your current 5-hour /
  weekly quota window by tokens, cost, output, calls, cache savings, speed, or
  recency. Includes Active Days, Streak, and Peak Day stats, an activity
  heatmap, and click-to-inspect drill-down for any session. Sessions whose
  transcripts Claude Code has since cleaned up stay on the leaderboard.
- **Optional unified cross-harness & multi-profile leaderboard**: Opt in to
  combine token totals, estimated USD cost, daily/sub-day activity heatmaps,
  and an 8-week ISO trend across Claude Code, Antigravity, Codex, and multiple
  local profiles — without sharing prompts, titles, or file paths.
- **5-hour & weekly rolling quota**: Check remaining quota percentages,
  progress bars, and reset countdowns (including model-specific weekly limits)
  directly alongside your usage stats. Checking quota costs no tokens.
- **Works across all Claude Code surfaces**:
  - **Claude desktop app (Code sessions)**: Interactive panel inline in the
    conversation, which you can move to a pane beside the chat.
  - **Terminal, IDE extensions & Remote Control**: Clean report in chat, plus
    an optional live status line.
  - **Dashboard artifact (opt-in)**: Publish the same dashboard (or the
    leaderboard) as a private page on claude.ai that you can share if you
    choose — handy for Remote Control users on the web.
- **Customizable preferences**: Turn the status line on or off from the **⚙**
  menu in the panel, or by asking in chat.
- **Optional prompt-free panel**: You can let the panel call the plugin's
  read-only tools without asking each time. This is off by default. See
  [Panel permissions](#panel-permissions).
- **Self update**: When a new version of the plugin is available you can
  easily upgrade to the latest version.  The update is digitally signed
  using post-quantum cryptography.
- **Zero extra dependencies**: Uses standard Python 3 (3.9+) only — nothing
  extra to install.

## Installation

Requires Python 3.9+ (`python3 --version`; on Windows ensure `python3` runs a
real Python 3.9+ interpreter rather than the Microsoft Store alias stub) and
the `claude` CLI.

### Quick install from GitHub

Claude Code installs plugins from a marketplace. The published plugin at
[https://github.com/tytso/claude-token-usage](https://github.com/tytso/claude-token-usage)
doubles as a one-plugin marketplace. Inside a Claude Code session:

```text
/plugin marketplace add tytso/claude-token-usage
/plugin install token-usage@teds-token-usage
```

Or from a terminal:

```bash
claude plugin marketplace add tytso/claude-token-usage
claude plugin install token-usage@teds-token-usage
```

> **Trust note:** Quick install accepts whatever the repository serves when you
> run the command, and Claude Code can independently refresh a remote
> marketplace. Once a verified self-update runs (or if you use the reviewed
> local install below), `teds-token-usage` points to a private local directory.

### Reviewed local install from a saved `.zip` archive

To inspect the exact files before installing (see also
[https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html)):

1. Download a release archive (`claude-token-usage-<version>.zip`) from GitHub
   Releases or `https://thunk.org/token-usage/` into a private folder outside
   any project, and record its SHA-256 (`shasum -a 256`, `sha256sum`, or
   PowerShell `Get-FileHash -Algorithm SHA256`).
2. Extract a review copy, verify it contains no symbolic links or junctions
   (`find . -type l` on macOS/Linux; `Get-ChildItem -Recurse -Force | Where-Object LinkType`
   in PowerShell), and inspect hidden files including `.claude-plugin/plugin.json`,
   `.claude-plugin/marketplace.json`, and `.mcp.json`.
3. Re-verify the `.zip` SHA-256 and extract to a private directory you keep
   (Claude Code loads relative local plugins in place) containing
   `.claude-plugin` (`ls -la` / `Get-ChildItem -Force`). Inspect existing
   registrations first:

```bash
claude plugin list --json
claude plugin marketplace list --json
```

   Stop if a conflicting `teds-token-usage` marketplace already exists (only
   remove or replace it deliberately). Next, register the reviewed local
   directory:

```bash
claude plugin marketplace add "FULL_PATH"
```

   Verify that `teds-token-usage` points to `"FULL_PATH"` before installing:

```bash
claude plugin marketplace list --json
```

   Stop unless `teds-token-usage` resolves to `"FULL_PATH"`. Finally, install
   the plugin from that verified local marketplace:

```bash
claude plugin install token-usage@teds-token-usage
```

To review every
future change yourself, disable self-updates (`TOKEN_USAGE_DISABLE_SELF_UPDATE=1`
or `token_usage_admin.py set-host --disable-self-update true`). Always pass
`--keep-data` if you ever run `claude plugin uninstall` during manual
replacement so `CLAUDE_PLUGIN_DATA` (`history_index.sqlite3`) is preserved.

This installs the plugin for both the `claude` CLI and local Code sessions in
the Claude desktop app, which share the same `~/.claude` settings. It covers
only sessions that run on this computer, not cloud or SSH sessions.

To load the plugin:

- **CLI**: Restart Claude Code, or run `/reload-plugins`.
- **Desktop app**: Start a new Code session. If `/token-usage` is not listed,
  quit and reopen the app.

Run `claude plugin list` to check the installation.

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
archive SHA-256 in a detached helper, then install the verified files locally
into a private per-profile `teds-token-usage` marketplace (using versioned
subdirectories and `--keep-data` so `CLAUDE_PLUGIN_DATA` is preserved). Output
is written to
`~/.claude/plugins/data/token-usage-teds-token-usage/update/update.log`.

Then restart Claude Code (or start a new Code session in the desktop app) so
the new version is loaded.

### Migration & Manual Key Recovery

- **Upgrading from an older unsigned version (`< 1.7.0`):** Older versions do
  not contain the Ed25519 + ML-DSA-65 verifiers or pinned public keys, so an
  unsigned update cannot establish cryptographic trust. Starting with `1.7.0`,
  all three plugin variants share unified version numbers and `v{version}`
  release tags. Inspect existing registrations
  (`claude plugin marketplace list --json`) before replacing
  `teds-token-usage` deliberately using the reviewed local `.zip` steps above
  (or quick install). If you uninstall the old plugin manually first, **always
  pass `--keep-data`**
  (`claude plugin uninstall --keep-data token-usage@teds-token-usage`) so
  `CLAUDE_PLUGIN_DATA` (preferences and >30-day `history_index.sqlite3`
  records) and unified rollups survive. When the first verified self-update
  runs, it automatically transitions `teds-token-usage` from the remote GitHub
  marketplace to a private per-profile local marketplace using `--keep-data`.
- **Manual recovery after unrecoverable signing-key loss:** If a signing key is
  lost and backups cannot restore it, automatic self-updates stop rather than
  falling back to a single signature or accepting an unchained mirror key.
  Download the replacement archive and verify its SHA-256 directly from
  [https://thunk.org/token-usage/installation.html](https://thunk.org/token-usage/installation.html),
  run `claude plugin uninstall --keep-data token-usage@teds-token-usage`,
  deliberately replace the existing `teds-token-usage` marketplace registration
  with your verified local directory (verify with
  `claude plugin marketplace list --json`), reinstall
  `token-usage@teds-token-usage`, and restart Claude Code. The recovered
  package carries a higher `bootstrap_generation`, offline-enrolling the
  replacement keys on startup while preserving `CLAUDE_PLUGIN_DATA`,
  preferences, unified rollups, and the monotonic `highest_release_sequence`
  floor (older `bootstrap_generation` packages are permanently rejected and
  cannot resume authority). If the website is unreachable or the checksum fails,
  stop and keep your current installation working—never downgrade or bypass
  verification.

### Uninstalling

Before uninstalling, run `prepare-uninstall` so your previous status line is
restored, plugin-managed permission rules are removed from `settings.json`, and
any exported unified rollup files are deleted cleanly:

```bash
python3 ~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage_admin.py prepare-uninstall --yes
claude plugin uninstall token-usage@teds-token-usage
claude plugin marketplace remove teds-token-usage
```

You can also ask Claude to *"uninstall token-usage"* to print the exact
cleanup command for your profile, or open **⚙ Preferences → Terminal wizard &
uninstall** in the panel. Uninstalling also deletes the plugin's data directory
(including its leaderboard history and saved dashboards); pass `--keep-data` to
`uninstall` to keep it. Sessions that are already open may keep the plugin
loaded until they are restarted.

## Usage

### 1. In Chat & Panel

Run `/token-usage` in chat, or ask in plain language:

> Show the total tokens, models consumed, and remaining quota for this conversation.

> Show my all-time token usage leaderboard and heaviest conversations.

> Which tools cost the most in this conversation, and why did the cost jump?

- In the **Claude desktop app**, this shows the interactive **Token Usage**
  panel inline in the conversation. To keep it visible beside the chat, click
  the panel's button for showing it in another pane.
- In the **terminal**, **IDE extensions**, and **Remote Control**, the report
  is shown directly in chat. Use the status line for at-a-glance numbers.
- In other hosts that render MCP Apps, the panel appears wherever the host
  places it.

A few handy variations:

- `/token-usage artifact` publishes the dashboard as a private claude.ai page;
  re-running it updates the same page.
- `/token-usage leaderboard 30d cost` ranks the last 30 days of sessions by
  cost (add `artifact` to publish it as a page).
- `/token-usage all 5h` reports on every conversation in the current 5-hour
  quota window (or try `weekly`, a number of hours, or `30d`).
- `/token-usage statusline on` installs the live status line.

If another command already uses the short name, use `/token-usage:token-usage`.

### 2. Preferences

Open the **⚙** menu in the panel — or simply ask Claude in chat — to turn the
Claude Code status line on or off. Claude Code asks you to approve the change
before your settings are modified, except in auto mode, where it decides for
you and may refuse (see [below](#if-claude-code-refuses-a-change)).

#### Panel permissions

Claude Desktop asks for permission each time the panel calls one of the
plugin's tools: on every refresh, every live update, and when you open
Preferences. The plugin does not change this unless you ask it to.

To stop the prompts, turn on **Panel without permission prompts** in the **⚙**
menu, or ask Claude to "turn on the token-usage panel permissions". Claude Code
asks you to approve the change. The plugin then adds allow rules for its five
read-only tools to your Claude Code `settings.json`. The rules apply to all
your sessions, so Claude can also call these tools without asking, including
the leaderboard, which covers other sessions — and, once **Unified
leaderboard** is enabled, also covers `scope="unified"` reads of opted-in local
peer rollups. A rule you have listed under `deny` or `ask` is left as it is.

These still ask:

- **Changing preferences or security settings, and installing updates.**
- **Breakdowns that show excerpts from your prompts.** Once you have turned
  excerpts on, a separate option in the **⚙** menu, **Detailed breakdown
  without prompts**, allows these too.

To remove the rules, turn the same options off, or ask Claude to "turn off the
token-usage panel permissions".

Versions 1.3.x added rules automatically. The first time a newer version
starts, it removes them, and the next report tells you so. Turn the option on
if you want them back.

#### If Claude Code refuses a change

In auto mode, Claude Code can block a settings change made from the panel
without asking you.   There are two ways around this refusal.
  1. Switch to manual mode, then retry the settings change.  Claude Code
  will ask whether the change should be allowed and click on "allow".
  Once the settings change is saved, you can switch back to manual mode.
  2.  Alternatively, you can use the command line scripts listed below
  which bypasses Claude Code's mysterious auto-classifier, and then
  restart Claude Code.  This may be annoying, but it's less aggravating
  than trying to second-guess what the auto-classifier will do,
  and it may be more convenient than having to
  toggle auto and manual mode just to adjust the settings.  Or just use
  Antigravity or Codex, which doesn't have this misfeature.

The scripts are in
`~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/`:

| Preference | Command |
| --- | --- |
| Interactive admin wizard (all settings, Unified, `host.json`, uninstall) | `python3 token_usage_admin.py` |
| Unified cross-harness rollup (enable / disable) | `python3 token_usage_admin.py enable-unified` / `disable-unified` |
| Profile label (for multi-profile Unified views) | `python3 token_usage_admin.py set-label "Work"` / `clear-label` |
| Token usage status line | `python3 token_usage.py --enable-statusline` |
| First-prompt session titles | `python3 token_usage.py --set-pref prompt_titles=true` |
| Panel without permission prompts | `python3 detailed_report.py --enable-panel-permissions` |
| Prompt excerpts, one conversation | `python3 detailed_report.py --enable-excerpts conversation --conversation-id <id>` |
| Prompt excerpts, all conversations | `python3 detailed_report.py --enable-excerpts all_local` |
| Detailed breakdown without prompts (needs prompt excerpts on) | `python3 detailed_report.py --enable-detailed-panel-permissions` |

To turn one off, use `--disable-…` in place of `--enable-…`
(`--disable-excerpts` takes no value), or `prompt_titles=false`.
`python3 detailed_report.py --show-policy` shows the current permission and
excerpt settings. When Claude Code blocks a panel settings change in auto mode,
the panel also offers a one-click **Copy command** box for the exact command.
These security settings live outside `token_usage.py` so that a rule allowing
Claude to run `token_usage.py` reports does not also let it change them.

### 2b. Unified Cross-Harness Leaderboard & Admin CLI

By default, every profile stays strictly local and never writes to the shared
rollup directory. To combine usage across Claude Code, Antigravity, Codex, or
multiple `CLAUDE_CONFIG_DIR` profiles:

1. **Opt in** in each profile you want to include — from **⚙ Preferences**
   (**Unified leaderboard**), by asking Claude (*"Enable unified token-usage
   rollup"*), or from a terminal:
   ```bash
   python3 ~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage_admin.py enable-unified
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

**Separate profiles** (for example, work and personal): `CLAUDE_CONFIG_DIR` must
be an absolute path such as `~/.claude-work`. If it is not, the plugin reports
an error rather than reading or changing your default profile.

**What Unified rollup shares**: Each opted-in profile writes only a private
(`0600`) SQLite file in a private (`0700`) rollup directory containing a
`buckets` table (per-session 15-minute UTC timing, randomized opaque
`session_num`, total tokens, output tokens, call counts, priced call counts,
and estimated USD cost) and a `meta` table (`plugin_version`,
`pricing_catalog_version` — recorded as `"custom"` when a custom catalog or
pricing override is active — `first_activity`/`last_activity`, optional
user-set `profile_label`, freshness timestamps, and sticky `archived_*` totals
if over 500k rows roll over). It never writes prompts, session titles, project
paths, model names, or real session UUIDs. Note that per-session
`(bucket, session_num)` rows do reveal when each session was active and its
per-15-minute token volume and cost to other opted-in profiles reading the same
rollup directory.

### 3. Optional Live Status Line

Show live token count, estimated cost (`Cost: $0.45`), context window usage
(`Ctx: <used>/<max> (<pct>%)`), generation speed (`Speed: 95 tok/s`), and
active model in the Claude Code status line. (Refreshing the status line never
touches your quota.)

Enable it in any of these ways:

1. **In chat (easiest)**: Ask Claude:
   > Enable the token-usage status line

   or run `/token-usage statusline on`. Your previous status line setting is
   preserved, so asking to disable it later restores what you had before.
2. **From a terminal**:
   ```bash
   python3 ~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py --enable-statusline
   ```
   Use `--disable-statusline` to remove it again and restore any previous
   status line.

### 4. Command-Line Reports

You can also run reports directly from your terminal using the Python
script `token_usage.py`, which is installed under a directory named for the
plugin version:

```bash
python3 ~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py
```

On Linux and macOS, if you have a directory in your `PATH` (such as
`/usr/local/bin` or `~/.local/bin`), it is more convenient to create a symbolic
link to the `token_usage.py` script. For example, if `~/bin` is already in your
`PATH`:

```bash
ln -sf ~/.claude/plugins/cache/teds-token-usage/token-usage/<version>/scripts/token_usage.py ~/bin
```

Because the path includes the version, re-create the link after updating the
plugin.

Without any arguments, `token_usage.py` displays information about the
current conversation (or, outside Claude Code, the most recent one, preferring
the current project). To see information for all recent conversations, use the
`--all` option. By default, `--all` prints conversations from the past 24
hours, or you can specify a time period such as `--all 48`, `--all 30d`,
`--all 5h` or `--all weekly`. The `5h` and `weekly` windows start when the
current 5-hour or weekly quota bucket began and report only the turns recorded
within that bucket. (If a conversation started before the current quota
bucket, only the turns within the bucket are counted.)

The `token_usage.py` script can also generate a leaderboard similar to what is
available in the panel. For example, the following generates the top 20
conversations by cost over the last 30 days:

```bash
token_usage.py --leaderboard --top 20 --sort cost --all 30d
```

To see which tools cost the most and where the cost jumped in the current
conversation, use `--breakdown` (add a number to list more spikes and turns):

```bash
token_usage.py --conversation-id <session-id> --breakdown --format markdown
```

There are more options and functionality supported by `token_usage.py`. To see
the complete list, use the `--help` option. For example, if you want the report
in an alternate format (including Markdown, JSON, or a standalone HTML
dashboard), or if you want to enable or disable the token-usage status line,
all of this can be done with the appropriate command-line options.

## Which Conversations Are Included

Token totals cover Claude Code sessions that ran on **this computer** for the
current user: the terminal, `claude -p`, IDE extensions, local Code sessions in
the desktop app, and Remote Control sessions running on this computer.

Not included (because their transcripts are not stored on this computer):

- Cowork and Code sessions that run in Anthropic's cloud — even when they work
  on a local folder.
- Chat conversations in the desktop app or on claude.ai.
- SSH and other remote-host sessions (run the script on that host instead).

The quota percentages *do* include all of these, because quota is per account.

## Account-Plan Quota Notes

- **Claude subscription plans**: Shows the **5-hour** and **weekly** buckets
  that `/usage` reports, with reset countdowns, plus model-specific weekly
  buckets when present.
- **API key / Amazon Bedrock / Google Cloud / Microsoft Foundry / offline /
  sandboxed**: Degrades cleanly with a short **Quota unavailable** notice while
  still showing all token, cost, speed, and model statistics.
- The quota shown is for the account the `claude` CLI is signed in to.

## Good to Know

- **Completed turns**: Token counts reflect completed responses; the currently
  streaming response is included as soon as it finishes.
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
- **Small background requests**: Requests Claude Code does not record in the
  transcript (such as session title generation) are not counted, so `/usage`
  can report slightly more.
- **Transcript retention**: Claude Code deletes terminal transcripts after 30
  days by default (`cleanupPeriodDays`), which limits how far back `--all` can
  look. The leaderboard keeps the totals of sessions recorded before cleanup,
  marked with `†`.
- **Inaccessible subagents**: If a subagent's transcript is missing or
  unreadable, it is listed under **Inaccessible Subagents** without failing the
  rest of the report.
- **Prompts as titles**: A session without a title is listed by its last
  prompt. To show `(untitled)` instead, ask Claude to turn off the
  token-usage `prompt_titles` preference.
- **Restricting the plugin**: Set these environment variables to `1` before
  starting Claude Code:
  - `TOKEN_USAGE_CURRENT_SESSION_ONLY` reports only on the current session.
    It also refuses changes that would share more later: turning Unified on,
    changing the profile label, and enabling prompt excerpts for anything but
    the current session. Turning Unified or excerpts off always works, and
    turning Unified off still deletes this profile's rollup files.
  - `TOKEN_USAGE_DISABLE_LEADERBOARD` turns off the leaderboard, turning
    Unified on, and changing the profile label.
  - `TOKEN_USAGE_DISABLE_PREFS_WRITE` stops the plugin, and anything that
    asks it to, from changing its preferences or security settings.
  - `TOKEN_USAGE_DISABLE_SELF_UPDATE` turns off updates from within the plugin.
  - `TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP` disables unified rollup reads and
    exports completely.
- **Privacy**: Token counts, costs and the leaderboard are computed locally
  from transcripts on this computer, and the plugin never reads your
  credentials. Two features reach beyond this computer:
  - **Plan limits**: The plugin runs `claude -p /usage`, which asks Anthropic
    for your plan limits using Claude Code's own sign-in. It makes no model
    call and costs no tokens.
  - **Updates**: Opening ⚙ Preferences, or asking whether an update is
    available, fetches the plugin's published `plugin.json` from GitHub
    (`raw.githubusercontent.com`), the first time Claude Code is
    started. and then at most once a day.  The request sends no usage
    data.  Installing an update runs `claude plugin` commands, which
	download from the marketplace you installed from.

---

For tips on how to be more efficient at managing token usage and the
context window, see [TIPS.md](TIPS.md).

If you are interested in the plugin's architecture, MCP tool schemas, environment
variables, or contributing, see [README-for-developers.md](README-for-developers.md).

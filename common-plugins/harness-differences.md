# How Antigravity, Claude Code and Codex Differ

The token-usage plugin has three variants that we keep as similar as possible.
This document records where the harnesses themselves differ, so that a design
that is right for one isn't copied to another where it makes no sense.

It describes the code as of commit `283e4f2` (agy 1.6.0, claude 1.5.0,
codex 1.2.0). Behavior that is planned but not implemented is listed only under
[Known gaps](#known-gaps).

## Summary

| | Antigravity | Claude Code | Codex |
| --- | --- | --- | --- |
| **Default profile root** | Three directories under `~/.gemini` | `~/.claude` | `~/.codex` |
| **What selects another profile** | `ANTIGRAVITY_APP_DATA_DIR`, or the location of `PLUGIN_DATA` | `CLAUDE_CONFIG_DIR` | `CODEX_HOME` |
| **Does the plugin data directory identify the profile?** | **Yes** | No | No |
| **Extra local transcript roots** | None | Cowork sessions | None |
| **History after a transcript is deleted** | Dropped | Kept, marked `†` | Kept, marked `†` |
| **Quota source** | `agy usage --json` | `claude -p /usage` | Recorded in the transcripts |
| **Status line** | Command in `settings.json` | Command in `settings.json` | MCP tool named in `config.toml` |
| **Interactive panel** | Side panel and sidebar page | Inline in the desktop app | Only in hosts that render MCP Apps |
| **Bundled prices** | Gemini, Claude, OpenAI and others | Claude | OpenAI |

## Profiles

In this project a *profile* is a separate set of transcripts, preferences and
history, typically one for work and one for personal use. Each profile has its
own Unified opt-in, and its own row in the Unified leaderboard.

This is the difference most likely to cause mistakes, because the harnesses
answer "which profile am I in?" in different ways. All three variants fail
closed if a profile or plugin-data environment variable is malformed or
relative: they report which variable is wrong rather than falling back to the
default profile.

### Antigravity

Everything lives under a common `~/.gemini`, and there are two cases:

- **The default profile spans three directories**: `~/.gemini/antigravity`
  (Desktop), `~/.gemini/antigravity-cli` (CLI) and `~/.gemini/antigravity-ide`
  (IDE). They are one logical profile, so they share one state directory,
  `~/.gemini/config/token-usage/`, and one leaderboard row. The list is exact:
  other directories under `~/.gemini` are not included.
- **Any other root is a separate profile**, for example `~/.gemini/<name>`. The
  plugin finds it from `ANTIGRAVITY_APP_DATA_DIR`, or by taking `<root>` from a
  `PLUGIN_DATA` of the form `<root>/plugin_data/<plugin>`. Shared directories
  (`/`, `/tmp`, `$HOME`, `~/.gemini`, and any ancestor of the default surfaces)
  are rejected.

So in Antigravity the plugin data directory carries **identity**. Ignoring it
would merge separate profiles.

An alternate Antigravity profile also leaves shared files alone: it will not
edit the default profile's `~/.gemini/antigravity-cli/settings.json` (its status
line stays unavailable until configured with
`token_usage_admin.py set-host --cli-settings-path <path>`), and it will not
edit `hooks.json` unless the plugin is installed inside that profile's own
directory. (This has not yet been tried with a real alternate Antigravity
profile.)

### Claude Code

A profile is a config directory, selected with `CLAUDE_CONFIG_DIR`:

```bash
alias claude-personal="CLAUDE_CONFIG_DIR=~/.claude-personal claude"
alias claude-work="CLAUDE_CONFIG_DIR=~/.claude-work claude"
```

- Each directory has its own transcripts, plugins and settings, so the plugin
  must be installed, and Unified enabled, in each one.
- `~/.claude` remains a third profile, used by anything started without one of
  the aliases.
- Both `CLAUDE_CONFIG_DIR` and `CLAUDE_PLUGIN_DATA` must be safe absolute paths
  (the shell expands `~` in the aliases above); an invalid value is refused
  rather than falling back to `~/.claude`.

`CLAUDE_PLUGIN_DATA` says only where the plugin keeps its state. Claude Code
chooses it, and it normally sits inside the profile at
`plugins/data/token-usage-teds-token-usage`. A copy loaded another way can get a
different directory (a development copy appears to get `token-usage-inline`)
while reading the same transcripts. It is never used to identify a profile: the
Unified source ID depends only on the profile root. When the admin CLI is run
with `--plugin-data` outside `<config_dir>/plugins/data/` and without
`TOKEN_USAGE_ROLLUP_DIR`, rollup export and deletion are skipped so a scratch
state directory can't replace or delete the real profile's rollup.

### Codex

A profile is a Codex home, selected with `CODEX_HOME`. As with Claude, the
plugin data directory normally sits inside it, at `plugins/data/token-usage`,
and does not identify the profile: the Unified source ID depends only on
`CODEX_HOME`, `--plugin-data` outside `<codex_home>/plugins/data/` (without
`TOKEN_USAGE_ROLLUP_DIR`) leaves the real profile's rollup alone, and invalid or
relative values in `CODEX_HOME`, `TOKEN_USAGE_PLUGIN_DATA` or `PLUGIN_DATA` are
refused rather than falling back to `~/.codex`.

Two Codex details to watch for:

- **Codex's own `--profile` option is something else.** It selects a
  configuration file, `$CODEX_HOME/<name>.config.toml`, within one Codex home.
  Our documentation should not use "profile" for it without saying so.
- **`PLUGIN_DATA` may arrive unexpanded.** `.mcp.json` passes
  `TOKEN_USAGE_PLUGIN_DATA=${PLUGIN_DATA}`, and the server treats the literal
  text `${PLUGIN_DATA}` as "not set".

## Claude Cowork and cloud sessions

Cowork is specific to Claude. It matters because it can add a second kind of
*local* transcript root that belongs to no `CLAUDE_CONFIG_DIR`:

```
<app data>/Claude/local-agent-mode-sessions/<account>/<org>/local_<id>/.claude/
```

- **Each local Cowork session has its own directory**, not one shared root.
- **Most Cowork sessions leave nothing here.** The agent normally runs in
  Anthropic's cloud, so its tokens are not recorded on this computer.
- **Plugins are separate.** Cowork loads the plugins enabled for the user's
  claude.ai account and doesn't read the CLI's `~/.claude`. In the other
  direction, account plugins can sync into Claude Code, where their names end
  in `@synced`.
- **Only the default profile scans for Cowork sessions.** Profiles selected with
  `CLAUDE_CONFIG_DIR` never include them.

Codex has cloud tasks, but they leave no local transcript, so there is nothing
to attribute. All local Codex threads are in one Codex home.

In general, work done in a provider's cloud is missing from token totals but
still uses up the account's quota. Totals and quota therefore need not agree.

## Transcripts and history

| | Antigravity | Claude Code | Codex |
| --- | --- | --- | --- |
| **Location in the profile** | `brain/<id>/.system_generated/logs/transcript.jsonl` | `projects/` | `sessions/` and `archived_sessions/` |
| **Session ID variable** | `ANTIGRAVITY_CONVERSATION_ID` | `CLAUDE_CODE_SESSION_ID` | `CODEX_THREAD_ID` |
| **Usual term** | Conversation | Session | Thread |
| **Index file** | `history_index_v3.sqlite3` | `history_index.sqlite3` | `history_index.sqlite3` |

**The index is not equally disposable.** Claude Code deletes terminal
transcripts after 30 days by default, so its index may be the only remaining
record of older sessions. The Codex index also keeps threads whose files are
gone. In both, treat the index as data: deleting or rebuilding it can lose
history permanently. Only genuine SQLite corruption replaces the Claude or Codex
index; after any other failure (such as a full disk, an I/O error or a read-only
state directory), the plugin serves the last saved snapshot with a warning—or
reports an error if it can't be read—rather than discarding the index or
silently rebuilding in memory from the remaining transcripts. In Antigravity the
index is a cache. It drops entries for missing transcripts and can be rebuilt
from the ones still on disk (falling back to parsing transcripts in memory if
the state directory isn't writable).

## Token counts, prices and speed

**Input tokens are counted differently.** Antigravity and Claude report uncached
input and cache reads as separate numbers. OpenAI includes cached tokens in the
input count, so the Codex variant subtracts them. All three show thinking or
reasoning tokens for reference, without adding them to the total again.

**Prices:**

- Claude has separate rates for 5-minute and 1-hour cache writes. The other two
  use one cache-write rate.
- The Antigravity catalog covers several providers and has placeholder model IDs
  to resolve.
- Codex priority and fast tiers are priced at standard rates.

**Cache lifetime:** Claude's is known, so an idle gap can be named as the cause
of a cost spike with the lifetime stated. The other two don't log one, so the
plugin must not claim one.

**Speed:** Claude and Codex transcripts time every response. Antigravity's
default timing is an estimate for tool-calling turns, so it alone offers
optional hooks (`hooks.json`) for exact timing and a live timer.

## Context window and auto-compaction

All three harnesses compact a conversation on their own before the model's
window is full, so a warning based on the model's maximum can come too late. The
plugin warns at 80% of the size at which the harness compacts, but each harness
reveals that size differently:

| | Antigravity | Claude Code | Codex |
| --- | --- | --- | --- |
| **Compacts at** | A limit set by its servers | About 367K tokens on current 1M models (a 400K window by default) | 90% of the raw window, about 95% of the usable window that it records |
| **User override** | `AGY_CLI_AUTO_COMPACT_OVERRIDE` | `/autocompact`, `--autocompact`, settings or `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | `model_auto_compact_token_limit` |
| **Status line percentage** | Share of the limit | Share of the auto-compact window (v2.1.336 or later) | Share of the usable window |
| **In transcripts** | Not recorded | Not recorded; compactions record their size | Usable window (`model_context_window`) |
| **Plugin's reports and panel** | Override if set, otherwise the model's window, marked as unknown | Estimated from the environment, user settings and the default | Usable window |

- Prefer the status line's percentage to a calculated one. Antigravity and Claude
  still send the model's full window as `context_window_size`, so dividing by
  that gives a different, lower number.
- The Codex variant doesn't read `model_auto_compact_token_limit`, so a user who
  lowers it is warned late.

## Quota

- **Antigravity** runs `agy usage --json`. It can be turned off for a profile
  where that command doesn't apply (`disable_quota` in `host.json`); only this
  variant has that setting.
- **Claude** runs `claude -p /usage` and parses its text. This makes no model
  call and uses no tokens.
- **Codex** needs no command. Its transcripts record the limits after each
  response, so the numbers are only as fresh as the last response.

## User interface

| Surface | Antigravity | Claude Code | Codex |
| --- | --- | --- | --- |
| **Desktop app** | Panel beside the chat, plus a full page from the sidebar | Panel inline in the conversation | Panel only if the host renders MCP Apps |
| **Terminal** | Chat text and status line | Chat text and status line | Chat text and status line |
| **Remote or headless** | Markdown file in the Artifacts pane | Chat text, an HTML file, or a published claude.ai page on request | Chat text or an HTML file |

- **"Artifact" means different things.** In Antigravity it is a local Markdown
  file shown in a pane, so writing one is routine. In Claude it is a page hosted
  on claude.ai, so publish one only when asked. Codex has no equivalent, and
  `--format artifact` there just prints Markdown. Claude Code and Codex also
  support standalone HTML dashboard pages (`--format html`); Antigravity does
  not.
- **Panel replies may lose their structured data.** Claude Desktop (and other
  MCP Apps hosts) can drop `structuredContent` and `_meta` from tool calls made
  by the panel. In both Claude Code and Codex, the report, preference, security
  and update tools accept `format="json"` so the panel can read structured data
  from text. Antigravity preserves `structuredContent` for panel calls and does
  not need that workaround.
- **Only Claude has panel permission rules.** Claude Desktop prompts for every
  tool call the panel makes, so the user can opt in to allow rules. The settings
  `panel_permissions` and `detailed_panel_permissions` exist only there. When
  Claude Code refuses a change from the panel, the panel offers copyable CLI
  commands that include `--app-data-dir` for non-default profiles.

### Status line

- **Antigravity** and **Claude** run a command configured in a JSON settings
  file: `~/.gemini/antigravity-cli/settings.json` for Antigravity's default
  profile (an alternate profile leaves it alone until given its own
  `--cli-settings-path` in `host.json`), or `settings.json` in the Claude config
  directory.
- **Codex** has no command status line. It calls an MCP tool about once a second,
  selected in the `[tui]` table of `config.toml`. Handlers must be fast and must
  not block, and edits to the file have to preserve the user's TOML. Codex
  refuses to edit a multi-line `status_line_provider` value or restore a damaged
  saved provider, since either could corrupt `config.toml`.

## Installing and updating

| | Antigravity | Claude Code | Codex |
| --- | --- | --- | --- |
| **Manifest** | `plugin.json` | `.claude-plugin/plugin.json` | `.codex-plugin/plugin.json` |
| **Source** | Repository or local directory | Marketplace | Marketplace |
| **Local checkout** | `agy plugin install <path>`; reinstall after changes | Runs in place; reload to pick up changes | Copied to a cache; add again after changes |
| **Self-update** | Downloads, validates, then reinstalls, with a backup | `claude plugin marketplace update`, then `plugin update` | `codex plugin marketplace upgrade`, then `plugin add` |
| **To load a new version** | Restart the MCP server or the app | Restart Claude Code | Start a new session |

Codex also passes only listed environment variables to the MCP server. A new
`TOKEN_USAGE_*` variable must be added to `env_vars` in its `.mcp.json`, or the
server will never see it.

### Local-only plugin installation (verified offline)

To verify that each host can activate local plugin files without performing a
second network download, run all host rehearsals inside disposable sandboxes:

- Set a temporary `HOME` (plus `XDG_CONFIG_HOME`, `XDG_DATA_HOME`,
  `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, and `TOKEN_USAGE_ROLLUP_DIR`), and block
  outbound network access (`HTTP_PROXY=http://127.0.0.1:1`,
  `HTTPS_PROXY=http://127.0.0.1:1`, `ALL_PROXY=http://127.0.0.1:1`,
  `NO_PROXY=""`, `GIT_TERMINAL_PROMPT=0`).
- Snapshot the developer's real `~/.gemini/config/token-usage`,
  `~/.gemini/config/plugins`, `~/.claude/plugins/data`,
  `~/.codex/plugins/data`, and the default `token-usage/rollups` directory
  before and after every rehearsal and assert zero changes.

Observed offline behavior on macOS (`agy 1.6.7`, `claude 2.1.358`,
`codex-cli 0.180.0`):

- **Antigravity (`agy 1.6.7`)**: `agy plugin validate --strict <dir>` and
  `agy plugin install <dir>` copy the local directory to
  `$HOME/.gemini/config/plugins/token-usage` (note: resolved from `HOME`, not
  `ANTIGRAVITY_APP_DATA_DIR`). `agy plugin list --json` returns a JSON array
  with `name`, `version`, `source: "antigravity"`, and `path`. Upgrading
  locally via `agy plugin uninstall token-usage` followed by
  `agy plugin install <v2-dir>` activates the new files offline.
- **Claude Code (`claude 2.1.358`)**: `claude plugin marketplace add <local-dir>`
  registers a directory marketplace (`"source": "directory"`,
  `"path": "<local-dir>"`, `"installLocation": "<local-dir>"` in
  `claude plugin marketplace list --json`). Pointing `.claude-plugin/marketplace.json`
  at a versioned subdirectory (`./releases/<seq>-<ver>`) causes
  `claude plugin install token-usage@teds-token-usage` to populate both
  `installPath` (`$CLAUDE_CONFIG_DIR/plugins/cache/teds-token-usage/token-usage/<ver>`)
  and `readFromFolder` (`<local-dir>/releases/<seq>-<ver>`). Adding a second
  versioned subdirectory, updating `marketplace.json`, and running
  `claude plugin marketplace update teds-token-usage` followed by
  `claude plugin update token-usage@teds-token-usage` upgrades offline while
  leaving `CLAUDE_PLUGIN_DATA` (`history_index.sqlite3`) intact. Transitioning
  an existing remote `teds-token-usage` marketplace to a local one requires
  `claude plugin uninstall --keep-data token-usage@teds-token-usage` (omitting
  `--keep-data` deletes `CLAUDE_PLUGIN_DATA`), `marketplace remove`,
  `marketplace add <local-dir>`, and `install`.
  `claude plugin list --json` may return either a JSON list or a dict wrapper
  (`{"plugins": [...]}`), and a single plugin ID can appear under multiple
  scopes (`user`, `project`, `local`); match the active scope and keep
  registration, `installPath`, `readFromFolder`, and the running plugin root
  distinct when validating or updating.
- **Codex (`codex-cli 0.180.0`)**: `codex plugin marketplace add <local-dir>`
  registers a local marketplace (`marketplaceSource.sourceType == "local"` in
  `codex plugin marketplace list --json`, wrapped in `{"marketplaces": [...]}`).
  `codex plugin add token-usage@teds-token-usage` copies the plugin into
  `$CODEX_HOME/plugins/cache/teds-token-usage/token-usage/<ver>` offline, and
  `codex plugin list --marketplace teds-token-usage --json` reports
  `{"installed": [...], "available": []}` with `marketplaceSource.sourceType`
  and `source.path`. Registration can outlive a deleted cache directory, so
  verify the active installation via `codex plugin list` and confirm the
  on-disk files exist rather than trusting a path alone. Updating the local
  marketplace directory to a new version and re-running
  `codex plugin add token-usage@teds-token-usage` populates the new versioned
  cache directory offline. If an existing `teds-token-usage` marketplace points
  to a remote or unexpected source, the updater must stop or explicitly replace
  the marketplace rather than invoking a remote upgrade.

## What this means when changing the plugin

1. **Identify a profile by its root.** For Claude and Codex, don't use the plugin
   data directory. For Antigravity, you may have to.
2. **Keep profile logic out of shared files.** `unified_rollup.py` is
   byte-identical in all three variants, so a rule about `PLUGIN_DATA` that suits
   Claude would also apply to Antigravity and could break its separate profiles.
   Put such rules in each variant's `preferences.py`, which is allowed to differ.
3. **Don't treat the Claude or Codex index as a cache.**
4. **Aligned doesn't mean identical.** [common-plugins/AGENTS.md](AGENTS.md) asks for a change to be made in
   all three variants, adapted to each. When a harness is left out because it
   works differently, say why in the commit message.

## Known gaps

Known differences between the intended behavior and the code at `283e4f2`:

- **Claude (deferred, no work planned):** any local Cowork sessions are included
  in the default profile's Unified row. Cowork normally runs in the cloud and
  leaves no local transcript, so this has no effect today. If local transcripts
  start to appear, Cowork should get a row of its own.

## Sources

Most of this comes from the code and from each variant's
`README-for-developers.md`. Facts from outside the repository:

- Cowork plugins and syncing:
  [Plugin loading reference](https://code.claude.com/docs/en/plugins/loading),
  [Install plugins](https://claude.com/docs/cowork/guide/plugins)
- Auto-compaction:
  [Claude Code model configuration](https://code.claude.com/docs/en/model-config),
  [Claude Code status line](https://code.claude.com/docs/en/statusline),
  [Antigravity `/context`](https://antigravity.google/docs/cli/commands/context/),
  [Codex configuration reference](https://developers.openai.com/codex/config-reference)
- Codex `--profile` and `CODEX_HOME`:
  [Advanced configuration](https://developers.openai.com/codex/config-advanced),
  [Environment variables](https://developers.openai.com/codex/environment-variables)

The harnesses change often, and their transcript formats are internal. Check
anything version-sensitive before relying on it.

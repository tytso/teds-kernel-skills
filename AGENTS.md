# Agent instructions

## Commit messages

When creating or revising git commit messages in this repository, read and
follow the skill in `skills/writing-commit-messages/SKILL.md`.

## token-usage plugins

The token-usage plugin ships in three variants, one per agent harness:

| Variant | Directory | Published mirror |
| --- | --- | --- |
| Antigravity (agy) | `agy-plugins/token-usage/` | `tytso/agy-token-usage` |
| Claude Code | `claude-plugins/token-usage/` | `tytso/claude-token-usage` |
| Codex | `codex-plugins/token-usage/` | `tytso/codex-token-usage` |

`.github/workflows/mirror-token-usage.yaml` publishes each directory to its
mirror with `git subtree split` on every push to `main`. Keep instructions
like these at the repository root: anything inside a variant directory ends
up in that mirror, where the other variants don't exist.

Read [common-plugins/harness-differences.md](common-plugins/harness-differences.md)
before changing profile resolution, transcripts, history indexes, status lines,
or UI surfaces: it documents where the three harnesses differ so a design that
fits one isn't copied to another where it makes no sense. Keep it up to date
when harness-specific behavior changes.

### Change all three variants together

- Treat the three variants as one product. A change to one variant goes in
  the same change to the others, adapted to each harness. A fix to shared
  logic (token accounting, cost, leaderboard, preferences, the panel UI,
  updates) is a fix to all three.
- Leave out only what a harness can't support, and say so in the commit
  message (for example, a feature that depends on an Antigravity-only UI
  surface).
- Files shared byte-for-byte must stay identical across variants. Today
  these are `scripts/self_update.py`, `scripts/cost_attribution.py`,
  `scripts/unified_rollup.py`, `tests/test_self_update.py`,
  `tests/test_cost_attribution.py`, and `tests/test_unified_rollup.py`; the
  `SHARED_FILES` list in `tests/test_self_update.py` checks them. Edit one
  copy, then copy it to the other two.
- Run every variant's test suite (`python3 -m unittest discover -s tests`
  from each variant directory). Validate with `agy plugin validate --strict`
  and `claude plugin validate`. `common-plugins/scripts/run_all_tests.sh`
  runs all of these and the other repository checks in one go; run it after
  every change.

### Design new features for Antigravity first

Antigravity supports the SEP-1865 MCP Apps extensions that the other
harnesses lack. These include opening the MCP App as an `aux_pane` side-panel
tab, and a persistent, full-page app view reached from the left navigation
sidebar. Design and implement new features in the Antigravity variant first,
using those surfaces where they help. Then port the feature to Codex and
Claude Code, falling back to what each one offers (an inline MCP Apps panel,
a status line, a chat report or a published artifact).

### Design for every UI surface

Each harness is used from several surfaces, and a feature has to make sense
on all of them:

- **Desktop app**: renders the interactive MCP App panel (in Antigravity, also
  the side panel and sidebar views).
- **Terminal UI**: no panel. Results appear as chat text and in the status
  line (`agy` TUI, Claude Code, Codex TUI).
- **Headless, through a web Remote Control interface** (Antigravity Remote
  Control and headless `agy`; Claude Code Remote Control): no local panel.
  Results appear in chat, or as an artifact (Antigravity's Artifacts pane, a
  published claude.ai page).

For each feature, decide what each surface shows and how users reach the
feature from it. Anything a panel button does should also be available by
asking in chat, through an MCP tool the agent can call. Plain-text tool
results must stand on their own where no panel is shown.

### Bump the version for every code change

The self-update feature offers an update only when the published version is
higher than the installed one. Any change to a variant's code, UI or skills
must therefore bump its version, or existing installs will never receive it.
Each variant records its version in three places, which must agree:

- the manifest: `plugin.json` (agy), `.claude-plugin/plugin.json` (Claude
  Code) or `.codex-plugin/plugin.json` (Codex)
- `PLUGIN_VERSION` in `scripts/preferences.py` (which `SERVER_VERSION` in
  `scripts/mcp_server.py` imports)
- `APP_VERSION` in `ui/app.html`

The variants have separate version numbers. Bump each variant you change.

# token-usage plugin instructions

The token-usage plugin ships in three variants, one per agent harness:

| Variant | Directory | Published mirror |
| --- | --- | --- |
| Antigravity (agy) | `agy-plugins/token-usage/` | `tytso/agy-token-usage` |
| Claude Code | `claude-plugins/token-usage/` | `tytso/claude-token-usage` |
| Codex | `codex-plugins/token-usage/` | `tytso/codex-token-usage` |

`.github/workflows/mirror-token-usage.yaml` publishes each directory to its
mirror with `git subtree split` on every push to `main`. Keep instructions
like these outside the variant directories (such as here in `common-plugins/`):
anything inside a variant directory ends up in that mirror, where the other
variants don't exist.

Read [harness-differences.md](harness-differences.md) before changing profile
resolution, transcripts, history indexes, status lines, or UI surfaces: it
documents where the three harnesses differ so a design that fits one isn't
copied to another where it makes no sense. Keep it up to date when
harness-specific behavior changes.

## Change all three variants together

- Treat the three variants as one product. A change to one variant goes in
  the same change to the others, adapted to each harness. A fix to shared
  logic (token accounting, cost, leaderboard, preferences, the panel UI,
  updates) is a fix to all three.
- Leave out only what a harness can't support, and say so in the commit
  message (for example, a feature that depends on an Antigravity-only UI
  surface).
- Files shared byte-for-byte must stay identical across variants. Today
  these are `scripts/self_update.py`, `scripts/release_manifest.py`,
  `scripts/signature_verify.py`, `scripts/trust_state.py`,
  `scripts/_vendor/ed25519.py`, `scripts/_vendor/mldsa.py`,
  `scripts/_vendor/VENDORED.md`, `scripts/cost_attribution.py`,
  `scripts/unified_rollup.py`, `tests/test_release_manifest.py`,
  `tests/test_self_update.py`, `tests/test_signature_verify.py`,
  `tests/test_trust_state.py`, `tests/test_cost_attribution.py`, and
  `tests/test_unified_rollup.py`. Edit
  one copy, then copy it to the other two. When adding or renaming a shared
  file, update **all three** lists together: `SHARED_FILES` in
  `tests/test_self_update.py`, `shared_files` in
  `common-plugins/scripts/run_all_tests.sh`, and this list.
- Any new `TOKEN_USAGE_*` (or harness path) environment variable read by the
  MCP server must also be added to `codex-plugins/token-usage/.mcp.json`
  `env_vars` (except `TOKEN_USAGE_APP_HTML`) and covered by a unit test.
- When adding or changing MCP tools, CLI flags, or default formats, audit
  `SKILL.md` (frontmatter trigger phrases and CLI fallbacks), `README.md`,
  and `README-for-developers.md` (including tool counts) across all three
  variants.

## Testing

- Run `common-plugins/scripts/run_all_tests.sh` after every change. Prefer
  it over invoking `python3 -m unittest` directly, because it isolates `HOME`
  and plugin environment variables, runs every variant's suite in its own
  process, checks byte-identical shared files and model-catalog sync, and
  runs `agy plugin validate --strict` and `claude plugin validate`.
- Do **not** treat `--allow-missing-node` as a passing verification for code
  or UI changes. If `node` or `claude` is hidden by a restricted sandbox,
  rerun `run_all_tests.sh` with host permissions so all Node.js panel tests
  and plugin validators actually execute with zero skips.
- Put variant-specific and Node.js panel tests in each variant's
  `tests/test_token_usage.py` (never in byte-identical
  `tests/test_self_update.py`). New Node.js panel tests must honor
  `TOKEN_USAGE_REQUIRE_NODE=1` (failing instead of skipping when set) and
  cover every variant whose `ui/app.html` changed.
- Keep tests portable across macOS and Linux: mock `sys.platform` when
  testing OS-specific behavior (such as `/proc` or `systemd`), and resolve
  home, config, and rollup paths from explicit `env` mappings rather than
  `Path.home()` or `os.path.expanduser()`.

## Design new features for Antigravity first

Antigravity supports the SEP-1865 MCP Apps extensions that the other
harnesses lack. These include opening the MCP App as an `aux_pane` side-panel
tab, and a persistent, full-page app view reached from the left navigation
sidebar. Design and implement new features in the Antigravity variant first,
using those surfaces where they help. Then port the feature to Codex and
Claude Code, falling back to what each one offers (an inline MCP Apps panel,
a status line, a chat report or a published artifact).

## Design for every UI surface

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

## Panel UI (`ui/app.html`) checklist

- **Async & race safety**: Enforce single in-flight panel RPCs with
  generation counters; test rapid pill, tab, and scope clicks while an RPC is
  in flight. Bound automatic follow-up requests (never loop on `null`,
  disabled features, or transient errors) and preserve caller-specified
  options (`limit`, `include_subagents`, explicit `include_quota=false`).
- **Avoid unnecessary subprocesses**: Do not send `include_quota: true` on
  routine leaderboard clicks unless explicitly refreshed or a quota bucket is
  active.
- **Rendering & accessibility**: Preserve keyboard focus across re-renders
  for interactive controls (such as Space/Enter toggles), use `textContent`
  and `makeEl()` only (zero `innerHTML`), never assume `localStorage` is
  writable in sandboxed iframes, and keep shared CSS rules (such as
  `[hidden]`) and host-specific copy aligned across all three `ui/app.html`
  files.

## Core invariants

- **Don't collapse error states**: Keep *corrupt* (`SQLITE_CORRUPT` /
  `SQLITE_NOTADB`) separate from *transient I/O* (`ENOSPC` / `EROFS` /
  `EIO`), *unreadable* separate from *missing*, and *lock-creation failure*
  separate from *lock busy*. Fail closed on corrupt or unreadable
  preferences, never unlink or rebuild Claude/Codex history indexes on I/O
  errors, and never overstate cleanup or opt-out success.
- **Security & CLI/MCP parity**: Treat all transcript-derived text as
  untrusted (no prompt excerpts or raw tool arguments in ordinary MCP tools
  or pre-approved CLI paths). Enforce session, leaderboard, write, and
  isolation guards inside shared helpers so MCP tools and CLI entry points
  stay in parity. Whenever adding a CLI flag, update CLI mutual-exclusion
  guards (`PREF_MUTATING_FLAGS`, `allow_abbrev=False`). Preserve the
  three-tier mutation split (`update_token_usage_preferences` for benign UI
  prefs, `update_token_usage_security` with `destructiveHint: True` for
  security/privacy settings, and standalone `token_usage_admin.py` for host
  overrides and rollup admin).
- **Protect hot paths**: Every status-line, hook, index-refresh, or
  background-export entry point must pass `include_breakdown=False` and
  `include_quota=False`, stay non-blocking on the MCP stdio loop, and be
  registered in each variant's attribution-free entry-point test table.
- **Verify undocumented harness internals**: Check real local transcripts or
  host behavior (and [harness-differences.md](harness-differences.md)) before
  designing around undocumented fields, environment variables, or host
  isolation guarantees.

## Bump the version once per published release

The self-update feature offers an update only when the published version is
higher than the installed one. Any release that changes a variant's code, UI
or skills must therefore bump its version above the last published version on
`origin/main`, or existing installs will never receive it.

Check `git diff origin/main..HEAD` before bumping: if an unpushed commit on
the current branch already bumped a variant's version above `origin/main`, do
**not** bump it again for follow-up or amended commits, and do not add legacy
migration code for unpublished intermediate versions. (If an unpushed series
starts with a patch bump and later adds a new feature before release, promote
that bump to a minor bump instead.)

Follow Semantic Versioning (`MAJOR.MINOR.PATCH`) when choosing the next
version:

- **Patch (`X.Y.Z` → `X.Y.(Z+1)`)**: bug fixes, security or hardening fixes,
  small UI/UX polish, model-catalog or documentation updates, and behavioral
  fixes that do not add a new user-facing feature or tool/CLI surface.
- **Minor (`X.Y.Z` → `X.(Y+1).0`)**: backwards-compatible new user-facing
  features, new MCP tools or CLI subcommands, or major architectural
  additions (for example, cost attribution, unified cross-harness rollups, or
  verified self-updates).
- **Major (`X.Y.Z` → `(X+1).0.0`)**: breaking changes to user-facing
  interfaces, configuration, or upgrade compatibility.

Each variant records its version in three places, which must agree:

- the manifest: `plugin.json` (agy), `.claude-plugin/plugin.json` (Claude
  Code) or `.codex-plugin/plugin.json` (Codex)
- `PLUGIN_VERSION` in `scripts/preferences.py` (which `SERVER_VERSION` in
  `scripts/mcp_server.py` imports)
- `APP_VERSION` in `ui/app.html`

The three variants share one unified version number (starting at `1.7.0`).
Source monorepo release tags use `token-usage-v{version}` and mirror release
tags use `v{version}`. Whenever bumping the version for a release, bump all
three variants together so their manifests, `PLUGIN_VERSION`, and `APP_VERSION`
all match; `build_release.py` and `run_all_tests.sh` enforce this invariant.

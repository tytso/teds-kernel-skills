# Agent instructions

## Commit messages and git workflow

- When creating or revising git commit messages in this repository, read and
  follow the skill in `skills/writing-commit-messages/SKILL.md`.
- When amending or rebasing an unpushed patch series, verify tests pass on
  each commit to preserve bisectability.
- Keep untracked backup or scratch files (`*.orig`, temporary diffs, review
  notes) out of `*-plugins/` directories so they are never accidentally
  committed and mirrored.

## Code and security reviews

- Keep security reports defensive (no exploit payloads).
- Ground severity ratings in realistic threat models: distinguish local,
  user-configured environment or debug knobs from untrusted inputs.
- Verify static-scanner or automated findings against actual host
  specifications (and `common-plugins/harness-differences.md` for
  `token-usage`) before proposing fixes.
- Weigh usability, atomicity, and cross-harness tradeoffs before recommending
  invasive mitigations.
- For open design choices, present a concise decision brief (options,
  tradeoffs, and a concrete recommendation).

## Repository layout

- `skills/`: standalone agent skills for Linux kernel development, packaged
  by the root `plugin.json`.
- `agy-plugins/`: plugins for Antigravity (`agy`), including
  `agy-plugins/token-usage/`.
- `claude-plugins/`: plugins for Claude Code, including
  `claude-plugins/token-usage/`.
- `codex-plugins/`: plugins for Codex, including
  `codex-plugins/token-usage/`.
- `common-plugins/`: documentation, shared model catalog (`model-catalog/`),
  and cross-variant tooling and test scripts (`scripts/`) shared across the
  harness-specific plugins.
- `.github/workflows/`: CI workflows for mirroring each `token-usage` variant
  to its own repository and checking/updating the model catalog.

## token-usage plugins

Before modifying any of the `token-usage` plugins (`agy-plugins/token-usage/`,
`claude-plugins/token-usage/`, `codex-plugins/token-usage/`, or shared files
under `common-plugins/`), read and follow
[common-plugins/AGENTS.md](common-plugins/AGENTS.md).

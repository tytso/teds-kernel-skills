# Agent instructions

## Commit messages

When creating or revising git commit messages in this repository, read and
follow the skill in `skills/writing-commit-messages/SKILL.md`.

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

# Ted's Kernel Skills

This repository contains agent skills for Linux kernel development, and the
`token-usage` plugins, which show what your AI coding sessions cost. They are
for use with agentic coding tools such as Antigravity, Claude Code, and Codex.

## Skills

Each directory under [`skills/`](skills/) is a standalone skill. Its
`SKILL.md` file tells the agent when to use the skill and what to do.

| Skill | What it does |
| --- | --- |
| [`filtering-mbox-headers`](skills/filtering-mbox-headers/SKILL.md) | Strips non-essential email headers from mbox files, such as mailing list archives, so that reading them uses fewer tokens. Requires Python 3. |
| [`kvm-xfstests`](skills/kvm-xfstests/SKILL.md) | Builds and boots kernels in a QEMU/KVM virtual machine to reproduce bugs or run xfstests and blktests. Requires `kvm-xfstests` from [xfstests-bld](https://github.com/tytso/xfstests-bld). |
| [`writing-commit-messages`](skills/writing-commit-messages/SKILL.md) | Writes or revises commit messages that explain why a change was made, leaving lasting implementation details to the source code. |
| [`writing-kunit-tests`](skills/writing-kunit-tests/SKILL.md) | Designs, implements, verifies, and reviews KUnit tests for the Linux kernel. |

### Installing the skills

For Antigravity, the top-level [`plugin.json`](plugin.json) packages all of
the skills as a single plugin:

```bash
agy plugin install https://github.com/tytso/teds-kernel-skills
```

For other tools, clone this repository and copy or symlink the skills you want
into the tool's skills directory. For example, for Claude Code, from the top
of the cloned repository:

```bash
mkdir -p ~/.claude/skills && ln -s "$PWD/skills/kvm-xfstests" ~/.claude/skills/
```

## Token-usage plugins

The `token-usage` plugin reports the tokens used by a session, its estimated
cost at API rates, how full the context window is, and how much of your quota
remains. There is a variant for each supported tool, published in its own
repository. Install the plugin from there, following the instructions in the
variant's README:

| Tool | Documentation | Published repository |
| --- | --- | --- |
| Antigravity | [README](agy-plugins/token-usage/README.md) | [tytso/agy-token-usage](https://github.com/tytso/agy-token-usage) |
| Claude Code | [README](claude-plugins/token-usage/README.md) | [tytso/claude-token-usage](https://github.com/tytso/claude-token-usage) |
| Codex | [README](codex-plugins/token-usage/README.md) | [tytso/codex-token-usage](https://github.com/tytso/codex-token-usage) |

Each variant also has a `TIPS.md` file with advice on using fewer tokens
([Antigravity](agy-plugins/token-usage/TIPS.md),
[Claude Code](claude-plugins/token-usage/TIPS.md),
[Codex](codex-plugins/token-usage/TIPS.md)).

## Development

The plugins are developed here; the published repositories are mirrors,
updated automatically on each push to `main`. Files used to maintain all three
variants are in [`common-plugins/`](common-plugins/):

- [`harness-differences.md`](common-plugins/harness-differences.md): how the
  three tools differ, and what that means for the plugins.
- [`model-catalog/`](common-plugins/model-catalog/README.md): the source of
  the model prices and context window limits used by the plugins.
- [`scripts/`](common-plugins/scripts/): installation, model catalog, and test
  scripts.

Before pushing a change to the plugins, run all of the tests:

```bash
common-plugins/scripts/run_all_tests.sh
```

Guidelines for coding agents working on this repository are in
[`AGENTS.md`](AGENTS.md) and
[`common-plugins/AGENTS.md`](common-plugins/AGENTS.md).

Please report bugs at <https://github.com/tytso/teds-kernel-skills/issues>.

## License

This repository is distributed under the MIT License; see
[`LICENSE.txt`](LICENSE.txt).

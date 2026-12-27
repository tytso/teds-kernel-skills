---
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
name: writing-commit-messages
description: >-
  Write or revise git commit messages (subject and description) that explain
  why a change was made and, at a high level, how, while moving lasting
  implementation details into the source code instead of the git log. Use
  when drafting, rewriting, or reviewing a commit message or patch
  description for the Linux kernel, e2fsprogs, teds-kernel-skills, or any
  project that has no commit-message conventions of its own.
license: MIT
---

# Write commit messages

A commit message says **why** the change was made and **how, at a high
level**, it does it. Reviewers have the diff for the details. Maintainers
read the source far more often than the git log, so anything that will
matter to a future maintainer belongs in the source: a file header, a
docstring or a comment. It does not belong only in the commit message.

## 1. Check the project's own conventions first

If the project documents its own rules, follow them where they differ from
this skill.

- **Linux kernel**: read `Documentation/process/submitting-patches.rst`
  ("Describe your changes", "Separate your changes", "Sign your work") and
  `Documentation/process/coding-assistants.rst` in the tree you are working
  on. The latter covers how AI-assisted changes are attributed, and AI
  agents must not add `Signed-off-by:`. Match the subsystem's subject
  prefix from `git log --oneline -- <path>`.
- **e2fsprogs**: follows kernel style. Match the prefix used in
  `git log --oneline -- <path>` (for example `e2fsck:`, `mke2fs:`,
  `libext2fs:`).
- **Other projects**: look for `CONTRIBUTING*`, `HACKING`, `docs/` and recent
  `git log` for the subject style, trailers, and any attribution or
  sign-off rules. Use this skill as the default when there are none.

## 2. Decide where each detail belongs

Draft the message, then go through every statement in it:

1. **Is it already documented in the source?** This includes module headers,
   docstrings, comments, READMEs and developer guides that are part of the
   change. If so, delete it from the message.
2. **If not, would it help someone who reads the code later?** Examples are
   design constraints, why the code is shaped the way it is, invariants,
   non-obvious failure modes, and steps a release must take. If so, add it
   to the source, in the place a maintainer will see it, and delete it from
   the message.
3. **Otherwise, does it describe the change rather than the code?** If so,
   keep it in the message. Things that belong only in the commit:
   - the problem or user-visible symptom being fixed, and its impact
   - why this approach was chosen over the alternatives that were
     considered
   - behavior changes users or callers will notice
   - how the change was tested, when that is not obvious
   - references: `Fixes:`, `Link:`, `Reported-by:`, `Closes:` and similar
     trailers, in the project's format

Never invent motivation. Only state reasons that the user gave or that are
plainly true from the code. If the "why" is unclear, ask the user rather
than guess.

## 3. Shape of the message

- **Subject**: `<prefix>: <summary>` in the imperative mood ("add",
  "fix", "let the plugin ...", not "added" or "adds"). Aim for 72
  characters or fewer, with no trailing period.
- **Blank line**, then the body.
- **Body**: plain text wrapped at about 72 columns, with no Markdown
  headings or emphasis. Start with the problem or motivation, then say
  briefly what the change does about it. A few short paragraphs usually
  suffice. Avoid a file-by-file or function-by-function inventory, since
  the diff already shows that.
- **Trailers** last, in the project's format and order. Add attribution
  lines only as the project's rules (or the user's instructions) require.

## 4. Self-check before handing it over

- [ ] The first paragraph explains why the change is needed.
- [ ] Nothing in the body repeats what the source comments or docs already
      say.
- [ ] Any lasting design note found only in the draft has been moved into
      the source, and those source edits are part of the change.
- [ ] No environment variable lists, option tables, per-function notes or
      test inventories (unless the project expects them).
- [ ] No claimed motivation that the user did not give.
- [ ] The subject prefix, trailers and sign-off rules match the project.

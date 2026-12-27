# Tips for Using Claude Code Efficiently

There are many complaints on social media and Reddit about people who
hit their 5-hour or weekly usage limits after only a few prompts, or
much sooner than they think is reasonable.  At the risk of being accused
of pulling a Jobsian "you're holding it wrong", if you better understand
how LLMs consume tokens, and you establish a few workflow habits, you
can dramatically lower your token spend, keep responses faster and
sharper, and avoid hitting your 5-hour or weekly usage limits.

Even if you are currently not hitting your quota usage limits, as of
this writing, it is very likely that many LLM providers are subsidizing
their subscription limits, and those limits may change in the future
when their investors demand that they start making a profit.  In
addition, your company is almost certainly paying on a per-token basis,
and if you plan to try out running some of your AI workloads using a
local LLM, it's best if you establish some best practices to use LLMs
more efficiently.  (And as a bonus, it's more environmentally friendly
as well!)


## Why Context Size Matters Most

Every time you send a message, Claude Code re-sends the **entire conversation
history** (system prompt, `CLAUDE.md` files, tool definitions, previous
messages, and past tool outputs) to the model.

As a result, total token spend grows **quadratically**, since each
turn re-sends everything before it.  Hence:
- A 20-turn conversation sitting at 150K tokens re-processes ~150K tokens on
  every new turn.
- Two focused 10-turn conversations at 30K tokens each use a fraction of the
  tokens—and usually produce better answers because the model isn't distracted
  by stale context.

Prompt caching reduces the cost of repeated input tokens, but Claude's prompt
cache expires after a short period of inactivity (5 minutes by default), and a
bloated context window still slows down responses and degrades accuracy.
Run `/context` at any time to see what is taking up space in the current
context window.

---

## 1. Start a New Conversation for Each New Topic

Treat each conversation like a focused git branch or issue ticket: **one topic,
bug, or feature per conversation**.

- Avoid asking an unrelated question at the end of a long debugging session.
  Dragging 100K+ tokens of old tool outputs into a new task wastes quota and
  confuses the model.  Run `/clear` (or start a new session) before switching
  topics.
- When wrapping up a long conversation that still has follow-up work, ask
  Claude to write a short handoff summary (decisions made, files changed,
  remaining TODOs) into a Markdown file, then start the next conversation by
  pointing it at that file.
- One reason why some users prefer to use a single, long-running
  conversation is because the AI has "learned" their preferences and
  codebase.  The next tip addresses this concern.

## 2. Capture Reusable Knowledge in `CLAUDE.md` and Reference Files

If you find yourself repeatedly explaining your coding style, build commands,
or repository layout, ask Claude to document them once so future conversations
don't have to rediscover them from scratch.

For example, at the end of a conversation you can ask:

> Summarize our coding conventions, documentation preferences, test commands,
> and key repository layout into concise notes I can keep in `CLAUDE.md` (and
> linked reference files).

(Running `/init` in a new repository produces a good first draft.)

Good places to store this knowledge in Claude Code:
- **Repository-level instructions**: `CLAUDE.md` at your project root for
  team-shared conventions, build/test commands, and architecture pointers
  (checked in), or `CLAUDE.local.md` for notes about the project that are just
  for you.
- **Personal global instructions**: `~/.claude/CLAUDE.md` for your personal
  coding, writing, and workflow preferences across all projects.
- **On-demand reference docs & Skills**: Keep `CLAUDE.md` short and focused,
  because it is loaded into **every conversation**. Put detailed guides in
  separate docs (e.g., `docs/architecture.md`) and reference them from
  `CLAUDE.md`, or package multi-step procedures as **Skills**
  (`.claude/skills/<name>/SKILL.md`, or `~/.claude/skills/` for personal ones).
  Claude Code uses *progressive disclosure* for skills—only their short
  descriptions are loaded until a task actually needs them.
- **Persist lessons as you go**: After correcting Claude or solving a tricky
  setup, ask it to remember the fix (for example, *"remember that the
  integration tests need `make db-up` first"*). Claude Code saves it to its
  memory or your `CLAUDE.md` so future conversations start out knowing it; run
  `/memory` to review and edit what has been saved.

## 3. Compact Long Conversations Early (`/compact`)

When a single task genuinely requires many turns, don't wait until the context
window is completely full (and Claude Code auto-compacts for you at an
inconvenient moment):

- Run `/compact` to summarize earlier turns and shrink the context window
  whenever you finish a major phase of work—or as soon as the Token Usage
  plugin warns you when context usage reaches 80%, though compacting at 60% or
  so is often wiser.  You can steer the summary, e.g. *`/compact keep the
  failing test names and the plan; drop the exploration`*.
- If you have already written a design doc or implementation plan to disk,
  running `/clear` and starting fresh from that plan is often even cleaner and
  cheaper than compacting.
- Starting a new conversation is an opportunity to adjust the model and
  effort level, which is the next tip.

## 4. Match the Model and Effort Level to the Task

Not every task needs the largest model at maximum reasoning effort:

- **Use faster, lighter models** (such as **Claude Haiku** or **Claude
  Sonnet**) and a lower effort level (`/effort low` or `medium`) for routine
  edits, boilerplate, documentation tweaks, and straightforward questions.
- **Reserve frontier reasoning models** (such as **Claude Opus** or **Claude
  Fable**) and `high` / `xhigh` effort for hard debugging, architectural
  design, security reviews, and subtle refactors.
- Use `/model` to switch models and `/effort` to change the effort level.
  Avoid switching models unnecessarily mid-conversation—changing models
  invalidates the prompt cache, forcing the entire conversation history to be
  re-processed uncached.

## 5. Write Specific, Scoped Prompts

Vague prompts force the agent to run many exploratory searches and read dozens
of files before it can start working.

- **Name the files, symbols, or directories** you already know are relevant
  (typing `@` lets you reference a file directly).
- **State constraints up front**: specify the scope, style, and verification
  step (e.g., *"Update `parse_args` in `cli.py` and run `pytest tests/test_cli.py`"*).
- **Batch related small asks** into a single message instead of sending five
  separate one-line follow-ups. Each extra turn re-sends the full conversation
  context.

## 6. Keep Tool Output Small and Targeted

Large command outputs (verbose test suites, full build logs, diffs of lockfiles
or generated files) stay in your conversation history and get re-sent on every
subsequent turn.

- Ask Claude to run **targeted tests** (e.g., a single test file or `-k`
  filter) while iterating, and only run the full test suite at the end.
- Prefer concise git commands (`git status -s`, `git diff --stat`) before
  pulling full diffs.
- For noisy commands, redirect output to a log file and inspect only the
  relevant errors instead of dumping thousands of lines into chat.

## 7. Plan Before Big Changes

Fixing a wrong implementation can easily cost twice as much as getting it right the first
time.

- For non-trivial features or refactors, switch to **plan mode** (press
  **Shift+Tab** until it says plan mode, or ask for a brief step-by-step plan)
  and confirm the approach before Claude starts editing files.
- For especially complex plans, ask Claude to write the plan to a file,
  and then ask another LLM, perhaps from another provider (for example,
  Gemini 4 Neon or GPT-6.3 Astra) to review the plan for gaps or problems,
  and to fix the plan before executing the implementation plan.  Then once
  you are satisfied with the plan, start a new conversation, perhaps
  using a cheaper model (for example, Sonnet or Haiku) for the execution
  phase, since all of the planning has been done by heavyweight models.
  Those of you who are Senior Staff Engineers will recognize this
  pattern; once the design doc has been LGTM'ed, you hand off the
  implementation to one or more junior engineers.
- If Claude heads down the wrong path, press **Esc** to stop it and redirect
  early rather than letting it spend several turns digging deeper.

## 8. Use Subagents Thoughtfully

Although there are plenty of thought pieces and YouTube videos extolling
the virtues of running swarms of parallel Claude Code agents and subagents,
using a large number of subagents will burn a huge number of tokens and
consume your quota.  Every subagent maintains its own context window
and consumes quota, and for simpler problems, using a single focused
turn might be more efficient.

An example of a good use of subagents would be delegating broad,
read-only codebase exploration to one or more research subagents
(such as Claude Code's built-in **Explore** agent, which can run on a
cheaper model).  This keeps all the intermediate search results and file
reads in the context of the subagent(s) and only returns a concise
summary to your main thread.

## 9. Trim Unused Plugins, Skills, and MCP Servers

Every enabled MCP server, plugin, and skill adds tool names, descriptions, or
instructions to the context of every conversation, and every line of
`CLAUDE.md` adds to your baseline token cost.

- Disable MCP servers you aren't actively using (`/mcp`), and disable or
  uninstall plugins you don't need (`/plugin`).  `claude plugin details
  <plugin>` shows a plugin's projected token cost.
- Keep global and project `CLAUDE.md` files concise; move rarely used
  instructions into on-demand Skills.
- `/context` shows how much of the context window your system prompt, tools,
  memory files, and messages are each using.

## 10. Monitor Your Usage with the Token Usage Plugin

The [token-usage plugin](https://github.com/tytso/claude-token-usage)
can help you build intuition for what consumes your quota or increases
your token spend.  Use `/token-usage` (or the **Token Usage** panel and
the Claude Code status line) to monitor your usage:

- **Context Window Bar**: Watch how quickly context grows during a conversation;
  treat 60–80% as a cue to `/compact` or start a fresh conversation.
- **Cache Hit Rate**: High cache hit rates mean prompt caching is working in
  your favor. Low hit rates often happen when you leave long gaps between turns
  in a large conversation (letting the cache expire) or switch models mid-thread.
- **Historical Leaderboard**: Check which past conversations used the most
  tokens to spot patterns (such as long uncompacted threads or heavy subagent
  runs).
- **5-Hour & Weekly Quota**: Check your remaining quota and reset timers before
  kicking off large multi-step tasks.

If you also use other coding harnesses, the token-usage plugin is also
available for [Antigravity](https://github.com/tytso/agy-token-usage)
and [Codex](https://github.com/tytso/codex-token-usage) in addition to
[Claude Code](https://github.com/tytso/claude-token-usage).

---

## Conclusion

I encourage every user of Large Language Models to adopt these techniques
to use AI more efficiently.  After all, tokenmaxing is **so**
April 2026.  Using fewer tokens is faster, cheaper, and will allow you
to do more with your AI subscription.

As a reminder, here is a checklist of techniques that are helpful
towards more efficient Claude Code usage:

- [ ] One focused topic per conversation (`/clear` between topics)
- [ ] Recurring repo & style notes saved in a lean `CLAUDE.md` (with deeper docs linked or in Skills)
- [ ] Run `/compact` (or start fresh) before the context window gets crowded
- [ ] Pick a lighter model / lower effort level for routine work
- [ ] Point to specific files and run targeted tests to avoid noisy logs
- [ ] Disable unused MCP servers and plugins, and keep `CLAUDE.md` lean
- [ ] Check `/token-usage` periodically to catch runaway sessions early

---

## For Further Reading

- Sebastian Nilsson. [Optimizing Token Usage for AI Coding Agents in 2026](https://sebnilsson.com/blog/optimizing-token-usage-for-ai-coding-agents-in-2026). September 9, 2026.
- Stevo Perisic. [Using AI Coding Tools More Efficiently: Practical Ways to Reduce Token Costs and Expand Engineering Capability](https://www.linkedin.com/pulse/using-ai-coding-tools-more-efficiently-practical-ways-stevo-perisic-bv6fe/). June 2, 2026.
- Prasad MK. [The Swarm Tax: What Multi-Agent Handoffs and Retry Loops Actually Cost You](https://blog.stackademic.com/the-swarm-tax-what-multi-agent-handoffs-and-retry-loops-actually-cost-you-9519894b7df4). August 12, 2026.
- Subash Palvel. [Agent Handoff and Swarm Architecture: Why Multi-Agent Loops Burn 4x Tokens in Production](https://subashpalvel.medium.com/agent-handoff-and-swarm-architecture-why-multi-agent-loops-burn-4x-tokens-in-production-49700200ca4d). December 2026.
- Bala Priya C. [The Complete Guide to Multi-Agent Design Patterns](https://machinelearningmastery.com/the-complete-guide-to-multi-agent-design-patterns/). December 22, 2026.
- Jongseok Park, Jiaxiang Yu, Eric Zhou, Tony Hong, Sunga Kim, Yusuf Afifi, Ian Wong, Ion Stoica, and Alvin Cheung. [System Optimizations for Cost-Efficient Agent Harnesses](https://arxiv.org/html/2611.12122v1). November 9, 2026.

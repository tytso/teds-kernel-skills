# Tips for Using Claude Code Efficiently

There are many complaints on social media and Reddit about people who
hit their 5-hour or weekly usage limits after only a few prompts, or
much sooner than they think is reasonable.  At the risk of sounding like
Steve Jobs saying "you're holding it wrong", I'd suggest that if you
understand how LLMs consume tokens and establish a few workflow habits,
you can dramatically lower your token spend, keep responses faster and
sharper, and avoid hitting your 5-hour or weekly usage limits.

Even if you aren't hitting your usage limits today, many LLM providers
are very likely subsidizing their subscriptions, and those limits may
shrink when investors demand a profit.  If your employer provides AI
tools, it may be paying per token.  And if you run a local LLM on your
own hardware, it will tend to be slower than a cloud-hosted one, so
every wasted token costs you time.  In all of these cases, it pays to
use LLMs efficiently.  (As a bonus, it's more environmentally
friendly as well!)


## Why Context Size Matters Most

Extending an existing conversation can be very costly
since each model call operates on the current conversation context, including
applicable instructions, previous messages, and retained tool
outputs. As the context grows, so does the number of input tokens
accounted for on each call.

As a result, the total number of input tokens processed grows roughly
**quadratically** with the length of the conversation, since each model
call processes the context accumulated so far.  (A single turn can involve
many model calls, because the agent makes another one after each round of
tool calls.)  For example:

- A conversation that grows steadily to 150K tokens over 20 model calls
  processes about 1.5 million input tokens in total.
- Splitting the same work into two conversations, each growing to 75K
  tokens over 10 model calls, processes about half as many.  It can
  produce better answers as well, because the model isn't
  distracted by stale context.

Prompt caching reduces the cost of repeated input tokens, but Claude's prompt
cache expires after a period of inactivity (5 minutes or 1 hour, depending on
your plan and settings), and a bloated context window can slow down responses
and degrade accuracy.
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
- Some users prefer a single, long-running conversation because the AI
  has "learned" their preferences and codebase.  If this is why you
  rarely start new conversations, see the next tip.

## 2. Capture Reusable Knowledge in `CLAUDE.md` and Reference Files

If you find yourself repeatedly explaining your coding style, build commands,
or architectural constraints, ask Claude to document them once so future conversations
don't have to rediscover them from scratch.

For example, at the end of a conversation you can ask:

> Write concise notes for `CLAUDE.md` on the non-obvious things you needed to
> know: build and test commands, conventions that differ from the usual
> defaults, and constraints that aren't apparent from the code. Leave out
> anything you could learn by reading the repository.

Good places to store this knowledge in Claude Code:
- **Repository-level instructions**: `CLAUDE.md` at your project root for
  team-shared conventions, build/test commands, and non-obvious constraints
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
  auto memory for this project, so future conversations can use it.  To share
  it with your team, say *"add this to `CLAUDE.md`"* instead.  Run `/memory` to
  review and edit both.

If you use multiple coding harnesses, you may wish to use `AGENTS.md`
instead of `CLAUDE.md`.  If the repository only contains `AGENTS.md`
then all of the major code harnesses will read it.  Claude Code will not
read the `AGENTS.md` file if `CLAUDE.md` exists.

## 3. Choose When to Compact (`/compact`)

When a task calls for a long conversation, `/compact` summarizes earlier
work to free up space in the context window.  But **compacting more
often isn't always cheaper**.

- **Weigh the cost of compacting.**  Reading tokens from a warm prompt
  cache is cheap.  Running `/compact` costs tokens and can reduce cache
  reuse.  You may also pay for Claude Code to re-read files the summary
  left out.  That can be worth it to help the model focus, but if you're
  nearly finished, you can usually skip `/compact`.
- **Watch out for context rot.**  At around 120K tokens, take a look at
  what's filling the context window.  Old build logs, search results,
  and false starts can distract the model.  If much of the context is
  stale exploration, run `/compact` at a natural stopping point, such as
  after tracking down a bug and before writing the fix.  Another good
  time is just before a break long enough for the prompt cache to expire.
  You can steer the summary, e.g. *`/compact keep the failing test names
  and the plan. Drop the exploration`*.
- **Keep relevant code in context.**  If you're tracing a Linux kernel
  bug through the VFS, ext4, and the block layer, you may have 200K+
  tokens of relevant headers and source files in context.  Keep that
  code in the warm cache while you work on the fix.  Treat the Token
  Usage plugin's 80% warning as a cue to find a good stopping point
  for `/compact`.  It is measured against the point where Claude Code
  compacts automatically, which can be well below the model's maximum
  context window.  On current 1M-token models that is about 400K tokens
  by default; run `/autocompact` to see or change it.
- If you have already written a design doc or implementation plan to disk,
  running `/clear` and starting fresh from that plan is often cleaner and
  cheaper than compacting—and gives you a chance to adjust the model and
  effort level (some models call this *reasoning* or *thinking* level; see the
  next tip).

## 4. Match the Model and Effort Level to the Task

Not every task needs the largest model at maximum effort level:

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
  separate one-line follow-ups. Each extra turn means at least one more model
  call over the current conversation context.

## 6. Keep Tool Output Small and Targeted

Large command outputs (verbose test suites, full build logs, diffs of lockfiles
or generated files) stay in your conversation context and are processed on every
subsequent model call.

- Ask Claude to run **targeted tests** (e.g., a single test file or `-k`
  filter) while iterating, and only run the full test suite at the end.
- Prefer concise git commands (`git status -s`, `git diff --stat`) before
  pulling full diffs.
- For noisy commands, redirect output to a log file and inspect only the
  relevant errors instead of dumping thousands of lines into chat.
- Create a script to filter files that you want Claude to read.  As
  an example of such a filter and its associated skill, see
  [filtering-mbox-headers](https://github.com/tytso/teds-kernel-skills/tree/main/skills/filtering-mbox-headers).

## 7. Plan Before Big Changes

Fixing a wrong implementation can easily cost twice as much as getting it right the first
time.

- For non-trivial features or refactors, run `/plan` (or ask for a brief
  step-by-step plan) and confirm the approach before Claude starts editing
  files.  If `/plan` opens a sidebar, Claude can still edit files while it
  plans; start with `claude --permission-mode plan` to prevent that.
- For especially complex plans, ask Claude to write the plan to a file.
  Then ask another LLM, perhaps from another provider (for example,
  Gemini 4 Neon or GPT-6.3 Astra), to review it for gaps or problems, and revise
  it before implementation.
- Once you are satisfied with the plan, start a new conversation, perhaps
  using a cheaper model (for example, Sonnet or Haiku), for the execution phase,
  since the heavyweight models have already done the planning.  Those of
  you who are (or aspire to be) Staff Engineers will recognize this pattern; once
  the design doc has been approved, you hand off the implementation to one
  or more junior engineers.
- If Claude heads down the wrong path, press **Esc** to stop it and redirect
  early rather than letting it spend several turns digging deeper.

## 8. Use Subagents Thoughtfully

Although there are plenty of think pieces and YouTube videos extolling
the virtues of running swarms of parallel Claude Code agents and subagents,
using a large number of subagents can consume substantially more tokens and
use up your quota.  Every subagent maintains its own context window
and consumes quota, and for simpler problems, using a single focused
agent might be more efficient.

An example of a good use of subagents would be delegating broad,
read-only codebase exploration to one or more research subagents
(such as Claude Code's built-in **Explore** agent).  This keeps all the
intermediate search results and file reads in the context of the
subagent(s) and only returns a concise summary to your main thread.
Explore normally uses your conversation's model; to run it on a cheaper
one, define your own `Explore` subagent with `model: haiku`.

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

- **Context Window**: Watch how quickly context grows during a conversation;
  if stale logs and exploration pile up (or usage reaches 60–80% of the
  auto-compact limit), look for a natural stopping point to `/compact` or start a fresh
  conversation.
- **Cache Hit Rate**: High cache hit rates mean prompt caching is working in
  your favor. Low hit rates often happen when you leave long gaps between turns
  in a large conversation (letting the cache expire) or switch models mid-thread.
- **Historical Leaderboard**: Check which past conversations used the most
  tokens to spot patterns (such as long uncompacted threads or heavy subagent
  runs).
- **5-Hour & Weekly Quota**: Check your remaining quota and reset timers before
  kicking off large multi-step tasks.

If you use other coding harnesses, the token-usage plugin is also
available for [Antigravity](https://github.com/tytso/agy-token-usage)
and [Codex](https://github.com/tytso/codex-token-usage).

---

## Conclusion

I encourage every user of LLMs to adopt these techniques
to use AI more efficiently.  After all, tokenmaxxing is **so**
April 2026.  Using fewer tokens is faster, cheaper, and will allow you
to do more with your AI subscription.

As a reminder, here is a checklist of techniques for using Claude Code
more efficiently:

- [ ] One focused topic per conversation (`/clear` between topics)
- [ ] Recurring repo & style notes saved in a lean `CLAUDE.md` (with deeper docs linked or in Skills)
- [ ] Run `/compact` (or start fresh) before the context window gets crowded
- [ ] Pick a lighter model / lower effort level for routine work
- [ ] Point to specific files and run targeted tests to avoid noisy logs
- [ ] Plan (and review the plan) before making big changes
- [ ] Use subagents sparingly, for bounded work such as codebase exploration
- [ ] Disable unused MCP servers and plugins, and keep `CLAUDE.md` lean
- [ ] Check `/token-usage` periodically to catch runaway sessions early

---

## For Further Reading/Viewing

### Articles and Guides

- Dex Horthy. [No Vibes Allowed: Solving Hard Problems in Complex Codebases](https://www.youtube.com/watch?v=rmvDxxNubIg). AI Engineer Code Summit (video), December 2, 2025.
- Sebastian Nilsson. [Optimizing Token Usage for AI Coding Agents in 2026](https://sebnilsson.com/blog/optimizing-token-usage-for-ai-coding-agents-in-2026). September 9, 2026.
- Stevo Perisic. [Using AI Coding Tools More Efficiently: Practical Ways to Reduce Token Costs and Expand Engineering Capability](https://www.linkedin.com/pulse/using-ai-coding-tools-more-efficiently-practical-ways-stevo-perisic-bv6fe/). June 2, 2026.
- Philipp Schmid. [Writing a Good AGENTS.md](https://www.philschmid.de/writing-good-agents). February 24, 2026.
- Prasad MK. [The Swarm Tax: What Multi-Agent Handoffs and Retry Loops Actually Cost You](https://blog.stackademic.com/the-swarm-tax-what-multi-agent-handoffs-and-retry-loops-actually-cost-you-9519894b7df4). August 12, 2026.
- Subash Palvel. [Agent Handoff and Swarm Architecture: Why Multi-Agent Loops Burn 4x Tokens in Production](https://subashpalvel.medium.com/agent-handoff-and-swarm-architecture-why-multi-agent-loops-burn-4x-tokens-in-production-49700200ca4d). December 2026.
- Bala Priya C. [The Complete Guide to Multi-Agent Design Patterns](https://machinelearningmastery.com/the-complete-guide-to-multi-agent-design-patterns/). December 22, 2026.

### Research Papers

- Kelly Hong, Anton Troynikov, and Jeff Huber. [Context Rot: How Increasing Input Tokens Impacts LLM Performance](https://research.trychroma.com/context-rot). Chroma Technical Report. July 14, 2025.
- Stefano Rando, Luca Romani, Alessio Sampieri, Luca Franco, John Yang, Yuta Kyuragi, Fabio Galasso, and Tatsunori Hashimoto. [LongCodeBench: Evaluating Coding LLMs at 1M Context Windows](https://arxiv.org/abs/2505.07897). May 12, 2025.
- Thibaud Gloaguen, Niels Mündler-Sasahara, Mark Niklas Müller, Veselin Raychev, and Martin Vechev. [Evaluating AGENTS.md: Are Repository-Level Context Files Helpful for Coding Agents?](https://arxiv.org/abs/2602.11988). February 12, 2026.
- Zerui Yang, Miaomiao Dong, Quan Xue, Chaorui Zhang, Xuanyu Zheng, Xiyuan Wang, Haolin Ruan, Xueyan Niu, Guangcheng Song, Weixi Zhang, Wei Han, and Bo Bai. [Context Has a Price: Adding and Removing Context for LLM Coding Agents under Prefix Caching](https://arxiv.org/abs/2611.22238). November 17, 2026.
- Hakan Torun and Ali Yılmaz. [Where the Tokens Go: Decision Models and Harness Optimizations in a Production Coding Agent](https://arxiv.org/abs/2612.11850). December 7, 2026.
- Jongseok Park, Jiaxiang Yu, Eric Zhou, Tony Hong, Sunga Kim, Yusuf Afifi, Ian Wong, Ion Stoica, and Alvin Cheung. [System Optimizations for Cost-Efficient Agent Harnesses](https://arxiv.org/abs/2611.12122). November 9, 2026.
- Longju Bai, Zhemin Huang, Huimin Zeng, Xingyao Wang, Jiao Sun, Kai-Wei Chang, Rada Mihalcea, Erik Brynjolfsson, Alex Pentland, and Jiaxin Pei. [How Do AI Agents Spend Your Money? Analyzing and Predicting Token Consumption in Agentic Coding Tasks](https://arxiv.org/abs/2604.22750). April 24, 2026.

# Tips for Using Codex Efficiently

There are many complaints on social media and Reddit about people who
hit their 5-hour or weekly usage limits after only a few prompts, or
much sooner than they think is reasonable.  At the risk of being accused
of pulling a Jobsian "you're holding it wrong", if you better understand
how LLMs consume tokens, and you establish a few workflow habits, you
can dramatically lower your token spend, keep responses faster and
sharper, and avoid hitting your 5-hour or weekly usage limits.

Even if you are currently not hitting your plan's usage limits, as of
this writing, it is very likely that many LLM providers are subsidizing
their subscription limits, and those limits may change in the future
when their investors demand that they start making a profit.  In
addition, your company is almost certainly paying on a per-token basis,
and if you plan to try out running some of your AI workloads using a
local LLM, it's best if you establish some best practices to use LLMs
more efficiently.  (And as a bonus, it's more environmentally friendly
as well!)


## Why Context Size Matters Most

Every time you send a message, Codex re-sends the **entire thread history**
(system instructions, `AGENTS.md` files, tool definitions, previous messages,
and past tool outputs) to the model.

As a result, total token spend grows **quadratically**, since each
turn re-sends everything before it.  Hence:
- A 20-turn thread sitting at 150K tokens re-processes ~150K tokens on
  every new turn.
- Two focused 10-turn threads at 30K tokens each use a fraction of the
  tokens—and usually produce better answers because the model isn't distracted
  by stale context.

Prompt caching reduces the cost of repeated input tokens, but caches expire
after periods of inactivity, and a bloated context window still slows down
responses and degrades accuracy.  Run `/status` at any time to see how much
of the context window is in use.

---

## 1. Start a New Thread for Each New Topic

Treat each thread like a focused git branch or issue ticket: **one topic,
bug, or feature per thread**.

- Avoid asking an unrelated question at the end of a long debugging session.
  Dragging 100K+ tokens of old tool outputs into a new task wastes your limits
  and confuses the model.  Run `/new` to start a fresh thread before switching
  topics.
- When wrapping up a long thread that still has follow-up work, ask Codex to
  write a short handoff summary (decisions made, files changed, remaining
  TODOs) into a Markdown file, then start the next thread by pointing it at
  that file.
- One reason why some users prefer to use a single, long-running
  thread is because the AI has "learned" their preferences and
  codebase.  The next tip addresses this concern.

## 2. Capture Reusable Knowledge in `AGENTS.md` and Reference Files

If you find yourself repeatedly explaining your coding style, build commands,
or repository layout, ask Codex to document them once so future threads
don't have to rediscover them from scratch.

For example, at the end of a thread you can ask:

> Summarize our coding conventions, documentation preferences, test commands,
> and key repository layout into concise notes I can keep in `AGENTS.md` (and
> linked reference files).

(Running `/init` in a new repository produces a good first draft.)

Good places to store this knowledge in Codex:
- **Repository-level instructions**: `AGENTS.md` at your project root (and in
  subdirectories, for instructions that apply only there) for team-shared
  conventions, build/test commands, and architecture pointers.
- **Personal global instructions**: `~/.codex/AGENTS.md` for your personal
  coding, writing, and workflow preferences across all projects.
- **On-demand reference docs & Skills**: Keep `AGENTS.md` short and focused,
  because it is loaded into **every thread**. Put detailed guides in separate
  docs (e.g., `docs/architecture.md`) and reference them from `AGENTS.md`, or
  package multi-step procedures as **Skills**
  (`.agents/skills/<name>/SKILL.md`). Codex uses *progressive disclosure* for
  skills—only their short descriptions are loaded until a task actually needs
  them.
- **Persist lessons as you go**: After correcting Codex or solving a tricky
  setup, ask it to add the fix to `AGENTS.md` (for example, *"add a note to
  AGENTS.md that the integration tests need `make db-up` first"*) so future
  threads start out knowing it.

## 3. Compact Long Threads Early (`/compact`)

When a single task genuinely requires many turns, don't wait until the context
window is completely full:

- Run `/compact` to summarize earlier turns and shrink the context window
  whenever you finish a major phase of work—or as soon as the Token Usage
  plugin warns you when context usage reaches 80%, though compacting at 60% or
  so is often wiser.
- If you have already written a design doc or implementation plan to disk,
  starting a **new thread** (`/new`) that reads that plan is often even
  cleaner and cheaper than compacting.
- Starting a new thread is an opportunity to adjust the model and
  reasoning effort, which is the next tip.

## 4. Match the Model and Reasoning Effort to the Task

Not every task needs the largest model at maximum reasoning effort:

- **Use faster, lighter models** (such as **GPT-6 Luna** or **GPT-6.1
  Terra**) and lower reasoning effort (`low` or `medium`) for routine edits,
  boilerplate, documentation tweaks, and straightforward questions.
- **Reserve frontier reasoning models** (such as **GPT-6.2 Sol** or **GPT-6.3
  Astra**) and `high` / `xhigh` reasoning effort for hard debugging,
  architectural design, security reviews, and subtle refactors.
- Use `/model` to pick both the model and its reasoning effort.  Avoid
  switching models unnecessarily mid-thread—changing models can invalidate
  the prompt cache, forcing the entire thread history to be re-processed
  uncached.

## 5. Write Specific, Scoped Prompts

Vague prompts force the agent to run many exploratory searches and read dozens
of files before it can start working.

- **Name the files, symbols, or directories** you already know are relevant
  (typing `@` lets you search for and insert a file path).
- **State constraints up front**: specify the scope, style, and verification
  step (e.g., *"Update `parse_args` in `cli.py` and run `pytest tests/test_cli.py`"*).
- **Batch related small asks** into a single message instead of sending five
  separate one-line follow-ups. Each extra turn re-sends the full thread
  context.

## 6. Keep Tool Output Small and Targeted

Large command outputs (verbose test suites, full build logs, diffs of lockfiles
or generated files) stay in your thread history and get re-sent on every
subsequent turn.

- Ask Codex to run **targeted tests** (e.g., a single test file or `-k`
  filter) while iterating, and only run the full test suite at the end.
- Prefer concise git commands (`git status -s`, `git diff --stat`) before
  pulling full diffs.
- For noisy commands, redirect output to a log file and inspect only the
  relevant errors instead of dumping thousands of lines into chat.

## 7. Plan Before Big Changes

Fixing a wrong implementation can easily cost twice as much as getting it right the first
time.

- For non-trivial features or refactors, ask for a brief step-by-step plan
  (or use Codex's plan mode, if your version has one) and confirm the
  approach before Codex starts editing files.
- For especially complex plans, ask Codex to write the plan to a file,
  and then ask another LLM, perhaps from another provider (for example,
  Claude Fable 5.2 or Gemini 4 Neon) to review the plan for gaps or
  problems, and to fix the plan before executing the implementation plan.
  Then once you are satisfied with the plan, start a new thread, perhaps
  using a cheaper model (for example, GPT-6.1 Terra) for the execution
  phase, since all of the planning has been done by heavyweight models.
  Those of you who are Senior Staff Engineers will recognize this
  pattern; once the design doc has been LGTM'ed, you hand off the
  implementation to one or more junior engineers.
- If Codex heads down the wrong path, press **Esc** to interrupt it and
  redirect early rather than letting it spend several turns digging deeper.

## 8. Use Subagents Thoughtfully

Although there are plenty of thought pieces and YouTube videos extolling
the virtues of running many parallel agents and subagents, using a large
number of subagents will burn a huge number of tokens and use up your
plan limits.  Every subagent thread maintains its own context window
and counts against your limits, and for simpler problems, using a single
focused turn might be more efficient.

An example of a good use of subagents would be delegating broad,
read-only codebase exploration to one or more research subagents.
This keeps all the intermediate search results and file reads in the
context of the subagent(s) and only returns a concise summary to your
main thread.

## 9. Trim Unused Plugins, Skills, and MCP Servers

Every enabled MCP server injects its tool definitions into the context of
every thread, and every line of `AGENTS.md` adds to your baseline token cost.

- Disable MCP servers you aren't actively using (set `enabled = false` in
  their `[mcp_servers.<name>]` table in `~/.codex/config.toml`; `/mcp` lists
  what is active), and remove plugins you don't need (`codex plugin remove`).
- Keep global and project `AGENTS.md` files concise; move rarely used
  instructions into on-demand Skills.

## 10. Monitor Your Usage with the Token Usage Plugin

The [token-usage plugin](https://github.com/tytso/codex-token-usage)
can help you build intuition for what uses up your limits or increases
your token spend.  Use `$token-usage` (or the Codex TUI status line) to
monitor your usage:

- **Context Window**: Watch how quickly context grows during a thread; treat
  60–80% as a cue to `/compact` or start a fresh thread.
- **Cache Hit Rate**: High cache hit rates mean prompt caching is working in
  your favor. Low hit rates often happen when you leave long gaps between turns
  in a large thread (letting the cache expire) or switch models mid-thread.
- **Historical Leaderboard**: Check which past threads used the most tokens to
  spot patterns (such as long uncompacted threads or heavy subagent runs).
- **5-Hour & Weekly Limits**: Check your remaining limits and reset timers
  before kicking off large multi-step tasks.

If you also use other coding harnesses, the token-usage plugin is also
available for [Antigravity](https://github.com/tytso/agy-token-usage)
and [Claude Code](https://github.com/tytso/claude-token-usage) in addition
to [Codex](https://github.com/tytso/codex-token-usage).

---

## Conclusion

I encourage every user of Large Language Models to adopt these techniques
to use AI more efficiently.  After all, tokenmaxing is **so**
April 2026.  Using fewer tokens is faster, cheaper, and will allow you
to do more with your AI subscription.

As a reminder, here is a checklist of techniques that are helpful
towards more efficient Codex usage:

- [ ] One focused topic per thread (`/new` between topics)
- [ ] Recurring repo & style notes saved in a lean `AGENTS.md` (with deeper docs linked or in Skills)
- [ ] Run `/compact` (or start fresh) before the context window gets crowded
- [ ] Pick a lighter model / lower reasoning effort for routine work
- [ ] Point to specific files and run targeted tests to avoid noisy logs
- [ ] Disable unused MCP servers and keep `AGENTS.md` lean
- [ ] Check `$token-usage` periodically to catch runaway threads early

---

## For Further Reading

- Sebastian Nilsson. [Optimizing Token Usage for AI Coding Agents in 2026](https://sebnilsson.com/blog/optimizing-token-usage-for-ai-coding-agents-in-2026). September 9, 2026.
- Stevo Perisic. [Using AI Coding Tools More Efficiently: Practical Ways to Reduce Token Costs and Expand Engineering Capability](https://www.linkedin.com/pulse/using-ai-coding-tools-more-efficiently-practical-ways-stevo-perisic-bv6fe/). June 2, 2026.
- Prasad MK. [The Swarm Tax: What Multi-Agent Handoffs and Retry Loops Actually Cost You](https://blog.stackademic.com/the-swarm-tax-what-multi-agent-handoffs-and-retry-loops-actually-cost-you-9519894b7df4). August 12, 2026.
- Subash Palvel. [Agent Handoff and Swarm Architecture: Why Multi-Agent Loops Burn 4x Tokens in Production](https://subashpalvel.medium.com/agent-handoff-and-swarm-architecture-why-multi-agent-loops-burn-4x-tokens-in-production-49700200ca4d). December 2026.
- Bala Priya C. [The Complete Guide to Multi-Agent Design Patterns](https://machinelearningmastery.com/the-complete-guide-to-multi-agent-design-patterns/). December 22, 2026.
- Jongseok Park, Jiaxiang Yu, Eric Zhou, Tony Hong, Sunga Kim, Yusuf Afifi, Ian Wong, Ion Stoica, and Alvin Cheung. [System Optimizations for Cost-Efficient Agent Harnesses](https://arxiv.org/html/2611.12122v1). November 9, 2026.

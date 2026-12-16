# Continued execution until a goal is achieved, in Claude Code

Research for the owner's question of 2026-12-16 (F-1698). Facts were read on 2026-12-16. Tags: [D] official documentation (code.claude.com/docs), [P] Anthropic publication, [C] community write-up, [I] my inference. Version numbers are as the documentation states them.

## 1. Main finding

The documentation names a fourth mechanism the brief did not list, and it fits the owner's problem most directly: `/goal` (a session-scoped Stop hook with a model evaluator) [D goal]. The documented division is:

| Need | Documented mechanism |
| - | - |
| Keep working turn after turn until a condition holds | `/goal`, or your own Stop hook [D goal] |
| Poll or re-check on a clock | `/loop` with `CronCreate`, or self-paced `/loop` with `ScheduleWakeup` [D scheduled-tasks] |
| React to an event instead of polling | Monitor tool, Channels [D scheduled-tasks, channels] |
| Survive a closed window or a closed session | Background sessions (agent view), Desktop or cloud scheduled tasks, GitHub Actions; for this project also launchd [D scheduled-tasks, agent-view] |
| Survive context loss between sessions | State on disk (progress file, task list, git), not conversation [P harness] |

No source found describes a single "goal-until-done across sessions" pattern. The pieces are documented separately; the combination below is my inference.

## 2. The three loop-like mechanisms

### 2.1 `CronCreate`, `CronList`, `CronDelete` [D scheduled-tasks, tools-reference]

- Session-scoped. `CronCreate` takes a 5-field cron expression, a prompt, and recurring or one-shot. Each task has an 8-character ID; `CronList` shows IDs, schedules, next run (v2.1.299+) and prompts; `CronDelete` cancels by ID. At most 50 tasks per session.
- Fires only while Claude Code is running and idle. A due prompt waits until the current turn ends, and runs at low priority between turns. Closing the terminal stops firing.
- No catch-up: a missed fire runs once when Claude becomes idle, not once per missed interval. A resumed session restores unexpired tasks but does not replay missed runs.
- Expiry: recurring tasks expire 30 days after creation (fire once more, then delete). Before v2.1.330 the limit was 7 days and tasks created on those versions keep it. This reconciles the brief's "7 days": it is the old limit.
- Jitter: recurring tasks run late by up to half the gap, at most 30 minutes, except `*/5 * * * *`. One-shots at :00 or :30 run up to 90 seconds early.
- `.claude/scheduled_tasks.json` holds tasks to keep across sessions when feature-flag fetching is off. `CLAUDE_CODE_DISABLE_CRON=1` disables the scheduler.
- Not documented: behaviour while the Mac sleeps. [I] A foreground session's timers cannot fire during sleep, and, by the no-catch-up rule, a missed fire runs once on wake at most. The docs state only that background sessions survive sleep [D agent-view].

### 2.2 `ScheduleWakeup` [D tools-reference, scheduled-tasks]

- Used by self-paced `/loop` (no interval given). At the end of each iteration Claude picks the next delay, 1 minute to 1 hour, and the delay and reason are printed. `stop: true` cancels the pending wakeup and ends the loop.
- The pending wakeup is listed as a one-shot task and appears in `session_crons` in Stop hook input.
- The loop expires 30 days after it starts. It can also stop if an iteration ends without scheduling the next; `CLAUDE_CODE_LOOP_KEEPALIVE` gives one extra iteration about 20 minutes later (documented only as an env var name and this effect).
- In a background session, a self-paced loop stops if the wakeup falls due while the process is not running (for example after a crash); replying to the session restarts it.
- Self-paced `/loop` is the only one of the three whose next step is decided by the model from what it saw. The documentation says Claude may use the Monitor tool instead of polling when it is available.

### 2.3 `/loop` skill [D scheduled-tasks]

- With an interval: converts to cron (`/loop 5m ...`; seconds round up to a minute; odd intervals round to a clean step). Without: self-paced. Without a prompt: the built-in maintenance prompt (continue unfinished work, tend the branch's PR, cleanup passes), or `.claude/loop.md` / `~/.claude/loop.md` (25,000 byte cap, edits apply next iteration).
- The prompt can be a skill (`/loop 20m /review-pr 1234`), but only skills Claude may invoke itself; built-in commands and `disable-model-invocation` skills arrive as plain text.
- Stopping: self-paced, Esc on an empty prompt; fixed-interval, only by asking Claude to cancel (Esc and Ctrl+C do not stop it).
- Documented comparison table: `/loop` needs an open session and a running machine, minimum interval 1 minute, restored on `--resume` with exceptions. Cloud tasks: minimum 1 hour, no local files. Desktop tasks: need the machine, not a session.

### 2.4 What none of the three provides [I, from the documented behaviour]

- No notion of a goal or a stop condition: the loop ends by time, by expiry or by the model's decision, not by a checked criterion. The checked criterion is `/goal`'s job.
- No persistence beyond the session and its resume. State lives in the transcript.
- No back-pressure on cost other than the 30-day expiry.

## 3. Mechanisms for "until a goal is met"

### 3.1 `/goal` [D goal]

- One goal per session. After every turn a small fast model reads the condition and the conversation and returns met, not yet met (reason becomes guidance), or impossible. It does not run commands or read files, so the condition must be demonstrable from the transcript. Condition up to 4,000 characters; a turn or time clause in the condition bounds it.
- Implemented as a session-scoped prompt-based Stop hook; unavailable if hooks are disabled or `allowManagedHooksOnly` is set. Evaluation tokens are billed in addition.
- Stops when met, impossible, a non-recoverable error (auth, credit exhausted, context overflow, model unavailable), or `/goal clear`. Rate-limit and usage-limit errors pause it; transient errors retry up to three times. No progress for several turns stops the loop with the goal kept.
- A running subagent or background command defers evaluation; check-ins start at 30 minutes, then back off to 1 and 2 hours; at most three idle check-ins between prompts (v2.1.246+).
- Resumes with `--continue`/`--resume` (picker needs v2.1.239+), turn count and timer reset. Works in `-p` mode, desktop and Remote Control.
- The documentation's own comparison: `/goal` and a Stop hook fire after each turn; `/loop` fires on time.

### 3.2 Stop hook [D hooks-guide]

- A command hook can return `decision: "block"` with a reason; Claude continues. Prompt hooks (single model call, may return `impossible`) and agent hooks (a subagent verifying with tools, up to 50 turns, experimental) exist. Agent hooks can verify real state, which `/goal`'s evaluator cannot.
- Loop guard: after 8 consecutive blocks with no tool call in between, Claude Code overrides the hook; scripts should check `stop_hook_active`; `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` raises the cap.
- Stop does not fire on user interrupts; API errors fire `StopFailure`.

### 3.3 Ralph loop [D plugin page; C]

- Anthropic-listed plugin `ralph-loop`: a Stop hook re-feeds the same prompt until Claude emits a completion promise string or `--max-iterations` is reached; `/cancel-ralph` stops it. Origin credited by community sources to a bash `while` loop by Geoffrey Huntley [C]. Works because files and git persist across iterations.
- Weakness (docs for the plugin and community): the completion test is a string the same model emits; an impossible task runs to the cap. `/goal` replaces the string with an independent evaluator [I].

### 3.4 Harness pattern for work across many sessions [P harness]

Anthropic's engineering post on long-running agents: a first run sets up the environment (init script, progress log, initial commit, a JSON feature list with every item failing); each later session does one feature, tests it end to end, commits, updates the progress file. JSON was chosen because models overwrite it less than Markdown; agents may change only the `passes` field. Failure modes listed: declaring victory early, leaving undocumented progress, marking features done untested. Related post: a separate evaluator agent because agents overrate their own work [P harness-design, seen in search results only, not fetched].

### 3.5 Headless and SDK [D goal, headless; partly not read]

`claude -p "/goal ..." --permission-mode auto` runs the goal loop in one process; `--output-format stream-json --verbose` shows progress. I did not read the Agent SDK pages, so I cannot state what the SDK offers beyond this. [not found]

## 4. Inter-session communication and coordination

### 4.1 Cross-session messaging [D cross-session-messaging]

- `SendMessage` and `ListAgents` (v2.1.224+, on by default on macOS and Linux), via a per-session Unix socket, never through Anthropic servers on one machine. Sessions found only if they bind an inbox socket; bare mode and containers vs. host cannot reach each other.
- Delivery: read between tool calls in an active turn; an idle session gets a new turn. Plain text only, about 1 million characters cap, burst limit, per-sender rate limit, at most 50 queued, at most 100 held.
- Sender authority: the receiving Claude is told the message is from another session; it cannot approve a prompt, commands in it do not run, the receiver's permission prompts still apply. The docs confirm that the receiver cannot rely on the sender's authority. Default inbound rule by permission mode class (`crossSessionInbound`: accept, hold, refuse); a bypass-mode receiver holds messages for approval unless the sender also bypasses.
- `notify_when_idle` on `SendMessage`: one notice when the watched local session next goes idle or exits, expires after 12 hours; only the main conversation can subscribe. This is the documented completion signal between sessions (v2.1.236+).
- The socket path and a token are exported to hooks and Bash as `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN`, so a script or hook can post into its own session; messages from a session's own verified child processes are delivered by default. Whether an external launchd job can post into another session's socket as an accepted peer is not documented [not found]; the docs say messages from a non-verified origin that assert no permission class are held by a bypass-mode receiver [D, inference for the external case].
- Known hazard: two sessions answering each other slowly can exchange thousands of messages unprompted, each counting toward usage.

### 4.2 Agent teams [D agent-teams] (experimental)

Lead plus teammates, a shared task list with pending / in progress / completed and dependencies (file-locked claiming), per-agent mailbox JSON at `~/.claude/teams/{team}/inboxes/{agent}.json`, task list at `~/.claude/tasks/{team}/` kept after the session. Hooks `TeammateIdle`, `TaskCreated`, `TaskCompleted` can exit 2 to keep a teammate working or refuse a completion: a documented quality gate. Limits: one team per session, no resume of in-process teammates, task status can lag, teammates stop after errors, lead fixed. The documentation itself advises single sessions or subagents for sequential work. A third-party reverse-engineering write-up (dev.to, "Reverse-engineering Claude Code agent teams") describes the same file layout [C].

### 4.3 Background sessions (agent view) [D agent-view] (research preview)

`claude --bg`, `/bg`, `claude agents`; a supervisor process keeps sessions running after the terminal closes; they survive machine sleep; `claude attach|logs|stop|respawn`, `claude agents --json`; state in `~/.claude/daemon/roster.json`, `jobs/<id>/state.json`, `CLAUDE_JOB_DIR` for scratch. `/loop` tasks carry over when a session is backgrounded. Dispatched sessions get their own worktree and never push to main or merge. A shutdown marks sessions active in the last 48 hours as failed; they can be resumed. Peek-and-reply is the documented human-to-session channel.

### 4.4 Channels [D channels] (research preview)

An MCP server pushes events (Telegram, Discord, iMessage, webhooks, CI) into a running session with `--channels`; two-way possible. Sender allowlist and pairing; permission relay lets an allowlisted sender approve tools; only Anthropic-allowlisted plugins unless a development flag is used; claude.ai or Console auth required. Events arrive only while the session is open. Documented as the alternative to polling.

### 4.5 Monitor tool [D tools-reference]

Runs a command (or WebSocket) in the background and feeds each output line to Claude. Fits "wait for an external condition" without a timer; documented as often more token-efficient than a polled loop. Does not survive `--resume` (monitors are not restarted).

## 5. Durable options outside the session [D scheduled-tasks, routines]

- Cloud scheduled tasks (formerly routines, research preview): schedule, API `/fire` and GitHub triggers; minimum 1 hour; fresh clone, no local files; 100 scheduled runs per hour per account and 30 per hour per task for manual/API fires.
- Desktop scheduled tasks: your machine, no open session, 1-minute minimum when Claude sets it.
- GitHub Actions `schedule` trigger.
- [Project context given in the brief] launchd survives a closed session; the docs do not cover launchd, but it is the same class as Desktop tasks (the machine must be awake).

## 6. Patterns that follow from the sources [I]

1. State outside the conversation. The goal, the checklist and the evidence live in files or a database, as in the harness post; the session is replaceable. `/goal` and loops lose their state on `/clear` and reset counters on resume.
2. Separate the doer from the judge. `/goal`'s independent evaluator, an agent Stop hook, and the harness post's evaluator agent all follow this. A self-emitted promise string (Ralph) is the weakest form.
3. Make the stop condition checkable from the transcript or from disk, and put a bound in it (turns, time, iteration cap). The documented caps (8 Stop-hook blocks, three retries, three idle check-ins, 30-day expiry) show Anthropic bounds every loop.
4. Choose the trigger by what starts the next step: previous turn end (`/goal`, Stop hook), clock (`/loop`, cron), event (Monitor, Channels, `notify_when_idle`, webhook), or an external supervisor (launchd, background session supervisor).
5. For work that must outlive the window: put the loop in a background session or an external scheduler that starts a fresh `claude -p` per iteration reading the state file; keep the session timer only as a convenience. Time-triggered session timers are the weakest of the options for unattended work (idle-only, no catch-up, dead with the window).
6. For session-to-session coordination: prefer a shared artefact (task state, files) plus `notify_when_idle` for the wake-up, over free-text messages, because the receiver cannot verify the sender and because message chat loops are a documented cost hazard.

## 7. What I could not find

- Any official or community guide that combines `/goal`, loops and cross-session messaging into a named architecture; the combination in section 6 is my inference.
- The documented behaviour of session timers during Mac sleep or lid close.
- Whether an external process (launchd job) can deliver a message that a bypass-mode session accepts without approval.
- The full tools-reference text for `ScheduleWakeup` beyond its one-line entry and the `/loop` section; no parameter schema beyond `stop`.
- The Agent SDK's own loop or scheduling facilities (pages not read).
- Quality or reliability studies of `/goal`, Ralph or agent teams beyond Anthropic's own posts and community blog posts; no independent measurements found.
- The wording of the harness-design (evaluator) post was seen only as a search result.

## 8. Sources

- [D scheduled-tasks] https://code.claude.com/docs/en/scheduled-tasks
- [D goal] https://code.claude.com/docs/en/goal
- [D tools-reference] https://code.claude.com/docs/en/tools-reference
- [D hooks-guide] https://code.claude.com/docs/en/hooks-guide
- [D cross-session-messaging] https://code.claude.com/docs/en/cross-session-messaging
- [D agent-teams] https://code.claude.com/docs/en/agent-teams
- [D agent-view] https://code.claude.com/docs/en/agent-view
- [D channels] https://code.claude.com/docs/en/channels
- [D routines] https://code.claude.com/docs/en/routines
- [D plugin page] https://claude.com/plugins/ralph-loop
- [P harness] https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents
- [P harness-design] https://www.anthropic.com/engineering/harness-design-long-running-apps
- [C] https://dev.to/nwyin/reverse-engineering-claude-code-agent-teams-architecture-and-protocol-o49 ; https://www.dreamhost.com/blog/ralph-wiggum/ ; https://betterstack.com/community/guides/ai/claude-code-loop/ (seen in search results; their claims are used only where marked [C])

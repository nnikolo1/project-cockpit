# Project task system · Problem Statement

## Objective: agent-assisted software development in a nutshell, opinionated (owner, 2026-11-24)

A pocket-size Swiss Army knife for agent-assisted software development: **in a nutshell** and **opinionated**. It combines several tools at once (continuous integration, quality gates, a queue, an agent manager, an artefact store, policy checks), each at a minimal level, as plain files and small commands, with no heavy framework; the combination is the point. Where a choice has to be made, the Cockpit makes it and says so; it does not offer every option. Every rule below has an enforcing mechanism.

Over the course of a few months the rate of code generation outran the ability of the human stake-holder to keep the project knowledge in his cognitive context window. Yet for the success of the project this is essential.

The information exchange between the agent and the human was sub-optimal which impeded both parties:

- the human found it difficult to keep track of the code-base and its alignment to the project goals;
- all too often the agent was staying idle as the human was slow in assessing the work done and assigning the next tasks.

The goal of this system is to better adjust the human-agent interaction to the inherent mismatch in data bandwidth and context window size between the two parties.

## Working Hypothesis

The working hypothesis of this project is that a better mapping of the agent-assisted software engineering project onto the traditional scaffold of a software engineering project may alleviate the issues encountered.

What are the features of the traditional software engineering project management which appears to be lacking (or not sufficiently well developed) in the agent-assisted software engineering project:

- strict separation of roles and responsibilities;
- documentation which targets human understanding.

The traditional (i.e. human-powered) software engineering project has a strict separation of roles and responsibilities:

- product manager
- project lead / manager
- team lead
- architect
- software engineers (which themselves tend to be split into a tech lead, regular engineers and junior engineers)
- DevOps engineers
- QA or test engineers

The above is a generalized description. Depending on project size some of these roles can be merged or further sub-divided into more specialized roles (e.g. backend or front-end engineers, data/database engineers, AI/ML engineers, UX designers, data scientists, etc.)

This separation is driven partially by the need for specialised expertise, but also because of the inherent human cognitive limitation - from certain project size up no single human can hold the entire project knowledge in his/her cognitive context window. The fact that AI agents can combine all these expert areas leads to the  temptation to merge them. An agent has been exposed during its pre-training (and, potentially, during the fine-tuning or RL phase) to all these specialised domains. Yet, role separation does not seem completely unnecessary - during the course of the project through trial and error it was established that a suitable SOP for ADRs is to do it in at least 2 rounds: in the first two different instances of the same AI agent come up with proposals independently of each other; in the second they critique each others solutions. This can be iterated till consensus emerges. This heuristic may not hold in all situations but illustrates that role speciation may be appropriate even for AI agents.

## Principles

More generally, the structure of the human-powered software engineering project exhibits features typical of human organisations - both the need for centralised coordination, and the need for  "checks and balances". This project management system will attempt to map onto this archetypal structure of human organisations in putting the human in the driver seat and introducing role separation between agents.

It will also try to address the mismatch in information bandwidth and context window between the humans and  agents by increasing the effort not just to capture the project knowledge in human-understandable form but also to apply information compression and aggregation so that the it can be consumed by a human quickly and efficiently. The idea is to create a "digital cockpit" which will provide a quick overview of important metrics and instruments so that the decisions can be made faster. Guided by the principle "a picture is worth thousand words" there will be increased emphasis on visualisations.

The human behind this project management system is acutely aware that there are dozens, if not hundreds, of such project management systems. Thus there will be a preference towards "buy" (or adopt) vs. "build". Yet, there is no fear in threading new ground - the super-human power of the agents drastically lowers the cost of code generation. There will be no fear in yielding this super-power judiciously. The goal is to come up with a project-management system which is light-weight, as general (and generalizable) as possible,  and leverages as much of the pre-existing tooling and infrastructure, as practical.

Scope (owner, 2026-11-24): besides viewing, the Project cockpit has an element of continuous integration and delivery and of an artefact store: it builds what its projects need (collectors, snapshots, reports, archives), checks it (the policy harness), delivers its own releases and managed files to the projects, and keeps the generated artefacts in a known place with their age and version; it stays small: plain folders and manifests before any registry.

The constitution is not aspirational (owner, 2026-11-24): every rule has an enforcing mechanism (a policy check, a gate in the Dispatcher or the merge step, or a generated artefact), and a rule without one is reported as a gap. The Cockpit is an opinionated combination of continuous integration, code quality gates, a queue and an agent manager.

Wrinkles on the path to automation are removed (owner, 2026-11-24): a step still done by hand is either automated or has an open task, and the manual-interventions log is the list.

The Cockpit UI is the owner's alone (owner, 2026-11-24): its state-changing actions (release, cancel, edit, deploy) are for the owner; agents use the hosting-service command line and the commands, never the UI.

## Local policy files: human in the loop (owner, 2026-11-25)

Local policy files are never overwritten automatically (owner, 2026-11-25): violations the compliance check finds in a project's local policy markdown files are highlighted in the Cockpit UI, and resolving them is a human-in-the-loop procedure; the check, the daily job and every agent only read these files, a fix is the owner's own act, and a Worker may at most prepare a proposed text.

## Supported platform: the owner's installed Python (owner, 2026-11-25)

Only the Python version installed on the owner's machine is supported and tested (owner, 2026-11-25, standing policy): code is developed and tested on that one version only, there is no compatibility matrix across versions or operating systems, and the documents name that version. When the installed version changes, the documents and the test setup follow it in the same change. The installer does not refuse another version: it finds the latest Python installed on the machine, uses it, and warns that it is not the tested one (today the tested version is Python 3.14) (owner, 2026-11-25).

## Blocked tasks are not assigned (owner, 2026-11-25)

A released task that is blocked by a task which is not yet merged is never assigned to a Worker (owner, 2026-11-25, constitutional amendment): a task's blockers are its relations "blocked by"; the task counts as blocked until every blocker is merged (a blocker that is open in any other state, failed or cancelled keeps it blocked until it is merged or the owner removes the relation); the Dispatcher skips blocked tasks when it chooses, and the Cockpit shows them as blocked. A blocked task may be released: release states the owner's decision, the blockers state the order.

## A pending deployment blocks every start (owner, 2026-12-02)

A deployment to production is a task of type `deployment`. It is never assigned to a Worker: the Interactive Agent works it with `ckp deploy`, and the Owner releases it; the release is the Owner's sanction, given case by case or in advance as the standing sanction below. While a deployment task is released and not yet merged or cancelled, the Dispatcher starts no new Worker in any project (the Dispatcher is shared); running Workers finish, then the deploy runs. The effect is derived, never stored as blocker relations, and ends the moment the task is merged or cancelled (owner, 2026-12-02, constitutional amendment).

**Standing sanction (owner, 2026-12-02, constitutional amendment).** The Owner sanctions in advance every deploy of a tested batch to production: the merged main branch passes the tests and the test environment, the dry run is clean, and no Worker runs. The Interactive Agent then deploys without asking and records the deploy in the deploy log. The sanction does not reach what always needs the Owner's explicit approval (DDL, configuration, the constitution, instruction files and other policy documents, "Some changes always need the Owner's approval"): a batch that contains such a change is deployed only when the approval is on its task. A deploy that does not meet these conditions needs the Owner's sanction for that deploy. The Owner can withdraw the standing sanction at any time.

## A change to the ERM includes its readers and writers (owner, 2026-12-02, constitutional amendment)

A change to the ERM is not done until the code that reads and writes the changed tables is changed too and is in production; a migration task is filed together with the tasks for its readers and writers, and none is reported complete before the whole set is live (owner, 2026-12-02).

## A table needs a business case (owner, 2026-12-02, constitutional standing rule)

A database table is introduced only if there is a business case for it (owner, 2026-12-02: "To have a table for the sake of it does not make sense").

## Questions and requests for permission are clearly marked (owner, 2026-12-02, constitutional rule; all projects at all times)

Every question to the Owner and every request for permission is clearly highlighted as such: it stands in its own line that begins with the word **Question:** or **Permission needed:**, names exactly what is asked and, where there are options, lists them. A question or a request for permission is never hidden in a statement of intent or an offer ("I'd do X unless you say otherwise", "if you want Y, say so"): what the assistant has decided it states and does; what it needs the Owner for it asks, marked. Vagueness in such a statement is a gross violation (owner, 2026-12-02).

## Unattended continuation: a goal that is not met keeps a scheduled check running (constitutional rule, owner, 2026-12-16; all projects at all times)

When the owner has set a goal that is not yet met ("don't stop until ...", a coverage or quality target), something other than the assistant's next turn must keep the work going while the owner is away. In the same turn the goal is given, the assistant sets up a recurring check that merges finished work, measures the goal, launches the next batch of work within the standing rules and ends itself when the goal is met. A durable scheduler (a launchd job, the Cockpit's scheduler) is preferred to a session-only job; a session-only job is logged as a gap with its expiry. A goal without such a check counts as a gap and is reported (owner, 2026-12-16, constitutional rule; occasion: nothing ran for six days because no agent was running and nothing started the next step).

## Bug-fix work carries a bug-fix report (constitutional policy, owner, 2026-12-16; all projects)

Bug-fix work is accompanied by a bug-fix report describing (1) the manifestation of the problem, (2) the cause identified, (3) the corrective action taken (owner, 2026-12-16). A bug-fix task is one whose work corrects a defect; its result carries the report. A fix without the report is unfinished work: the Interactive Agent does not merge it until the report exists. The report is filed in `docs/bugfix-reports/` of the respective project, one file per bug, named by date and a short slug (owner, 2026-12-16), with a README in the folder stating the template.

## The manual-interventions log is kept (constitutional rule, owner, 2026-12-17; all projects)

When a task depends on the owner doing something by hand (a reload, a click, an install, a restart, a setting to change), or when the assistant works around a gap by hand, it records that in the project's running log, `docs/manual-interventions-log.md` (created if the project has none), in the same turn: When / Who / What / Why / Status. The Status is updated when the step gets automated; rows are never deleted. The log shows how much manual priming a project really needs before it is used more widely (owner, 2026-12-17: "what you are following now shall be a generic constitutional rule"). This is the list that "Wrinkles on the path to automation are removed" (owner, 2026-11-24) refers to.

## Every turn printed on the terminal is timestamped (constitutional setting, owner, 2026-12-16; all projects)

Each turn the assistant prints on the terminal carries a timestamp (date and local time, to the minute) on its own first line (owner, 2026-12-16: "each turn printed on the terminal shall be timestamped"; "It applies to all projects"). The assistant reads the clock with a command at the start of each turn; no hook or setting is needed.

## Every turn lists all open questions and permission requests (constitutional setting, owner, 2026-12-16; all projects)

Each turn the assistant prints ends with the list of all open questions and permission requests to the owner, each in its marked form (**Question:** or **Permission needed:**), so that the owner is constantly reminded (owner, 2026-12-16: "each turn of CC shall list all the open questions and permission requests ... This shall apply to all projects"). A question or request leaves the list when the owner has answered it or it has been withdrawn, and the turn says which.

## The Interactive Agent changes settings to achieve a task's goals (owner, 2026-12-04, constitutional amendment; all projects)

The Interactive Agent is free to change any settings in order to achieve the goals of a task, unless the change requires a privilege escalation, costs, or a change of an ERM (owner, 2026-12-04). Such a change is made through the settings tool, logged with its before and after and the instruction it serves, and reported in the same turn. A change that escalates a privilege (identities, access, permissions, credentials), that spends or commits money, or that changes the ERM (the data model, DDL, migrations, deletions of data) still needs the Owner's explicit approval on the task. The constitution and the instruction files still change only on the Owner's explicit instruction. This amends "Some changes always need the Owner's approval" (2026-11-30) for configuration.

## Design stance: a tool like git, for several repositories (owner, 2026-11-25)

In every design discussion for the Project cockpit, think of it as a tool similar to git: a tool in its own right that is used as part of the tooling of other projects and must support several code repositories of the same owner at once (owner, 2026-11-25, standing rule). A design that assumes one project, or the Cockpit's own repository as the only case, is corrected before it is proposed: where data lives, what a setting applies to, what a command or an API takes, and what a view shows are all stated per project, with the single-project setup as the special case.

## Generated data stays out of git (owner, 2026-11-25)

Data that is derived or produced by processing (reports of checks, statistics, snapshots, logs, caches) belongs to the Cockpit's data folder, not to a project's git repository; a repository holds what a person decided and wrote (decisions, documents, the module map, policies). A generated file is written into a repository only when the owner has decided so for that file.

## Every UI action has a test (owner, 2026-11-25)

Every action the UI offers is covered by a test (owner, 2026-11-25): each server action and each page action has at least one test that exercises it (the happy path and the refusal), a test enumerates the actions the code defines and fails for an action no test names, and a new action ships with its tests in the same change; an action without a test is a policy violation that the policy harness reports.

## Daily reports (owner, 2026-11-25)

Every project the Cockpit serves has a daily session report (owner, 2026-11-25, constitutional policy): a dated, terse, factual log of what happened that day, in the project's report folder (default `docs/session_reports/session-report-YYYY.MM.DD.md`), opened at the start of a session, appended to at idle moments, and closed out completely when the date changes. The day's token statistics, as granular as the data allows (totals, per hour, per source, per model, per session, the Workers' proxy usage, the vendor quota readings, the age of each input), are generated by a script, never typed by hand, into the project's data folder (`daily-token-stats/YYYY-MM-DD.md`) and the report names that file; generated and processing data never goes into a project's git repository (owner, 2026-11-25), so the report holds the narrative and the pointer, not the numbers. The policy harness checks it: a day with activity and no report, or a report without its token statistics, is a violation that files a task.

Continuous integration is automatic (owner, 2026-11-24): no check, gate or report depends on a person remembering to run it; "by hand" is an oxymoron for CI.

## Amendment: the Interactive Agent merges unmerged tasks (owner, 2026-11-24)

The Interactive Agent has the authority to merge tasks in the state `unmerged`, and does so unprompted. Before merging it verifies (1) that the commit matches the task brief and (2) that it obeys all policies (tests passing included). If both hold, it merges. If no policy is violated and no test fails but the commit does not meet the brief fully, it merges and files a task meant to finish the job. If a policy is violated or a test fails, it does not merge as it is: where a quick fix is possible it fixes the defect itself and then merges, saying so in the merge message and the log; otherwise it formulates a new follow-up task whose work is to remove the existing issues (owner, 2026-11-24, constitutional amendment; amended 2026-12-02: the global rule, "if a quick fix is possible, fix it", is the right one). The Interactive Agent may delegate the merge to a background agent by supplying it with this brief; for that merge the background agent holds the privileges of the Interactive Agent, so it can merge and formulate tasks; in this way the Interactive Agent can parallelise the merging (owner, 2026-11-24). Merging is parallelised whenever conflicts can be avoided (branches that touch disjoint or cleanly combinable files go to separate merge agents at once; the others are merged in turn) (owner, 2026-11-24, standing policy). After each merge the Interactive Agent runs the test environment (`tools/test_env.py`) on the merged main branch and reports a failure at once; deploying to production needs the Owner's sanction, given in advance for a tested batch when no Worker runs (owner, 2026-11-30; standing sanction, 2026-12-02). At the start of a session the IA merges the unmerged tasks first and reports afterwards, instead of reporting finished work that is yet to be merged (owner, 2026-12-01).

Findings are released by the finder and worked by someone else (owner, 2026-11-24): A policy violation identified by the interactive agent may be filed and released by it as a task, to be worked by a background agent (a Worker); the finder itself never works the task, so the separation of powers holds. The release applies only to tasks labelled policy-finding that carry the policy sentence and the evidence, with a trail comment naming the policy (owner, 2026-11-24; amends the policy-finding rule of the same day).

Policy is code (owner, 2026-11-24): a standing policy is a check that a program can run, and a violation is like a failing test in a coding harness: it automatically triggers remediation, a task filed and released at once, which the finder does not work on itself. The checks and the remediation are an extension of the coding agent's own harness, run by the daily job for every project the Cockpit serves; the owner decides policies, the harness enforces them.

The host operating system does not dictate the architecture (owner, 2026-11-24): the system is not bent to fit one operating system or one version of it; where the current host needs workarounds, they are a cost to weigh against moving, not a requirement.

Any text or code produced follows the principle "less is more": it is included only if it is absolutely necessary or specifically asked for by the owner.

## The Definition of a Task

The "task" is the most basic entity in the project management system. It can be many types - a bug fix, a feature implementation or something else. It can consist of other tasks (and thus tasks may form trees of sub-tasks) and it could depend on other tasks. A task is about change of state - the creation, update or deletion of a file (e.g. code, documentation, configuration setting, database record). This is a (preliminary) list of its attributes:

| Field | Meaning |
|---|---|
| id, parent id | Position in the tree: project, module, work package, task, subtask. Parent is nullable. |
| title, description | What and why. |
| type | The kind of task, a value of a lookup table that can change by data: for example question, feature, bug, test, research, documentation, devops (owner, 2026-12-01). A task of type question is an open question to the owner and is never assigned to a Worker. |
| class | must-have or nice-to-have. Must-haves are on the critical path of the project. |
| deadline | Optional date. |
| priority | 1-3 (highest - lowest) |
| stage | See below |

There can be relations between tasks. It could be a "vertical" 1:n relationship ("composed of") or "horizontal" m:n relationships ("blocked by", "related to"). Example of the latter: a bug may be related to a discrete feature (which itself sis a task).

### Context management

Managing the context of the agents' sessions is part of task management (owner, 2026-11-24): what a Worker knows when it starts is as much a part of a task as its description. A Worker session is attached to its project (its working directory, its project memory and settings) and receives, besides the task, a short dated synopsis of the latest interactive session of that project, which is kept outside every repository; the synopsis and the project memory are written without secrets or personal data, are never copied into commits, and go stale visibly. What the IA learns in a session that binds later work (decisions, standing rules, open questions) is handed on this way, not left in the conversation.

## The Life Stages of a Task

Much like a human, a task begins its life as an embryo. Tasks are filed by and through the Interactive Agent (IA) only (owner, 2026-11-30): in the same step the IA analyses the task, a coding task for compatibility with the ADRs, the policies and the existing code, and records the analysis. An embryo created by the IA counts as released once 10 days have passed since its creation. An issue created elsewhere is an embryo without an analysis and cannot be released until it has one. The Owner releases a task by hand, through the page, the command line or the IA, and the IA refuses to release a task that fails the check (owner, 2026-11-30). A Worker does not create tasks: it may suggest one in its good-bye note, and the IA that mops up decides whether to file tasks from it. A released task can be assigned by the Dispatcher to a Worker, and while the Worker works on it the task is WIP. When the Worker has finished, the task is unmerged, or failed if the Worker gave up or left no usable result. Once the IA has merged its branch into the main branch, the task is merged. Only the Owner or an interactive agent can change the status of a task once it is merged or failed. A task filed by an agent because it found a file that contradicts a standing policy counts as released at once; the agent that found the contradiction does not work on that task.

## The Roles

The actors are the **Non-Deterministic Trinity** (owner, 2026-11-30): the Owner, the Interactive Agent (IA) and the Worker, none of whose behaviour is deterministic; and the Dispatcher, a deterministic procedure outside the trinity.

### The Owner

This is the human, acting via the Cockpit page or the command line.

### The Dispatcher

This is a deterministic procedure, not an AI agent. It runs on the host and assigns released tasks to Workers, following priority and taking deadlines and blockers into account. When a Worker has ended, it decides from the Worker's good-bye note whether the task is unmerged or failed. There is one Task Queue, and it serves all the owner's projects: one Dispatcher, one pool of Workers, one ranking across the projects, in which the Project cockpit, being the meta-project that provides the bedrock for all projects, is the top-priority project unless the owner says otherwise, and all the other projects are equal unless the owner says otherwise (owner, 2026-11-24, a constitutional setup; how projects are ranked against each other and which are served is decided separately). It follows that the processing data (the processing log, the Dispatcher's state, the Workers' area, the proxy and its usage file) is stored in one place for all projects, with a project field on each record, and not in one folder per project.

### The Interactive Agent (IA)

This is an AI agent working with the Owner in an interactive session. It files every task, with its analysis, and releases a task on the Owner's decision, refusing one that fails the check. It merges the Workers' results into the main branch and then sets the task to merged.

### A Worker

This is a headless AI agent that works on one task, in its own clone, as an unprivileged user in a container. Multiple Workers may be active at any given time.

## Turns end with a clear status (constitutional amendment, owner, 2026-11-25)

Every turn ends in a way that makes it abundantly clear whether the assistant is about to work on anything: either it states plainly that it is idle and waits for the owner (and for what), or it states what it is doing next and then does it. Every turn also reports the number of sub-agents currently running and any intention to launch one (owner, 2026-11-25, constitutional amendment; applies to all projects at all times).


## Labels are the owner's (standing rule, owner, 2026-11-25)

Never apply a label that the owner has not proposed himself: not a new label, not an existing one the owner did not name for that purpose (owner, 2026-11-25, standing rule; applies to all projects at all times). Occasion: the assistant had applied the label `interactive-only` on its own initiative; it was removed and can no longer be set.


## No underground scripts (standing rule, owner, 2026-11-27)

Any helper script the assistant creates ad hoc becomes part of the git repository of the project it serves: no script lives only in a temporary or scratch folder, and there are no throw-away scripts (owner, 2026-11-27, standing rule; applies to all projects at all times). Occasion: the housekeeping scripts of a merge run existed only in /tmp, could not be reviewed or tested, and one of them closed three failed tasks as merged.

**The boundary (owner, 2026-11-27; this is the one place it is written, the other instruction files carry a two-line core and point here):**

- **Read-only inspection** (grep, `gh issue view`, `wc`, listing, reading a log) may be a one-line shell command. This is the older rule of the owner's user-level instructions ("Re-usability and Reproducibility"): a genuine one-off investigative question may be done inline, a question likely to come up again becomes a small documented, argument-driven script.- **Anything that changes state** (issues, labels, comments, repository files, settings, services) **or decides something** (classifies, selects a worklist, judges "merged") is a committed, tested tool with the usual rules (tests where it decides something, the code checklist, the module map), and it runs as a dry run first. **Bulk work shows its plan to the owner before it applies**; bulk means more than 5 issues or files, or any label or state change across several tasks (owner, 2026-11-27, on the advice of a second assistant: this is the clause that would have stopped the incident that led to the rule).
- **A single inline command that changes one item** (owner, 2026-11-27, option C): allowed only if (1) no committed tool covers that action (if one exists, for example `ckp task comment`, it is used even for one item), (2) it is not bulk by the definition above, (3) the change is logged with before and after, and (4) the second time the same inline action is needed it becomes a committed, tested tool. Otherwise the previous bullet applies in full.
- **Editor-tool edits** (the editor's Edit and Write tools) are exempt, but only for files in the repository that go through the merge gate; the diff is the review.
- **Instruction files outside git** (the user-level instruction file and the assistant's memory notes) are not merge-gated, so the exemption above does not cover them: they may be edited with the editor tools, and each change is logged in the feedback log. (A small repository for them is the alternative; not decided.)
- **Live configuration outside git** (for example the queue's `dispatcher-settings.json`) changes only through a tool or the Settings page, with the before and after values logged; never by a shell substitution or an inline program.
- The boundary applies to every script and command the assistant runs, in the main session and in sub-agents; a sub-agent's brief carries it (the rule is also in the contract of every refactoring slice). A generator a sub-agent used is committed under `tools/` with tests before its branch is merged, and a branch that refers to a scratchpad or `/tmp` path is not merged; this is checked before the merge (the merge-run tool checks it when it exists).

## Some changes always need the Owner's approval (standing rule, owner, 2026-11-30)

These changes are always approved by the Owner, explicitly and on the task, before they are merged, applied or deployed: no agent, Worker or automation approves them, whatever the project:
- DDL: any change to the structure of a table (columns, constraints), a new or dropped table, and the migration code that carries it; indexes, triggers and views are decided without supervision (scope amendment, owner, 2026-11-20, which stands, owner, 2026-11-30), provided a trigger or view does not change what the data means;
- configuration that requires a privilege escalation or costs money (every other setting is the Interactive Agent's to change, see "The Interactive Agent changes settings to achieve a task's goals", owner, 2026-12-04, which amends this bullet);
- the constitution, the instruction files (`CLAUDE.md`) and the other policy documents (ADRs, owner defaults, specifications).

The Interactive Agent changes them only on the Owner's explicit instruction. How the rule is policed, and which paths count as configuration or policy, is for the policy harness and the merge checklist (a deterministic check of a diff), not for this text (owner, 2026-11-30).

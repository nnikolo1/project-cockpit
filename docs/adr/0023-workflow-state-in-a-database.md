# 0023. The Cockpit owns the workflow state in a database; the command line steers everything

Status: accepted in part (owner, 2026-11-29); the parts still open are listed at the end
Date: 2026-11-29
Modules: taskqueue, internal
Supersedes in part: [0001](0001-github-is-the-store-and-identity-provider.md) (the state and, since 2026-12-01, the content of tasks), [0003](0003-protected-attributes-are-labels.md) (workflow state)

## Context
ADR 0001 kept all state in GitHub, with labels as the workflow states. In use, labels proved a poor state machine: any combination is possible, anyone with write access can set any label, labels cannot be restricted by name, reads were silently thinned (2026-11-21), and a label swap is not atomic. The same failure (an illegal state transition nobody could refuse) came back on 2026-11-21, 2026-11-25 and 2026-11-27, each time answered by one more check on top of labels. The owner's conclusion on 2026-11-29: the Cockpit is no longer a thin client over the hosting service and an agent; it owns the processing states.

## Decision (owner, 2026-11-29)
- **The Cockpit owns the workflow state of its tasks in a database**: a task's processing state, who moved it, priority and deadline, the authority analysis, and the event history of every transition. Transitions are forward-only and checked; derivable facts (merged is a fact of git, running a fact of a process) are derived, not stored.
- **The machinery around hosting-service labels as state becomes obsolete and is removed from the codebase** (protected-label checks, the revert of unauthorised labels, label swaps, the marker comments as state), in steps, behind the task functions.
- **The Cockpit owns the whole task in the database, text and discussion included, and tasks are not hosting-service issues** (owner, 2026-12-01): a single source of truth and no synchronisation between two stores; editing a task on the hosting service is not possible because there is nothing to edit there. The hosting service holds the code, the branches, the pull requests and the release tags. The existing tasks are imported once. A read-only projection of tasks onto the hosting service is optional, can be added later, is one-way and is never read back.
- **The forward path builds on the `ckp` architecture** ([contract](../contracts/ckp-architecture.md)), adjusting it where needed.
- **The tool is steerable from the command line, and the page can do nothing the command line cannot** (design principle): every page action calls the same function as a `ckp` subcommand; a test enumerates the page's actions and fails for one with no command.
- The Task Queue stays deterministic or owner-controlled; a Worker cannot manipulate it.
- **Deploy is deterministic and done by the Interactive Agent** (owner, 2026-11-30): the IA runs the deterministic scripts (`ckp deploy`: a dry run unless applied, with a rollback), the deployment to the test environment and its tests as part of its merge step, the promotion to production only with the Owner's sanction. There is no separate deploy job. The Owner can run the same scripts through the page or the command line.
- **The management of parallel execution is out of scope** (owner, 2026-12-01): the Dispatcher honours blockers and nothing else about which tasks run together; the Interactive Agent decides what to release and with which blockers. The conflict-aware choice of ADR 0014 and 0015 is not reinstated; a `related` dependency between tasks is informational.
- **The Cockpit moves to the database and to the `ckp` code, production included** (owner, 2026-12-01), in steps: the schema, the gate, the one-time import (its plan shown to the owner before it is applied), the switch of the Dispatcher, `ckp` and the page, then the cut-over of production by a deploy. **Once the owner confirms that production has transitioned, all the old code is purged from the repository** (the shims, the label machinery, the old modules, their tests and module-map entries); nothing is purged before that confirmation.
- **The database is backed up to the owner's Google Drive** (owner, 2026-12-01); the destination is a local setting, not part of the repository. The backup joins the daily project backup (`tools/project_backup.py`, contract `docs/contracts/backup.md`) and takes a consistent copy through SQLite's own backup call, not a copy of the live file; a restore is tested before the cut-over.
- **A Worker can never write to the database** (owner, 2026-12-01): writing is for the Owner and the Interactive Agent, and for the Dispatcher, a deterministic process on the host that is not a Worker, for the moves that are its own (owner, 2026-12-01). The database file lives outside everything a Worker can see: it is never mounted into the container and a Worker has no network, so the protection does not rest on a permission alone; a test from inside the container shows it.
- **The schema version is SQLite's `PRAGMA user_version`** (owner, 2026-12-01): migrations are numbered files applied in order; the database refuses a code version older than its own. No version table and no approval table; the owner's approval of table-level DDL stays a rule of the constitution, policed by the policy harness.
- **Tasks are filed by and through the Interactive Agent only** (owner, 2026-11-30). For a coding task it checks, in the same step, compatibility with the ADRs, the policies and the existing code, and records the result as an analysis (an entity of its own, many per task). A task is released by hand, by the Owner through the page or the command line, or by the Interactive Agent; **the Interactive Agent refuses to release a task that fails the check**. Filing writes the task into the database. The analysis is a record, not a guard (owner, 2026-12-01): neither the database nor the gate refuses a release or a merge for want of one; the Interactive Agent's refusal is a rule of its behaviour.

## Consequences
- The audit trail that ADR 0001 took from the hosting service is the database's event history; it needs a backup and the owner's approval of the schema.
- A one-time import of today's tasks, with their text, comments and states, from the hosting service, as a committed and tested tool run as a dry run first.
- No comments table (owner, 2026-12-01): the old issues stay on the hosting service as a read-only record and the import copies the task, not its thread; a note on a move goes into the event, a note on an analysis into the analysis.
- The standing rule of 2026-11-20 (an open question is a hosting-service issue), the constitution's wording "a light-weight viewer over GitHub" and ADR 0001 are to be amended for the owner's approval.
- New work is written against the task functions (transitions), not against labels, so that the change of backend is local.
- Rules that existed only because labels were state (the owner-proposed-labels rule for workflow state, the 10-day embryo rule's label form) are restated as rules of the store.

## Not decided
- The database technology and how roles are enforced: leaning to SQLite behind a single-writer gate that identifies callers by operating-system user, with the transition table in the database; the alternative is a client-server database. See the memo of 2026-11-28 and the design discussion of 2026-11-29.
- Where the database lives (per environment), backup and migration, and the identity of each actor (Worker, Dispatcher, Interactive Agent, owner).
- Whether blocker relations move into the database.
- The order of the steps.

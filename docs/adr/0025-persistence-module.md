# 0025. A persistence module is the single source of truth on everything persisted

Status: accepted (owner, 2026-12-01)
Date: 2026-12-01
Modules: persistence
Amends: [0024](0024-settings-module.md) (the settings module becomes `persistence/settings`)

## Context
The Cockpit persists many kinds of data: the workflow database, the processing and usage logs, settings, state snapshots, caches, backups. They sit in several folders, paths are constants spread over several modules, and the backup tool carries its own hard-coded list of files, which made it read stale copies and miss the live files (found 2026-12-01). The inventory is in [the persistence contract](../contracts/persistence.md).

## Decision (owner, 2026-12-01)
- **A `persistence` module handles all persisted data and its backup**, with the sub-modules `persistence/database` (the workflow store and the gate), `persistence/settings` (ADR 0024), `persistence/logs` (the append-only line files: processing log, usage, quota readings, action log) and `persistence/backup`; the layout adapter (where things live, per operating system) belongs to it.
- **It is the single source of truth on any persisted data.** Everything persisted is declared in **a manifest** (name, place through the layout, format, version, writer, backup rule, whether it can be rebuilt, whether it holds a secret); the inventory of the contract is derived from it. An undeclared file in the data or configuration folders is a violation.
- **A path is obtained only through the module**: no path literal and no layout constant elsewhere. Writes go through its thin primitives (atomic write, append a line, read, mode, version key); consumers keep their own logic and the module does not know what the data means.
- **The backup job reads the manifest**, not a list of its own.
- **Raw logs are transient, the distilled facts are durable** (owner, 2026-12-01): the raw line files rotate monthly and are purged after `log_retention_days` (default 90, a setting); what must last is distilled into the database (a `job` row per Worker run, a `quota_reading` row per change of the vendor's windows), so the Token tab reads the tables and each card names its source.
- **It is checked mechanically**: a read-only persistence check (the files against the manifest, modes, version keys) and a deterministic scan of the policy harness for writes and path literals outside the module.

## Consequences
- A sequence of tasks: the manifest, the primitives, the check and the backup that reads the manifest first; then each writer (the queue and the Dispatcher state, the proxy, the quota collector, the caches, the deploy, the tools) moves onto the primitives, one task each; then the old constants and files are removed. The cut-over to the database and the migration of the settings (ADR 0023, 0024) come first.
- The module map gains `persistence` and its four sub-modules; `devops/backup` moves under it.
- The risk is a module that knows too much; the primitives stay thin for that reason.

## Not decided
- The database's place and the single location of the action log.
- Whether a job (one execution of a Worker on a task, identified by the task and a number) is defined in the manifest's contract only, or gets a table.

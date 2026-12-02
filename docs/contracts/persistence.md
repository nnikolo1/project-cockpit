# Contract: everything the Cockpit persists

Date: 2026-12-01
Modules: persistence

A proposal for the owner's review (owner, 2026-12-01: the persistence schema, with the policies, is a value add-on of the Cockpit as a wrapper around the coding assistant). It lists every kind of persisted data: what it holds, its format, who owns it (the one writer), where it lives, how its version is marked, whether it is backed up, and whether it can be rebuilt. Wording is generic: `<data>` is the data folder of an environment, `<config>` its configuration folder, `<repo>` a project's repository; the real locations come from the layout adapter and the settings (ADR 0024), never from this text.

## Rules that hold for all of it

1. **One owner per fact** (ADR 0024): a fact has one writer and one place; everything else derives from it or points to it.
2. **A format has a version.** A database carries `PRAGMA user_version` (ADR 0023); a JSON file carries a `version` key; a log line type is named and its fields documented here or in its own contract. A change of a format is a migration, never a silent change.
3. **No secret is persisted by the Cockpit** except in the token files the owner makes (mode 0600, outside git). Everywhere else a secret appears only as the path of its file (a `secret_path` setting). No persisted record holds a token.
4. **Generated data stays out of git.** Data that the Cockpit generates (logs, usage, statistics, caches) lives in `<data>`; only project data and the policies live in the repository.
5. **Raw logs rotate and are purged** (owner, 2026-12-01): monthly files, purged after `log_retention_days` (default 90, a setting); the facts that must last are distilled into the database (the `job` and `quota_reading` tables), so the Token tab reads the tables and each card names its source.
6. **A Worker never writes** to anything below except its own task folder's outbox (ADR 0023).
7. **Where it lives is resolved by the layout adapter**, so the same contract holds on macOS and on Linux.

## The inventory

| Data | Holds | Format | Single writer | Lives in | Version | Backed up | Rebuildable |
|---|---|---|---|---|---|---|---|
| Workflow database | the ERM of `docs/erm-baseline.md`, in one baseline migration (`0001_schema.sql`, version 1; owner, 2026-12-02: one baseline until the first live database exists): tasks, their state history, dependencies (each one blocker: task1 blocks task2), analyses (a record, no type); the jobs, one row per Worker run with its outcome and token counts (append-only); the quota readings (append-only); both distilled from the raw logs by `ckp usage ingest` (PC-183) until the Dispatcher writes them itself (a job's model and effort as the Dispatcher's start and end entries carry them; a run from before they did is written as an import of an old run, both null, and the plan counts each kind; PC-203); the open legacy tasks written once by `ckp task import` (PC-182): a blocker becomes a dependency row, the legacy `must`/`nice` labels and `related` links are not carried (the plan counts them per project), no request levels are carried (PC-203); the model and the effort, requested per task (`task.model`, `task.effort_level`, each nullable on its own: the policy default) and as run per job (`job.model`, `job.effort_level`; a new job needs both, only the import of old runs may leave them out), against the lookups `model` (the vendor's name with its version, and `retired`; no seed rows: the gate registers an unknown model with retired 0) and `effort_level` (Claude's API levels) | SQLite | the gate (Owner, Interactive Agent, Dispatcher) | `<data>/workflow.db` (to be settled) | `user_version` | yes, by SQLite's backup call (to be built) | no |
| Processing log | what the Dispatcher saw and did: starts, ends, refusals, run summaries, heartbeats; a start or end entry may carry the run's `model` and `effort_level` (read by `ckp usage ingest`; absent in the entries written before task 6 of the ERM baseline); an entry written before the cut-over names its task by the project's name (`<name>-<n>`), which the ingest maps to the database's id (`<short>-<n>`) by the project registry (PC-209) | JSON lines | the Dispatcher | `<data>/task-queue/processing/processing.jsonl` | line type names | yes | no |
| Dispatcher state | the Workers a firing leaves running, capacity readings | JSON | the Dispatcher | `<data>/task-queue/dispatcher-state.json` | none yet | yes | yes |
| Usage records | one record per model request: time, Worker slot, four token counts, the vendor's quota headers; `job` (`<task>/<attempt>`, null when not known), `model` (null if absent), `v` (PC-170) | JSON lines | the host proxy | `<data>/task-queue/proxy-usage.jsonl` | `v`: 1; a line without it is version 0 | yes | no |
| Quota readings | the vendor's 5-hour and 7-day readings over time | JSON lines | the quota collector | `<data>/task-queue/quota-history.jsonl` | none yet | yes | no |
| Interactive token inputs | usage derived from the assistant's transcripts and statistics cache | JSON lines | the token-input refresh | `<data>/<project>/transcript-usage.jsonl`, `stats-cache-usage.jsonl` (to move) | none yet | yes | yes, from the transcripts |
| Worker areas | per task `inbox/` (bundle, task text, synopsis) and `outbox/` (started, good-bye note, result bundle) | files | inbox: the Dispatcher; outbox: the Worker | `<data>/task-queue/area/<project>/<task>/` | none | the good-bye notes only | partly |
| Action log | every action taken from the page or the command line, every settings change with its before and after | JSON lines | the Cockpit | `<data>/<project>/actions.jsonl` (two places today; one is to be chosen, ADR 0024) | none yet | no | no |
| Settings | scalars and flat lists, per scope: global, project, environment | JSON | the settings module, on the owner's instruction | `<config>/settings.json`, `projects/<id>.json`, `environments/<name>.json` (not migrated yet) | `version` | yes, never the secrets | no |
| Token files | the model credential, the viewer's access token | text | the owner | a path named in a `secret_path` setting | none | no | no |
| Releases | the installed trees of the Cockpit, the `current` link | folders | the deploy | `<data>/releases/<project>/` | the release tag | no | yes, from the tag |
| Deploy log and lock | what was deployed and when | JSON lines, a lock file | the deploy | `<data>/deploy-log.jsonl`, `deploy.lock` | none | no | no |
| Caches | the viewer's cached reads, card metadata, code snapshots | JSON | the viewer and the collectors | `<data>/cache/`, `<data>/<project>/cardmeta/`, `codeintel/` | schema in the file name | partly | yes |
| Daily token statistics | one report per day, generated | markdown | the statistics script | `<data>/<project>/daily-token-stats/` | none | no | yes |
| Heartbeats | the monitoring service's ping addresses, the last ping times | JSON | the heartbeat command | `<config>` or `<data>` (to be settled) | none | no (the addresses are secret) | no |
| Synopsis | a dated summary of a project's latest interactive session, given to each Worker | markdown | the Interactive Agent | `<data>/task-queue/synopsis/<project>.md` | its date | no | no |
| Backups | one archive per project per day, create-only; removed after ten days by the owner's Apps Script | tar.gz | the daily backup job | the owner's Drive folder (a local setting) | `backup.json` | itself | no |
| Project data | the module map, the parity map and similar declared data | JSON | merged changes | `<repo>/docs/` | none | git | n/a |
| Policies | the constitution, ADRs, owner defaults, the specification, instruction files | markdown | merged changes, on the owner's approval | `<repo>/docs/`, `CLAUDE.md` | git | git | n/a |
| The log of turns and the daily reports | the owner's instructions, one row each, with an identifier; a dated log per day | markdown | the Interactive Agent, by a script | today in the owner's own project repository (to be made generic) | row identifiers | git | no |
| The coding assistant's own data | its transcripts, settings and memory | the vendor's | the vendor's tool | `~/.claude/` | the vendor's | the transcripts are archived and mirrored by the backup | no |

## Which source is the authority for which fact (token and quota figures)

The host proxy is itself a source: it sees every request a Worker makes (owner, 2026-12-01). Several sources describe overlapping facts; each fact has one authority, the others only cross-check it, which is what the reconcile card of the Token Usage page shows.

| Fact | Authority | Cross-checks |
|---|---|---|
| Tokens a Worker used, per request, per task and job | the proxy's usage records | the good-bye note's own count; the quota reading's change |
| Tokens of an interactive session, per message | the assistant's transcripts (derived into `transcript-usage`) | the vendor's statistics cache, which leaves out the days that have transcripts |
| The state of the vendor's 5-hour and 7-day windows, as the Workers see it | the proxy's headers on the Workers' requests | the status-line reading; they describe the same account, so a difference is a finding (owner, 2026-12-01) |
| (Units, checked 2026-12-01 on 180 paired readings) | the status line writes `used_percentage` as an integer 0 to 100 and `resets_at` as epoch seconds; the proxy's headers give `utilization` as a fraction 0 to 1 in a string and the reset as epoch seconds in a string | to compare: `used_percentage` is about `round(100 * utilization)`, and the resets are equal; the utilization agrees exactly in about three quarters of the pairs and is off by one point in most of the rest, which is rounding, so a difference of up to two points is not a finding |
| The same windows, as the interactive sessions see it | the status-line snapshot of the interactive session | the proxy's headers; the page shows both, each with its source and age (owner, 2026-12-01) |
| That a Worker was refused | the proxy (the upstream status and headers) | the Worker's own output, as a fallback |
| When a run started and ended and how it ended | the Dispatcher's processing log | the Worker's outbox |
| A day's totals, per source, per model | derived on read from the above; never stored as a second truth | the reconcile card |

## Known gaps (found 2026-12-01)

- The backup job reads `<data>/<project>/`, the old per-project folders, where the usage and quota copies are stale; the live files are in `<data>/task-queue/`. It must read the queue-owned files from the queue's data root.
- Several facts have more than one place: the project list (the queue settings, the registry file, an old projects file, the new `project` table), two copies of the action log, stale per-project copies from the 26 November move of the queue data.
- The log of turns, the daily report tool and the status line live in the owner's private files and are not yet part of the repository.
- No file has a version key yet, except the database (to come with the settings module and the formats' contracts).

# ERM baseline: for the owner's review (draft, 2026-12-02)

Status: **a proposal for review.** Nothing in the code or the migrations changes until the Owner approves this document. It replaces the piecemeal changes of 2026-12-02. The log rows (F-nnnn) are in the owner's feedback log.

Rule applied (constitution, "A table needs a business case"): each table says who reads it.

## A. Decided by the Owner (the words are in the log)

| Element | What was decided | Source |
|---|---|---|
| `project` | `id` is the abbreviation (PC, JC), the primary key; `name`, `repo` | F-1197, F-1200 |
| `task.task_id` | the project abbreviation, a dash and an auto-incrementing number; `project_id` is a foreign key | F-1200, F-1239 |
| `task.parent_id` | nullable foreign key to `task` | ERM v8 (F-1240) |
| `task.title`, `task.description` | separate columns | ERM v8 |
| `task.type` | foreign key to the lookup `task_type`; `question` is never assigned to a Worker | F-1233, F-1235 |
| `task.class` | must or nice | ERM v8 (in question, see C) |
| `task.module` | text, no foreign key ("module is hard to define") | ERM v8 |
| `task.priority`, `task.deadline` | priority 1 to 3; a deadline | ERM v8 |
| `task_dependency` | `blocks` and `related` between two tasks (`related` in question, see C) | ERM v8 |
| `state` | a lookup: embryo, released, wip, unmerged, merged, failed, cancelled | F-1200 |
| `actor` | a lookup: owner, interactive, worker; a null actor on a transition is the Dispatcher | F-1200 and the decision on `event.actor` |
| `transition` | `id`, `from_state`, `to_state`, `actor` (nullable) | ERM v8 |
| `event` | `id`, `at`, `task_id`, `transition_id` (null: the creation event), `detail`; the state is derived from the events; no `created_at` | ERM v8 |
| `analysis` | a record linked to the task, not a guard | F-1197, F-1200 |
| `job` | one row per Worker run: `job_id` (task, slash, attempt), `task_id`, `attempt`, `worker`, `model`, `started_at`, `ended_at`, `outcome`, `requests`, the four token counts, `detail` | F-1300 |
| `quota_reading` | `id`, `at`, `source`, `window`, `percent`, `resets_at` | F-1302 |
| `task_type` rows | `question` and `deployment` | F-1235, F-1377 |
| levels | the model and the effort are recorded for the task (the request) and for the job (what ran); lookups, not CHECK constraints; the effort levels are those of Claude's API; the model names are the vendor's, not aliases; the table is called `model` and has "the full supported matrix" | F-1515 to F-1531, F-1546, F-1548 |
| the policy table | the default model and effort per task type is part of the settings; effort is `xhigh` for all types for now | F-1525, F-1526 |
| the model versions | recorded; the model lookup is refreshed on demand; **the version is part of the model's name** (the owner's example: `opus_5`), so what `model` stores is the vendor's name for it with its version, exactly the string the Worker's `--model` takes; there is no separate version column | F-1530, F-1531, F-1549 |
| no `analysis_type` | no decision or state depends on the type of an analysis | F-1544 |

## B. Mine, not decided by the Owner

| Element | What it is | Why it is there |
|---|---|---|
| `task.text_hash` | a hash of title and description | the gate marks an analysis stale when the text changed (the constitution's "stale") |
| `task.module` as a plain text | (decided, see A) | |
| `analysis.ref`, `analysis.detail`, `event.detail` | free text | the reference to the owner's instruction, and the explanation of a change |
| the other `task_type` rows | feature, bug, test, research, documentation, devops | the legacy type labels (feature, bug, doc, devops in both repositories; research and test in one); "doc" is spelled "documentation" |
| the migration chain | 0001 to 0005 | no database exists yet: one baseline migration is the alternative |

## C. Open (each needs one answer from the Owner)

1. **`task.class`** (must or nice): nothing but the gate reads it. Keep, with a named reader, or drop?
2. **`task_dependency.type = related`**: nothing reads it. Keep, with a named reader, or drop?
3. **The shape of the model table** (the owner: the table is simply `model`, with "the full supported matrix", vendor names, no aliases). It lists which effort levels each vendor model supports. An illustration, not real data: *Opus 4.7: low, medium, high, xhigh, max; Opus 4.6: low, medium, high* (an older model lacks `xhigh`). Two ways to hold it:
   1. **one table `model(name, effort, retired)`**, one row per supported pair, primary key (name, effort); `task` and `job` have columns `model` and `effort` with a composite foreign key to it (a task's request is both or neither; a job's are both); there is no separate `effort_level` lookup; or
   2. **two lookups `model(name, retired)` and `effort(name)` plus a table `model_effort(model, effort)`** for the supported pairs; `task` and `job` have `model` and `effort` as separate foreign keys, and the gate checks that the pair is in `model_effort`; a request may then name an effort alone.
4. **`task_type` rows**: the set as above, `doc` or `documentation`, and whether a `decision` type is needed.
5. **The migration**: keep the chain 0001 to 0005 or replace it with one baseline migration until the first live database exists.

## D. What changes in the code once this is approved

Per the constitution ("A change to the ERM includes its readers and writers"): the gate (`ckp/core/workflow.py`), the usage ingest and the import, the Dispatcher's database source, the `ckp task` commands, the page's adapter, the persistence contract. They change together in one set of tasks, filed together, and nothing is reported complete before the whole set is live.

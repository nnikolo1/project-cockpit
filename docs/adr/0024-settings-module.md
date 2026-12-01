# 0024. One settings module handles all the settings

Status: accepted in part (owner, 2026-12-01); the parts still open are listed at the end
Date: 2026-12-01
Modules: settings (the module of the module map to be created), devops/deployment

## Context
Anything the Cockpit persists outside the database is a setting, a record of where things are, or a secret. Today these sit in four folders, some facts live in several places (the project list in the queue settings, the registry file and an old projects file), validation is hand-coded per group of settings, and nothing offers one way to change them from both the command line and the page.

## Decision (owner, 2026-12-01)
- **All settings are handled by one module**: no new ad hoc configuration file, and the existing ones move into it.
- **The settings are defined once, as data, independent of the platform**: key, group, type, default, bounds, scope, label and description. Validation, the `ckp settings` command and the Settings page form are derived from that definition; the page can do nothing the command line cannot. Locations come from a layout adapter, and the files of the operating system (launchd, systemd) are generated from the settings, never edited.
- **One owner per fact** (DRY): a fact held in two places is removed from one. A project's identity belongs to the database; per-machine facts (folders, ports, the Drive folder) are settings of the project or the environment; secrets are only ever a path in a setting, never a value.
- **A change is made by the owner, or by the Interactive Agent on the owner's instruction, never by a Worker**, and is logged with its before and after values.

- **The settings are held in several files, one per scope**: one global file, one file per project and one file per environment (owner, 2026-12-01); the single-project, single-environment installation is the special case.

- **The change log is the Cockpit's existing action log** (`actions.jsonl`; owner, 2026-12-01): one audit trail of changes outside the database, with the before and after values of every settings change.

- **A setting is a scalar or a flat list of scalars, never an object** (owner, 2026-12-01): the queue's list of project objects goes away, since the projects are in the database and the settings refer to them by id.

- **The file format is JSON, as now** (owner, 2026-12-01).

- **A change made by the Interactive Agent is marked `by: interactive, on instruction` and carries a reference to the owner's instruction** (owner, 2026-12-01): the identifier of the turn in the assistant's feedback log (an F-number, written before the change is made, so that it can be quoted); the Cockpit stores only that identifier, never the content.

- **The choice to use a module map is a setting; the content of the map (`docs/cockpit-modules.json`) is project data** (owner, 2026-12-01), as are the other data files of the repository such as the parity map.
- **The migration of the existing files is a one-time tool whose plan is shown to the owner before it is applied; it is to be done as soon as possible** (owner, 2026-12-01), so that the scattered settings are mopped up.

## Not decided
- The single location of the action log (it exists today in two per-project data folders).
- The removal of the stale copies (a plan of 11 items has been shown to the owner and awaits the owner's word).
- The name and place of the module in the module map (proposed: `settings`, top-level).
- The border towards other tools: their settings (the coding assistant's, the hosting service's) are proposed to be checked against what the documents expect, not managed.

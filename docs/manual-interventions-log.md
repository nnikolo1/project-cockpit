# Manual interventions log

| When | Who | What | Why | Status |
|---|---|---|---|---|
| 2026-12-04 | assistant (owner's instruction F-1627) | Installed and loaded the daily backup job with `ckp jobs apply backup --apply` (03:30, target the local backups folder, not Drive) and started it once; before that took one local backup by hand with tools/project_backup.py and a converted copy of the projects file | the deploy gate held the deploy: both backups were over 26 h old and no backup job existed | Job automated; the Drive target is not set (the Drive folder and the Apps Script retention are the open item) |
| 2026-12-04 | assistant (owner's yes to the folder suggestion) | Re-applied the backup job with `ckp jobs apply backup --apply`: target `My Drive/Claude/project-cockpit-backups` (created), started once | the backups go to Drive as designed | Done; the Apps Script retention (tools/drive_retention.gs) is not installed in Drive yet |

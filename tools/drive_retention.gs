/**
 * Retention of the daily Cockpit backups in Google Drive (PC-62; owner, 2026-12-01: "Backups older than 10 days are removed from GDrive").
 * The owner installs it by hand in Apps Script (script.google.com, a new project under the owner's own account), runs installDailyTrigger()
 * once and logs that in the manual-interventions log. It holds no secret: Drive access is the owner's own grant at installation.
 *
 * In every sub-folder of the Drive folder `project_cockpits` (one per project) it moves to the bin each backup archive whose date in the
 * name is more than MAX_AGE_DAYS days before today, except the newest MIN_KEEP archives of the folder, so that a paused backup cannot
 * empty it (set MIN_KEEP to 0 when installing to drop that guard). Only archives named like the backup job's
 * (<project>-YYYY-MM-DD[-n].tar.gz) are looked at; every other file is left alone.
 */
const ROOT_NAME = 'project_cockpits';
const MAX_AGE_DAYS = 10;
const MIN_KEEP = 3;
const ARCHIVE = /^.+-(\d{4}-\d{2}-\d{2})(?:-(\d+))?\.tar\.gz$/;
const DAY_MS = 24 * 3600 * 1000;

/**
 * Pure: the files to move to the bin. `files`: [{name, created (ms)}, ...] of one folder (other fields are passed through); `today`:
 * 'YYYY-MM-DD'. An archive is old when today minus the date in its name is more than maxAgeDays days; the newest minKeep archives
 * (by the date in the name, then the suffix, then the creation time) are never selected; a file not named like an archive never is.
 */
function selectForBin(files, today, maxAgeDays = MAX_AGE_DAYS, minKeep = MIN_KEEP) {
  const t = Date.parse(today + 'T00:00:00Z');
  const archives = [];
  files.forEach(f => {
    const m = ARCHIVE.exec(f.name);
    const day = m ? Date.parse(m[1] + 'T00:00:00Z') : NaN;
    if (!isNaN(day)) archives.push({ f: f, day: day, n: Number(m[2] || 1), created: f.created || 0 });
  });
  archives.sort((a, b) => b.day - a.day || b.n - a.n || b.created - a.created);
  return archives.slice(Math.max(0, minKeep)).filter(x => (t - x.day) / DAY_MS > maxAgeDays).map(x => x.f);
}

function removeOldBackups() {
  const today = Utilities.formatDate(new Date(), 'UTC', 'yyyy-MM-dd');
  const roots = DriveApp.getFoldersByName(ROOT_NAME);
  while (roots.hasNext()) {
    const subs = roots.next().getFolders();
    while (subs.hasNext()) pruneFolder_(subs.next(), today);
  }
}

function pruneFolder_(folder, today) {
  const files = [];
  const it = folder.getFiles();
  while (it.hasNext()) {
    const f = it.next();
    files.push({ name: f.getName(), created: f.getDateCreated().getTime(), file: f });
  }
  selectForBin(files, today).forEach(x => {
    console.log('%s: moving %s to the bin (older than %d days)', folder.getName(), x.name, MAX_AGE_DAYS);
    x.file.setTrashed(true);
  });
}

/** Run once by hand: a daily trigger for removeOldBackups (a second run would add a second trigger, so it removes earlier ones first). */
function installDailyTrigger() {
  ScriptApp.getProjectTriggers().filter(t => ['removeOldBackups', 'keepNewestBackups'].indexOf(t.getHandlerFunction()) >= 0)
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('removeOldBackups').timeBased().everyDays(1).atHour(6).create();
}

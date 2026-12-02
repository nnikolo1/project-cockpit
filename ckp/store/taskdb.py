"""The workflow-state database (ADR 0023, PC-162): open a SQLite file, apply the missing migrations, refuse a newer one.

The schema version is SQLite's `PRAGMA user_version`; migration file N (migrations/NNNN_name.sql) sets it to N. The code
expects VERSION: one baseline migration, 0001_schema.sql, holds the whole ERM until the first live database exists (owner,
2026-12-02). Foreign keys are on for every connection opened here. The location of the database is the caller's (a parameter)."""
import logging
import pathlib
import re
import sqlite3

log = logging.getLogger(__name__)

MIGRATIONS = pathlib.Path(__file__).with_name("migrations")
VERSION = 1   # the schema version this code reads and writes (docs/erm-baseline.md)


class TooNew(Exception):
    """The database's schema version is newer than the code knows."""


def migrations(folder=MIGRATIONS):
    """-> [(N, path)] in order; the numbers must run 1..n without a gap."""
    found = sorted((int(m.group(1)), p) for p in pathlib.Path(folder).glob("*.sql") if (m := re.match(r"(\d+)_", p.name)))
    if [n for n, _ in found] != list(range(1, len(found) + 1)):
        raise ValueError(f"migrations must be numbered 1..n without a gap: {[p.name for _, p in found]}")
    return found


def version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def open_db(path, folder=MIGRATIONS):
    """Open the database at `path` (created when missing), apply the missing migrations, each in one transaction, and
    return the connection (foreign keys on, autocommit). Raises TooNew for a database newer than the code."""
    steps = migrations(folder)
    if folder == MIGRATIONS and len(steps) != VERSION:
        raise ValueError(f"the code expects schema version {VERSION}, the migrations reach {len(steps)}")
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        for n, file in steps:
            conn.execute("BEGIN IMMEDIATE")  # re-read under the write lock: another opener may have migrated meanwhile
            try:
                have = version(conn)
                if have > len(steps):
                    raise TooNew(f"{path}: schema version {have} is newer than the code's {len(steps)}")
                if have >= n:
                    conn.execute("ROLLBACK")
                    continue
                log.info("%s: applying migration %s", path, file.name)
                for stmt in _statements(file.read_text()):
                    conn.execute(stmt)
                if version(conn) != n:
                    raise ValueError(f"{file.name} must set PRAGMA user_version = {n}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if version(conn) > len(steps):
            raise TooNew(f"{path}: schema version {version(conn)} is newer than the code's {len(steps)}")
        return conn
    except BaseException:
        conn.close()
        raise


def _statements(sql):
    """Split a script into complete statements (sqlite3.complete_statement), so that it runs inside our transaction;
    executescript would commit first."""
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip() and not all(l.strip().startswith("--") or not l.strip() for l in buf.splitlines()):
        raise ValueError(f"incomplete SQL statement at the end of a migration: {buf.strip()[:60]}")
    return out

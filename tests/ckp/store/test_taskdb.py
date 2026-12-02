"""Tests of ckp/store/taskdb.py and its one baseline migration: the whole workflow-state schema (docs/erm-baseline.md, ADR 0023)."""
import sqlite3

import pytest

from ckp.store import taskdb


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    yield conn
    conn.close()


def add_task(conn, task_id="PC-1", **kw):
    row = dict(task_id=task_id, project_id="PC", parent_id=None, title="t", description="d", type="feature",
               module=None, priority=2, deadline=None, text_hash="h", model=None, effort_level=None)
    row.update(kw)
    conn.execute(f"INSERT INTO task ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def tid(conn, frm, to, actor="owner"):
    return conn.execute("SELECT id FROM transition WHERE from_state=? AND to_state=? AND actor IS ?", (frm, to, actor)).fetchone()[0]


def event(conn, transition_id=None, task_id="PC-1", at="2026-12-01T10:00:00Z"):
    conn.execute("INSERT INTO event (at, task_id, transition_id, detail) VALUES (?,?,?,'')", (at, task_id, transition_id))


def state(conn, task_id="PC-1"):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (task_id,)).fetchone()[0]


# --- migration and version

def test_applies_to_an_empty_file_and_sets_the_version(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    assert taskdb.version(conn) == len(taskdb.migrations()) == taskdb.VERSION == 1
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_one_baseline_migration():
    assert [p.name for _, p in taskdb.migrations()] == ["0001_schema.sql"]


def test_the_code_refuses_migrations_that_do_not_reach_its_version(tmp_path, monkeypatch):
    monkeypatch.setattr(taskdb, "VERSION", 2)
    with pytest.raises(ValueError, match="expects schema version 2"):
        taskdb.open_db(tmp_path / "w.db")
    assert not (tmp_path / "w.db").exists()


def test_applying_again_does_nothing(tmp_path):
    taskdb.open_db(tmp_path / "w.db").close()
    conn = taskdb.open_db(tmp_path / "w.db")  # a second run of migration 1 would fail on CREATE TABLE
    assert taskdb.version(conn) == 1
    assert conn.execute("SELECT count(*) FROM state").fetchone()[0] == 7


def test_a_newer_database_is_refused(tmp_path):
    taskdb.open_db(tmp_path / "w.db").close()
    raw = sqlite3.connect(tmp_path / "w.db")
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(taskdb.TooNew):
        taskdb.open_db(tmp_path / "w.db")


def test_migrations_apply_in_order_and_a_gap_is_refused(tmp_path):
    folder = tmp_path / "m"
    folder.mkdir()
    (folder / "0001_a.sql").write_text("CREATE TABLE a (x);\nPRAGMA user_version = 1;\n")
    (folder / "0002_b.sql").write_text("CREATE TABLE b (y REFERENCES a(x));\nPRAGMA user_version = 2;\n")
    conn = taskdb.open_db(tmp_path / "x.db", folder)
    assert taskdb.version(conn) == 2
    conn.close()
    (folder / "0004_d.sql").write_text("PRAGMA user_version = 4;\n")
    with pytest.raises(ValueError):
        taskdb.open_db(tmp_path / "x.db", folder)


def test_a_failing_migration_leaves_no_trace(tmp_path):
    folder = tmp_path / "m"
    folder.mkdir()
    (folder / "0001_a.sql").write_text("CREATE TABLE a (x);\nINSERT INTO nowhere VALUES (1);\nPRAGMA user_version = 1;\n")
    with pytest.raises(sqlite3.OperationalError):
        taskdb.open_db(tmp_path / "x.db", folder)
    raw = sqlite3.connect(tmp_path / "x.db")
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
    assert raw.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


# --- schema shape: the tables and their columns, the only trigger, the only indexes and the only view

ERM = {
    "state": ["name"], "actor": ["name"], "task_type": ["name"], "effort_level": ["name"], "model": ["name", "retired"],
    "project": ["id", "name", "repo"], "transition": ["id", "from_state", "to_state", "actor"],
    "task": ["task_id", "project_id", "parent_id", "title", "description", "type", "module", "priority", "deadline", "text_hash",
             "model", "effort_level"],
    "task_dependency": ["task1_id", "task2_id"], "event": ["id", "at", "task_id", "transition_id", "detail"],
    "analysis": ["id", "at", "task_id", "actor", "result", "ref", "detail"],
    "job": ["job_id", "task_id", "attempt", "worker", "model", "started_at", "ended_at", "outcome", "requests", "input_tokens",
            "output_tokens", "cache_creation_tokens", "cache_read_tokens", "detail", "effort_level"],
    "quota_reading": ["id", "at", "source", "window", "percent", "resets_at"],
}


def test_the_tables_and_columns_are_the_erm(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    assert tables == set(ERM)
    for t, cols in ERM.items():
        assert [r[1] for r in db.execute(f"PRAGMA table_info({t})")] == cols, t


def test_the_removed_elements_are_gone(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not tables & {"analysis_type", "model_level"}
    cols = {(t, r[1]) for t in ERM for r in db.execute(f"PRAGMA table_info({t})")}
    assert not cols & {("analysis", "type"), ("task", "class"), ("task_dependency", "type"), ("model", "level"),
                       ("model", "family"), ("task", "model_level"), ("job", "model_level")}


def test_one_trigger_three_indexes_one_view(db):
    objs = db.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'index', 'view') AND sql IS NOT NULL").fetchall()
    assert sorted(objs) == [("index", "event_one_creation"), ("index", "job_task"), ("index", "quota_reading_source_window_at"), ("trigger", "event_guard"), ("view", "task_state")]


# --- seed rows

def test_seed_rows(db):
    names = lambda t: {r[0] for r in db.execute(f"SELECT name FROM {t}")}
    assert names("state") == {"embryo", "released", "wip", "unmerged", "merged", "failed", "cancelled"}
    assert names("actor") == {"owner", "interactive", "worker"}
    assert names("task_type") == {"question", "feature", "bug", "test", "research", "documentation", "devops", "deployment"}
    assert [r[0] for r in db.execute("SELECT name FROM effort_level ORDER BY rowid")] == ["low", "medium", "high", "xhigh", "max"]
    assert db.execute("SELECT count(*) FROM model").fetchone()[0] == 0   # the gate registers a model on first use
    moves = {("embryo", "released"), ("embryo", "cancelled"), ("released", "cancelled"), ("wip", "cancelled"),
             ("unmerged", "cancelled"), ("unmerged", "merged"), ("failed", "released")}
    rows = set(db.execute("SELECT from_state, to_state, actor FROM transition"))
    expected = {(f, t, a) for a in ("owner", "interactive") for f, t in moves}
    expected |= {("embryo", "released", None), ("released", "wip", None), ("wip", "unmerged", None), ("wip", "failed", None)}
    assert rows == expected and db.execute("SELECT count(*) FROM transition").fetchone()[0] == len(expected)


# --- foreign keys and checks

@pytest.mark.parametrize("kw", [dict(project_id="XX", task_id="XX-1"), dict(type="nonsense"), dict(parent_id="PC-99"),
                                dict(model="claude-unknown-1"), dict(effort_level="huge")])
def test_foreign_keys_are_enforced(db, kw):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        add_task(db, **kw)


def test_the_request_is_nullable_on_its_own_and_takes_lookup_rows(db):
    db.execute("INSERT INTO model (name) VALUES ('claude-opus-5-5')")
    add_task(db, "PC-1", model="claude-opus-5-5")
    add_task(db, "PC-2", effort_level="xhigh")
    add_task(db, "PC-3", model="claude-opus-5-5", effort_level="max")
    assert db.execute("SELECT model, effort_level FROM task ORDER BY task_id").fetchall() == [
        ("claude-opus-5-5", None), (None, "xhigh"), ("claude-opus-5-5", "max")]


def test_model_rows_and_the_retired_flag(db):
    db.execute("INSERT INTO model (name) VALUES ('claude-opus-5-5')")
    assert db.execute("SELECT retired FROM model").fetchone() == (0,)
    db.execute("INSERT INTO model (name, retired) VALUES ('claude-haiku-4-5', 1)")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("INSERT INTO model (name, retired) VALUES ('claude-x-1', 2)")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO model (name) VALUES ('claude-opus-5-5')")


def test_foreign_keys_of_event_transition_and_analysis(db):
    add_task(db)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO transition (from_state, to_state, actor) VALUES ('embryo', 'limbo', NULL)")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO analysis (at, task_id, actor, result, ref, detail) VALUES ('t', 'PC-1', 'astrologer', 'ok', '', '')")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO analysis (at, task_id, actor, result, ref, detail) VALUES ('t', 'PC-9', 'owner', 'ok', '', '')")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        event(db, task_id="PC-77")


def test_module_has_no_foreign_key(db):
    add_task(db, module="anything/at/all")


@pytest.mark.parametrize("kw", [dict(priority=0), dict(priority=4), dict(task_id="PX-1"), dict(task_id="PC1")])
def test_task_checks_refuse_bad_values(db, kw):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        add_task(db, **kw)


def test_dependency_checks(db):
    add_task(db, "PC-1")
    add_task(db, "PC-2")
    db.execute("INSERT INTO task_dependency VALUES ('PC-1', 'PC-2')")
    db.execute("INSERT INTO task_dependency VALUES ('PC-2', 'PC-1')")   # a cycle is the gate's refusal, not the schema's
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("INSERT INTO task_dependency VALUES ('PC-1', 'PC-1')")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO task_dependency VALUES ('PC-1', 'PC-2')")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO task_dependency VALUES ('PC-1', 'PC-9')")


# --- the index and the trigger

def test_index_refuses_a_second_creation_event(db):
    """The index is the second line behind the trigger: shown by dropping the trigger in this test's database."""
    add_task(db)
    event(db)
    db.execute("DROP TRIGGER event_guard")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        event(db)


def test_trigger_refuses_a_second_creation_event(db):
    add_task(db)
    event(db)
    with pytest.raises(sqlite3.IntegrityError, match="creation event"):
        event(db)


def test_trigger_refuses_an_event_before_the_creation(db):
    add_task(db)
    with pytest.raises(sqlite3.IntegrityError, match="no creation event"):
        event(db, tid(db, "embryo", "released"))


def test_trigger_refuses_a_move_from_another_state(db):
    add_task(db)
    event(db)
    with pytest.raises(sqlite3.IntegrityError, match="current state"):
        event(db, tid(db, "unmerged", "merged"))
    event(db, tid(db, "embryo", "released"))
    with pytest.raises(sqlite3.IntegrityError, match="current state"):
        event(db, tid(db, "embryo", "released"))


def test_legal_chain_and_derived_state_and_age(db):
    add_task(db)
    assert state(db) == "embryo"  # no event at all
    event(db, at="2026-12-01T08:00:00Z")
    assert state(db) == "embryo"  # only the creation
    chain = [tid(db, "embryo", "released", "interactive"), tid(db, "released", "wip", None),
             tid(db, "wip", "unmerged", None), tid(db, "unmerged", "merged", "interactive")]
    for i, t in enumerate(chain):
        event(db, t, at=f"2026-12-0{i + 2}T08:00:00Z")
    assert state(db) == "merged"
    assert db.execute("SELECT first_event_at FROM task_state WHERE task_id='PC-1'").fetchone()[0] == "2026-12-01T08:00:00Z"


def test_null_actor_transition_works(db):
    add_task(db)
    event(db)
    event(db, tid(db, "embryo", "released", None))  # the Dispatcher's 10-day rule
    event(db, tid(db, "released", "wip", None))
    event(db, tid(db, "wip", "failed", None))
    assert state(db) == "failed"
    event(db, tid(db, "failed", "released", "owner"))
    assert state(db) == "released"


def test_states_are_per_task(db):
    add_task(db, "PC-1")
    add_task(db, "PC-2")
    event(db, task_id="PC-1")
    event(db, task_id="PC-2")
    event(db, tid(db, "embryo", "cancelled"), task_id="PC-1")
    assert (state(db, "PC-1"), state(db, "PC-2")) == ("cancelled", "embryo")

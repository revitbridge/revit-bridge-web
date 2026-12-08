import contextlib
import sqlite3

from backend.log_store import InteractionLogStore


OLD_SCHEMA = """
    CREATE TABLE IF NOT EXISTS interaction_logs (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp        TEXT NOT NULL,
        module           TEXT NOT NULL,
        session_id       TEXT,
        client_ip        TEXT,
        user_agent       TEXT,
        user_input       TEXT,
        assistant_output TEXT,
        model            TEXT,
        duration_ms      INTEGER,
        status           TEXT DEFAULT 'ok'
    );
    CREATE INDEX IF NOT EXISTS idx_logs_ts ON interaction_logs(timestamp);
    CREATE INDEX IF NOT EXISTS idx_logs_module ON interaction_logs(module);
    CREATE INDEX IF NOT EXISTS idx_logs_ip ON interaction_logs(client_ip);
"""


def test_the_calls_table_is_added_to_an_existing_database(tmp_path):
    path = tmp_path / "logs.db"
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(OLD_SCHEMA)
        conn.execute("INSERT INTO interaction_logs (timestamp, module, user_input, assistant_output, model) "
                     "VALUES ('2099-01-01 00:00:00', 'chat', 'old question', 'old answer', 'm')")
    store = InteractionLogStore(path)
    assert store.query()["items"][0]["user_input"] == "old question"           # untouched
    store.record_call(session_id="s", turn=1, round=1, role="planner", model="m",
                      usage={"input": 5, "output": None, "cache_read": None, "cache_write": None}, ms=3)
    assert store.calls_of_session("s")[0]["input"] == 5 and store.calls_of_session("s")[0]["output"] is None
    InteractionLogStore(path)                                                   # a second start changes nothing
    assert len(store.calls_of_session("s")) == 1


def test_plan_and_step_ids_follow_model_calls_without_splitting_run_totals(tmp_path):
    store = InteractionLogStore(tmp_path / "usage.sqlite")
    args = dict(session_id="s", turn=1, role="planner", model="m", usage={"input": 5}, ms=10, run_label="job")
    store.record_call(**args, round=1)
    store.record_call(**args, round=2, plan_id="p", step_id="wall")
    assert (store.runs()[0]["plan_id"], store.runs()[0]["step_id"]) == ("p", "wall")
    store.record_call(**args, round=3, plan_id="p", step_id="window")
    row, = store.runs()
    assert (row["calls"], row["input"], row["plan_id"], row["step_id"]) == (3, 15, "p", None)
    assert [(r["plan_id"], r["step_id"]) for r in store.calls_of_session("s")] == [
        (None, None), ("p", "wall"), ("p", "window")]
    store.record_call(**args, round=4, plan_id="another", step_id="window")
    assert store.runs()[0]["plan_id"] is None


def test_old_calls_age_out_with_the_logs(tmp_path):
    store = InteractionLogStore(tmp_path / "logs.db")
    with contextlib.closing(sqlite3.connect(tmp_path / "logs.db")) as conn, conn:
        conn.execute("INSERT INTO llm_calls (created_at, session_id, turn, round, role, ms) "
                     "VALUES ('2000-01-01 00:00:00', 'old', 1, 1, 'planner', 1)")
    store.record_call(session_id="new", turn=1, round=1, role="planner", model="m", usage={}, ms=1)
    InteractionLogStore(tmp_path / "logs.db")                                   # startup purge
    assert store.calls_of_session("old") == [] and len(store.calls_of_session("new")) == 1


# -- the prompt prefix -------------------------------------------------------------------

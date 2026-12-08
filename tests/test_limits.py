import contextlib
import time

from backend import log_store as log_store_module


def test_old_logs_are_purged_while_the_host_runs(tmp_path, monkeypatch):
    store = log_store_module.InteractionLogStore(tmp_path / "logs.db")
    with contextlib.closing(store._conn()) as conn, conn:
        conn.execute("INSERT INTO interaction_logs (timestamp, module) VALUES (?, ?)",
                     ("2000-01-01 00:00:00", "chat"))
    store.log(module="chat", user_input="today")
    assert store.query()["total"] == 2                      # the next purge is not due yet

    later = time.monotonic() + log_store_module.PURGE_INTERVAL_SECONDS + 1
    monkeypatch.setattr(log_store_module.time, "monotonic", lambda: later)
    store.log(module="chat", user_input="a day later")
    rows = store.query()["items"]
    assert [r["user_input"] for r in rows] == ["a day later", "today"]

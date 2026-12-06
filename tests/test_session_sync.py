import os
import pickle
import sys
import time
import uuid

import pandas as pd


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("GROQ_API_KEY", "test-key")

import server  # noqa: E402


def _populated_snapshot(df):
    """Shape of the dict save_session() writes to disk."""
    return {
        "dfs": {"sales": df},
        "df": df,
        "dataset_names": ["sales"],
        "dataset_name": "sales",
        "profile": server.profile_datasets({"sales": df}, {}),
        "history": None,
        "chat_log": [],
        "raw_charts": [],
        "is_truncated": False,
        "created_at": time.time(),
        "last_accessed": time.time(),
    }


def test_get_session_picks_up_session_saved_by_another_worker(monkeypatch):
    """A stale in-RAM session must not shadow a newer session on disk.

    Mirrors the Render setup: two Gunicorn workers share the disk session
    cache, but each keeps its own SESSION_STORE. A page load can cache an
    empty session in worker B while the upload populates worker A and saves
    it to disk. Worker B must reload the newer disk copy instead of answering
    "No datasets loaded".
    """
    session_id = "cross-worker-" + uuid.uuid4().hex
    path = server._get_session_path(session_id)
    if os.path.exists(path):
        os.remove(path)

    # Worker B: page load caches an empty session in memory.
    stale = server.get_session(session_id)
    assert not stale.get("dfs")

    # Worker A: upload finishes and persists a populated session.
    df = pd.DataFrame({"value": [1, 2, 3]})
    with open(path, "wb") as f:
        pickle.dump(_populated_snapshot(df), f, protocol=pickle.HIGHEST_PROTOCOL)
    future_ns = time.time_ns() + 1_000_000
    os.utime(path, ns=(future_ns, future_ns))

    # Keep the reload offline.
    monkeypatch.setattr(server, "create_namespace", lambda dfs: {"df": next(iter(dfs.values()))})
    monkeypatch.setattr(server, "CSVInsightAgent", lambda *a, **k: object())

    try:
        restored = server.get_session(session_id)
        assert "sales" in (restored.get("dfs") or {})
        assert restored is not stale
    finally:
        server.SESSION_STORE.pop(session_id, None)
        if os.path.exists(path):
            os.remove(path)

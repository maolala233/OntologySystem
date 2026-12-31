import time
from app.services import build_resources as memory
from app.adapters.axiom_gates import gate_owlrl_consistency


def test_budget(monkeypatch):
    monkeypatch.setenv("BUILD_HOST_RESERVE_MB", "2048")
    monkeypatch.setenv("AXIOM_MAX_FACTS", "24000")
    for host, group, expected in [(8000, 2000, 24000), (8000, 1000, 12000),
                                  (2400, 2000, 4000), (None, None, 12000)]:
        monkeypatch.setattr(memory, "available", lambda: (host, group))
        assert memory.batch_budget() == expected


def test_admission_and_stage_peaks(monkeypatch):
    from threading import Lock
    from types import SimpleNamespace
    lock = Lock()
    client = SimpleNamespace(lock=lambda *args, **kwargs: lock)
    stages = [dict(key="a", status="running"), dict(key="b", status="pending")]
    a, b = [memory.BuildResources(stages, client) for _ in range(2)]
    monkeypatch.setenv("BUILD_MAX_ACTIVE", "1")
    monkeypatch.setenv("BUILD_START_MB", "768")
    monkeypatch.setattr(memory, "headroom", lambda: 100)
    assert not a.admit()
    monkeypatch.setattr(memory, "headroom", lambda: 3000)
    assert a.admit() and not b.admit()
    samples = iter([135, 230, 125])
    monkeypatch.setattr(memory, "rss", lambda: next(samples))
    a.sample()
    a.sample()
    stages[0]["status"], stages[1]["status"] = "done", "running"
    a.sample()
    assert [s["peak_rss_mb"] for s in stages] == [230, 125]
    a.close()
    assert b.admit()
    b.close()


def test_queued_and_running_stale_distinct(monkeypatch):
    from app.tasks.pipeline_tasks import _progress_alive
    monkeypatch.setenv("BUILD_QUEUE_TIMEOUT", "900")
    p = {"status": "queued", "updated_at": time.time()-300, "stats": {"broker_pending": True}}
    assert _progress_alive(p)
    assert not _progress_alive({**p, "status": "running"})
    assert not _progress_alive({**p, "updated_at": time.time()-950})


def test_incremental_rechecks_changed_class_and_invalidates_schema(monkeypatch):
    from app.services import env_config_service
    class Cache(dict):
        def setex(self, key, ttl, value):
            self[key] = value
    cache = Cache()
    monkeypatch.setattr(env_config_service, "get_redis_client", lambda **kw: cache)
    monkeypatch.setenv("AXIOM_MAX_FACTS", "450")
    rows = [dict(id=i, class_label="A") for i in range(1001)]
    schema = {"classes": [{"label":"A"}, {"label":"B"}, {"label":"C"}]}
    c = [{"kind":"subclass_of", "classes":["A", "B"]}]
    def check():
        passed, rejected, stats = gate_owlrl_consistency(c, schema, rows, [])
        assert passed and not rejected and not stats.get("incomplete")
        return stats
    cold = check()
    warm = check()
    assert cold["closures"] > 1 and warm["closures"] == 0
    rows[10]["class_label"] = "C"
    changed = check()
    assert 0 < changed["closures"] < cold["closures"] and changed["cache_hits"]
    schema["classes"][2]["disjoint_with"] = ["A"]
    assert check()["cache_hits"] == 0

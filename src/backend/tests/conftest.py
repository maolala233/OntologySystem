"""管线锁相关单测的轻量桩。

单测只验证锁生命周期，不需要真实 broker、Redis 或 worker：
- 本地环境没装 celery 时，用最小模块顶替 `app.tasks.celery_app`
- 无论真/假 celery，`fake_celery` fixture 都把 `celery_app` 换成可控假对象
- Redis 与进度读写通过 fixture 注入，不触碰真实中间件
"""
from __future__ import annotations

import fnmatch
import os
import sys
import types

import pytest


class FakeInspector:
    """模拟 celery.control.inspect() 的三个查询。"""

    def __init__(self) -> None:
        self.active_data: dict = {}
        self.reserved_data: dict = {}
        self.scheduled_data: dict = {}

    def active(self):
        return self.active_data

    def reserved(self):
        return self.reserved_data

    def scheduled(self):
        return self.scheduled_data


class FakeCeleryApp:
    def __init__(self) -> None:
        self.inspector = FakeInspector()

    @property
    def control(self):
        return types.SimpleNamespace(
            inspect=lambda timeout=2.0: self.inspector)

    def task(self, *args, **kwargs):
        def _deco(fn):
            return fn
        return _deco

    def __getattr__(self, name):
        return lambda *a, **k: None


class FakeRedis:
    """只实现锁生命周期用到的命令（get/set nx/delete/scan_iter）。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.store.pop(key, None)

    def scan_iter(self, match="*", count=None):
        for key in list(self.store):
            if fnmatch.fnmatch(key, match):
                yield key


_FAKE_CELERY = FakeCeleryApp()

# 本地未安装 celery 时，让 app.tasks.celery_app 可导入；装了则用真实模块，
# fake_celery fixture 会替换其中的 celery_app 对象。
try:  # noqa: SIM105
    import celery  # noqa: F401
except ImportError:
    if "app.tasks.celery_app" not in sys.modules:
        _celery_mod = types.ModuleType("app.tasks.celery_app")
        _celery_mod.celery_app = _FAKE_CELERY
        sys.modules["app.tasks.celery_app"] = _celery_mod


@pytest.fixture
def fake_celery(monkeypatch):
    import app.tasks.celery_app as celery_mod

    _FAKE_CELERY.inspector = FakeInspector()
    monkeypatch.setattr(celery_mod, "celery_app", _FAKE_CELERY)
    return _FAKE_CELERY


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def pipeline_module(monkeypatch, fake_redis):
    import app.tasks.pipeline_tasks as pt

    monkeypatch.setattr(pt, "_redis", lambda: fake_redis)
    return pt


@pytest.fixture
def progress_state(monkeypatch, pipeline_module):
    """可控的进度读写：测试往 state 里放 {tid: progress}。"""
    state: dict[str, dict] = {}

    def _get(tid):
        return state.get(tid)

    def _finish(tid, status, message="", stats=None):
        state[tid] = {"status": status, "message": message,
                      "updated_at": __import__("time").time()}

    monkeypatch.setattr(pipeline_module, "get_task_progress", _get)
    monkeypatch.setattr(pipeline_module, "finish_task_progress", _finish)
    return state


# ── 集成测试 DB fixtures（MySQL 独立测试库，避免污染业务库） ──────────────
@pytest.fixture(scope="session")
def _pytest_engine():
    """独立 MySQL schema：ontology_pytest；不可用时整组用例 skip。"""
    import pymysql
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from app.core.config import settings
    from app.infrastructure.database import Base

    base = make_url(settings.DATABASE_URL)
    if base.get_backend_name() != "mysql":
        pytest.skip("集成测试需要 MySQL（当前 DATABASE_URL 非 mysql）")
    test_url = base.set(database="ontology_pytest")
    try:
        conn = pymysql.connect(host=base.host, port=int(base.port or 3306),
                               user=base.username, password=base.password or "",
                               connect_timeout=5)
        with conn.cursor() as cur:
            if os.getenv("PYTEST_RECREATE_DB", "").strip().lower() in ("1", "true", "on", "yes"):
                cur.execute("DROP DATABASE IF EXISTS ontology_pytest")
            cur.execute("CREATE DATABASE IF NOT EXISTS ontology_pytest "
                        "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        conn.close()
        engine = create_engine(test_url, pool_pre_ping=True)
        # 首次建表较慢（本地 HDD 上每张 ~2s）；之后 checkfirst 只补缺表。
        Base.metadata.create_all(engine)
        # 会话开始清一次存量行（跨运行复用 schema；DDL 只建一次）。
        with engine.begin() as clean:
            clean.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            for table in reversed(Base.metadata.sorted_tables):
                clean.execute(text(f"DELETE FROM `{table.name}`"))
            clean.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    except Exception as exc:  # noqa: BLE001 —— 本地/CI 无 MySQL 时跳过集成用例
        pytest.skip(f"MySQL 测试库不可用：{exc}")
    yield engine
    engine.dispose()


@pytest.fixture()
def db(_pytest_engine):
    """每个用例一个 savepoint 事务：commit 只释放 savepoint，结束整体回滚。"""
    from sqlalchemy.orm import sessionmaker

    conn = _pytest_engine.connect()
    trans = conn.begin()
    Session = sessionmaker(bind=conn, autoflush=False, autocommit=False,
                           expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    session = Session()
    try:
        yield session
    finally:
        session.close()
        if trans.is_active:
            trans.rollback()
        conn.close()


@pytest.fixture()
def user(db):
    from app.infrastructure.database import User

    row = User(username="pytest-user", hashed_password="x", role="admin", is_active=True)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.fixture()
def project(db, user):
    from app.infrastructure.database import Project

    row = Project(name="pytest-project", description="fixture", owner_id=user.id,
                  graph_data={"nodes": [], "edges": []}, is_published=False)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row

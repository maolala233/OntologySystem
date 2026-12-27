"""Monotonic graph generation used by snapshots, cursors and caches.

The version is stored on ``projects.graph_version`` and bumped in the same
transaction as any graph/document/review/rule mutation.  The ORM hook below
covers regular service/API writes and row-table updates; explicit SQL paths
can call :func:`bump_graph_version` directly.
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy import bindparam, event, text


def can_share_graph_cache(db) -> bool:
    return not (db.info.get("graph_write") or db.in_nested_transaction()
                or db.new or db.dirty or db.deleted)


def bump_graph_version(db, project_id: int | Iterable[int] | None) -> int:
    """Increment one or more project graph generations in the current transaction."""
    if project_id is None:
        return 0
    ids = [int(project_id)] if isinstance(project_id, (int, str)) else sorted({int(x) for x in project_id})
    ids = [x for x in ids if x > 0]
    if not ids:
        return 0
    db.info["graph_write"] = True
    for pid in ids:
        try:
            db.execute(
                text("UPDATE projects SET graph_version = COALESCE(graph_version, 0) + 1 WHERE id = :pid"),
                {"pid": pid},
            )
        except Exception as exc:  # noqa: BLE001
            if _missing_column(exc):
                return 0
            raise
    return len(ids)


def _missing_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "graph_version" in msg and ("unknown column" in msg or "no such column" in msg)


def bump_project_for_connection(conn, project_ids: Iterable[int]) -> None:
    ids = sorted({int(x) for x in project_ids if x and int(x) > 0})
    if not ids:
        return
    for pid in ids:
        try:
            conn.execute(
                text("UPDATE projects SET graph_version = COALESCE(graph_version, 0) + 1 WHERE id = :pid"),
                {"pid": pid},
            )
        except Exception as exc:  # noqa: BLE001
            if _missing_column(exc):
                return
            raise


def register_graph_revision_listeners(session_cls) -> None:
    """Install a before_flush hook once per Session class.

    We bump for row-table edits that may not touch Project.graph_data as well as
    Project graph pointers.  The update participates in the caller transaction,
    so a rolled-back write never advances the public snapshot.
    """
    if getattr(session_cls, "_graph_revision_listener_installed", False):
        return

    @event.listens_for(session_cls, "after_transaction_end")
    def _clear_write_marker(session, transaction):
        if transaction.parent is None:
            session.info.pop("graph_write", None)

    @event.listens_for(session_cls, "before_flush")
    def _on_before_flush(session, flush_context, instances):  # noqa: ANN001
        # Row-table sync runs in a separate short session after the main graph
        # transaction has already bumped the project version. Touching the
        # project row there deadlocks against the uncommitted main transaction.
        if session.info.get("defer_graph_version_bump"):
            session.info["graph_write"] = True
            return
        # Import lazily: this module is imported at the bottom of database.py.
        from sqlalchemy import inspect as sa_inspect

        from app.infrastructure.database import (
            DocumentChunk,
            Entity,
            OntologyRule,
            Project,
            ProvenanceRecord,
            Relation,
            ReviewItem,
            UploadedDocument,
        )

        project_ids: set[int] = set()
        chunk_doc_ids: set[int] = set()
        for obj in list(session.new) + list(session.dirty) + list(session.deleted):
            if isinstance(obj, Project):
                if obj in session.new or obj in session.deleted:
                    continue
                state = sa_inspect(obj)
                if any(
                    name in state.attrs and state.attrs[name].history.has_changes()
                    for name in ("graph_data", "ttl_content", "current_version_id", "schema_locked")
                ) and obj.id:
                    project_ids.add(int(obj.id))
            elif isinstance(obj, (Entity, Relation, ProvenanceRecord, ReviewItem, OntologyRule)):
                pid = getattr(obj, "project_id", None)
                if pid:
                    project_ids.add(int(pid))
            elif isinstance(obj, UploadedDocument):
                if getattr(obj, "project_id", None):
                    project_ids.add(int(obj.project_id))
            elif isinstance(obj, DocumentChunk):
                did = getattr(obj, "document_id", None)
                if did:
                    chunk_doc_ids.add(int(did))

        if chunk_doc_ids:
            try:
                rows = session.connection().execute(
                    text("SELECT DISTINCT project_id FROM uploaded_documents WHERE id IN :ids").bindparams(
                        bindparam("ids", expanding=True)
                    ),
                    {"ids": sorted(chunk_doc_ids)},
                ).all()
                project_ids.update(int(r[0]) for r in rows if r and r[0])
            except Exception as exc:
                if "no such table: uploaded_documents" not in str(exc).lower():
                    raise
        if project_ids:
            session.info["graph_write"] = True
            bump_project_for_connection(session.connection(), project_ids)

    session_cls._graph_revision_listener_installed = True

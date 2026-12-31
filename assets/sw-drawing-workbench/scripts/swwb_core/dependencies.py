"""Dependency graph with transitive STALE propagation."""
from __future__ import annotations

import uuid
from collections import deque

from .errors import ErrorCategory, WorkbenchError
from .store import utc_now


class DependencyGraph:
    def __init__(self, store):
        self.store = store

    def _node_exists(self, node_id):
        return bool(
            self.store.get_row("artifacts", "artifact_id", node_id)
            or self.store.get_row("evidence", "evidence_id", node_id)
        )

    def add_dependency(self, upstream_id, downstream_id, relation="depends_on"):
        if upstream_id == downstream_id:
            raise WorkbenchError("DEPENDENCY_CYCLE", "A node cannot depend on itself",
                                 category=ErrorCategory.VALIDATION)
        upstream = (self.store.get_row("artifacts", "artifact_id", upstream_id)
                    or self.store.get_row("evidence", "evidence_id", upstream_id))
        downstream = (self.store.get_row("artifacts", "artifact_id", downstream_id)
                      or self.store.get_row("evidence", "evidence_id", downstream_id))
        if not upstream or not downstream:
            raise WorkbenchError("DEPENDENCY_NODE_NOT_FOUND",
                                 "Both dependency nodes must already be registered",
                                 category=ErrorCategory.INPUT)
        if upstream["project_id"] != downstream["project_id"]:
            raise WorkbenchError("DEPENDENCY_PROJECT_MISMATCH",
                                 "Cross-project dependency edges are forbidden",
                                 category=ErrorCategory.VALIDATION)
        with self.store.transaction():
            cycle = self.store.connection.execute(
                "WITH RECURSIVE reach(node) AS ("
                " SELECT downstream_id FROM dependency_edges WHERE upstream_id=?"
                " UNION SELECT e.downstream_id FROM dependency_edges e JOIN reach r"
                " ON e.upstream_id=r.node)"
                " SELECT 1 FROM reach WHERE node=? LIMIT 1",
                (downstream_id, upstream_id),
            ).fetchone()
            if cycle:
                raise WorkbenchError("DEPENDENCY_CYCLE", "Dependency edge would create a cycle",
                                     category=ErrorCategory.VALIDATION)
            self.store.connection.execute(
                "INSERT OR IGNORE INTO dependency_edges(upstream_id,downstream_id,relation,created_at) "
                "VALUES(?,?,?,?)", (upstream_id, downstream_id, relation, utc_now())
            )

    def add_dependencies(self, downstream_id, upstream_ids, relation="depends_on"):
        for upstream_id in upstream_ids:
            self.add_dependency(upstream_id, downstream_id, relation)

    def downstream(self, node_id, transitive=True):
        if transitive:
            rows = self.store.connection.execute(
                "WITH RECURSIVE reach(node) AS ("
                " SELECT downstream_id FROM dependency_edges WHERE upstream_id=?"
                " UNION SELECT e.downstream_id FROM dependency_edges e JOIN reach r"
                " ON e.upstream_id=r.node)"
                " SELECT node FROM reach ORDER BY node", (node_id,)
            ).fetchall()
        else:
            rows = self.store.connection.execute(
                "SELECT downstream_id AS node FROM dependency_edges WHERE upstream_id=? ORDER BY downstream_id",
                (node_id,),
            ).fetchall()
        return [row["node"] for row in rows]

    def mark_stale_from(self, source_id, reason, actor="dependency-graph", connection=None):
        if not self._node_exists(source_id):
            raise WorkbenchError("DEPENDENCY_NODE_NOT_FOUND", "Unknown source node: " + source_id,
                                 category=ErrorCategory.INPUT)
        impacted = self.downstream(source_id, transitive=True)
        now = utc_now()

        def apply(conn):
            for node_id in impacted:
                artifact = self.store.get_row("artifacts", "artifact_id", node_id)
                if artifact:
                    conn.execute(
                        "UPDATE artifacts SET status='STALE',updated_at=? WHERE artifact_id=?",
                        (now, node_id),
                    )
                evidence = self.store.get_row("evidence", "evidence_id", node_id)
                if evidence and evidence["status"] != "STALE":
                    conn.execute(
                        "UPDATE evidence SET status='STALE',stale_reason=? WHERE evidence_id=?",
                        (str(reason), node_id),
                    )
            source = self.store.get_row("artifacts", "artifact_id", source_id)
            if source:
                project_id, revision_id = source["project_id"], source["revision_id"]
            else:
                source = self.store.get_row("evidence", "evidence_id", source_id)
                project_id, revision_id = source["project_id"], source["revision_id"]
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex,
                "EVIDENCE_STALE" if impacted else "DEPENDENCY_INVALIDATED",
                project_id, revision_id, actor,
                {"source_id": source_id, "impacted_ids": impacted, "reason": str(reason)},
            )

        if connection is not None:
            apply(connection)
        else:
            with self.store.transaction() as conn:
                apply(conn)
        return impacted

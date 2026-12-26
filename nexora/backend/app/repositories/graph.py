"""Workspace-scoped repository and shared atomic cleanup helpers for Phase 15."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.enums import GraphNodeType, ProcessingStatus
from app.models.graph_and_audit import (
    KnowledgeEdge,
    KnowledgeEdgeEvidence,
    KnowledgeNode,
    KnowledgeNodeMention,
)
from app.models.knowledge import Document, DocumentChunk
from app.services.graph_grounding import EdgeEvidenceMetric, aggregate_edge_metrics


@dataclass(frozen=True)
class GraphCleanupStats:
    edges_removed: int = 0
    edges_recalculated: int = 0
    nodes_removed: int = 0


def capture_affected_edge_ids(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
) -> set[uuid.UUID]:
    """Capture edge IDs backed by ``document_id`` BEFORE deleting document provenance."""
    stmt = (
        select(KnowledgeEdgeEvidence.edge_id)
        .where(
            KnowledgeEdgeEvidence.workspace_id == workspace_id,
            KnowledgeEdgeEvidence.document_id == document_id,
        )
        .distinct()
    )
    return set(session.execute(stmt).scalars().all())


def delete_empty_verified_edges(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    edge_ids: set[uuid.UUID],
) -> int:
    """Step 3: Delete ONLY ``verified`` edges with zero remaining evidence rows.

    ``legacy_unverified`` edges are explicitly preserved so unverified pre-0005 data is
    never silently deleted by orphan cleanup.
    """
    if not edge_ids:
        return 0
    has_evidence = (
        select(KnowledgeEdgeEvidence.id)
        .where(
            KnowledgeEdgeEvidence.workspace_id == workspace_id,
            KnowledgeEdgeEvidence.edge_id == KnowledgeEdge.id,
        )
        .exists()
    )
    stmt = delete(KnowledgeEdge).where(
        KnowledgeEdge.workspace_id == workspace_id,
        KnowledgeEdge.id.in_(edge_ids),
        KnowledgeEdge.provenance_status == "verified",
        ~has_evidence,
    )
    result = session.execute(stmt)
    return int(result.rowcount or 0)


def recalculate_surviving_verified_edges(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    edge_ids: set[uuid.UUID],
) -> int:
    """Step 4: Recalculate surviving affected ``verified`` edges via the shared helper."""
    if not edge_ids:
        return 0

    edge_rows = (
        session.execute(
            select(KnowledgeEdge).where(
                KnowledgeEdge.workspace_id == workspace_id,
                KnowledgeEdge.id.in_(edge_ids),
                KnowledgeEdge.provenance_status == "verified",
            )
        )
        .scalars()
        .all()
    )
    if not edge_rows:
        return 0

    surviving_ids = [edge.id for edge in edge_rows]
    ev_rows = session.execute(
        select(
            KnowledgeEdgeEvidence.edge_id,
            KnowledgeEdgeEvidence.document_id,
            KnowledgeEdgeEvidence.confidence,
        ).where(
            KnowledgeEdgeEvidence.workspace_id == workspace_id,
            KnowledgeEdgeEvidence.edge_id.in_(surviving_ids),
        )
    ).all()

    grouped: dict[uuid.UUID, list[EdgeEvidenceMetric]] = defaultdict(list)
    for edge_id, doc_id, conf in ev_rows:
        grouped[edge_id].append(EdgeEvidenceMetric(document_id=str(doc_id), confidence=float(conf)))

    now = datetime.now(UTC)
    updated = 0
    for edge in edge_rows:
        metrics = aggregate_edge_metrics(grouped.get(edge.id, []))
        if metrics is None:
            # Verified edge unexpectedly has zero evidence; delete instead of faking scores.
            session.delete(edge)
            continue
        edge.confidence = metrics.confidence
        edge.weight = metrics.weight
        edge.updated_at = now
        updated += 1
    session.flush()
    return updated


def delete_orphaned_entity_nodes(
    session: Session,
    *,
    workspace_id: uuid.UUID,
) -> int:
    """Step 5: Delete non-document nodes with zero mentions AND zero surviving edges."""
    has_mentions = (
        select(KnowledgeNodeMention.id)
        .where(
            KnowledgeNodeMention.workspace_id == workspace_id,
            KnowledgeNodeMention.node_id == KnowledgeNode.id,
        )
        .exists()
    )
    has_edges = (
        select(KnowledgeEdge.id)
        .where(
            KnowledgeEdge.workspace_id == workspace_id,
            or_(
                KnowledgeEdge.source_node_id == KnowledgeNode.id,
                KnowledgeEdge.target_node_id == KnowledgeNode.id,
            ),
        )
        .exists()
    )
    stmt = delete(KnowledgeNode).where(
        KnowledgeNode.workspace_id == workspace_id,
        KnowledgeNode.type != GraphNodeType.DOCUMENT,
        ~has_mentions,
        ~has_edges,
    )
    result = session.execute(stmt)
    return int(result.rowcount or 0)


def run_post_provenance_cleanup(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    affected_edge_ids: set[uuid.UUID],
) -> GraphCleanupStats:
    """Execute Steps 3–5 atomically inside the caller's active transaction."""
    edges_removed = delete_empty_verified_edges(
        session,
        workspace_id=workspace_id,
        edge_ids=affected_edge_ids,
    )
    edges_recalculated = recalculate_surviving_verified_edges(
        session,
        workspace_id=workspace_id,
        edge_ids=affected_edge_ids,
    )
    nodes_removed = delete_orphaned_entity_nodes(
        session,
        workspace_id=workspace_id,
    )
    return GraphCleanupStats(
        edges_removed=edges_removed,
        edges_recalculated=edges_recalculated,
        nodes_removed=nodes_removed,
    )


class KnowledgeGraphRepository:
    """All workspace-isolated read and write queries for knowledge graph entities and links."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_document_anchor_node(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> KnowledgeNode | None:
        stmt = select(KnowledgeNode).where(
            KnowledgeNode.workspace_id == workspace_id,
            KnowledgeNode.type == GraphNodeType.DOCUMENT,
            KnowledgeNode.document_id == document_id,
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def upsert_document_anchor_node(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        label: str,
        normalized_label: str,
        now: datetime,
    ) -> KnowledgeNode:
        existing = self.get_document_anchor_node(
            workspace_id=workspace_id,
            document_id=document_id,
        )
        if existing is not None:
            existing.label = label
            existing.normalized_label = normalized_label
            existing.updated_at = now
            self.session.flush()
            return existing

        node = KnowledgeNode(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            type=GraphNodeType.DOCUMENT,
            label=label,
            normalized_label=normalized_label,
            document_id=document_id,
            created_at=now,
            updated_at=now,
        )
        self.session.add(node)
        self.session.flush()
        return node

    def upsert_entity_node(
        self,
        *,
        workspace_id: uuid.UUID,
        node_type: GraphNodeType,
        label: str,
        normalized_label: str,
        description: str | None,
        now: datetime,
    ) -> KnowledgeNode:
        stmt = select(KnowledgeNode).where(
            KnowledgeNode.workspace_id == workspace_id,
            KnowledgeNode.type == node_type,
            KnowledgeNode.normalized_label == normalized_label,
        )
        existing = self.session.execute(stmt).scalar_one_or_none()
        if existing is not None:
            if description and not existing.description:
                existing.description = description
            existing.updated_at = now
            self.session.flush()
            return existing

        node = KnowledgeNode(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            type=node_type,
            label=label,
            normalized_label=normalized_label,
            description=description,
            document_id=None,
            created_at=now,
            updated_at=now,
        )
        self.session.add(node)
        self.session.flush()
        return node

    def upsert_verified_edge(
        self,
        *,
        workspace_id: uuid.UUID,
        source_node_id: uuid.UUID,
        target_node_id: uuid.UUID,
        relation: str,
        now: datetime,
    ) -> KnowledgeEdge:
        """Fetch or create edge, promoting any matching ``legacy_unverified`` edge to verified."""
        stmt = select(KnowledgeEdge).where(
            KnowledgeEdge.workspace_id == workspace_id,
            KnowledgeEdge.source_node_id == source_node_id,
            KnowledgeEdge.target_node_id == target_node_id,
            KnowledgeEdge.relation == relation,
        )
        existing = self.session.execute(stmt).scalar_one_or_none()
        if existing is not None:
            if existing.provenance_status != "verified":
                existing.provenance_status = "verified"
                existing.confidence = 0.0
                existing.weight = 1.0
            existing.updated_at = now
            self.session.flush()
            return existing

        edge = KnowledgeEdge(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            relation=relation,
            weight=1.0,
            confidence=0.0,
            provenance_status="verified",
            created_at=now,
            updated_at=now,
        )
        self.session.add(edge)
        self.session.flush()
        return edge

    def delete_document_provenance(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> None:
        self.session.execute(
            delete(KnowledgeEdgeEvidence).where(
                KnowledgeEdgeEvidence.workspace_id == workspace_id,
                KnowledgeEdgeEvidence.document_id == document_id,
            )
        )
        self.session.execute(
            delete(KnowledgeNodeMention).where(
                KnowledgeNodeMention.workspace_id == workspace_id,
                KnowledgeNodeMention.document_id == document_id,
            )
        )
        self.session.flush()

    def delete_legacy_anchor_mentions_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        anchor_node_id: uuid.UUID,
    ) -> int:
        """Remove superseded ``legacy_unverified`` ``mentioned_in`` anchor edges on re-extract."""
        result = self.session.execute(
            delete(KnowledgeEdge).where(
                KnowledgeEdge.workspace_id == workspace_id,
                KnowledgeEdge.source_node_id == anchor_node_id,
                KnowledgeEdge.relation == "mentioned_in",
                KnowledgeEdge.provenance_status == "legacy_unverified",
            )
        )
        return int(result.rowcount or 0)

    def insert_node_mentions(
        self,
        rows: Sequence[dict[str, object]],
    ) -> None:
        if not rows:
            return
        stmt = (
            pg_insert(KnowledgeNodeMention)
            .values(list(rows))
            .on_conflict_do_nothing(constraint="uq_knode_mentions_ws_node_doc_chunk")
        )
        self.session.execute(stmt)

    def insert_edge_evidence(
        self,
        rows: Sequence[dict[str, object]],
    ) -> None:
        if not rows:
            return
        stmt = (
            pg_insert(KnowledgeEdgeEvidence)
            .values(list(rows))
            .on_conflict_do_nothing(constraint="uq_kedge_evidence_ws_edge_doc_chunk")
        )
        self.session.execute(stmt)

    def get_node_counts_map(
        self,
        *,
        workspace_id: uuid.UUID,
        node_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, tuple[int, int]]:
        if not node_ids:
            return {}
        rows = self.session.execute(
            select(
                KnowledgeNodeMention.node_id,
                func.count(KnowledgeNodeMention.id),
                func.count(func.distinct(KnowledgeNodeMention.document_id)),
            )
            .where(
                KnowledgeNodeMention.workspace_id == workspace_id,
                KnowledgeNodeMention.node_id.in_(node_ids),
            )
            .group_by(KnowledgeNodeMention.node_id)
        ).all()
        return {nid: (int(mc), int(dc)) for nid, mc, dc in rows}

    def get_edge_counts_map(
        self,
        *,
        workspace_id: uuid.UUID,
        edge_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, tuple[int, int]]:
        if not edge_ids:
            return {}
        rows = self.session.execute(
            select(
                KnowledgeEdgeEvidence.edge_id,
                func.count(KnowledgeEdgeEvidence.id),
                func.count(func.distinct(KnowledgeEdgeEvidence.document_id)),
            )
            .where(
                KnowledgeEdgeEvidence.workspace_id == workspace_id,
                KnowledgeEdgeEvidence.edge_id.in_(edge_ids),
            )
            .group_by(KnowledgeEdgeEvidence.edge_id)
        ).all()
        return {eid: (int(ec), int(dc)) for eid, ec, dc in rows}

    def list_graph(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID | None,
        node_types: Sequence[GraphNodeType],
        relation: str | None,
        search_query: str | None,
        include_documents: bool,
        include_legacy: bool,
        max_nodes: int,
        max_edges: int,
    ) -> tuple[
        list[KnowledgeNode],
        list[KnowledgeEdge],
        int,
        int,
        int,
        int,
        bool,
        list[str],
        dict[str, int],
    ]:
        # Available relations and node counts across workspace for filter menus.
        rel_rows = (
            self.session.execute(
                select(KnowledgeEdge.relation)
                .where(KnowledgeEdge.workspace_id == workspace_id)
                .distinct()
                .order_by(KnowledgeEdge.relation.asc())
            )
            .scalars()
            .all()
        )
        available_relations = [str(r) for r in rel_rows]

        type_rows = self.session.execute(
            select(KnowledgeNode.type, func.count(KnowledgeNode.id))
            .where(KnowledgeNode.workspace_id == workspace_id)
            .group_by(KnowledgeNode.type)
        ).all()
        counts_by_type = {t.value: int(cnt) for t, cnt in type_rows}

        node_stmt = select(KnowledgeNode).where(KnowledgeNode.workspace_id == workspace_id)
        if not include_documents:
            node_stmt = node_stmt.where(KnowledgeNode.type != GraphNodeType.DOCUMENT)
        if node_types:
            node_stmt = node_stmt.where(KnowledgeNode.type.in_(node_types))
        if search_query:
            pattern = f"%{search_query.strip().lower()}%"
            node_stmt = node_stmt.where(
                or_(
                    KnowledgeNode.normalized_label.like(pattern),
                    func.lower(KnowledgeNode.label).like(pattern),
                )
            )
        if document_id is not None:
            mentioned_ids = (
                select(KnowledgeNodeMention.node_id)
                .where(
                    KnowledgeNodeMention.workspace_id == workspace_id,
                    KnowledgeNodeMention.document_id == document_id,
                )
                .distinct()
            )
            legacy_anchor = select(KnowledgeNode.id).where(
                KnowledgeNode.workspace_id == workspace_id,
                KnowledgeNode.type == GraphNodeType.DOCUMENT,
                KnowledgeNode.document_id == document_id,
            )
            legacy_targets = select(KnowledgeEdge.target_node_id).where(
                KnowledgeEdge.workspace_id == workspace_id,
                KnowledgeEdge.source_node_id.in_(legacy_anchor),
                KnowledgeEdge.relation == "mentioned_in",
                KnowledgeEdge.provenance_status == "legacy_unverified",
            )
            doc_filter_clause = or_(
                KnowledgeNode.id.in_(mentioned_ids),
                and_(
                    KnowledgeNode.type == GraphNodeType.DOCUMENT,
                    KnowledgeNode.document_id == document_id,
                ),
            )
            if include_legacy:
                doc_filter_clause = or_(doc_filter_clause, KnowledgeNode.id.in_(legacy_targets))
            node_stmt = node_stmt.where(doc_filter_clause)

        total_nodes = int(
            self.session.execute(
                select(func.count()).select_from(node_stmt.subquery())
            ).scalar_one()
            or 0
        )
        nodes = list(
            self.session.execute(
                node_stmt.order_by(
                    KnowledgeNode.type.asc(),
                    KnowledgeNode.normalized_label.asc(),
                ).limit(max_nodes)
            )
            .scalars()
            .all()
        )

        node_ids = [n.id for n in nodes]
        if not node_ids:
            return (
                [],
                [],
                total_nodes,
                0,
                0,
                0,
                total_nodes > 0,
                available_relations,
                counts_by_type,
            )

        edge_stmt = select(KnowledgeEdge).where(
            KnowledgeEdge.workspace_id == workspace_id,
            KnowledgeEdge.source_node_id.in_(node_ids),
            KnowledgeEdge.target_node_id.in_(node_ids),
        )
        if not include_legacy:
            edge_stmt = edge_stmt.where(KnowledgeEdge.provenance_status == "verified")
        if relation:
            edge_stmt = edge_stmt.where(KnowledgeEdge.relation == relation)
        if document_id is not None:
            doc_ev_edges = (
                select(KnowledgeEdgeEvidence.edge_id)
                .where(
                    KnowledgeEdgeEvidence.workspace_id == workspace_id,
                    KnowledgeEdgeEvidence.document_id == document_id,
                )
                .distinct()
            )
            doc_anchor_ids = select(KnowledgeNode.id).where(
                KnowledgeNode.workspace_id == workspace_id,
                KnowledgeNode.type == GraphNodeType.DOCUMENT,
                KnowledgeNode.document_id == document_id,
            )
            if include_legacy:
                edge_stmt = edge_stmt.where(
                    or_(
                        KnowledgeEdge.id.in_(doc_ev_edges),
                        and_(
                            KnowledgeEdge.source_node_id.in_(doc_anchor_ids),
                            KnowledgeEdge.provenance_status == "legacy_unverified",
                        ),
                    )
                )
            else:
                edge_stmt = edge_stmt.where(KnowledgeEdge.id.in_(doc_ev_edges))

        prov_counts = self.session.execute(
            select(KnowledgeEdge.provenance_status, func.count(KnowledgeEdge.id))
            .select_from(edge_stmt.subquery())
            .group_by(KnowledgeEdge.provenance_status)
        ).all()
        verified_edge_count = 0
        legacy_edge_count = 0
        for status_val, cnt in prov_counts:
            if status_val == "verified":
                verified_edge_count = int(cnt)
            else:
                legacy_edge_count = int(cnt)
        total_edges = verified_edge_count + legacy_edge_count

        edges = list(
            self.session.execute(
                edge_stmt.order_by(
                    KnowledgeEdge.provenance_status.asc(),
                    KnowledgeEdge.weight.desc(),
                    KnowledgeEdge.relation.asc(),
                ).limit(max_edges)
            )
            .scalars()
            .all()
        )
        truncated = (total_nodes > len(nodes)) or (total_edges > len(edges))
        return (
            nodes,
            edges,
            total_nodes,
            total_edges,
            verified_edge_count,
            legacy_edge_count,
            truncated,
            available_relations,
            counts_by_type,
        )

    def get_node_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        node_id: uuid.UUID,
    ) -> KnowledgeNode | None:
        return self.session.execute(
            select(KnowledgeNode).where(
                KnowledgeNode.workspace_id == workspace_id,
                KnowledgeNode.id == node_id,
            )
        ).scalar_one_or_none()

    def get_edge_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        edge_id: uuid.UUID,
    ) -> KnowledgeEdge | None:
        return self.session.execute(
            select(KnowledgeEdge).where(
                KnowledgeEdge.workspace_id == workspace_id,
                KnowledgeEdge.id == edge_id,
            )
        ).scalar_one_or_none()

    def get_node_neighbors(
        self,
        *,
        workspace_id: uuid.UUID,
        node_id: uuid.UUID,
        include_legacy: bool,
        limit: int = 100,
    ) -> tuple[list[KnowledgeEdge], list[KnowledgeNode], bool]:
        edge_stmt = select(KnowledgeEdge).where(
            KnowledgeEdge.workspace_id == workspace_id,
            or_(
                KnowledgeEdge.source_node_id == node_id,
                KnowledgeEdge.target_node_id == node_id,
            ),
        )
        if not include_legacy:
            edge_stmt = edge_stmt.where(KnowledgeEdge.provenance_status == "verified")
        total = int(
            self.session.execute(
                select(func.count()).select_from(edge_stmt.subquery())
            ).scalar_one()
            or 0
        )
        edges = list(
            self.session.execute(
                edge_stmt.order_by(
                    KnowledgeEdge.provenance_status.asc(),
                    KnowledgeEdge.weight.desc(),
                ).limit(limit)
            )
            .scalars()
            .all()
        )
        neighbor_ids = {
            e.target_node_id if e.source_node_id == node_id else e.source_node_id for e in edges
        }
        neighbors: list[KnowledgeNode] = []
        if neighbor_ids:
            neighbors = list(
                self.session.execute(
                    select(KnowledgeNode).where(
                        KnowledgeNode.workspace_id == workspace_id,
                        KnowledgeNode.id.in_(neighbor_ids),
                    )
                )
                .scalars()
                .all()
            )
        return edges, neighbors, total > len(edges)

    def list_node_mentions(
        self,
        *,
        workspace_id: uuid.UUID,
        node_id: uuid.UUID,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[KnowledgeNodeMention, str, int, int | None, str | None]], int]:
        base = (
            select(
                KnowledgeNodeMention,
                Document.title,
                DocumentChunk.chunk_index,
                DocumentChunk.page_or_slide_number,
                DocumentChunk.heading_path,
            )
            .join(
                DocumentChunk,
                and_(
                    DocumentChunk.workspace_id == KnowledgeNodeMention.workspace_id,
                    DocumentChunk.document_id == KnowledgeNodeMention.document_id,
                    DocumentChunk.id == KnowledgeNodeMention.chunk_id,
                ),
            )
            .join(
                Document,
                and_(
                    Document.workspace_id == KnowledgeNodeMention.workspace_id,
                    Document.id == KnowledgeNodeMention.document_id,
                ),
            )
            .where(
                KnowledgeNodeMention.workspace_id == workspace_id,
                KnowledgeNodeMention.node_id == node_id,
            )
        )
        total = int(
            self.session.execute(
                select(func.count())
                .select_from(KnowledgeNodeMention)
                .where(
                    KnowledgeNodeMention.workspace_id == workspace_id,
                    KnowledgeNodeMention.node_id == node_id,
                )
            ).scalar_one()
            or 0
        )
        rows = list(
            self.session.execute(
                base.order_by(
                    KnowledgeNodeMention.confidence.desc(),
                    Document.title.asc(),
                    DocumentChunk.chunk_index.asc(),
                )
                .limit(limit)
                .offset(offset)
            ).all()
        )
        return [(r[0], str(r[1]), int(r[2]), r[3], r[4]) for r in rows], total

    def list_edge_evidence(
        self,
        *,
        workspace_id: uuid.UUID,
        edge_id: uuid.UUID,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[KnowledgeEdgeEvidence, str, int, int | None, str | None]], int]:
        base = (
            select(
                KnowledgeEdgeEvidence,
                Document.title,
                DocumentChunk.chunk_index,
                DocumentChunk.page_or_slide_number,
                DocumentChunk.heading_path,
            )
            .join(
                DocumentChunk,
                and_(
                    DocumentChunk.workspace_id == KnowledgeEdgeEvidence.workspace_id,
                    DocumentChunk.document_id == KnowledgeEdgeEvidence.document_id,
                    DocumentChunk.id == KnowledgeEdgeEvidence.chunk_id,
                ),
            )
            .join(
                Document,
                and_(
                    Document.workspace_id == KnowledgeEdgeEvidence.workspace_id,
                    Document.id == KnowledgeEdgeEvidence.document_id,
                ),
            )
            .where(
                KnowledgeEdgeEvidence.workspace_id == workspace_id,
                KnowledgeEdgeEvidence.edge_id == edge_id,
            )
        )
        total = int(
            self.session.execute(
                select(func.count())
                .select_from(KnowledgeEdgeEvidence)
                .where(
                    KnowledgeEdgeEvidence.workspace_id == workspace_id,
                    KnowledgeEdgeEvidence.edge_id == edge_id,
                )
            ).scalar_one()
            or 0
        )
        rows = list(
            self.session.execute(
                base.order_by(
                    KnowledgeEdgeEvidence.confidence.desc(),
                    Document.title.asc(),
                    DocumentChunk.chunk_index.asc(),
                )
                .limit(limit)
                .offset(offset)
            ).all()
        )
        return [(r[0], str(r[1]), int(r[2]), r[3], r[4]) for r in rows], total

    def list_document_graph_statuses(
        self,
        *,
        workspace_id: uuid.UUID,
    ) -> list[tuple[Document, int, int]]:
        mention_counts = (
            select(
                KnowledgeNodeMention.document_id.label("doc_id"),
                func.count(KnowledgeNodeMention.id).label("cnt"),
            )
            .where(KnowledgeNodeMention.workspace_id == workspace_id)
            .group_by(KnowledgeNodeMention.document_id)
            .subquery()
        )
        ev_counts = (
            select(
                KnowledgeEdgeEvidence.document_id.label("doc_id"),
                func.count(KnowledgeEdgeEvidence.id).label("cnt"),
            )
            .where(KnowledgeEdgeEvidence.workspace_id == workspace_id)
            .group_by(KnowledgeEdgeEvidence.document_id)
            .subquery()
        )
        stmt = (
            select(
                Document,
                func.coalesce(mention_counts.c.cnt, 0),
                func.coalesce(ev_counts.c.cnt, 0),
            )
            .outerjoin(mention_counts, mention_counts.c.doc_id == Document.id)
            .outerjoin(ev_counts, ev_counts.c.doc_id == Document.id)
            .where(
                Document.workspace_id == workspace_id,
                Document.processing_status == ProcessingStatus.INDEXED,
            )
            .order_by(Document.updated_at.desc())
        )
        rows = self.session.execute(stmt).all()
        return [(row[0], int(row[1]), int(row[2])) for row in rows]

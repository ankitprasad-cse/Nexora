"""Knowledge graph and workspace activity audit log ORM models."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import GraphNodeType


class KnowledgeNode(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Canonical entity or document anchor node scoped strictly to a workspace."""

    __tablename__ = "knowledge_nodes"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_knodes_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "document_id"],
            ["documents.workspace_id", "documents.id"],
            ondelete="CASCADE",
            name="fk_knowledge_nodes_ws_doc",
        ),
        CheckConstraint("length(btrim(label)) > 0", name="label_not_blank"),
        CheckConstraint(
            "length(btrim(normalized_label)) > 0",
            name="normalized_label_not_blank",
        ),
        CheckConstraint(
            "(type = 'document' AND document_id IS NOT NULL) "
            "OR (type <> 'document' AND document_id IS NULL)",
            name="document_anchor_scope",
        ),
        Index(
            "uq_knodes_ws_type_norm_label",
            "workspace_id",
            "type",
            "normalized_label",
            unique=True,
            postgresql_where=text("type <> 'document'"),
        ),
        Index(
            "uq_knodes_ws_document_anchor",
            "workspace_id",
            "document_id",
            unique=True,
            postgresql_where=text("type = 'document'"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    type: Mapped[GraphNodeType] = mapped_column(
        SAEnum(
            GraphNodeType,
            name="graph_node_type",
            native_enum=True,
            values_callable=lambda enum_cls: [e.value for e in enum_cls],
        ),
        index=True,
        nullable=False,
    )
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_label: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=True,
    )

    outgoing_edges: Mapped[list[KnowledgeEdge]] = relationship(
        back_populates="source_node",
        primaryjoin=(
            "and_(KnowledgeNode.workspace_id == KnowledgeEdge.workspace_id, "
            "KnowledgeNode.id == KnowledgeEdge.source_node_id)"
        ),
        foreign_keys="[KnowledgeEdge.workspace_id, KnowledgeEdge.source_node_id]",
        overlaps="incoming_edges,target_node",
        passive_deletes=True,
    )
    incoming_edges: Mapped[list[KnowledgeEdge]] = relationship(
        back_populates="target_node",
        primaryjoin=(
            "and_(KnowledgeNode.workspace_id == KnowledgeEdge.workspace_id, "
            "KnowledgeNode.id == KnowledgeEdge.target_node_id)"
        ),
        foreign_keys="[KnowledgeEdge.workspace_id, KnowledgeEdge.target_node_id]",
        overlaps="outgoing_edges,source_node",
        passive_deletes=True,
    )
    mentions: Mapped[list[KnowledgeNodeMention]] = relationship(
        back_populates="node",
        primaryjoin=(
            "and_(KnowledgeNode.workspace_id == KnowledgeNodeMention.workspace_id, "
            "KnowledgeNode.id == KnowledgeNodeMention.node_id)"
        ),
        foreign_keys="[KnowledgeNodeMention.workspace_id, KnowledgeNodeMention.node_id]",
        passive_deletes=True,
    )


class KnowledgeEdge(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Directed, weighted relationship edge connecting two nodes in the same workspace."""

    __tablename__ = "knowledge_edges"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_kedges_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "source_node_id",
            "target_node_id",
            "relation",
            name="uq_kedges_ws_src_tgt_rel",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_node_id"],
            ["knowledge_nodes.workspace_id", "knowledge_nodes.id"],
            ondelete="CASCADE",
            name="fk_knowledge_edges_ws_source",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "target_node_id"],
            ["knowledge_nodes.workspace_id", "knowledge_nodes.id"],
            ondelete="CASCADE",
            name="fk_knowledge_edges_ws_target",
        ),
        CheckConstraint("source_node_id <> target_node_id", name="no_self_loop"),
        CheckConstraint("length(btrim(relation)) > 0", name="relation_not_blank"),
        CheckConstraint("weight > 0.0", name="weight_positive"),
        CheckConstraint(
            "provenance_status IN ('verified', 'legacy_unverified')",
            name="provenance_status",
        ),
        CheckConstraint(
            "(provenance_status = 'verified' AND confidence IS NOT NULL "
            "AND confidence >= 0.0 AND confidence <= 1.0) "
            "OR (provenance_status = 'legacy_unverified' AND confidence IS NULL)",
            name="confidence_provenance",
        ),
        Index("ix_knowledge_edges_ws_relation", "workspace_id", "relation"),
        Index("ix_knowledge_edges_ws_provenance", "workspace_id", "provenance_status"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=False,
    )
    source_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=False,
    )
    target_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=False,
    )
    relation: Mapped[str] = mapped_column(String(120), nullable=False)
    weight: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    provenance_status: Mapped[str] = mapped_column(
        String(24),
        default="verified",
        server_default="verified",
        nullable=False,
    )

    source_node: Mapped[KnowledgeNode] = relationship(
        back_populates="outgoing_edges",
        primaryjoin=(
            "and_(KnowledgeEdge.workspace_id == KnowledgeNode.workspace_id, "
            "KnowledgeEdge.source_node_id == KnowledgeNode.id)"
        ),
        foreign_keys="[KnowledgeEdge.workspace_id, KnowledgeEdge.source_node_id]",
        overlaps="incoming_edges,target_node",
    )
    target_node: Mapped[KnowledgeNode] = relationship(
        back_populates="incoming_edges",
        primaryjoin=(
            "and_(KnowledgeEdge.workspace_id == KnowledgeNode.workspace_id, "
            "KnowledgeEdge.target_node_id == KnowledgeNode.id)"
        ),
        foreign_keys="[KnowledgeEdge.workspace_id, KnowledgeEdge.target_node_id]",
        overlaps="outgoing_edges,source_node",
    )
    evidence_rows: Mapped[list[KnowledgeEdgeEvidence]] = relationship(
        back_populates="edge",
        primaryjoin=(
            "and_(KnowledgeEdge.workspace_id == KnowledgeEdgeEvidence.workspace_id, "
            "KnowledgeEdge.id == KnowledgeEdgeEvidence.edge_id)"
        ),
        foreign_keys="[KnowledgeEdgeEvidence.workspace_id, KnowledgeEdgeEvidence.edge_id]",
        passive_deletes=True,
    )


class KnowledgeNodeMention(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Verified chunk-level source provenance for a canonical knowledge graph node."""

    __tablename__ = "knowledge_node_mentions"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "node_id",
            "document_id",
            "chunk_id",
            name="uq_knode_mentions_ws_node_doc_chunk",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "node_id"],
            ["knowledge_nodes.workspace_id", "knowledge_nodes.id"],
            ondelete="CASCADE",
            name="fk_knode_mentions_ws_node",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "document_id", "chunk_id"],
            ["document_chunks.workspace_id", "document_chunks.document_id", "document_chunks.id"],
            ondelete="CASCADE",
            name="fk_knode_mentions_ws_doc_chunk",
        ),
        CheckConstraint("length(btrim(excerpt)) > 0", name="excerpt_not_blank"),
        CheckConstraint(
            "excerpt_type IN ('verbatim_quote', 'server_excerpt')",
            name="excerpt_type",
        ),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="confidence_bounds",
        ),
        Index("ix_knode_mentions_ws_node", "workspace_id", "node_id"),
        Index("ix_knode_mentions_ws_doc", "workspace_id", "document_id"),
        Index(
            "ix_knode_mentions_ws_doc_chunk",
            "workspace_id",
            "document_id",
            "chunk_id",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    node_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chunk_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    excerpt_type: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    node: Mapped[KnowledgeNode] = relationship(
        back_populates="mentions",
        primaryjoin=(
            "and_(KnowledgeNodeMention.workspace_id == KnowledgeNode.workspace_id, "
            "KnowledgeNodeMention.node_id == KnowledgeNode.id)"
        ),
        foreign_keys="[KnowledgeNodeMention.workspace_id, KnowledgeNodeMention.node_id]",
    )


class KnowledgeEdgeEvidence(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Verified chunk-level source evidence supporting a knowledge graph edge."""

    __tablename__ = "knowledge_edge_evidence"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "edge_id",
            "document_id",
            "chunk_id",
            name="uq_kedge_evidence_ws_edge_doc_chunk",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "edge_id"],
            ["knowledge_edges.workspace_id", "knowledge_edges.id"],
            ondelete="CASCADE",
            name="fk_kedge_evidence_ws_edge",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "document_id", "chunk_id"],
            ["document_chunks.workspace_id", "document_chunks.document_id", "document_chunks.id"],
            ondelete="CASCADE",
            name="fk_kedge_evidence_ws_doc_chunk",
        ),
        CheckConstraint("length(btrim(excerpt)) > 0", name="excerpt_not_blank"),
        CheckConstraint(
            "excerpt_type IN ('verbatim_quote', 'server_excerpt')",
            name="excerpt_type",
        ),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="confidence_bounds",
        ),
        Index("ix_kedge_evidence_ws_edge", "workspace_id", "edge_id"),
        Index("ix_kedge_evidence_ws_doc", "workspace_id", "document_id"),
        Index(
            "ix_kedge_evidence_ws_doc_chunk",
            "workspace_id",
            "document_id",
            "chunk_id",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    edge_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chunk_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    excerpt_type: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    edge: Mapped[KnowledgeEdge] = relationship(
        back_populates="evidence_rows",
        primaryjoin=(
            "and_(KnowledgeEdgeEvidence.workspace_id == KnowledgeEdge.workspace_id, "
            "KnowledgeEdgeEvidence.edge_id == KnowledgeEdge.id)"
        ),
        foreign_keys="[KnowledgeEdgeEvidence.workspace_id, KnowledgeEdgeEvidence.edge_id]",
    )


class ActivityLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Append-only workspace audit trail for uploads, invites, role changes, and deletes."""

    __tablename__ = "activity_logs"
    __table_args__ = (Index("ix_activity_logs_ws_created", "workspace_id", "created_at"),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    action: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    resource_type: Mapped[str] = mapped_column(String(80), nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

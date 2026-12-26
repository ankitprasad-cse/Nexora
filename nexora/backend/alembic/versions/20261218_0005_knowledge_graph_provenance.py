"""Knowledge graph provenance, canonical normalization, and legacy-safe schema upgrade.

Revision ID: 20261218_0005
Revises: 20261218_0004
Create Date: 2026-12-20 01:40:00

NOTE: PostgreSQL cannot drop individual values from an existing enum type in place.
``downgrade()`` reverts all tables, columns, indexes, and constraints cleanly while
leaving the expanded ``graph_node_type`` enum labels on the type.
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261218_0005"
down_revision: str | None = "20261218_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.migration.20261218_0005")

_NEW_NODE_TYPES = ("person", "organization", "technology", "location", "other")
_MAX_LABEL_LEN = 200
_MAX_RELATION_LEN = 120
_QUANT_4 = Decimal("0.0001")

# Frozen canonical normalizers matching app.services.graph_grounding.
# Kept self-contained so future app refactors cannot alter historical migration behavior.
_SEPARATOR_PUNCT_RE = re.compile(r"[,;:\"'`\u201c\u201d\u2018\u2019()\[\]{}\u2010-\u2015_\-/]+")
_TRAILING_DOT_RE = re.compile(r"\.+(?=\s|$)")
_WHITESPACE_RE = re.compile(r"\s+")
_EDGE_TRIM_CHARS = " ,;:\"'`\u201c\u201d\u2018\u2019()[]{}!?-\u2010\u2011\u2012\u2013\u2014\u2015_/"
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_entity_label(label: str) -> str:
    nfkc = unicodedata.normalize("NFKC", label or "").lower()
    cleaned = _SEPARATOR_PUNCT_RE.sub(" ", nfkc)
    cleaned = _TRAILING_DOT_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(_EDGE_TRIM_CHARS)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        cleaned = _WHITESPACE_RE.sub(" ", nfkc.strip())
    return cleaned[:_MAX_LABEL_LEN]


def _normalize_relation(relation: str) -> str:
    nfkc = unicodedata.normalize("NFKC", relation or "").lower()
    slug = _NON_ALNUM_RE.sub("_", nfkc).strip("_")
    slug = re.sub(r"_+", "_", slug)
    if not slug:
        slug = "related_to"
    return slug[:_MAX_RELATION_LEN]


def _round_half_up_4(value: Decimal) -> float:
    return float(value.quantize(_QUANT_4, rounding=ROUND_HALF_UP))


def _find_fk_names(
    conn: sa.Connection,
    table_name: str,
    columns: tuple[str, ...],
) -> list[str]:
    """Locate FK constraint names on ``table_name`` matching the exact ordered column list."""
    rows = conn.execute(
        sa.text(
            """
            SELECT c.conname,
                   ARRAY_AGG(a.attname ORDER BY u.ord) AS cols
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN LATERAL UNNEST(c.conkey) WITH ORDINALITY AS u(attnum, ord) ON true
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = u.attnum
            WHERE c.contype = 'f'
              AND t.relname = :table_name
              AND n.nspname = current_schema()
            GROUP BY c.conname
            """
        ),
        {"table_name": table_name},
    ).all()
    target = list(columns)
    return [str(row[0]) for row in rows if list(row[1]) == target]


def _drop_fks_for_columns(
    conn: sa.Connection,
    table_name: str,
    columns: tuple[str, ...],
) -> None:
    for conname in _find_fk_names(conn, table_name, columns):
        op.drop_constraint(conname, table_name, type_="foreignkey")


def _merge_legacy_edges_by_key(conn: sa.Connection) -> tuple[int, int]:
    """Normalize edge relations and deterministically merge colliding legacy edges.

    Returns ``(normalized_count, merged_count)``.
    """
    edge_rows = conn.execute(
        sa.text(
            """
            SELECT id, workspace_id, source_node_id, target_node_id, relation, weight, created_at
            FROM knowledge_edges
            ORDER BY created_at ASC, id::text ASC
            """
        )
    ).mappings().all()

    normalized_count = 0
    groups: dict[tuple[Any, Any, Any, str], list[dict[str, Any]]] = defaultdict(list)
    for row in edge_rows:
        norm_rel = _normalize_relation(str(row["relation"]))
        entry = dict(row)
        entry["norm_relation"] = norm_rel
        if norm_rel != row["relation"]:
            normalized_count += 1
        key = (row["workspace_id"], row["source_node_id"], row["target_node_id"], norm_rel)
        groups[key].append(entry)

    merged_count = 0
    for key, items in groups.items():
        # Already ordered by (created_at ASC, id::text ASC).
        winner = items[0]
        total_weight = sum((Decimal(str(item["weight"])) for item in items), Decimal("0"))
        winner_weight = _round_half_up_4(max(total_weight, Decimal("0.0001")))
        if len(items) > 1:
            dup_ids = [item["id"] for item in items[1:]]
            conn.execute(
                sa.text("DELETE FROM knowledge_edges WHERE id = ANY(:ids)"),
                {"ids": dup_ids},
            )
            merged_count += len(dup_ids)

        if winner["norm_relation"] != winner["relation"] or float(winner["weight"]) != (
            winner_weight
        ):
            conn.execute(
                sa.text(
                    """
                    UPDATE knowledge_edges
                    SET relation = :rel,
                        weight = :weight,
                        confidence = NULL,
                        provenance_status = 'legacy_unverified'
                    WHERE id = :id
                    """
                ),
                {"id": winner["id"], "rel": key[3], "weight": winner_weight},
            )
    return normalized_count, merged_count


def _migrate_legacy_nodes_and_edges(conn: sa.Connection) -> None:
    """Backfill normalized labels, preserve legacy document links, and resolve collisions."""
    now = datetime.now(timezone.utc)

    # 1. Backfill normalized_label on all existing knowledge_nodes in Python.
    node_rows = conn.execute(
        sa.text(
            """
            SELECT id, workspace_id, type::text AS node_type, label, document_id, created_at
            FROM knowledge_nodes
            ORDER BY created_at ASC, id::text ASC
            """
        )
    ).mappings().all()

    anchor_by_ws_doc: dict[tuple[Any, Any], Any] = {}
    for row in node_rows:
        norm_label = _normalize_entity_label(str(row["label"]))
        conn.execute(
            sa.text("UPDATE knowledge_nodes SET normalized_label = :norm WHERE id = :id"),
            {"id": row["id"], "norm": norm_label},
        )
        if row["node_type"] == "document" and row["document_id"] is not None:
            anchor_by_ws_doc[(row["workspace_id"], row["document_id"])] = row["id"]

    # 2. Preserve legacy non-document nodes that carried document_id WITHOUT fabricating chunks.
    doc_titles: dict[tuple[Any, Any], str] = {}
    legacy_doc_nodes = [
        row
        for row in node_rows
        if row["node_type"] != "document" and row["document_id"] is not None
    ]
    if legacy_doc_nodes:
        doc_rows = conn.execute(
            sa.text("SELECT id, workspace_id, title FROM documents")
        ).all()
        for doc_id, ws_id, title in doc_rows:
            doc_titles[(ws_id, doc_id)] = str(title)

    migrated_legacy_links = 0
    for row in legacy_doc_nodes:
        ws_id = row["workspace_id"]
        doc_id = row["document_id"]
        key = (ws_id, doc_id)
        anchor_id = anchor_by_ws_doc.get(key)
        if anchor_id is None:
            title = (doc_titles.get(key) or "Untitled Document").strip()[:_MAX_LABEL_LEN]
            if not title:
                title = "Untitled Document"
            anchor_id = uuid.uuid4()
            conn.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_nodes (
                        id, workspace_id, type, label, normalized_label,
                        document_id, created_at, updated_at
                    ) VALUES (
                        :id, :ws_id, 'document'::graph_node_type, :label, :norm_label,
                        :doc_id, :now, :now
                    )
                    """
                ),
                {
                    "id": anchor_id,
                    "ws_id": ws_id,
                    "label": title,
                    "norm_label": _normalize_entity_label(title),
                    "doc_id": doc_id,
                    "now": now,
                },
            )
            anchor_by_ws_doc[key] = anchor_id

        conn.execute(
            sa.text(
                """
                INSERT INTO knowledge_edges (
                    id, workspace_id, source_node_id, target_node_id, relation,
                    weight, confidence, provenance_status, created_at, updated_at
                ) VALUES (
                    :id, :ws_id, :src_id, :tgt_id, 'mentioned_in',
                    1.0, NULL, 'legacy_unverified', :now, :now
                )
                ON CONFLICT (workspace_id, source_node_id, target_node_id, relation) DO NOTHING
                """
            ),
            {
                "id": uuid.uuid4(),
                "ws_id": ws_id,
                "src_id": anchor_id,
                "tgt_id": row["id"],
                "now": now,
            },
        )
        conn.execute(
            sa.text("UPDATE knowledge_nodes SET document_id = NULL WHERE id = :id"),
            {"id": row["id"]},
        )
        migrated_legacy_links += 1

    # 3. Resolve collisions among non-document nodes on (workspace_id, type, normalized_label).
    entity_rows = conn.execute(
        sa.text(
            """
            SELECT n.id,
                   n.workspace_id,
                   n.type::text AS node_type,
                   n.normalized_label,
                   n.created_at,
                   (
                       SELECT COUNT(*)
                       FROM knowledge_edges e
                       WHERE e.workspace_id = n.workspace_id
                         AND (e.source_node_id = n.id OR e.target_node_id = n.id)
                   ) AS incident_count
            FROM knowledge_nodes n
            WHERE n.type <> 'document'::graph_node_type
            """
        )
    ).mappings().all()

    node_groups: dict[tuple[Any, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in entity_rows:
        node_groups[(row["workspace_id"], row["node_type"], row["normalized_label"])].append(
            dict(row)
        )

    merged_nodes = 0
    self_loops_removed = 0
    remap: dict[Any, Any] = {}
    dup_node_ids: list[Any] = []

    for group_key, items in node_groups.items():
        if len(items) <= 1:
            continue
        # Deterministic winner: highest incident edge count, earliest created_at, lexical id.
        items.sort(key=lambda r: (-int(r["incident_count"]), r["created_at"], str(r["id"])))
        winner = items[0]
        for dup in items[1:]:
            remap[dup["id"]] = winner["id"]
            dup_node_ids.append(dup["id"])
            merged_nodes += 1
        logger.info(
            "Merged %d colliding knowledge_nodes into %s (%s, %s, %s)",
            len(items) - 1,
            winner["id"],
            group_key[0],
            group_key[1],
            group_key[2],
        )

    if remap:
        affected_edges = conn.execute(
            sa.text(
                """
                SELECT id, workspace_id, source_node_id, target_node_id, relation, weight,
                       created_at
                FROM knowledge_edges
                WHERE source_node_id = ANY(:dup_ids) OR target_node_id = ANY(:dup_ids)
                ORDER BY created_at ASC, id::text ASC
                """
            ),
            {"dup_ids": dup_node_ids},
        ).mappings().all()

        # Temporarily rewrite remapped pointers after removing self-loops; drop unique collisions
        # cleanly by collecting all edges in affected workspaces and merging via Python.
        affected_ws_ids = list({row["workspace_id"] for row in affected_edges})
        ws_edges = conn.execute(
            sa.text(
                """
                SELECT id, workspace_id, source_node_id, target_node_id, relation, weight,
                       created_at
                FROM knowledge_edges
                WHERE workspace_id = ANY(:ws_ids)
                ORDER BY created_at ASC, id::text ASC
                """
            ),
            {"ws_ids": affected_ws_ids},
        ).mappings().all()

        merged_edge_groups: dict[tuple[Any, Any, Any, str], list[dict[str, Any]]] = defaultdict(
            list
        )
        drop_edge_ids: list[Any] = []
        for edge in ws_edges:
            new_src = remap.get(edge["source_node_id"], edge["source_node_id"])
            new_tgt = remap.get(edge["target_node_id"], edge["target_node_id"])
            if new_src == new_tgt:
                drop_edge_ids.append(edge["id"])
                self_loops_removed += 1
                continue
            norm_rel = _normalize_relation(str(edge["relation"]))
            entry = dict(edge)
            entry["new_src"] = new_src
            entry["new_tgt"] = new_tgt
            entry["norm_rel"] = norm_rel
            merged_edge_groups[(edge["workspace_id"], new_src, new_tgt, norm_rel)].append(entry)

        if drop_edge_ids:
            conn.execute(
                sa.text("DELETE FROM knowledge_edges WHERE id = ANY(:ids)"),
                {"ids": drop_edge_ids},
            )

        # Delete duplicate edges first so winner updates never hit uq_kedges_ws_src_tgt_rel.
        dup_edge_ids: list[Any] = []
        updates: list[dict[str, Any]] = []
        for key, items in merged_edge_groups.items():
            winner = items[0]
            total_weight = sum((Decimal(str(item["weight"])) for item in items), Decimal("0"))
            winner_weight = _round_half_up_4(max(total_weight, Decimal("0.0001")))
            if len(items) > 1:
                dup_edge_ids.extend(item["id"] for item in items[1:])
            updates.append(
                {
                    "id": winner["id"],
                    "src": key[1],
                    "tgt": key[2],
                    "rel": key[3],
                    "weight": winner_weight,
                }
            )

        if dup_edge_ids:
            conn.execute(
                sa.text("DELETE FROM knowledge_edges WHERE id = ANY(:ids)"),
                {"ids": dup_edge_ids},
            )
        for upd in updates:
            conn.execute(
                sa.text(
                    """
                    UPDATE knowledge_edges
                    SET source_node_id = :src,
                        target_node_id = :tgt,
                        relation = :rel,
                        weight = :weight,
                        confidence = NULL,
                        provenance_status = 'legacy_unverified'
                    WHERE id = :id
                    """
                ),
                upd,
            )

        conn.execute(
            sa.text("DELETE FROM knowledge_nodes WHERE id = ANY(:ids)"),
            {"ids": dup_node_ids},
        )

    # 4. Normalize all edge relations and merge any remaining collisions deterministically.
    norm_rel_count, merged_edges = _merge_legacy_edges_by_key(conn)

    # 5. Pre-constraint invariant checks before adding strict constraints.
    remaining_collisions = conn.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM (
                SELECT 1
                FROM knowledge_nodes
                WHERE type <> 'document'::graph_node_type
                GROUP BY workspace_id, type, normalized_label
                HAVING COUNT(*) > 1
            ) sub
            """
        )
    ).scalar_one()
    if int(remaining_collisions or 0) > 0:
        raise RuntimeError(
            "knowledge_nodes collision check failed after migration resolution."
        )

    scope_violations = conn.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM knowledge_nodes
            WHERE (type = 'document'::graph_node_type AND document_id IS NULL)
               OR (type <> 'document'::graph_node_type AND document_id IS NOT NULL)
            """
        )
    ).scalar_one()
    if int(scope_violations or 0) > 0:
        raise RuntimeError(
            "knowledge_nodes document_anchor_scope check failed after migration resolution."
        )

    logger.info(
        "Phase 15 legacy graph migration complete: legacy_links=%d merged_nodes=%d "
        "self_loops_removed=%d normalized_relations=%d merged_edges=%d",
        migrated_legacy_links,
        merged_nodes,
        self_loops_removed,
        norm_rel_count,
        merged_edges,
    )


def upgrade() -> None:
    # 1. Expand graph_node_type enum (must run outside transaction block in PostgreSQL).
    with op.get_context().autocommit_block():
        for enum_val in _NEW_NODE_TYPES:
            op.execute(f"ALTER TYPE graph_node_type ADD VALUE IF NOT EXISTS '{enum_val}'")

    conn = op.get_bind()

    # 2. Add graph extraction tracking columns to documents.
    op.add_column(
        "documents",
        sa.Column(
            "graph_status",
            sa.String(length=24),
            server_default=sa.text("'none'"),
            nullable=False,
        ),
    )
    op.add_column(
        "documents",
        sa.Column("graph_indexed_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("graph_extracted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("documents", sa.Column("graph_last_error", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_documents_graph_status_valid",
        "documents",
        "graph_status IN ('none', 'indexed', 'stale', 'failed')",
    )
    op.create_index(
        "ix_documents_ws_graph_status",
        "documents",
        ["workspace_id", "graph_status"],
    )

    # 3. Add composite unique constraints enabling DB-level tenant & doc/chunk integrity.
    op.create_unique_constraint("uq_documents_ws_id", "documents", ["workspace_id", "id"])
    op.create_unique_constraint(
        "uq_chunks_ws_doc_id",
        "document_chunks",
        ["workspace_id", "document_id", "id"],
    )

    # 4. Harden document_chunks FK: (workspace_id, document_id) -> documents(workspace_id, id).
    _drop_fks_for_columns(conn, "document_chunks", ("document_id",))
    _drop_fks_for_columns(conn, "document_chunks", ("workspace_id",))
    op.create_foreign_key(
        "fk_document_chunks_ws_doc",
        "document_chunks",
        "documents",
        ["workspace_id", "document_id"],
        ["workspace_id", "id"],
        ondelete="CASCADE",
    )

    # 5. Add new nullable columns on knowledge_nodes & knowledge_edges before backfill.
    op.add_column(
        "knowledge_nodes",
        sa.Column("normalized_label", sa.String(length=200), nullable=True),
    )
    op.add_column("knowledge_nodes", sa.Column("description", sa.Text(), nullable=True))

    op.add_column("knowledge_edges", sa.Column("confidence", sa.Float(), nullable=True))
    op.add_column(
        "knowledge_edges",
        sa.Column("provenance_status", sa.String(length=24), nullable=True),
    )
    op.execute(
        "UPDATE knowledge_edges SET provenance_status = 'legacy_unverified', confidence = NULL"
    )

    # 6. Drop old case-sensitive constraint before merging collisions.
    op.drop_constraint("uq_knodes_ws_type_label", "knowledge_nodes", type_="unique")

    # 7. Canonical backfill, legacy link preservation, and deterministic collision resolution.
    _migrate_legacy_nodes_and_edges(conn)

    # 8. Enforce NOT NULL, defaults, CHECKs, composite FKs, and partial unique indexes.
    op.alter_column("knowledge_nodes", "normalized_label", nullable=False)
    op.create_unique_constraint("uq_knodes_ws_id", "knowledge_nodes", ["workspace_id", "id"])
    op.create_check_constraint(
        "ck_knowledge_nodes_normalized_label_not_blank",
        "knowledge_nodes",
        "length(btrim(normalized_label)) > 0",
    )
    op.create_check_constraint(
        "ck_knowledge_nodes_document_anchor_scope",
        "knowledge_nodes",
        "(type = 'document' AND document_id IS NOT NULL) "
        "OR (type <> 'document' AND document_id IS NULL)",
    )
    op.create_index(
        "uq_knodes_ws_type_norm_label",
        "knowledge_nodes",
        ["workspace_id", "type", "normalized_label"],
        unique=True,
        postgresql_where=sa.text("type <> 'document'"),
    )
    op.create_index(
        "uq_knodes_ws_document_anchor",
        "knowledge_nodes",
        ["workspace_id", "document_id"],
        unique=True,
        postgresql_where=sa.text("type = 'document'"),
    )
    _drop_fks_for_columns(conn, "knowledge_nodes", ("document_id",))
    op.create_foreign_key(
        "fk_knowledge_nodes_ws_doc",
        "knowledge_nodes",
        "documents",
        ["workspace_id", "document_id"],
        ["workspace_id", "id"],
        ondelete="CASCADE",
    )

    op.alter_column(
        "knowledge_edges",
        "provenance_status",
        nullable=False,
        server_default=sa.text("'verified'"),
    )
    op.create_unique_constraint("uq_kedges_ws_id", "knowledge_edges", ["workspace_id", "id"])
    op.create_check_constraint(
        "ck_knowledge_edges_relation_not_blank",
        "knowledge_edges",
        "length(btrim(relation)) > 0",
    )
    op.create_check_constraint(
        "ck_knowledge_edges_provenance_status",
        "knowledge_edges",
        "provenance_status IN ('verified', 'legacy_unverified')",
    )
    op.create_check_constraint(
        "ck_knowledge_edges_confidence_provenance",
        "knowledge_edges",
        "(provenance_status = 'verified' AND confidence IS NOT NULL "
        "AND confidence >= 0.0 AND confidence <= 1.0) "
        "OR (provenance_status = 'legacy_unverified' AND confidence IS NULL)",
    )
    op.create_index(
        "ix_knowledge_edges_ws_relation",
        "knowledge_edges",
        ["workspace_id", "relation"],
    )
    op.create_index(
        "ix_knowledge_edges_ws_provenance",
        "knowledge_edges",
        ["workspace_id", "provenance_status"],
    )
    _drop_fks_for_columns(conn, "knowledge_edges", ("source_node_id",))
    _drop_fks_for_columns(conn, "knowledge_edges", ("target_node_id",))
    _drop_fks_for_columns(conn, "knowledge_edges", ("workspace_id",))
    op.create_foreign_key(
        "fk_knowledge_edges_ws_source",
        "knowledge_edges",
        "knowledge_nodes",
        ["workspace_id", "source_node_id"],
        ["workspace_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_knowledge_edges_ws_target",
        "knowledge_edges",
        "knowledge_nodes",
        ["workspace_id", "target_node_id"],
        ["workspace_id", "id"],
        ondelete="CASCADE",
    )

    # 9. Create provenance tables with composite (workspace_id, document_id, chunk_id) FKs.
    op.create_table(
        "knowledge_node_mentions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("node_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("excerpt", sa.Text(), nullable=False),
        sa.Column("excerpt_type", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "node_id"],
            ["knowledge_nodes.workspace_id", "knowledge_nodes.id"],
            ondelete="CASCADE",
            name="fk_knode_mentions_ws_node",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "document_id", "chunk_id"],
            ["document_chunks.workspace_id", "document_chunks.document_id", "document_chunks.id"],
            ondelete="CASCADE",
            name="fk_knode_mentions_ws_doc_chunk",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "node_id",
            "document_id",
            "chunk_id",
            name="uq_knode_mentions_ws_node_doc_chunk",
        ),
        sa.CheckConstraint(
            "length(btrim(excerpt)) > 0",
            name="ck_knowledge_node_mentions_excerpt_not_blank",
        ),
        sa.CheckConstraint(
            "excerpt_type IN ('verbatim_quote', 'server_excerpt')",
            name="ck_knowledge_node_mentions_excerpt_type",
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_knowledge_node_mentions_confidence_bounds",
        ),
    )
    op.create_index(
        "ix_knode_mentions_ws_node",
        "knowledge_node_mentions",
        ["workspace_id", "node_id"],
    )
    op.create_index(
        "ix_knode_mentions_ws_doc",
        "knowledge_node_mentions",
        ["workspace_id", "document_id"],
    )
    op.create_index(
        "ix_knode_mentions_ws_doc_chunk",
        "knowledge_node_mentions",
        ["workspace_id", "document_id", "chunk_id"],
    )

    op.create_table(
        "knowledge_edge_evidence",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("edge_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("excerpt", sa.Text(), nullable=False),
        sa.Column("excerpt_type", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "edge_id"],
            ["knowledge_edges.workspace_id", "knowledge_edges.id"],
            ondelete="CASCADE",
            name="fk_kedge_evidence_ws_edge",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "document_id", "chunk_id"],
            ["document_chunks.workspace_id", "document_chunks.document_id", "document_chunks.id"],
            ondelete="CASCADE",
            name="fk_kedge_evidence_ws_doc_chunk",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "edge_id",
            "document_id",
            "chunk_id",
            name="uq_kedge_evidence_ws_edge_doc_chunk",
        ),
        sa.CheckConstraint(
            "length(btrim(excerpt)) > 0",
            name="ck_knowledge_edge_evidence_excerpt_not_blank",
        ),
        sa.CheckConstraint(
            "excerpt_type IN ('verbatim_quote', 'server_excerpt')",
            name="ck_knowledge_edge_evidence_excerpt_type",
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_knowledge_edge_evidence_confidence_bounds",
        ),
    )
    op.create_index(
        "ix_kedge_evidence_ws_edge",
        "knowledge_edge_evidence",
        ["workspace_id", "edge_id"],
    )
    op.create_index(
        "ix_kedge_evidence_ws_doc",
        "knowledge_edge_evidence",
        ["workspace_id", "document_id"],
    )
    op.create_index(
        "ix_kedge_evidence_ws_doc_chunk",
        "knowledge_edge_evidence",
        ["workspace_id", "document_id", "chunk_id"],
    )


def downgrade() -> None:
    conn = op.get_bind()

    dup_labels = conn.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM (
                SELECT 1
                FROM knowledge_nodes
                GROUP BY workspace_id, type, label
                HAVING COUNT(*) > 1
            ) sub
            """
        )
    ).scalar_one()
    if int(dup_labels or 0) > 0:
        raise RuntimeError(
            "Cannot downgrade: duplicate (workspace_id, type, label) rows exist in "
            "knowledge_nodes (for example, multiple document anchors sharing a title)."
        )

    op.drop_table("knowledge_edge_evidence")
    op.drop_table("knowledge_node_mentions")

    op.drop_constraint("fk_knowledge_edges_ws_source", "knowledge_edges", type_="foreignkey")
    op.drop_constraint("fk_knowledge_edges_ws_target", "knowledge_edges", type_="foreignkey")
    op.drop_index("ix_knowledge_edges_ws_provenance", table_name="knowledge_edges")
    op.drop_index("ix_knowledge_edges_ws_relation", table_name="knowledge_edges")
    op.drop_constraint("ck_knowledge_edges_confidence_provenance", "knowledge_edges", type_="check")
    op.drop_constraint("ck_knowledge_edges_provenance_status", "knowledge_edges", type_="check")
    op.drop_constraint("ck_knowledge_edges_relation_not_blank", "knowledge_edges", type_="check")
    op.drop_constraint("uq_kedges_ws_id", "knowledge_edges", type_="unique")
    op.drop_column("knowledge_edges", "provenance_status")
    op.drop_column("knowledge_edges", "confidence")
    op.create_foreign_key(
        None, "knowledge_edges", "workspaces", ["workspace_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        None, "knowledge_edges", "knowledge_nodes", ["source_node_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        None, "knowledge_edges", "knowledge_nodes", ["target_node_id"], ["id"], ondelete="CASCADE"
    )

    op.drop_constraint("fk_knowledge_nodes_ws_doc", "knowledge_nodes", type_="foreignkey")
    op.drop_index("uq_knodes_ws_document_anchor", table_name="knowledge_nodes")
    op.drop_index("uq_knodes_ws_type_norm_label", table_name="knowledge_nodes")
    op.drop_constraint("ck_knowledge_nodes_document_anchor_scope", "knowledge_nodes", type_="check")
    op.drop_constraint(
        "ck_knowledge_nodes_normalized_label_not_blank",
        "knowledge_nodes",
        type_="check",
    )
    op.drop_constraint("uq_knodes_ws_id", "knowledge_nodes", type_="unique")
    op.drop_column("knowledge_nodes", "description")
    op.drop_column("knowledge_nodes", "normalized_label")
    op.create_unique_constraint(
        "uq_knodes_ws_type_label",
        "knowledge_nodes",
        ["workspace_id", "type", "label"],
    )
    op.create_foreign_key(
        None, "knowledge_nodes", "documents", ["document_id"], ["id"], ondelete="CASCADE"
    )

    op.drop_constraint("fk_document_chunks_ws_doc", "document_chunks", type_="foreignkey")
    op.create_foreign_key(
        None, "document_chunks", "documents", ["document_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        None, "document_chunks", "workspaces", ["workspace_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_constraint("uq_chunks_ws_doc_id", "document_chunks", type_="unique")
    op.drop_constraint("uq_documents_ws_id", "documents", type_="unique")

    op.drop_index("ix_documents_ws_graph_status", table_name="documents")
    op.drop_constraint("ck_documents_graph_status_valid", "documents", type_="check")
    op.drop_column("documents", "graph_last_error")
    op.drop_column("documents", "graph_extracted_at")
    op.drop_column("documents", "graph_indexed_sha256")
    op.drop_column("documents", "graph_status")
    # Note: PostgreSQL enum labels added to graph_node_type remain on the type after downgrade.

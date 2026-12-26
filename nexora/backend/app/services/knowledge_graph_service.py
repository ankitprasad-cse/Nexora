"""Workspace-isolated Phase 15 Knowledge Graph service.

Enforces:
- Strict ``workspace -> document`` lock order matching deletion and ingestion commit paths.
- External Gemini Interactions API calls executed strictly OUTSIDE database transactions.
- Zero silent model fallback and deterministic error normalization.
- Exact ``indexed_sha256`` optimistic drift protection (``409 DOCUMENT_MODIFIED_RETRY``).
- Shared deterministic edge aggregation and 7-step atomic cleanup across all mutations.
- Honest separation between ``verified`` and ``legacy_unverified`` relationships.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, cast

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    NexoraError,
    ResourceNotFoundError,
)
from app.models.enums import DocumentUploadStatus, GraphNodeType, ProcessingStatus
from app.models.graph_and_audit import KnowledgeEdge, KnowledgeNode
from app.models.identity import User
from app.repositories.graph import (
    KnowledgeGraphRepository,
    capture_affected_edge_ids,
    run_post_provenance_cleanup,
)
from app.repositories.identity import ActivityLogRepository, WorkspaceRepository
from app.repositories.tenant import ChunkRepository, DocumentRepository
from app.schemas.knowledge_graph import (
    DocumentGraphStatus,
    DocumentGraphStatusItem,
    DocumentGraphStatusListResponse,
    EdgeEvidenceResponse,
    EdgeProvenanceStatus,
    GraphEdgeDetailResponse,
    GraphEdgeResponse,
    GraphExcerptType,
    GraphExtractResponse,
    GraphNodeDetailResponse,
    GraphNodeResponse,
    GraphPayloadResponse,
    NodeMentionResponse,
)
from app.services.base import BaseService
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiGenerationService
from app.services.graph_grounding import (
    GRAPH_EXTRACTION_JSON_SCHEMA,
    GRAPH_EXTRACTION_SYSTEM_INSTRUCTION,
    GraphChunkInput,
    build_graph_extraction_prompt,
    normalize_entity_label,
    select_graph_chunks_evenly,
    verify_graph_extraction,
)

logger = logging.getLogger("nexora.knowledge_graph")


def _to_node_response(
    node: KnowledgeNode,
    counts: dict[uuid.UUID, tuple[int, int]],
) -> GraphNodeResponse:
    mc, dc = counts.get(node.id, (0, 0))
    return GraphNodeResponse(
        id=node.id,
        workspace_id=node.workspace_id,
        type=node.type,
        label=node.label,
        normalized_label=node.normalized_label,
        description=node.description,
        document_id=node.document_id,
        mention_count=mc,
        document_count=dc,
    )


def _to_edge_response(
    edge: KnowledgeEdge,
    counts: dict[uuid.UUID, tuple[int, int]],
) -> GraphEdgeResponse:
    ec, dc = counts.get(edge.id, (0, 0))
    status = cast(EdgeProvenanceStatus, edge.provenance_status)
    return GraphEdgeResponse(
        id=edge.id,
        workspace_id=edge.workspace_id,
        source_node_id=edge.source_node_id,
        target_node_id=edge.target_node_id,
        relation=edge.relation,
        weight=float(edge.weight),
        confidence=None
        if status == "legacy_unverified"
        else (None if edge.confidence is None else float(edge.confidence)),
        provenance_status=status,
        evidence_count=0 if status == "legacy_unverified" else ec,
        document_count=0 if status == "legacy_unverified" else dc,
    )


class KnowledgeGraphService(BaseService):
    """Coordinates knowledge graph exploration, extraction, reprocessing, and cleanup."""

    def __init__(
        self,
        session: Session,
        generation_service: GeminiGenerationService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.generation = generation_service
        self.workspaces = WorkspaceRepository(session)
        self.documents = DocumentRepository(session)
        self.chunks = ChunkRepository(session)
        self.graph = KnowledgeGraphRepository(session)
        self.audit = ActivityLogRepository(session)

    def get_graph(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID | None = None,
        node_types: Sequence[GraphNodeType] = (),
        relation: str | None = None,
        q: str | None = None,
        include_documents: bool = True,
        include_legacy: bool = True,
        max_nodes: int = 100,
        max_edges: int = 200,
    ) -> GraphPayloadResponse:
        if document_id is not None:
            doc = self.documents.get_in_workspace(document_id, workspace_id=workspace_id)
            if doc is None:
                raise ResourceNotFoundError("Document was not found in this workspace.")

        clean_relation = relation.strip().lower() if relation and relation.strip() else None
        clean_query = q.strip() if q and q.strip() else None
        (
            nodes,
            edges,
            total_nodes,
            total_edges,
            verified_edge_count,
            legacy_edge_count,
            truncated,
            available_relations,
            counts_by_type,
        ) = self.graph.list_graph(
            workspace_id=workspace_id,
            document_id=document_id,
            node_types=node_types,
            relation=clean_relation,
            search_query=clean_query,
            include_documents=include_documents,
            include_legacy=include_legacy,
            max_nodes=max_nodes,
            max_edges=max_edges,
        )
        node_counts = self.graph.get_node_counts_map(
            workspace_id=workspace_id,
            node_ids=[n.id for n in nodes],
        )
        edge_counts = self.graph.get_edge_counts_map(
            workspace_id=workspace_id,
            edge_ids=[e.id for e in edges if e.provenance_status == "verified"],
        )
        return GraphPayloadResponse(
            workspace_id=workspace_id,
            nodes=[_to_node_response(n, node_counts) for n in nodes],
            edges=[_to_edge_response(e, edge_counts) for e in edges],
            total_nodes=total_nodes,
            total_edges=total_edges,
            verified_edge_count=verified_edge_count,
            legacy_edge_count=legacy_edge_count,
            truncated=truncated,
            available_relations=available_relations,
            counts_by_type=counts_by_type,
        )

    def get_node_detail(
        self,
        *,
        workspace_id: uuid.UUID,
        node_id: uuid.UUID,
        include_legacy: bool = True,
        mentions_limit: int = 20,
        mentions_offset: int = 0,
    ) -> GraphNodeDetailResponse:
        node = self.graph.get_node_in_workspace(workspace_id=workspace_id, node_id=node_id)
        if node is None:
            raise ResourceNotFoundError("Knowledge graph node was not found in this workspace.")

        edges, neighbors, edges_truncated = self.graph.get_node_neighbors(
            workspace_id=workspace_id,
            node_id=node_id,
            include_legacy=include_legacy,
        )
        all_node_ids = [node.id, *(n.id for n in neighbors)]
        node_counts = self.graph.get_node_counts_map(
            workspace_id=workspace_id,
            node_ids=all_node_ids,
        )
        edge_counts = self.graph.get_edge_counts_map(
            workspace_id=workspace_id,
            edge_ids=[e.id for e in edges if e.provenance_status == "verified"],
        )
        mention_rows, total_mentions = self.graph.list_node_mentions(
            workspace_id=workspace_id,
            node_id=node_id,
            limit=mentions_limit,
            offset=mentions_offset,
        )
        return GraphNodeDetailResponse(
            node=_to_node_response(node, node_counts),
            connected_edges=[_to_edge_response(e, edge_counts) for e in edges],
            neighbors=[_to_node_response(n, node_counts) for n in neighbors],
            edges_truncated=edges_truncated,
            mentions=[
                NodeMentionResponse(
                    id=m.id,
                    node_id=m.node_id,
                    document_id=m.document_id,
                    document_title=doc_title,
                    chunk_id=m.chunk_id,
                    chunk_index=chunk_idx,
                    page_or_slide_number=page_num,
                    heading_path=heading,
                    excerpt=m.excerpt,
                    excerpt_type=cast(GraphExcerptType, m.excerpt_type),
                    confidence=float(m.confidence),
                    source_sha256=m.source_sha256,
                )
                for m, doc_title, chunk_idx, page_num, heading in mention_rows
            ],
            mentions_total=total_mentions,
            mentions_limit=mentions_limit,
            mentions_offset=mentions_offset,
        )

    def get_edge_detail(
        self,
        *,
        workspace_id: uuid.UUID,
        edge_id: uuid.UUID,
        evidence_limit: int = 20,
        evidence_offset: int = 0,
    ) -> GraphEdgeDetailResponse:
        edge = self.graph.get_edge_in_workspace(workspace_id=workspace_id, edge_id=edge_id)
        if edge is None:
            raise ResourceNotFoundError("Knowledge graph edge was not found in this workspace.")
        src = self.graph.get_node_in_workspace(
            workspace_id=workspace_id,
            node_id=edge.source_node_id,
        )
        tgt = self.graph.get_node_in_workspace(
            workspace_id=workspace_id,
            node_id=edge.target_node_id,
        )
        if src is None or tgt is None:
            raise ResourceNotFoundError("Knowledge graph edge endpoints were not found.")

        node_counts = self.graph.get_node_counts_map(
            workspace_id=workspace_id,
            node_ids=[src.id, tgt.id],
        )
        if edge.provenance_status == "legacy_unverified":
            # Never fabricate chunk evidence for legacy edges.
            return GraphEdgeDetailResponse(
                edge=_to_edge_response(edge, {}),
                source_node=_to_node_response(src, node_counts),
                target_node=_to_node_response(tgt, node_counts),
                evidence=[],
                evidence_total=0,
                evidence_limit=evidence_limit,
                evidence_offset=evidence_offset,
            )

        edge_counts = self.graph.get_edge_counts_map(
            workspace_id=workspace_id,
            edge_ids=[edge.id],
        )
        ev_rows, total_ev = self.graph.list_edge_evidence(
            workspace_id=workspace_id,
            edge_id=edge.id,
            limit=evidence_limit,
            offset=evidence_offset,
        )
        return GraphEdgeDetailResponse(
            edge=_to_edge_response(edge, edge_counts),
            source_node=_to_node_response(src, node_counts),
            target_node=_to_node_response(tgt, node_counts),
            evidence=[
                EdgeEvidenceResponse(
                    id=ev.id,
                    edge_id=ev.edge_id,
                    document_id=ev.document_id,
                    document_title=doc_title,
                    chunk_id=ev.chunk_id,
                    chunk_index=chunk_idx,
                    page_or_slide_number=page_num,
                    heading_path=heading,
                    excerpt=ev.excerpt,
                    excerpt_type=cast(GraphExcerptType, ev.excerpt_type),
                    confidence=float(ev.confidence),
                    source_sha256=ev.source_sha256,
                )
                for ev, doc_title, chunk_idx, page_num, heading in ev_rows
            ],
            evidence_total=total_ev,
            evidence_limit=evidence_limit,
            evidence_offset=evidence_offset,
        )

    def list_document_statuses(
        self,
        *,
        workspace_id: uuid.UUID,
    ) -> DocumentGraphStatusListResponse:
        rows = self.graph.list_document_graph_statuses(workspace_id=workspace_id)
        items: list[DocumentGraphStatusItem] = []
        for doc, mention_cnt, ev_cnt in rows:
            status = cast(DocumentGraphStatus, doc.graph_status)
            is_stale = status == "stale" or (
                status == "indexed"
                and doc.indexed_sha256 is not None
                and doc.graph_indexed_sha256 != doc.indexed_sha256
            )
            items.append(
                DocumentGraphStatusItem(
                    document_id=doc.id,
                    title=doc.title,
                    processing_status=doc.processing_status.value,
                    indexed_sha256=doc.indexed_sha256,
                    graph_status=status,
                    graph_indexed_sha256=doc.graph_indexed_sha256,
                    graph_extracted_at=doc.graph_extracted_at,
                    graph_last_error=doc.graph_last_error,
                    is_stale=is_stale,
                    mention_count=mention_cnt,
                    edge_evidence_count=ev_cnt,
                )
            )
        return DocumentGraphStatusListResponse(workspace_id=workspace_id, documents=items)

    def _record_extraction_failure(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        expected_sha256: str | None,
        error_message: str,
    ) -> None:
        """Persist sanitized failure status only if ``indexed_sha256`` has not drifted."""
        try:
            self.session.rollback()
            if self.workspaces.get_by_id_for_update(workspace_id) is None:
                self.session.rollback()
                return
            doc = self.documents.get_by_id_for_update(
                document_id=document_id,
                workspace_id=workspace_id,
            )
            if doc is not None and doc.indexed_sha256 == expected_sha256:
                doc.graph_status = "failed"
                doc.graph_last_error = error_message[:500]
                self.session.commit()
            else:
                self.session.rollback()
        except Exception:
            self.session.rollback()

    def extract_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
        force: bool = False,
    ) -> GraphExtractResponse:
        # Phase A: Read document snapshot & check idempotency, then release DB tx.
        doc = self.documents.get_in_workspace(document_id, workspace_id=workspace_id)
        if doc is None:
            raise ResourceNotFoundError("Document was not found in this workspace.")

        is_ready = (
            doc.upload_status == DocumentUploadStatus.UPLOADED
            and bool(doc.storage_verified)
            and doc.processing_status == ProcessingStatus.INDEXED
        )
        if not is_ready:
            raise ConflictError(
                "Document must be fully indexed before extracting a knowledge graph.",
                code="DOCUMENT_NOT_INDEXED",
            )

        expected_sha256 = doc.indexed_sha256
        doc_title = doc.title

        if (
            not force
            and doc.graph_status == "indexed"
            and expected_sha256 is not None
            and doc.graph_indexed_sha256 == expected_sha256
        ):
            self.session.rollback()
            return GraphExtractResponse(
                workspace_id=workspace_id,
                document_id=document_id,
                status="indexed",
                skipped=True,
                source_sha256=expected_sha256,
            )

        db_chunks = self.chunks.list_for_document(
            workspace_id=workspace_id,
            document_id=document_id,
        )
        if not db_chunks:
            self.session.rollback()
            raise ConflictError(
                "Document has no indexed text chunks available for extraction.",
                code="DOCUMENT_CHUNKS_MISSING",
            )

        chunk_inputs = [
            GraphChunkInput(
                chunk_id=str(c.id),
                chunk_index=c.chunk_index,
                content=c.content,
                page_or_slide_number=c.page_or_slide_number,
                heading_path=c.heading_path,
            )
            for c, _doc in db_chunks
        ]
        selected_chunks, truncated = select_graph_chunks_evenly(chunk_inputs)
        # Release DB transaction/locks BEFORE external Gemini call.
        self.session.rollback()

        prompt = build_graph_extraction_prompt(
            document_title=doc_title,
            chunks=selected_chunks,
        )
        try:
            gen_result = self.generation.generate_json(
                prompt,
                schema=GRAPH_EXTRACTION_JSON_SCHEMA,
                system_instruction=GRAPH_EXTRACTION_SYSTEM_INSTRUCTION,
                tier="default",
                store=False,
            )
        except GeminiServiceError as exc:
            self._record_extraction_failure(
                workspace_id=workspace_id,
                document_id=document_id,
                expected_sha256=expected_sha256,
                error_message=exc.message,
            )
            raise NexoraError(
                exc.message,
                code=exc.code,
                status_code=exc.status_code,
            ) from exc

        verified = verify_graph_extraction(gen_result.data, selected_chunks)
        warnings = list(verified.warnings)
        if truncated:
            warnings.append(
                f"Sampled {len(selected_chunks)} of {len(chunk_inputs)} chunks for bounded "
                "extraction."
            )

        # Phase B: Atomic final write obeying workspace -> document lock order.
        try:
            if self.workspaces.get_by_id_for_update(workspace_id) is None:
                self.session.rollback()
                raise ResourceNotFoundError("Workspace was not found.")
            locked_doc = self.documents.get_by_id_for_update(
                document_id=document_id,
                workspace_id=workspace_id,
            )
            if locked_doc is None:
                self.session.rollback()
                raise ResourceNotFoundError("Document was not found in this workspace.")
            if (
                locked_doc.processing_status != ProcessingStatus.INDEXED
                or locked_doc.indexed_sha256 != expected_sha256
            ):
                self.session.rollback()
                raise ConflictError(
                    "Document changed during graph extraction; please retry.",
                    code="DOCUMENT_MODIFIED_RETRY",
                )

            now = datetime.now(UTC)

            # Step 1: Capture affected edge IDs BEFORE removing old document provenance.
            affected_edge_ids = capture_affected_edge_ids(
                self.session,
                workspace_id=workspace_id,
                document_id=document_id,
            )

            # Step 2: Remove previous document provenance & superseded legacy anchor links,
            # then upsert canonical nodes, document anchor node, edges, mentions, and evidence.
            self.graph.delete_document_provenance(
                workspace_id=workspace_id,
                document_id=document_id,
            )
            anchor_node = self.graph.upsert_document_anchor_node(
                workspace_id=workspace_id,
                document_id=document_id,
                label=locked_doc.title[:200],
                normalized_label=normalize_entity_label(locked_doc.title),
                now=now,
            )
            self.graph.delete_legacy_anchor_mentions_for_document(
                workspace_id=workspace_id,
                anchor_node_id=anchor_node.id,
            )

            canonical_nodes: dict[tuple[str, str], KnowledgeNode] = {}
            mention_rows: list[dict[str, object]] = []
            for entity in verified.entities:
                node_type = GraphNodeType(entity.node_type)
                node = self.graph.upsert_entity_node(
                    workspace_id=workspace_id,
                    node_type=node_type,
                    label=entity.label,
                    normalized_label=entity.normalized_label,
                    description=entity.description,
                    now=now,
                )
                canonical_nodes[(entity.node_type, entity.normalized_label)] = node
                for mention in entity.mentions:
                    mention_rows.append(
                        {
                            "id": uuid.uuid4(),
                            "workspace_id": workspace_id,
                            "node_id": node.id,
                            "document_id": document_id,
                            "chunk_id": uuid.UUID(mention.chunk_id),
                            "excerpt": mention.excerpt,
                            "excerpt_type": mention.excerpt_type,
                            "confidence": mention.confidence,
                            "source_sha256": expected_sha256,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
            self.graph.insert_node_mentions(mention_rows)

            evidence_rows: list[dict[str, object]] = []
            touched_edge_ids: set[uuid.UUID] = set()
            for v_edge in verified.edges:
                src_node = canonical_nodes.get((v_edge.source_type, v_edge.source_normalized_label))
                tgt_node = canonical_nodes.get((v_edge.target_type, v_edge.target_normalized_label))
                if src_node is None or tgt_node is None or src_node.id == tgt_node.id:
                    continue
                edge = self.graph.upsert_verified_edge(
                    workspace_id=workspace_id,
                    source_node_id=src_node.id,
                    target_node_id=tgt_node.id,
                    relation=v_edge.relation,
                    now=now,
                )
                touched_edge_ids.add(edge.id)
                affected_edge_ids.add(edge.id)
                for ev in v_edge.evidence:
                    evidence_rows.append(
                        {
                            "id": uuid.uuid4(),
                            "workspace_id": workspace_id,
                            "edge_id": edge.id,
                            "document_id": document_id,
                            "chunk_id": uuid.UUID(ev.chunk_id),
                            "excerpt": ev.excerpt,
                            "excerpt_type": ev.excerpt_type,
                            "confidence": ev.confidence,
                            "source_sha256": expected_sha256,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
            self.graph.insert_edge_evidence(evidence_rows)
            self.session.flush()

            # Steps 3–5: Delete empty verified edges, recalculate surviving edges, prune orphans.
            cleanup = run_post_provenance_cleanup(
                self.session,
                workspace_id=workspace_id,
                affected_edge_ids=affected_edge_ids,
            )

            # Step 6: Update document graph extraction status and hashes.
            locked_doc.graph_status = "indexed"
            locked_doc.graph_indexed_sha256 = expected_sha256
            locked_doc.graph_extracted_at = now
            locked_doc.graph_last_error = None

            # Step 7: Record metadata-only audit event.
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="knowledge_graph.extracted",
                resource_type="document",
                resource_id=document_id,
                metadata={
                    "model": gen_result.model,
                    "source_sha256": expected_sha256,
                    "force": force,
                    "node_count": len(canonical_nodes),
                    "edge_count": len(touched_edge_ids),
                    "mention_count": len(mention_rows),
                    "evidence_count": len(evidence_rows),
                    "edges_removed": cleanup.edges_removed,
                    "edges_recalculated": cleanup.edges_recalculated,
                    "nodes_removed": cleanup.nodes_removed,
                    "truncated": truncated,
                },
            )
            self.session.commit()
            return GraphExtractResponse(
                workspace_id=workspace_id,
                document_id=document_id,
                status=cast(Literal["indexed"], "indexed"),
                skipped=False,
                model=gen_result.model,
                source_sha256=expected_sha256,
                node_count=len(canonical_nodes),
                edge_count=len(touched_edge_ids),
                mention_count=len(mention_rows),
                evidence_count=len(evidence_rows),
                warnings=warnings,
            )
        except NexoraError:
            raise
        except Exception:
            self.session.rollback()
            raise

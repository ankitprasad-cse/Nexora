"""Offline RAG similarity-threshold calibration CLI (Phase 17 M4).

Usage from ``backend/``:
    python -m app.cli.rag_eval validate --dataset eval.json
    python -m app.cli.rag_eval evaluate --dataset eval.json --snapshots snap.json \\
        --mode hybrid --format both --output-json out.json --output-md out.md
    python -m app.cli.rag_eval evaluate --dataset eval.json --workspace-id <uuid> \\
        --mode hybrid [--per-threshold-sql] [--fail-on-missing]

Safety & honesty guarantees:
- Offline CLI only (zero HTTP endpoints).
- Never modifies ``rag_min_similarity_score`` or any production configuration.
- Strictly read-only in live PostgreSQL mode (no INSERT/UPDATE/DELETE/DDL/commit).
- Enforces existing workspace-scoped repository filters for both retrieval and missing-ID checks.
- Reports counts only for missing/inaccessible expected IDs (never raw UUID lists, document
  contents, titles, raw query text, raw workspace IDs, API keys, or credentials).
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TextIO

from app.services.rag_eval_math import (
    BASELINE_THRESHOLD,
    DEFAULT_CANDIDATE_POOL_SIZE,
    DEFAULT_MIN_QUERIES,
    DEFAULT_RRF_K,
    DEFAULT_THRESHOLDS,
    DEFAULT_TOP_K,
    HNSW_APPROXIMATE_NOTE,
    MAX_HYBRID_POOL_CAP,
    EvalMode,
    EvalQuery,
    EvalValidationError,
    ExecutionMode,
    KeywordCandidateRecord,
    MissingExpectedCounts,
    QuerySnapshot,
    SemanticCandidateRecord,
    evaluate_thresholds,
    format_report_json,
    format_report_markdown,
    parse_candidate_snapshots,
    parse_eval_dataset,
    parse_thresholds,
    sha256_text,
)
from app.services.retrieval_math import clamp_unit_score, cosine_distance_to_similarity

MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024


class LiveEvalBackend(Protocol):
    """Injectable strictly read-only live retrieval backend for CLI execution and tests."""

    embedding_model: str
    embedding_dimensions: int

    def verify_collection_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> bool: ...

    def embed_query(self, query: str) -> list[float]: ...

    def search_semantic(
        self,
        *,
        workspace_id: uuid.UUID,
        query_embedding: list[float],
        limit: int,
        min_similarity: float,
        query: EvalQuery,
    ) -> tuple[SemanticCandidateRecord, ...]: ...

    def search_keyword(
        self,
        *,
        workspace_id: uuid.UUID,
        query_text: str,
        limit: int,
        query: EvalQuery,
    ) -> tuple[KeywordCandidateRecord, ...]: ...

    def inspect_missing_expected(
        self,
        *,
        workspace_id: uuid.UUID,
        queries: Sequence[EvalQuery],
        mode: EvalMode = "semantic",
    ) -> MissingExpectedCounts: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class LiveRuntimeConfig:
    embedding_model: str
    embedding_dimensions: int
    max_query_chars: int
    default_top_k: int
    default_pool_size: int
    default_rrf_k: int
    warning: str | None = None


class _SqlAlchemyLiveEvalBackend:
    """Strictly read-only wrapper over existing workspace-scoped repositories and Gemini."""

    def __init__(self, *, session: Any, embeddings: Any, settings: Any) -> None:
        from app.repositories.tenant import ChunkRepository, CollectionRepository

        self._session = session
        self._embeddings = embeddings
        self.embedding_model = str(settings.gemini_embedding_model)
        self.embedding_dimensions = int(settings.embedding_dimensions)
        self._enforce_read_only_transaction()
        self._chunks = ChunkRepository(session)
        self._collections = CollectionRepository(session)

    def _enforce_read_only_transaction(self) -> None:
        from sqlalchemy import text

        bind = getattr(self._session, "bind", None)
        if bind is None:
            get_bind = getattr(self._session, "get_bind", None)
            if callable(get_bind):
                try:
                    bind = get_bind()
                except Exception:
                    bind = None
        dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect_name is None or dialect_name == "postgresql":
            self._session.execute(text("SET TRANSACTION READ ONLY"))

    def verify_collection_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> bool:
        return bool(
            self._collections.exists_in_workspace(
                collection_id=collection_id,
                workspace_id=workspace_id,
            )
        )

    def embed_query(self, query: str) -> list[float]:
        return self._embeddings.embed_query(query)

    def search_semantic(
        self,
        *,
        workspace_id: uuid.UUID,
        query_embedding: list[float],
        limit: int,
        min_similarity: float,
        query: EvalQuery,
    ) -> tuple[SemanticCandidateRecord, ...]:
        from app.models.enums import DocumentFormat

        fmt = DocumentFormat(query.doc_format) if query.doc_format is not None else None
        rows = self._chunks.search_semantic(
            workspace_id=workspace_id,
            query_embedding=query_embedding,
            limit=limit,
            offset=0,
            min_similarity=min_similarity,
            collection_id=query.collection_id,
            document_ids=query.document_ids or None,
            doc_format=fmt,
            tag_ids=query.tag_ids or None,
        )
        seen_chunks: set[uuid.UUID] = set()
        deduped: list[SemanticCandidateRecord] = []
        for chunk, doc, distance in rows:
            if chunk.id in seen_chunks:
                continue
            seen_chunks.add(chunk.id)
            deduped.append(
                SemanticCandidateRecord(
                    chunk_id=chunk.id,
                    document_id=doc.id,
                    rank=len(deduped) + 1,
                    similarity_score=cosine_distance_to_similarity(distance),
                )
            )
        return tuple(deduped)

    def search_keyword(
        self,
        *,
        workspace_id: uuid.UUID,
        query_text: str,
        limit: int,
        query: EvalQuery,
    ) -> tuple[KeywordCandidateRecord, ...]:
        from app.models.enums import DocumentFormat

        fmt = DocumentFormat(query.doc_format) if query.doc_format is not None else None
        rows = self._chunks.search_keyword(
            workspace_id=workspace_id,
            search_text=query_text,
            limit=limit,
            offset=0,
            collection_id=query.collection_id,
            document_ids=query.document_ids or None,
            doc_format=fmt,
            tag_ids=query.tag_ids or None,
        )
        return tuple(
            KeywordCandidateRecord(
                chunk_id=chunk.id,
                document_id=doc.id,
                rank=idx,
                keyword_score=clamp_unit_score(rank_score),
            )
            for idx, (chunk, doc, rank_score) in enumerate(rows, start=1)
        )

    def inspect_missing_expected(
        self,
        *,
        workspace_id: uuid.UUID,
        queries: Sequence[EvalQuery],
        mode: EvalMode = "semantic",
    ) -> MissingExpectedCounts:
        """Check expected IDs strictly inside ``workspace_id`` using shared access filters.

        Distinguishes records excluded by per-query scope filters from genuinely ineligible
        records (status/storage/index/embedding). Never issues cross-workspace queries and
        returns privacy-safe counts only so nonexistent and other-workspace IDs remain
        indistinguishable.
        """
        from sqlalchemy import or_, select

        from app.models.enums import DocumentFormat
        from app.models.knowledge import Document, DocumentChunk

        exp_chunks_total = 0
        missing_chunks_total = 0
        out_of_scope_chunks_total = 0
        ineligible_chunks_total = 0
        exp_docs_total = 0
        missing_docs_total = 0
        out_of_scope_docs_total = 0
        ineligible_docs_total = 0
        per_q_missing_chunks: dict[str, int] = {}
        per_q_missing_docs: dict[str, int] = {}

        def _chunk_elig_stmt(
            *,
            collection_id: uuid.UUID | None,
            document_ids: Sequence[uuid.UUID] | None,
            doc_format: DocumentFormat | None,
            tag_ids: Sequence[uuid.UUID] | None,
        ) -> Any:
            stmt = self._chunks.apply_chunk_access_filters(
                select(DocumentChunk.id),
                workspace_id=workspace_id,
                collection_id=collection_id,
                document_ids=document_ids,
                doc_format=doc_format,
                tag_ids=tag_ids,
                require_embedding=(mode == "semantic"),
            )
            if mode == "hybrid":
                stmt = stmt.where(
                    or_(
                        DocumentChunk.embedding.is_not(None),
                        DocumentChunk.search_vector.is_not(None),
                    )
                )
            return stmt

        for q in queries:
            if q.expect_empty:
                continue
            fmt = DocumentFormat(q.doc_format) if q.doc_format is not None else None

            if q.expected_chunk_ids:
                chunk_id_list = list(q.expected_chunk_ids)
                exp_chunks_total += len(chunk_id_list)
                elig_stmt = _chunk_elig_stmt(
                    collection_id=q.collection_id,
                    document_ids=q.document_ids or None,
                    doc_format=fmt,
                    tag_ids=q.tag_ids or None,
                ).where(DocumentChunk.id.in_(chunk_id_list))
                eligible_ids = set(self._session.execute(elig_stmt).scalars().all())
                absent_ids = [cid for cid in chunk_id_list if cid not in eligible_ids]
                if absent_ids:
                    missing_chunks_total += len(absent_ids)
                    per_q_missing_chunks[q.query_id] = len(absent_ids)
                    unscoped_stmt = _chunk_elig_stmt(
                        collection_id=None,
                        document_ids=None,
                        doc_format=None,
                        tag_ids=None,
                    ).where(DocumentChunk.id.in_(absent_ids))
                    unscoped_elig_ids = set(self._session.execute(unscoped_stmt).scalars().all())
                    out_of_scope_chunks_total += len(unscoped_elig_ids)
                    remaining_ids = [cid for cid in absent_ids if cid not in unscoped_elig_ids]
                    if remaining_ids:
                        # Strictly workspace-scoped count of existing but genuinely ineligible rows.
                        in_ws_stmt = select(DocumentChunk.id).where(
                            DocumentChunk.workspace_id == workspace_id,
                            DocumentChunk.id.in_(remaining_ids),
                        )
                        in_ws_ids = set(self._session.execute(in_ws_stmt).scalars().all())
                        ineligible_chunks_total += len(in_ws_ids)

            if q.expected_document_ids:
                doc_id_list = list(q.expected_document_ids)
                exp_docs_total += len(doc_id_list)
                doc_stmt = self._chunks.apply_document_access_filters(
                    select(Document.id),
                    workspace_id=workspace_id,
                    collection_id=q.collection_id,
                    document_ids=q.document_ids or None,
                    doc_format=fmt,
                    tag_ids=q.tag_ids or None,
                ).where(Document.id.in_(doc_id_list))
                eligible_doc_ids = set(self._session.execute(doc_stmt).scalars().all())
                absent_doc_ids = [did for did in doc_id_list if did not in eligible_doc_ids]
                if absent_doc_ids:
                    missing_docs_total += len(absent_doc_ids)
                    per_q_missing_docs[q.query_id] = len(absent_doc_ids)
                    unscoped_doc_stmt = self._chunks.apply_document_access_filters(
                        select(Document.id),
                        workspace_id=workspace_id,
                    ).where(Document.id.in_(absent_doc_ids))
                    unscoped_doc_ids = set(self._session.execute(unscoped_doc_stmt).scalars().all())
                    out_of_scope_docs_total += len(unscoped_doc_ids)
                    remaining_doc_ids = [
                        did for did in absent_doc_ids if did not in unscoped_doc_ids
                    ]
                    if remaining_doc_ids:
                        # Strictly workspace-scoped count of existing but genuinely ineligible docs.
                        in_ws_doc_stmt = select(Document.id).where(
                            Document.workspace_id == workspace_id,
                            Document.id.in_(remaining_doc_ids),
                        )
                        in_ws_doc_ids = set(self._session.execute(in_ws_doc_stmt).scalars().all())
                        ineligible_docs_total += len(in_ws_doc_ids)

        return MissingExpectedCounts(
            expected_chunks_total=exp_chunks_total,
            missing_or_inaccessible_chunks=missing_chunks_total,
            in_workspace_out_of_scope_chunks=out_of_scope_chunks_total,
            in_workspace_ineligible_chunks=ineligible_chunks_total,
            expected_documents_total=exp_docs_total,
            missing_or_inaccessible_documents=missing_docs_total,
            in_workspace_out_of_scope_documents=out_of_scope_docs_total,
            in_workspace_ineligible_documents=ineligible_docs_total,
            checked=True,
            per_query_missing_chunks=per_q_missing_chunks,
            per_query_missing_documents=per_q_missing_docs,
        )

    def close(self) -> None:
        # Strictly read-only: always roll back before closing, never commit.
        with suppress(Exception):
            self._session.rollback()
        self._session.close()


def _load_runtime_defaults() -> LiveRuntimeConfig:
    try:
        from app.core.config import get_settings

        settings = get_settings()
        return LiveRuntimeConfig(
            embedding_model=str(settings.gemini_embedding_model),
            embedding_dimensions=int(settings.embedding_dimensions),
            max_query_chars=int(settings.gemini_max_query_chars),
            default_top_k=int(settings.rag_chat_top_k),
            default_pool_size=int(settings.rag_candidate_pool_size),
            default_rrf_k=int(settings.rag_rrf_k),
        )
    except ImportError:
        return LiveRuntimeConfig(
            embedding_model="gemini-embedding-2",
            embedding_dimensions=1536,
            max_query_chars=4000,
            default_top_k=DEFAULT_TOP_K,
            default_pool_size=DEFAULT_CANDIDATE_POOL_SIZE,
            default_rrf_k=DEFAULT_RRF_K,
        )
    except Exception as exc:
        return LiveRuntimeConfig(
            embedding_model="gemini-embedding-2",
            embedding_dimensions=1536,
            max_query_chars=4000,
            default_top_k=DEFAULT_TOP_K,
            default_pool_size=DEFAULT_CANDIDATE_POOL_SIZE,
            default_rrf_k=DEFAULT_RRF_K,
            warning=(
                f"Failed to load runtime settings ({type(exc).__name__}); using fallback defaults."
            ),
        )


def _default_open_live_backend() -> LiveEvalBackend | None:
    from app.core.config import get_settings
    from app.db.session import get_session_factory
    from app.services.embedding_service import GeminiEmbeddingService

    settings = get_settings()
    factory = get_session_factory(settings)
    if factory is None:
        return None
    session = factory()
    try:
        embeddings = GeminiEmbeddingService(settings=settings)
        return _SqlAlchemyLiveEvalBackend(session=session, embeddings=embeddings, settings=settings)
    except Exception:
        with suppress(Exception):
            session.rollback()
        with suppress(Exception):
            session.close()
        raise


def _build_parser() -> argparse.ArgumentParser:
    default_grid = ",".join(f"{t:.2f}" for t in DEFAULT_THRESHOLDS)
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.rag_eval",
        description=(
            "Offline RAG similarity-threshold calibration harness (read-only; never changes "
            "production config).\n\n"
            f"Default thresholds include the {BASELINE_THRESHOLD:.2f} baseline ({default_grid}). "
            f"Custom --thresholds preserve exact values: if {BASELINE_THRESHOLD:.2f} is omitted, "
            "a warning is emitted unless --no-baseline is passed.\n\n"
            f"Note: {HNSW_APPROXIMATE_NOTE}"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    val_cmd = sub.add_parser(
        "validate",
        help="Validate an evaluation dataset JSON file offline (no DB or Gemini calls).",
    )
    val_cmd.add_argument("--dataset", required=True, help="Path to evaluation dataset JSON.")
    val_cmd.add_argument(
        "--max-query-chars",
        type=int,
        default=None,
        help="Override maximum query character length (defaults to GEMINI_MAX_QUERY_CHARS).",
    )

    eval_cmd = sub.add_parser(
        "evaluate",
        help="Evaluate similarity thresholds using offline snapshots or read-only live workspace.",
    )
    eval_cmd.add_argument("--dataset", required=True, help="Path to evaluation dataset JSON.")

    source_group = eval_cmd.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--snapshots",
        help="Path to versioned offline candidate snapshot JSON (zero DB / Gemini calls).",
    )
    source_group.add_argument(
        "--workspace-id",
        help="Target workspace UUID for strictly read-only live Neon + Gemini evaluation.",
    )

    eval_cmd.add_argument(
        "--mode",
        choices=("semantic", "hybrid"),
        default="hybrid",
        help="Retrieval mode: 'semantic' isolates threshold; 'hybrid' applies RRF fusion.",
    )
    eval_cmd.add_argument(
        "--thresholds",
        default=None,
        help=(
            f"Comma-separated thresholds in [0.0, 1.0]. Default: {default_grid}. "
            f"Custom lists never silently insert {BASELINE_THRESHOLD:.2f}."
        ),
    )
    eval_cmd.add_argument(
        "--no-baseline",
        action="store_true",
        help=f"Suppress {BASELINE_THRESHOLD:.2f} baseline comparison deltas and warnings.",
    )
    eval_cmd.add_argument("--top-k", type=int, default=None, help="Cutoff K (default: 6).")
    eval_cmd.add_argument(
        "--candidate-pool-size",
        type=int,
        default=None,
        help="Candidate pool size per channel (default: 40, max: 250).",
    )
    eval_cmd.add_argument(
        "--max-query-chars",
        type=int,
        default=None,
        help="Override maximum query character length (defaults to GEMINI_MAX_QUERY_CHARS).",
    )
    eval_cmd.add_argument("--rrf-k", type=int, default=None, help="RRF constant k (default: 60).")
    eval_cmd.add_argument(
        "--min-queries",
        type=int,
        default=DEFAULT_MIN_QUERIES,
        help=(
            f"Minimum positive queries per granularity (chunk & doc independently; "
            f"default: {DEFAULT_MIN_QUERIES})."
        ),
    )
    eval_cmd.add_argument(
        "--per-threshold-sql",
        action="store_true",
        help=(
            "Live mode only: execute semantic SQL independently per threshold instead of "
            "single-query pooling at min(thresholds)."
        ),
    )
    eval_cmd.add_argument(
        "--fail-on-missing",
        action="store_true",
        help="Live mode only: exit code 1 when missing/inaccessible expected IDs are detected.",
    )
    eval_cmd.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "markdown", "both"),
        default="markdown",
        help="Stdout report format when output file paths are not given (default: markdown).",
    )
    eval_cmd.add_argument("--output-json", help="Write JSON report to this file path.")
    eval_cmd.add_argument("--output-md", help="Write Markdown report to this file path.")
    return parser


def _parse_workspace_uuid(raw_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw_id.strip())
    except ValueError:
        raise EvalValidationError("Argument '--workspace-id' must be a valid UUID.") from None


def _write_text_file(path_str: str, content: str) -> None:
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content + "\n", encoding="utf-8")


def _read_file_bytes(
    path_str: str,
    *,
    label: str,
    max_bytes: int = MAX_INPUT_FILE_BYTES,
) -> bytes:
    path = Path(path_str)
    if not path.is_file():
        raise EvalValidationError(f"{label} file not found.")
    if path.stat().st_size > max_bytes:
        raise EvalValidationError(f"{label} exceeds maximum allowed size ({max_bytes} bytes).")
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise EvalValidationError(f"{label} exceeds maximum allowed size ({max_bytes} bytes).")
    return data


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    open_backend: Callable[[], LiveEvalBackend | None] | None = None,
    clock: Callable[[], datetime] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute the RAG calibration CLI and return a POSIX exit code."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    try:
        args = _build_parser().parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    defaults = _load_runtime_defaults()
    now_fn = clock or (lambda: datetime.now(UTC))

    try:
        if args.command == "validate":
            max_chars = (
                args.max_query_chars
                if args.max_query_chars is not None
                else defaults.max_query_chars
            )
            if max_chars < 1:
                raise EvalValidationError("Argument '--max-query-chars' must be >= 1.")
            dataset_bytes = _read_file_bytes(args.dataset, label="Evaluation dataset")
            dataset, warnings = parse_eval_dataset(dataset_bytes, max_query_chars=max_chars)
            if defaults.warning:
                warnings.insert(0, defaults.warning)
            for warn in warnings:
                print(f"Warning: {warn}", file=err)
            chunk_q = sum(1 for q in dataset.queries if not q.expect_empty and q.expected_chunk_ids)
            doc_q = sum(
                1 for q in dataset.queries if not q.expect_empty and q.expected_document_ids
            )
            neg_q = sum(1 for q in dataset.queries if q.expect_empty)
            print(
                f"VALID dataset_id={dataset.dataset_id} "
                f"dataset_sha256={dataset.dataset_sha256} "
                f"total={len(dataset.queries)} "
                f"chunk_labeled={chunk_q} doc_labeled={doc_q} negative={neg_q}",
                file=out,
            )
            return 0

        if args.command != "evaluate":
            print(f"Error: unsupported command '{args.command}'.", file=err)
            return 2

        if args.snapshots is not None and args.per_threshold_sql:
            raise EvalValidationError(
                "Argument '--per-threshold-sql' cannot be used with '--snapshots'."
            )
        if args.snapshots is not None and args.fail_on_missing:
            raise EvalValidationError(
                "Argument '--fail-on-missing' requires live '--workspace-id' mode."
            )

        mode: EvalMode = args.mode
        thresholds, baseline_present, warnings = parse_thresholds(
            args.thresholds,
            no_baseline=args.no_baseline,
        )
        if defaults.warning:
            warnings.insert(0, defaults.warning)
        baseline_enabled = not args.no_baseline
        top_k = args.top_k if args.top_k is not None else defaults.default_top_k
        pool_size = (
            args.candidate_pool_size
            if args.candidate_pool_size is not None
            else defaults.default_pool_size
        )
        rrf_k = args.rrf_k if args.rrf_k is not None else defaults.default_rrf_k
        min_queries = args.min_queries
        max_chars = (
            args.max_query_chars if args.max_query_chars is not None else defaults.max_query_chars
        )
        if top_k < 1 or pool_size < 1 or pool_size > MAX_HYBRID_POOL_CAP or rrf_k < 1:
            raise EvalValidationError(
                f"Require top_k >= 1, 1 <= candidate_pool_size <= {MAX_HYBRID_POOL_CAP}, "
                "and rrf_k >= 1."
            )
        if min_queries < 1:
            raise EvalValidationError("Argument '--min-queries' must be >= 1.")
        if max_chars < 1:
            raise EvalValidationError("Argument '--max-query-chars' must be >= 1.")

        dataset_bytes = _read_file_bytes(args.dataset, label="Evaluation dataset")
        dataset, ds_warnings = parse_eval_dataset(
            dataset_bytes,
            max_query_chars=max_chars,
        )
        warnings.extend(ds_warnings)

        if args.snapshots is not None:
            snap_bytes = _read_file_bytes(args.snapshots, label="Candidate snapshot")
            snapshot, snap_warnings = parse_candidate_snapshots(
                snap_bytes,
                dataset=dataset,
                requested_min_threshold=min(thresholds),
            )
            warnings.extend(snap_warnings)
            if top_k > snapshot.candidate_pool_size:
                raise EvalValidationError(
                    f"Argument '--top-k' ({top_k}) cannot exceed snapshot "
                    f"candidate_pool_size ({snapshot.candidate_pool_size})."
                )
            if snapshot.embedding_dimensions != defaults.embedding_dimensions:
                warnings.append(
                    f"Snapshot embedding_dimensions ({snapshot.embedding_dimensions}) does not "
                    f"match configured architecture default ({defaults.embedding_dimensions})."
                )
            snapshot_missing = MissingExpectedCounts(
                expected_chunks_total=sum(
                    len(q.expected_chunk_ids) for q in dataset.queries if not q.expect_empty
                ),
                expected_documents_total=sum(
                    len(q.expected_document_ids) for q in dataset.queries if not q.expect_empty
                ),
                checked=False,
            )
            report = evaluate_thresholds(
                dataset=dataset,
                candidates_by_query=snapshot.queries,
                semantic_by_query_threshold=None,
                mode=mode,
                retrieval_execution_mode="snapshot_replay",
                thresholds=thresholds,
                baseline_enabled=baseline_enabled,
                baseline_present=baseline_present,
                top_k=top_k,
                candidate_pool_size=snapshot.candidate_pool_size,
                rrf_k=rrf_k,
                embedding_model=snapshot.embedding_model,
                embedding_dimensions=snapshot.embedding_dimensions,
                source="snapshots",
                snapshots_sha256=snapshot.snapshots_sha256,
                workspace_id_sha256=None,
                min_queries=min_queries,
                missing_expected=snapshot_missing,
                evaluation_timestamp=now_fn(),
                warnings=warnings,
            )
        else:
            if top_k > MAX_HYBRID_POOL_CAP:
                raise EvalValidationError(
                    f"Argument '--top-k' ({top_k}) cannot exceed maximum candidate pool cap "
                    f"({MAX_HYBRID_POOL_CAP})."
                )
            workspace_id = _parse_workspace_uuid(args.workspace_id)
            backend_opener = open_backend or _default_open_live_backend
            backend = backend_opener()
            if backend is None:
                print("Error: DATABASE_URL is not configured.", file=err)
                return 1
            try:
                effective_pool = min(MAX_HYBRID_POOL_CAP, max(pool_size, top_k))
                if top_k > pool_size:
                    warnings.append(
                        f"Requested top_k ({top_k}) exceeds candidate_pool_size ({pool_size}); "
                        f"expanded effective candidate pool to {effective_pool}."
                    )
                checked_collections: set[uuid.UUID] = set()
                for q in dataset.queries:
                    if q.collection_id is not None and q.collection_id not in checked_collections:
                        if not backend.verify_collection_in_workspace(
                            workspace_id=workspace_id,
                            collection_id=q.collection_id,
                        ):
                            print(
                                f"Error: collection filter for query '{q.query_id}' "
                                "was not found in the target workspace.",
                                file=err,
                            )
                            return 1
                        checked_collections.add(q.collection_id)

                missing_counts = backend.inspect_missing_expected(
                    workspace_id=workspace_id,
                    queries=dataset.queries,
                    mode=mode,
                )

                exec_mode: ExecutionMode = (
                    "per_threshold_sql" if args.per_threshold_sql else "single_query_pool"
                )
                candidates_by_query: dict[str, QuerySnapshot] = {}
                sem_by_q_t: dict[tuple[str, float], tuple[SemanticCandidateRecord, ...]] | None = (
                    {} if args.per_threshold_sql else None
                )
                min_t = min(thresholds)

                for q in dataset.queries:
                    query_vec = backend.embed_query(q.query)
                    if sem_by_q_t is not None:
                        for t in thresholds:
                            sem_by_q_t[(q.query_id, t)] = backend.search_semantic(
                                workspace_id=workspace_id,
                                query_embedding=query_vec,
                                limit=effective_pool,
                                min_similarity=t,
                                query=q,
                            )
                        sem_default: tuple[SemanticCandidateRecord, ...] = ()
                    else:
                        sem_default = backend.search_semantic(
                            workspace_id=workspace_id,
                            query_embedding=query_vec,
                            limit=effective_pool,
                            min_similarity=min_t,
                            query=q,
                        )

                    kw_rows: tuple[KeywordCandidateRecord, ...] = ()
                    if mode == "hybrid":
                        kw_rows = backend.search_keyword(
                            workspace_id=workspace_id,
                            query_text=q.query,
                            limit=effective_pool,
                            query=q,
                        )
                    candidates_by_query[q.query_id] = QuerySnapshot(
                        query_id=q.query_id,
                        semantic_candidates=sem_default,
                        keyword_candidates=kw_rows,
                    )

                report = evaluate_thresholds(
                    dataset=dataset,
                    candidates_by_query=candidates_by_query,
                    semantic_by_query_threshold=sem_by_q_t,
                    mode=mode,
                    retrieval_execution_mode=exec_mode,
                    thresholds=thresholds,
                    baseline_enabled=baseline_enabled,
                    baseline_present=baseline_present,
                    top_k=top_k,
                    candidate_pool_size=effective_pool,
                    rrf_k=rrf_k,
                    embedding_model=backend.embedding_model,
                    embedding_dimensions=backend.embedding_dimensions,
                    source="postgres",
                    snapshots_sha256=None,
                    workspace_id_sha256=sha256_text(str(workspace_id)),
                    min_queries=min_queries,
                    missing_expected=missing_counts,
                    evaluation_timestamp=now_fn(),
                    warnings=warnings,
                )
            finally:
                backend.close()

        for warn in report.warnings:
            print(f"Warning: {warn}", file=err)

        json_text = format_report_json(report)
        md_text = format_report_markdown(report)

        wrote_file = False
        if args.output_json:
            _write_text_file(args.output_json, json_text)
            wrote_file = True
        if args.output_md:
            _write_text_file(args.output_md, md_text)
            wrote_file = True

        if not wrote_file:
            if args.output_format == "json":
                print(json_text, file=out)
            elif args.output_format == "markdown":
                print(md_text, file=out)
            else:
                print(json_text, file=out)
                print("", file=out)
                print(md_text, file=out)

        if args.fail_on_missing and (
            report.missing_expected.missing_or_inaccessible_chunks > 0
            or report.missing_expected.missing_or_inaccessible_documents > 0
        ):
            print(
                "Error: missing or inaccessible expected IDs detected (--fail-on-missing).",
                file=err,
            )
            return 1
        return 0

    except EvalValidationError as exc:
        print(f"Validation error: {exc}", file=err)
        return 2
    except Exception as exc:
        print(f"Error: rag_eval failed ({type(exc).__name__}).", file=err)
        return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()

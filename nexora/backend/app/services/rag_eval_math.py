"""Pure stdlib RAG similarity-threshold evaluation math, validators, and formatters (M4).

Design & safety invariants:
- Zero SQLAlchemy, FastAPI, Pydantic, or Gemini imports so every metric, validator, and
  formatter is deterministically testable without database or network dependencies.
- Reuses ``app.services.retrieval_math`` (``fuse_rrf_rankings``, ``clamp_unit_score``,
  ``normalize_query_text``) so offline replay matches production hybrid RRF semantics.
- Strict privacy: reports never emit raw query text, document content, snippets, titles,
  filenames, raw workspace/user IDs, raw missing expected UUID lists, or credentials.
- Strict honesty: missing/inaccessible expected IDs remain in the ground-truth denominator,
  and recommendations are suppressed per granularity whenever ``insufficient_data`` is True.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.services.retrieval_math import (
    RetrievalCandidate,
    clamp_unit_score,
    fuse_rrf_rankings,
    normalize_query_text,
)

EvalMode = Literal["semantic", "hybrid"]
ExecutionMode = Literal["snapshot_replay", "single_query_pool", "per_threshold_sql"]
GranularityName = Literal["chunk_level", "document_level"]

DATASET_SCHEMA_VERSION = 1
SNAPSHOT_SCHEMA_VERSION = 1
BASELINE_THRESHOLD = 0.35
DEFAULT_THRESHOLDS: tuple[float, ...] = (0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75)
DEFAULT_MIN_QUERIES = 10
DEFAULT_TOP_K = 6
DEFAULT_RRF_K = 60
DEFAULT_CANDIDATE_POOL_SIZE = 40
MAX_HYBRID_POOL_CAP = 250
SQL_SIMILARITY_BOUNDARY_TOLERANCE = 1e-12

HNSW_APPROXIMATE_NOTE = (
    "pgvector HNSW (ix_document_chunks_embedding_hnsw, m=16, ef_construction=64) is an "
    "approximate nearest-neighbour index. Neither single-query pooling nor per-threshold SQL "
    "guarantees exact ground-truth nearest-neighbour rankings; separate per-threshold SQL runs "
    "may return slightly different candidate sets due to approximate traversal and pre-rank "
    "filtering interactions."
)

MISSING_ID_ISOLATION_NOTE = (
    "Expected IDs absent from the workspace-scoped eligible set remain in the original "
    "ground-truth denominator. Without cross-workspace queries, genuinely missing/deleted IDs "
    "and IDs belonging to another workspace are deliberately indistinguishable to prevent "
    "tenant existence leaks."
)

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_LOWER_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DATASET_ROOT_KEYS = frozenset({"schema_version", "dataset_id", "description", "queries"})
_DATASET_QUERY_KEYS = frozenset(
    {
        "query_id",
        "query",
        "expected_chunk_ids",
        "expected_document_ids",
        "expect_empty",
        "collection_id",
        "document_ids",
        "format",
        "tag_ids",
    }
)
_SNAPSHOT_ROOT_KEYS = frozenset(
    {
        "schema_version",
        "snapshot_id",
        "dataset_id",
        "dataset_sha256",
        "created_at",
        "embedding_model",
        "embedding_dimensions",
        "candidate_pool_size",
        "min_similarity_floor",
        "queries",
    }
)
_SNAPSHOT_QUERY_KEYS = frozenset({"query_id", "semantic_candidates", "keyword_candidates"})
_SEMANTIC_CAND_KEYS = frozenset({"chunk_id", "document_id", "rank", "similarity_score"})
_KEYWORD_CAND_KEYS = frozenset({"chunk_id", "document_id", "rank", "keyword_score"})
_ALLOWED_FORMATS = frozenset({"pdf", "docx", "pptx", "txt", "md"})


class EvalValidationError(ValueError):
    """Raised when evaluation datasets, snapshots, or CLI parameters fail validation."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def require_sha256_lower_hex(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _SHA256_LOWER_HEX_RE.match(value):
        raise EvalValidationError(
            f"Field '{field_name}' must be exactly 64 lowercase hexadecimal characters."
        )
    return value


def _reject_json_constant(token: str) -> Any:
    raise EvalValidationError(f"Non-finite JSON constant '{token}' is not allowed.")


def _strict_json_loads(raw_bytes: bytes, *, label: str) -> Any:
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EvalValidationError(f"{label} must be valid UTF-8.") from exc
    try:
        return json.loads(decoded, parse_constant=_reject_json_constant)
    except EvalValidationError:
        raise
    except json.JSONDecodeError as exc:
        raise EvalValidationError(
            f"{label} is not valid JSON (line {exc.lineno}, column {exc.colno})."
        ) from None


def _reject_unknown_keys(obj: Mapping[str, Any], allowed: frozenset[str], *, context: str) -> None:
    extra = sorted(set(obj.keys()) - allowed)
    if extra:
        raise EvalValidationError(f"{context} contains unknown field(s): {', '.join(extra)}.")


def _require_identifier(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise EvalValidationError(f"Field '{field_name}' must match ^[A-Za-z0-9._:-]{{1,128}}$.")
    return value


def _require_exact_int(value: Any, *, field_name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise EvalValidationError(f"Field '{field_name}' must be an integer >= {minimum}.")
    return value


def _require_unit_float(
    value: Any,
    *,
    field_name: str,
    allow_none: bool = False,
) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise EvalValidationError(f"Field '{field_name}' must be a number in [0.0, 1.0].")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvalValidationError(f"Field '{field_name}' must be a number in [0.0, 1.0].")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise EvalValidationError(f"Field '{field_name}' must be a finite number in [0.0, 1.0].")
    return numeric


def _parse_uuid(value: Any, *, field_name: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise EvalValidationError(f"Field '{field_name}' must be a valid UUID string.")
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        raise EvalValidationError(f"Field '{field_name}' must be a valid UUID string.") from None


def _parse_uuid_list(
    value: Any,
    *,
    field_name: str,
    allow_none: bool,
    warnings: list[str],
    context: str,
) -> tuple[uuid.UUID, ...]:
    if value is None:
        if allow_none:
            return ()
        raise EvalValidationError(f"{context} field '{field_name}' must be a list of UUID strings.")
    if not isinstance(value, list):
        raise EvalValidationError(f"{context} field '{field_name}' must be a list of UUID strings.")
    seen: set[uuid.UUID] = set()
    ordered: list[uuid.UUID] = []
    dup_count = 0
    for idx, item in enumerate(value):
        parsed = _parse_uuid(item, field_name=f"{context}.{field_name}[{idx}]")
        if parsed in seen:
            dup_count += 1
            continue
        seen.add(parsed)
        ordered.append(parsed)
    if dup_count > 0:
        warnings.append(f"{context}: deduplicated {dup_count} duplicate UUID(s) in '{field_name}'.")
    return tuple(ordered)


def _require_utc_timestamp(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise EvalValidationError(
            f"Field '{field_name}' must be a valid timezone-aware UTC ISO-8601 timestamp."
        )
    text_val = value.strip()
    normalized = text_val[:-1] + "+00:00" if text_val.endswith("Z") else text_val
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise EvalValidationError(
            f"Field '{field_name}' must be a valid timezone-aware UTC ISO-8601 timestamp."
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise EvalValidationError(
            f"Field '{field_name}' must be timezone-aware UTC (e.g., ending with 'Z' or '+00:00')."
        )
    return parsed.astimezone(UTC)


def _format_utc_iso(value: datetime) -> str:
    utc_val = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return utc_val.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class EvalQuery:
    query_id: str
    query: str
    query_sha256: str
    expected_chunk_ids: tuple[uuid.UUID, ...]
    expected_document_ids: tuple[uuid.UUID, ...]
    expect_empty: bool = False
    collection_id: uuid.UUID | None = None
    document_ids: tuple[uuid.UUID, ...] = ()
    doc_format: str | None = None
    tag_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class EvalDataset:
    schema_version: int
    dataset_id: str
    dataset_sha256: str
    description: str | None
    queries: tuple[EvalQuery, ...]


@dataclass(frozen=True)
class SemanticCandidateRecord:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    rank: int
    similarity_score: float


@dataclass(frozen=True)
class KeywordCandidateRecord:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    rank: int
    keyword_score: float | None = None


@dataclass(frozen=True)
class QuerySnapshot:
    query_id: str
    semantic_candidates: tuple[SemanticCandidateRecord, ...]
    keyword_candidates: tuple[KeywordCandidateRecord, ...]


@dataclass(frozen=True)
class SnapshotDataset:
    schema_version: int
    snapshot_id: str
    snapshots_sha256: str
    dataset_id: str
    dataset_sha256: str
    created_at: datetime
    embedding_model: str
    embedding_dimensions: int
    candidate_pool_size: int
    min_similarity_floor: float
    queries: Mapping[str, QuerySnapshot]


@dataclass(frozen=True)
class MissingExpectedCounts:
    """Privacy-safe counts only — raw missing UUID lists are never stored for reporting."""

    expected_chunks_total: int = 0
    missing_or_inaccessible_chunks: int = 0
    in_workspace_out_of_scope_chunks: int = 0
    in_workspace_ineligible_chunks: int = 0
    expected_documents_total: int = 0
    missing_or_inaccessible_documents: int = 0
    in_workspace_out_of_scope_documents: int = 0
    in_workspace_ineligible_documents: int = 0
    checked: bool = True
    per_query_missing_chunks: Mapping[str, int] | None = None
    per_query_missing_documents: Mapping[str, int] | None = None


@dataclass(frozen=True)
class GranularityMetrics:
    evaluated_queries: int
    min_queries_required: int
    insufficient_data: bool
    queries_with_results: int
    precision_at_k: float
    recall_at_k: float
    f1_at_k: float
    precision_returned: float | None
    hit_rate_at_k: float
    mrr_at_k: float
    ndcg_at_k: float
    abstention_rate: float
    avg_returned: float


@dataclass(frozen=True)
class NegativeQueryMetrics:
    evaluated_queries: int
    false_positive_count: int
    false_positive_rate: float


@dataclass(frozen=True)
class PerQueryEvalSummary:
    query_id: str
    query_sha256: str
    expect_empty: bool
    retrieved_count: int
    missing_expected_chunk_count: int
    missing_expected_document_count: int
    chunk_relevant_retrieved: int | None
    chunk_first_relevant_rank: int | None
    chunk_precision_at_k: float | None
    chunk_recall_at_k: float | None
    chunk_f1_at_k: float | None
    chunk_precision_returned: float | None
    chunk_ndcg_at_k: float | None
    doc_relevant_retrieved: int | None
    doc_first_relevant_rank: int | None
    doc_precision_at_k: float | None
    doc_recall_at_k: float | None
    doc_f1_at_k: float | None
    doc_precision_returned: float | None
    doc_ndcg_at_k: float | None


@dataclass(frozen=True)
class ThresholdEvaluation:
    threshold: float
    is_baseline: bool
    chunk_level: GranularityMetrics | None
    document_level: GranularityMetrics | None
    negative_queries: NegativeQueryMetrics | None
    delta_vs_baseline_chunk: Mapping[str, float | None] | None
    delta_vs_baseline_document: Mapping[str, float | None] | None
    per_query: tuple[PerQueryEvalSummary, ...]


@dataclass(frozen=True)
class GranularityRecommendation:
    threshold: float
    selection_basis: str
    ndcg_at_k: float
    f1_at_k: float
    recall_at_k: float
    precision_at_k: float


@dataclass(frozen=True)
class EvaluationReport:
    report_schema_version: int
    evaluation_timestamp: str
    dataset_id: str
    dataset_sha256: str
    dataset_schema_version: int
    source: Literal["snapshots", "postgres"]
    snapshots_sha256: str | None
    workspace_id_sha256: str | None
    mode: EvalMode
    retrieval_execution_mode: ExecutionMode
    thresholds: tuple[float, ...]
    baseline_enabled: bool
    baseline_threshold: float | None
    baseline_present: bool
    top_k: int
    candidate_pool_size: int
    rrf_k: int | None
    embedding_model: str
    embedding_dimensions: int
    min_queries_required: int
    total_queries: int
    chunk_level_evaluated_queries: int
    chunk_level_insufficient_data: bool
    document_level_evaluated_queries: int
    document_level_insufficient_data: bool
    negative_query_count: int
    missing_expected: MissingExpectedCounts
    results: tuple[ThresholdEvaluation, ...]
    chunk_level_recommendation: GranularityRecommendation | None
    document_level_recommendation: GranularityRecommendation | None
    warnings: tuple[str, ...]
    hnsw_approximate_note: str
    missing_id_isolation_note: str


def parse_thresholds(
    raw_value: str | None,
    *,
    no_baseline: bool = False,
) -> tuple[tuple[float, ...], bool, list[str]]:
    """Parse, deduplicate, and sort similarity thresholds without silently inserting 0.35."""
    warnings: list[str] = []
    if raw_value is None:
        thresholds = DEFAULT_THRESHOLDS
    else:
        parts = [item.strip() for item in raw_value.split(",")]
        if not raw_value.strip() or any(not p for p in parts):
            raise EvalValidationError(
                "Thresholds must be a comma-separated list of numbers in [0.0, 1.0]."
            )
        parsed_values: list[float] = []
        for idx, token in enumerate(parts):
            try:
                num = float(token)
            except ValueError:
                raise EvalValidationError(
                    f"Threshold entry #{idx + 1} is not a valid number."
                ) from None
            if not math.isfinite(num) or num < 0.0 or num > 1.0:
                raise EvalValidationError(
                    f"Threshold entry #{idx + 1} must be a finite number in [0.0, 1.0]."
                )
            parsed_values.append(num)
        thresholds = tuple(sorted(set(parsed_values)))
        if not thresholds:
            raise EvalValidationError("At least one similarity threshold is required.")

    has_baseline = any(math.isclose(t, BASELINE_THRESHOLD, abs_tol=1e-9) for t in thresholds)
    if no_baseline:
        return thresholds, False, warnings

    if not has_baseline:
        warnings.append(
            f"Baseline threshold {BASELINE_THRESHOLD:.2f} is absent from the requested "
            "threshold list; baseline comparison deltas are omitted. Pass --no-baseline to "
            "suppress this warning."
        )
    return thresholds, has_baseline, warnings


def parse_eval_dataset(
    raw_bytes: bytes,
    *,
    max_query_chars: int = 4000,
) -> tuple[EvalDataset, list[str]]:
    """Strictly validate a versioned JSON evaluation dataset without echoing raw query text."""
    warnings: list[str] = []
    data = _strict_json_loads(raw_bytes, label="Evaluation dataset")
    if not isinstance(data, dict):
        raise EvalValidationError("Evaluation dataset root must be a JSON object.")

    _reject_unknown_keys(data, _DATASET_ROOT_KEYS, context="Evaluation dataset")
    schema_version = _require_exact_int(data.get("schema_version"), field_name="schema_version")
    if schema_version != DATASET_SCHEMA_VERSION:
        raise EvalValidationError(
            f"Unsupported dataset schema_version '{schema_version}'; expected "
            f"{DATASET_SCHEMA_VERSION}."
        )

    dataset_id = _require_identifier(data.get("dataset_id"), field_name="dataset_id")
    description_raw = data.get("description")
    if description_raw is not None and not isinstance(description_raw, str):
        raise EvalValidationError("Field 'description' must be a string or null.")
    description = description_raw.strip() if isinstance(description_raw, str) else None

    raw_queries = data.get("queries")
    if not isinstance(raw_queries, list) or not raw_queries:
        raise EvalValidationError("Evaluation dataset 'queries' must be a non-empty list.")

    seen_ids: set[str] = set()
    parsed_queries: list[EvalQuery] = []
    for idx, entry in enumerate(raw_queries):
        ctx = f"queries[{idx}]"
        if not isinstance(entry, dict):
            raise EvalValidationError(f"{ctx} must be a JSON object.")
        _reject_unknown_keys(entry, _DATASET_QUERY_KEYS, context=ctx)

        query_id = _require_identifier(entry.get("query_id"), field_name=f"{ctx}.query_id")
        if query_id in seen_ids:
            raise EvalValidationError(f"Duplicate query_id '{query_id}' in evaluation dataset.")
        seen_ids.add(query_id)
        q_ctx = f"query '{query_id}'"

        raw_query = entry.get("query")
        if not isinstance(raw_query, str):
            raise EvalValidationError(f"{q_ctx} field 'query' must be a string.")
        try:
            cleaned_query = normalize_query_text(raw_query, max_chars=max_query_chars)
        except ValueError:
            raise EvalValidationError(
                f"{q_ctx} field 'query' is blank or exceeds {max_query_chars} characters."
            ) from None

        expect_empty_raw = entry.get("expect_empty", False)
        if not isinstance(expect_empty_raw, bool):
            raise EvalValidationError(f"{q_ctx} field 'expect_empty' must be a boolean.")

        exp_chunks = _parse_uuid_list(
            entry.get("expected_chunk_ids", []),
            field_name="expected_chunk_ids",
            allow_none=False,
            warnings=warnings,
            context=q_ctx,
        )
        exp_docs = _parse_uuid_list(
            entry.get("expected_document_ids", []),
            field_name="expected_document_ids",
            allow_none=False,
            warnings=warnings,
            context=q_ctx,
        )

        if expect_empty_raw:
            if exp_chunks or exp_docs:
                raise EvalValidationError(
                    f"{q_ctx} has expect_empty=true so expected_chunk_ids and "
                    "expected_document_ids must both be empty."
                )
        elif not exp_chunks and not exp_docs:
            raise EvalValidationError(
                f"{q_ctx} must specify at least one expected_chunk_ids or "
                "expected_document_ids entry (or set expect_empty=true)."
            )

        col_raw = entry.get("collection_id")
        collection_id = (
            _parse_uuid(col_raw, field_name=f"{q_ctx}.collection_id")
            if col_raw is not None
            else None
        )
        filter_doc_ids = _parse_uuid_list(
            entry.get("document_ids"),
            field_name="document_ids",
            allow_none=True,
            warnings=warnings,
            context=q_ctx,
        )
        filter_tag_ids = _parse_uuid_list(
            entry.get("tag_ids"),
            field_name="tag_ids",
            allow_none=True,
            warnings=warnings,
            context=q_ctx,
        )
        fmt_raw = entry.get("format")
        doc_format: str | None = None
        if fmt_raw is not None:
            if not isinstance(fmt_raw, str) or fmt_raw not in _ALLOWED_FORMATS:
                allowed_txt = ", ".join(sorted(_ALLOWED_FORMATS))
                raise EvalValidationError(f"{q_ctx} field 'format' must be one of: {allowed_txt}.")
            doc_format = fmt_raw

        parsed_queries.append(
            EvalQuery(
                query_id=query_id,
                query=cleaned_query,
                query_sha256=sha256_text(cleaned_query),
                expected_chunk_ids=exp_chunks,
                expected_document_ids=exp_docs,
                expect_empty=expect_empty_raw,
                collection_id=collection_id,
                document_ids=filter_doc_ids,
                doc_format=doc_format,
                tag_ids=filter_tag_ids,
            )
        )

    dataset_sha = require_sha256_lower_hex(sha256_bytes(raw_bytes), field_name="dataset_sha256")
    return (
        EvalDataset(
            schema_version=schema_version,
            dataset_id=dataset_id,
            dataset_sha256=dataset_sha,
            description=description,
            queries=tuple(parsed_queries),
        ),
        warnings,
    )


def _validate_semantic_candidates(
    raw_list: Any,
    *,
    context: str,
) -> tuple[SemanticCandidateRecord, ...]:
    if not isinstance(raw_list, list):
        raise EvalValidationError(f"{context} field 'semantic_candidates' must be a list.")
    seen_chunks: set[uuid.UUID] = set()
    records: list[SemanticCandidateRecord] = []
    expected_rank = 1
    prev_score: float | None = None
    for idx, item in enumerate(raw_list):
        c_ctx = f"{context}.semantic_candidates[{idx}]"
        if not isinstance(item, dict):
            raise EvalValidationError(f"{c_ctx} must be a JSON object.")
        _reject_unknown_keys(item, _SEMANTIC_CAND_KEYS, context=c_ctx)
        chunk_id = _parse_uuid(item.get("chunk_id"), field_name=f"{c_ctx}.chunk_id")
        doc_id = _parse_uuid(item.get("document_id"), field_name=f"{c_ctx}.document_id")
        rank = _require_exact_int(item.get("rank"), field_name=f"{c_ctx}.rank", minimum=1)
        score = _require_unit_float(
            item.get("similarity_score"),
            field_name=f"{c_ctx}.similarity_score",
            allow_none=False,
        )
        assert score is not None
        if chunk_id in seen_chunks:
            raise EvalValidationError(f"{context}: duplicate chunk_id in semantic_candidates.")
        if rank != expected_rank:
            raise EvalValidationError(
                f"{context}: semantic_candidates ranks must be contiguous ascending 1..N "
                f"(expected {expected_rank}, got {rank})."
            )
        if prev_score is not None and score > prev_score:
            raise EvalValidationError(
                f"{context}: semantic_candidates similarity_score must be non-increasing by rank."
            )
        seen_chunks.add(chunk_id)
        prev_score = score
        expected_rank += 1
        records.append(
            SemanticCandidateRecord(
                chunk_id=chunk_id,
                document_id=doc_id,
                rank=rank,
                similarity_score=score,
            )
        )
    return tuple(records)


def _validate_keyword_candidates(
    raw_list: Any,
    *,
    context: str,
) -> tuple[KeywordCandidateRecord, ...]:
    if not isinstance(raw_list, list):
        raise EvalValidationError(f"{context} field 'keyword_candidates' must be a list.")
    seen_chunks: set[uuid.UUID] = set()
    records: list[KeywordCandidateRecord] = []
    expected_rank = 1
    has_null: bool | None = None
    prev_score: float | None = None
    for idx, item in enumerate(raw_list):
        c_ctx = f"{context}.keyword_candidates[{idx}]"
        if not isinstance(item, dict):
            raise EvalValidationError(f"{c_ctx} must be a JSON object.")
        _reject_unknown_keys(item, _KEYWORD_CAND_KEYS, context=c_ctx)
        chunk_id = _parse_uuid(item.get("chunk_id"), field_name=f"{c_ctx}.chunk_id")
        doc_id = _parse_uuid(item.get("document_id"), field_name=f"{c_ctx}.document_id")
        rank = _require_exact_int(item.get("rank"), field_name=f"{c_ctx}.rank", minimum=1)
        kw_score = _require_unit_float(
            item.get("keyword_score"),
            field_name=f"{c_ctx}.keyword_score",
            allow_none=True,
        )
        if chunk_id in seen_chunks:
            raise EvalValidationError(f"{context}: duplicate chunk_id in keyword_candidates.")
        if rank != expected_rank:
            raise EvalValidationError(
                f"{context}: keyword_candidates ranks must be contiguous ascending 1..N "
                f"(expected {expected_rank}, got {rank})."
            )
        if kw_score is None:
            if has_null is False:
                raise EvalValidationError(
                    f"{context}: keyword_candidates keyword_score cannot mix null and numeric "
                    "values."
                )
            has_null = True
        else:
            if has_null is True:
                raise EvalValidationError(
                    f"{context}: keyword_candidates keyword_score cannot mix null and numeric "
                    "values."
                )
            has_null = False
            if prev_score is not None and kw_score > prev_score:
                raise EvalValidationError(
                    f"{context}: keyword_candidates keyword_score must be non-increasing by rank."
                )
            prev_score = kw_score
        seen_chunks.add(chunk_id)
        expected_rank += 1
        records.append(
            KeywordCandidateRecord(
                chunk_id=chunk_id,
                document_id=doc_id,
                rank=rank,
                keyword_score=kw_score,
            )
        )
    return tuple(records)


def parse_candidate_snapshots(
    raw_bytes: bytes,
    *,
    dataset: EvalDataset,
    requested_min_threshold: float,
) -> tuple[SnapshotDataset, list[str]]:
    """Strictly validate an offline candidate snapshot JSON file against the dataset."""
    warnings: list[str] = []
    data = _strict_json_loads(raw_bytes, label="Candidate snapshot")
    if not isinstance(data, dict):
        raise EvalValidationError("Candidate snapshot root must be a JSON object.")

    _reject_unknown_keys(data, _SNAPSHOT_ROOT_KEYS, context="Candidate snapshot")
    schema_version = _require_exact_int(data.get("schema_version"), field_name="schema_version")
    if schema_version != SNAPSHOT_SCHEMA_VERSION:
        raise EvalValidationError(
            f"Unsupported snapshot schema_version '{schema_version}'; expected "
            f"{SNAPSHOT_SCHEMA_VERSION}."
        )

    snapshot_id = _require_identifier(data.get("snapshot_id"), field_name="snapshot_id")
    snap_dataset_id = _require_identifier(data.get("dataset_id"), field_name="dataset_id")
    snap_dataset_sha = require_sha256_lower_hex(
        data.get("dataset_sha256"),
        field_name="dataset_sha256",
    )
    if snap_dataset_id != dataset.dataset_id:
        raise EvalValidationError(
            f"Snapshot dataset_id '{snap_dataset_id}' does not match dataset_id "
            f"'{dataset.dataset_id}'."
        )
    if snap_dataset_sha != dataset.dataset_sha256:
        raise EvalValidationError(
            "Snapshot dataset_sha256 does not match the provided evaluation dataset file."
        )

    created_at = _require_utc_timestamp(data.get("created_at"), field_name="created_at")

    emb_model = data.get("embedding_model")
    if not isinstance(emb_model, str) or not emb_model.strip():
        raise EvalValidationError("Field 'embedding_model' must be a non-empty string.")
    emb_model = emb_model.strip()

    emb_dims = _require_exact_int(
        data.get("embedding_dimensions"),
        field_name="embedding_dimensions",
        minimum=1,
    )
    pool_size = _require_exact_int(
        data.get("candidate_pool_size"),
        field_name="candidate_pool_size",
        minimum=1,
    )
    min_floor = _require_unit_float(
        data.get("min_similarity_floor"),
        field_name="min_similarity_floor",
        allow_none=False,
    )
    assert min_floor is not None
    if requested_min_threshold < min_floor - 1e-12:
        raise EvalValidationError(
            f"Requested threshold {requested_min_threshold} is below snapshot "
            f"min_similarity_floor {min_floor}."
        )

    raw_queries = data.get("queries")
    if not isinstance(raw_queries, list):
        raise EvalValidationError("Candidate snapshot 'queries' must be a list.")

    snapshots_by_id: dict[str, QuerySnapshot] = {}
    for idx, entry in enumerate(raw_queries):
        ctx = f"snapshot.queries[{idx}]"
        if not isinstance(entry, dict):
            raise EvalValidationError(f"{ctx} must be a JSON object.")
        _reject_unknown_keys(entry, _SNAPSHOT_QUERY_KEYS, context=ctx)
        query_id = _require_identifier(entry.get("query_id"), field_name=f"{ctx}.query_id")
        if query_id in snapshots_by_id:
            raise EvalValidationError(f"Duplicate query_id '{query_id}' in candidate snapshot.")
        q_ctx = f"snapshot query '{query_id}'"

        sem_cands = _validate_semantic_candidates(
            entry.get("semantic_candidates"),
            context=q_ctx,
        )
        kw_cands = _validate_keyword_candidates(
            entry.get("keyword_candidates"),
            context=q_ctx,
        )
        # Ensure cross-channel chunk_id overlaps agree on owning document_id.
        doc_by_chunk = {cand.chunk_id: cand.document_id for cand in sem_cands}
        for kw_cand in kw_cands:
            sem_doc = doc_by_chunk.get(kw_cand.chunk_id)
            if sem_doc is not None and sem_doc != kw_cand.document_id:
                raise EvalValidationError(
                    f"{q_ctx}: conflicting document_id for overlapping chunk_id across channels."
                )

        snapshots_by_id[query_id] = QuerySnapshot(
            query_id=query_id,
            semantic_candidates=sem_cands,
            keyword_candidates=kw_cands,
        )

    dataset_ids = {q.query_id for q in dataset.queries}
    missing_qids = sorted(dataset_ids - set(snapshots_by_id.keys()))
    if missing_qids:
        preview = ", ".join(missing_qids[:5])
        suffix = f" (+{len(missing_qids) - 5} more)" if len(missing_qids) > 5 else ""
        raise EvalValidationError(
            f"Candidate snapshot is missing {len(missing_qids)} dataset query(s): "
            f"{preview}{suffix}."
        )
    extra_qids = sorted(set(snapshots_by_id.keys()) - dataset_ids)
    if extra_qids:
        warnings.append(
            f"Candidate snapshot contains {len(extra_qids)} extra query(s) not present in dataset."
        )

    snapshots_sha = require_sha256_lower_hex(
        sha256_bytes(raw_bytes),
        field_name="snapshots_sha256",
    )
    return (
        SnapshotDataset(
            schema_version=schema_version,
            snapshot_id=snapshot_id,
            snapshots_sha256=snapshots_sha,
            dataset_id=snap_dataset_id,
            dataset_sha256=snap_dataset_sha,
            created_at=created_at,
            embedding_model=emb_model,
            embedding_dimensions=emb_dims,
            candidate_pool_size=pool_size,
            min_similarity_floor=min_floor,
            queries=snapshots_by_id,
        ),
        warnings,
    )


def _to_retrieval_candidate(
    chunk_id: uuid.UUID,
    document_id: uuid.UUID,
    score: float,
) -> RetrievalCandidate:
    return RetrievalCandidate(
        chunk_id=chunk_id,
        document_id=document_id,
        document_title="",
        collection_id=None,
        doc_format="",
        chunk_index=0,
        page_or_slide_number=None,
        heading_path=None,
        content="",
        score=clamp_unit_score(score),
    )


def _rank_for_threshold(
    *,
    sem_candidates: Sequence[SemanticCandidateRecord],
    kw_candidates: Sequence[KeywordCandidateRecord],
    threshold: float,
    mode: EvalMode,
    top_k: int,
    rrf_k: int,
    similarity_tolerance: float = 0.0,
    trust_sql_filter: bool = False,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Return top-K ``(chunk_id, document_id)`` pairs matching production retrieval semantics."""
    seen_sem: set[uuid.UUID] = set()
    ordered_sem: list[SemanticCandidateRecord] = []
    for cand in sorted(sem_candidates, key=lambda c: (c.rank, str(c.chunk_id))):
        if cand.chunk_id in seen_sem:
            continue
        seen_sem.add(cand.chunk_id)
        ordered_sem.append(cand)

    if trust_sql_filter:
        filtered_sem = ordered_sem
    else:
        filtered_sem = [
            cand
            for cand in ordered_sem
            if cand.similarity_score + similarity_tolerance >= threshold
        ]
    if mode == "semantic":
        return [(cand.chunk_id, cand.document_id) for cand in filtered_sem[:top_k]]

    sem_objs = [
        _to_retrieval_candidate(cand.chunk_id, cand.document_id, cand.similarity_score)
        for cand in filtered_sem
    ]
    kw_sorted = sorted(kw_candidates, key=lambda c: (c.rank, str(c.chunk_id)))
    kw_objs = [
        _to_retrieval_candidate(
            cand.chunk_id,
            cand.document_id,
            cand.keyword_score if cand.keyword_score is not None else 0.0,
        )
        for cand in kw_sorted
    ]
    fused = fuse_rrf_rankings(sem_objs, kw_objs, rrf_k=rrf_k)
    return [(item.chunk_id, item.document_id) for item in fused[:top_k]]


def _dedupe_doc_ids(pairs: Sequence[tuple[uuid.UUID, uuid.UUID]]) -> list[uuid.UUID]:
    """Deduplicate retrieved hits by document_id preserving highest rank."""
    seen: set[uuid.UUID] = set()
    ordered: list[uuid.UUID] = []
    for _chunk_id, doc_id in pairs:
        if doc_id in seen:
            continue
        seen.add(doc_id)
        ordered.append(doc_id)
    return ordered


def _compute_single_query_ir(
    retrieved_ids: Sequence[uuid.UUID],
    expected_ids: frozenset[uuid.UUID],
    *,
    top_k: int,
) -> tuple[int, int | None, float, float, float, float | None, float, float, float]:
    """Compute exact IR metrics for one positive query.

    Returns ``(rel_retrieved, first_rank, precision_at_k, recall_at_k, f1_at_k,
    precision_returned, hit_rate, mrr, ndcg)``.
    """
    total_expected = len(expected_ids)
    assert total_expected > 0
    seen_retrieved: set[uuid.UUID] = set()
    unique_retrieved: list[uuid.UUID] = []
    for item_id in retrieved_ids:
        if item_id in seen_retrieved:
            continue
        seen_retrieved.add(item_id)
        unique_retrieved.append(item_id)
    cutoff = unique_retrieved[:top_k]
    returned_count = len(cutoff)

    rel_retrieved = 0
    first_rank: int | None = None
    dcg = 0.0
    for rank, item_id in enumerate(cutoff, start=1):
        if item_id in expected_ids:
            rel_retrieved += 1
            if first_rank is None:
                first_rank = rank
            dcg += 1.0 / math.log2(rank + 1)

    idcg_limit = min(total_expected, top_k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, idcg_limit + 1))

    precision_at_k = rel_retrieved / top_k
    recall_at_k = rel_retrieved / total_expected
    denom = precision_at_k + recall_at_k
    f1_at_k = (2.0 * precision_at_k * recall_at_k / denom) if denom > 0.0 else 0.0
    precision_returned = (rel_retrieved / returned_count) if returned_count > 0 else None
    hit_rate = 1.0 if rel_retrieved > 0 else 0.0
    mrr = (1.0 / first_rank) if first_rank is not None else 0.0
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    return (
        rel_retrieved,
        first_rank,
        precision_at_k,
        recall_at_k,
        f1_at_k,
        precision_returned,
        hit_rate,
        mrr,
        ndcg,
    )


def _aggregate_granularity(
    rows: Sequence[tuple[int, float, float, float, float | None, float, float, float]],
    *,
    min_queries_required: int,
) -> GranularityMetrics | None:
    count = len(rows)
    if count == 0:
        return None
    prec_returned_vals = [row[4] for row in rows if row[4] is not None]
    abstentions = sum(1 for row in rows if row[0] == 0)
    return GranularityMetrics(
        evaluated_queries=count,
        min_queries_required=min_queries_required,
        insufficient_data=count < min_queries_required,
        queries_with_results=len(prec_returned_vals),
        precision_at_k=sum(row[1] for row in rows) / count,
        recall_at_k=sum(row[2] for row in rows) / count,
        f1_at_k=sum(row[3] for row in rows) / count,
        precision_returned=(
            sum(prec_returned_vals) / len(prec_returned_vals) if prec_returned_vals else None
        ),
        hit_rate_at_k=sum(row[5] for row in rows) / count,
        mrr_at_k=sum(row[6] for row in rows) / count,
        ndcg_at_k=sum(row[7] for row in rows) / count,
        abstention_rate=abstentions / count,
        avg_returned=sum(row[0] for row in rows) / count,
    )


def _compute_deltas(
    current: GranularityMetrics | None,
    baseline: GranularityMetrics | None,
) -> dict[str, float | None] | None:
    if current is None or baseline is None:
        return None
    prec_ret_delta = (
        current.precision_returned - baseline.precision_returned
        if current.precision_returned is not None and baseline.precision_returned is not None
        else None
    )
    return {
        "precision_at_k": current.precision_at_k - baseline.precision_at_k,
        "recall_at_k": current.recall_at_k - baseline.recall_at_k,
        "f1_at_k": current.f1_at_k - baseline.f1_at_k,
        "precision_returned": prec_ret_delta,
        "hit_rate_at_k": current.hit_rate_at_k - baseline.hit_rate_at_k,
        "mrr_at_k": current.mrr_at_k - baseline.mrr_at_k,
        "ndcg_at_k": current.ndcg_at_k - baseline.ndcg_at_k,
        "abstention_rate": current.abstention_rate - baseline.abstention_rate,
    }


def _select_recommendation(
    results: Sequence[ThresholdEvaluation],
    *,
    granularity: GranularityName,
) -> GranularityRecommendation | None:
    eligible: list[tuple[float, GranularityMetrics]] = []
    for entry in results:
        block = entry.chunk_level if granularity == "chunk_level" else entry.document_level
        if block is None or block.insufficient_data:
            return None
        eligible.append((entry.threshold, block))
    if not eligible:
        return None
    # Deterministic informational ranking: nDCG@K, F1@K, Recall@K, then higher threshold.
    best_t, best_m = max(
        eligible,
        key=lambda item: (item[1].ndcg_at_k, item[1].f1_at_k, item[1].recall_at_k, item[0]),
    )
    return GranularityRecommendation(
        threshold=best_t,
        selection_basis="max (ndcg_at_k, f1_at_k, recall_at_k, threshold) — advisory only",
        ndcg_at_k=best_m.ndcg_at_k,
        f1_at_k=best_m.f1_at_k,
        recall_at_k=best_m.recall_at_k,
        precision_at_k=best_m.precision_at_k,
    )


def evaluate_thresholds(
    *,
    dataset: EvalDataset,
    candidates_by_query: Mapping[str, QuerySnapshot],
    semantic_by_query_threshold: Mapping[tuple[str, float], tuple[SemanticCandidateRecord, ...]]
    | None = None,
    mode: EvalMode,
    retrieval_execution_mode: ExecutionMode,
    thresholds: Sequence[float],
    baseline_enabled: bool,
    baseline_present: bool,
    top_k: int,
    candidate_pool_size: int,
    rrf_k: int,
    embedding_model: str,
    embedding_dimensions: int,
    source: Literal["snapshots", "postgres"],
    snapshots_sha256: str | None = None,
    workspace_id_sha256: str | None = None,
    min_queries: int = DEFAULT_MIN_QUERIES,
    missing_expected: MissingExpectedCounts | None = None,
    evaluation_timestamp: datetime | None = None,
    warnings: Sequence[str] = (),
) -> EvaluationReport:
    """Evaluate all requested thresholds reproducibly across chunk, doc, and negative sets."""
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
        raise EvalValidationError("top_k must be >= 1.")
    if (
        isinstance(candidate_pool_size, bool)
        or not isinstance(candidate_pool_size, int)
        or candidate_pool_size < 1
    ):
        raise EvalValidationError("candidate_pool_size must be >= 1.")
    if isinstance(rrf_k, bool) or not isinstance(rrf_k, int) or rrf_k < 1:
        raise EvalValidationError("rrf_k must be >= 1.")
    if isinstance(min_queries, bool) or not isinstance(min_queries, int) or min_queries < 1:
        raise EvalValidationError("min_queries must be >= 1.")
    if (
        isinstance(embedding_dimensions, bool)
        or not isinstance(embedding_dimensions, int)
        or embedding_dimensions < 1
    ):
        raise EvalValidationError("embedding_dimensions must be an integer >= 1.")
    if not thresholds:
        raise EvalValidationError("At least one threshold must be provided.")
    validated_thresholds: list[float] = []
    for idx, raw_t in enumerate(thresholds):
        if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
            raise EvalValidationError(f"Threshold entry #{idx + 1} must be a number in [0.0, 1.0].")
        num_t = float(raw_t)
        if not math.isfinite(num_t) or num_t < 0.0 or num_t > 1.0:
            raise EvalValidationError(
                f"Threshold entry #{idx + 1} must be a finite number in [0.0, 1.0]."
            )
        validated_thresholds.append(num_t)
    if snapshots_sha256 is not None:
        snapshots_sha256 = require_sha256_lower_hex(
            snapshots_sha256,
            field_name="snapshots_sha256",
        )
    if workspace_id_sha256 is not None:
        workspace_id_sha256 = require_sha256_lower_hex(
            workspace_id_sha256,
            field_name="workspace_id_sha256",
        )

    ordered_thresholds = tuple(sorted(set(validated_thresholds)))
    baseline_in_grid = any(
        math.isclose(t, BASELINE_THRESHOLD, abs_tol=1e-9) for t in ordered_thresholds
    )
    if baseline_present and not baseline_in_grid:
        raise EvalValidationError(
            f"baseline_present=True requires baseline threshold {BASELINE_THRESHOLD:.2f} "
            "to be present in thresholds."
        )
    ts_utc = _format_utc_iso(evaluation_timestamp or datetime.now(UTC))
    missing = missing_expected or MissingExpectedCounts()
    per_q_missing_chunks = missing.per_query_missing_chunks or {}
    per_q_missing_docs = missing.per_query_missing_documents or {}

    chunk_pos_count = sum(1 for q in dataset.queries if not q.expect_empty and q.expected_chunk_ids)
    doc_pos_count = sum(
        1 for q in dataset.queries if not q.expect_empty and q.expected_document_ids
    )
    neg_count = sum(1 for q in dataset.queries if q.expect_empty)

    all_warnings = list(warnings)
    if chunk_pos_count < min_queries:
        all_warnings.append(
            f"chunk_level evaluated_queries ({chunk_pos_count}) is below min_queries "
            f"({min_queries}); chunk_level threshold recommendation is suppressed."
        )
    if doc_pos_count < min_queries:
        all_warnings.append(
            f"document_level evaluated_queries ({doc_pos_count}) is below min_queries "
            f"({min_queries}); document_level threshold recommendation is suppressed."
        )
    if missing.checked and (
        missing.missing_or_inaccessible_chunks > 0 or missing.missing_or_inaccessible_documents > 0
    ):
        all_warnings.append(
            f"Detected {missing.missing_or_inaccessible_chunks} missing/inaccessible expected "
            f"chunk(s) and {missing.missing_or_inaccessible_documents} missing/inaccessible "
            "expected document(s); original ground-truth denominators were preserved."
        )

    trust_sql_filter = (
        retrieval_execution_mode == "per_threshold_sql" and semantic_by_query_threshold is not None
    )
    similarity_tolerance = (
        SQL_SIMILARITY_BOUNDARY_TOLERANCE
        if retrieval_execution_mode == "single_query_pool"
        else 0.0
    )

    raw_evals: list[
        tuple[
            float,
            bool,
            GranularityMetrics | None,
            GranularityMetrics | None,
            NegativeQueryMetrics | None,
            tuple[PerQueryEvalSummary, ...],
        ]
    ] = []

    for threshold in ordered_thresholds:
        is_base = (
            baseline_enabled
            and baseline_present
            and math.isclose(threshold, BASELINE_THRESHOLD, abs_tol=1e-9)
        )
        chunk_rows: list[tuple[int, float, float, float, float | None, float, float, float]] = []
        doc_rows: list[tuple[int, float, float, float, float | None, float, float, float]] = []
        neg_fps = 0
        per_query_summaries: list[PerQueryEvalSummary] = []

        for q in dataset.queries:
            snap = candidates_by_query.get(q.query_id)
            if snap is None:
                raise EvalValidationError(f"Missing retrieved candidates for query '{q.query_id}'.")

            if semantic_by_query_threshold is not None:
                sem_entry = semantic_by_query_threshold.get((q.query_id, threshold))
                if sem_entry is None:
                    raise EvalValidationError(
                        f"Missing semantic candidates for query '{q.query_id}' "
                        f"at threshold {_fmt_threshold(threshold)}."
                    )
                sem_cands = sem_entry
            else:
                sem_cands = snap.semantic_candidates

            ranked_pairs = _rank_for_threshold(
                sem_candidates=sem_cands,
                kw_candidates=snap.keyword_candidates,
                threshold=threshold,
                mode=mode,
                top_k=top_k,
                rrf_k=rrf_k,
                similarity_tolerance=similarity_tolerance,
                trust_sql_filter=trust_sql_filter,
            )
            retrieved_count = len(ranked_pairs)

            c_rel = c_first = None
            c_p = c_r = c_f1 = c_pr = c_ndcg = None
            d_rel = d_first = None
            d_p = d_r = d_f1 = d_pr = d_ndcg = None

            if q.expect_empty:
                if retrieved_count > 0:
                    neg_fps += 1
            else:
                if q.expected_chunk_ids:
                    chunk_ids = [cid for cid, _did in ranked_pairs]
                    (
                        c_rel,
                        c_first,
                        c_p,
                        c_r,
                        c_f1,
                        c_pr,
                        c_hit,
                        c_mrr,
                        c_ndcg,
                    ) = _compute_single_query_ir(
                        chunk_ids,
                        frozenset(q.expected_chunk_ids),
                        top_k=top_k,
                    )
                    chunk_rows.append((len(chunk_ids), c_p, c_r, c_f1, c_pr, c_hit, c_mrr, c_ndcg))
                if q.expected_document_ids:
                    doc_ids = _dedupe_doc_ids(ranked_pairs)
                    (
                        d_rel,
                        d_first,
                        d_p,
                        d_r,
                        d_f1,
                        d_pr,
                        d_hit,
                        d_mrr,
                        d_ndcg,
                    ) = _compute_single_query_ir(
                        doc_ids,
                        frozenset(q.expected_document_ids),
                        top_k=top_k,
                    )
                    doc_rows.append((len(doc_ids), d_p, d_r, d_f1, d_pr, d_hit, d_mrr, d_ndcg))

            per_query_summaries.append(
                PerQueryEvalSummary(
                    query_id=q.query_id,
                    query_sha256=q.query_sha256,
                    expect_empty=q.expect_empty,
                    retrieved_count=retrieved_count,
                    missing_expected_chunk_count=per_q_missing_chunks.get(q.query_id, 0),
                    missing_expected_document_count=per_q_missing_docs.get(q.query_id, 0),
                    chunk_relevant_retrieved=c_rel,
                    chunk_first_relevant_rank=c_first,
                    chunk_precision_at_k=c_p,
                    chunk_recall_at_k=c_r,
                    chunk_f1_at_k=c_f1,
                    chunk_precision_returned=c_pr,
                    chunk_ndcg_at_k=c_ndcg,
                    doc_relevant_retrieved=d_rel,
                    doc_first_relevant_rank=d_first,
                    doc_precision_at_k=d_p,
                    doc_recall_at_k=d_r,
                    doc_f1_at_k=d_f1,
                    doc_precision_returned=d_pr,
                    doc_ndcg_at_k=d_ndcg,
                )
            )

        chunk_block = _aggregate_granularity(chunk_rows, min_queries_required=min_queries)
        doc_block = _aggregate_granularity(doc_rows, min_queries_required=min_queries)
        neg_block = (
            NegativeQueryMetrics(
                evaluated_queries=neg_count,
                false_positive_count=neg_fps,
                false_positive_rate=neg_fps / neg_count,
            )
            if neg_count > 0
            else None
        )
        raw_evals.append(
            (threshold, is_base, chunk_block, doc_block, neg_block, tuple(per_query_summaries))
        )

    baseline_chunk = next((r[2] for r in raw_evals if r[1]), None)
    baseline_doc = next((r[3] for r in raw_evals if r[1]), None)

    final_results: list[ThresholdEvaluation] = []
    for threshold, is_base, chunk_block, doc_block, neg_block, per_q in raw_evals:
        chunk_delta = (
            _compute_deltas(chunk_block, baseline_chunk)
            if baseline_enabled and baseline_present
            else None
        )
        doc_delta = (
            _compute_deltas(doc_block, baseline_doc)
            if baseline_enabled and baseline_present
            else None
        )
        final_results.append(
            ThresholdEvaluation(
                threshold=threshold,
                is_baseline=is_base,
                chunk_level=chunk_block,
                document_level=doc_block,
                negative_queries=neg_block,
                delta_vs_baseline_chunk=chunk_delta,
                delta_vs_baseline_document=doc_delta,
                per_query=per_q,
            )
        )

    results_tuple = tuple(final_results)
    return EvaluationReport(
        report_schema_version=1,
        evaluation_timestamp=ts_utc,
        dataset_id=dataset.dataset_id,
        dataset_sha256=dataset.dataset_sha256,
        dataset_schema_version=dataset.schema_version,
        source=source,
        snapshots_sha256=snapshots_sha256,
        workspace_id_sha256=workspace_id_sha256,
        mode=mode,
        retrieval_execution_mode=retrieval_execution_mode,
        thresholds=ordered_thresholds,
        baseline_enabled=baseline_enabled,
        baseline_threshold=BASELINE_THRESHOLD if (baseline_enabled and baseline_present) else None,
        baseline_present=baseline_present if baseline_enabled else False,
        top_k=top_k,
        candidate_pool_size=candidate_pool_size,
        rrf_k=rrf_k if mode == "hybrid" else None,
        embedding_model=embedding_model,
        embedding_dimensions=embedding_dimensions,
        min_queries_required=min_queries,
        total_queries=len(dataset.queries),
        chunk_level_evaluated_queries=chunk_pos_count,
        chunk_level_insufficient_data=chunk_pos_count < min_queries,
        document_level_evaluated_queries=doc_pos_count,
        document_level_insufficient_data=doc_pos_count < min_queries,
        negative_query_count=neg_count,
        missing_expected=missing,
        results=results_tuple,
        chunk_level_recommendation=_select_recommendation(results_tuple, granularity="chunk_level"),
        document_level_recommendation=_select_recommendation(
            results_tuple, granularity="document_level"
        ),
        warnings=tuple(all_warnings),
        hnsw_approximate_note=HNSW_APPROXIMATE_NOTE,
        missing_id_isolation_note=MISSING_ID_ISOLATION_NOTE,
    )


def _round_opt(value: float | None) -> float | None:
    return round(value, 6) if value is not None else None


def _granularity_to_dict(block: GranularityMetrics | None) -> dict[str, Any] | None:
    if block is None:
        return None
    return {
        "evaluated_queries": block.evaluated_queries,
        "min_queries_required": block.min_queries_required,
        "insufficient_data": block.insufficient_data,
        "queries_with_results": block.queries_with_results,
        "precision_at_k": round(block.precision_at_k, 6),
        "recall_at_k": round(block.recall_at_k, 6),
        "f1_at_k": round(block.f1_at_k, 6),
        "precision_returned": _round_opt(block.precision_returned),
        "hit_rate_at_k": round(block.hit_rate_at_k, 6),
        "mrr_at_k": round(block.mrr_at_k, 6),
        "ndcg_at_k": round(block.ndcg_at_k, 6),
        "abstention_rate": round(block.abstention_rate, 6),
        "avg_returned": round(block.avg_returned, 6),
    }


def _deltas_to_dict(deltas: Mapping[str, float | None] | None) -> dict[str, float | None] | None:
    if deltas is None:
        return None
    return {k: _round_opt(v) for k, v in deltas.items()}


def _rec_to_dict(rec: GranularityRecommendation | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {
        "threshold": rec.threshold,
        "selection_basis": rec.selection_basis,
        "ndcg_at_k": round(rec.ndcg_at_k, 6),
        "f1_at_k": round(rec.f1_at_k, 6),
        "recall_at_k": round(rec.recall_at_k, 6),
        "precision_at_k": round(rec.precision_at_k, 6),
    }


def report_to_dict(report: EvaluationReport) -> dict[str, Any]:
    """Serialize report into strictly privacy-safe primitives (counts only for missing IDs)."""
    return {
        "report_schema_version": report.report_schema_version,
        "evaluation_timestamp": report.evaluation_timestamp,
        "metadata": {
            "dataset_id": report.dataset_id,
            "dataset_sha256": report.dataset_sha256,
            "dataset_schema_version": report.dataset_schema_version,
            "source": report.source,
            "snapshots_sha256": report.snapshots_sha256,
            "workspace_id_sha256": report.workspace_id_sha256,
            "mode": report.mode,
            "retrieval_execution_mode": report.retrieval_execution_mode,
            "thresholds": list(report.thresholds),
            "baseline_enabled": report.baseline_enabled,
            "baseline_threshold": report.baseline_threshold,
            "baseline_present": report.baseline_present,
            "top_k": report.top_k,
            "candidate_pool_size": report.candidate_pool_size,
            "rrf_k": report.rrf_k,
            "embedding_model": report.embedding_model,
            "embedding_dimensions": report.embedding_dimensions,
            "min_queries_required": report.min_queries_required,
        },
        "summary": {
            "total_queries": report.total_queries,
            "chunk_level": {
                "evaluated_queries": report.chunk_level_evaluated_queries,
                "min_queries_required": report.min_queries_required,
                "insufficient_data": report.chunk_level_insufficient_data,
            },
            "document_level": {
                "evaluated_queries": report.document_level_evaluated_queries,
                "min_queries_required": report.min_queries_required,
                "insufficient_data": report.document_level_insufficient_data,
            },
            "negative_queries": report.negative_query_count,
        },
        "missing_expected": {
            "checked": report.missing_expected.checked,
            "expected_chunks_total": report.missing_expected.expected_chunks_total,
            "missing_or_inaccessible_chunks": (
                report.missing_expected.missing_or_inaccessible_chunks
                if report.missing_expected.checked
                else None
            ),
            "in_workspace_out_of_scope_chunks": (
                report.missing_expected.in_workspace_out_of_scope_chunks
                if report.missing_expected.checked
                else None
            ),
            "in_workspace_ineligible_chunks": (
                report.missing_expected.in_workspace_ineligible_chunks
                if report.missing_expected.checked
                else None
            ),
            "expected_documents_total": report.missing_expected.expected_documents_total,
            "missing_or_inaccessible_documents": (
                report.missing_expected.missing_or_inaccessible_documents
                if report.missing_expected.checked
                else None
            ),
            "in_workspace_out_of_scope_documents": (
                report.missing_expected.in_workspace_out_of_scope_documents
                if report.missing_expected.checked
                else None
            ),
            "in_workspace_ineligible_documents": (
                report.missing_expected.in_workspace_ineligible_documents
                if report.missing_expected.checked
                else None
            ),
        },
        "recommendations": {
            "chunk_level": _rec_to_dict(report.chunk_level_recommendation),
            "document_level": _rec_to_dict(report.document_level_recommendation),
        },
        "warnings": list(report.warnings),
        "notes": {
            "hnsw_approximate": report.hnsw_approximate_note,
            "missing_id_isolation": report.missing_id_isolation_note,
        },
        "results": [
            {
                "threshold": entry.threshold,
                "is_baseline": entry.is_baseline,
                "chunk_level": _granularity_to_dict(entry.chunk_level),
                "document_level": _granularity_to_dict(entry.document_level),
                "negative_queries": (
                    {
                        "evaluated_queries": entry.negative_queries.evaluated_queries,
                        "false_positive_count": entry.negative_queries.false_positive_count,
                        "false_positive_rate": round(entry.negative_queries.false_positive_rate, 6),
                    }
                    if entry.negative_queries is not None
                    else None
                ),
                "delta_vs_baseline": {
                    "chunk_level": _deltas_to_dict(entry.delta_vs_baseline_chunk),
                    "document_level": _deltas_to_dict(entry.delta_vs_baseline_document),
                },
                "per_query": [
                    {
                        "query_id": pq.query_id,
                        "query_sha256": pq.query_sha256,
                        "expect_empty": pq.expect_empty,
                        "retrieved_count": pq.retrieved_count,
                        "missing_expected_chunk_count": pq.missing_expected_chunk_count,
                        "missing_expected_document_count": pq.missing_expected_document_count,
                        "chunk_relevant_retrieved": pq.chunk_relevant_retrieved,
                        "chunk_first_relevant_rank": pq.chunk_first_relevant_rank,
                        "chunk_precision_at_k": _round_opt(pq.chunk_precision_at_k),
                        "chunk_recall_at_k": _round_opt(pq.chunk_recall_at_k),
                        "chunk_f1_at_k": _round_opt(pq.chunk_f1_at_k),
                        "chunk_precision_returned": _round_opt(pq.chunk_precision_returned),
                        "chunk_ndcg_at_k": _round_opt(pq.chunk_ndcg_at_k),
                        "doc_relevant_retrieved": pq.doc_relevant_retrieved,
                        "doc_first_relevant_rank": pq.doc_first_relevant_rank,
                        "doc_precision_at_k": _round_opt(pq.doc_precision_at_k),
                        "doc_recall_at_k": _round_opt(pq.doc_recall_at_k),
                        "doc_f1_at_k": _round_opt(pq.doc_f1_at_k),
                        "doc_precision_returned": _round_opt(pq.doc_precision_returned),
                        "doc_ndcg_at_k": _round_opt(pq.doc_ndcg_at_k),
                    }
                    for pq in entry.per_query
                ],
            }
            for entry in report.results
        ],
    }


def format_report_json(report: EvaluationReport) -> str:
    return json.dumps(report_to_dict(report), indent=2, sort_keys=True)


def _fmt_threshold(value: float) -> str:
    formatted = f"{value:.6f}".rstrip("0")
    if formatted.endswith("."):
        return formatted + "00"
    if "." in formatted and len(formatted.split(".")[1]) < 2:
        return formatted + "0"
    return formatted


def _fmt_num(val: float | None) -> str:
    return f"{val:.4f}" if val is not None else "N/A"


def _fmt_delta(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val:+.4f}"


def _render_granularity_table(
    report: EvaluationReport,
    *,
    granularity: GranularityName,
    title: str,
) -> list[str]:
    is_chunk = granularity == "chunk_level"
    eval_count = (
        report.chunk_level_evaluated_queries
        if is_chunk
        else report.document_level_evaluated_queries
    )
    insuff = (
        report.chunk_level_insufficient_data
        if is_chunk
        else report.document_level_insufficient_data
    )
    rec = report.chunk_level_recommendation if is_chunk else report.document_level_recommendation
    lines = [
        f"## {title}",
        "",
        (
            f"- Evaluated positive queries: **{eval_count}** "
            f"(minimum required: **{report.min_queries_required}**, "
            f"insufficient_data: **{str(insuff).lower()}**)"
        ),
    ]
    if rec is not None:
        lines.append(
            f"- Advisory suggestion: **{_fmt_threshold(rec.threshold)}** "
            f"(nDCG@K={rec.ndcg_at_k:.4f}, F1@K={rec.f1_at_k:.4f}, "
            f"Recall@K={rec.recall_at_k:.4f}; does not modify production config)"
        )
    else:
        lines.append("- Advisory suggestion: **suppressed** (insufficient data or no queries)")

    if eval_count == 0:
        lines.extend(["", "_N/A — no positive queries at this granularity._", ""])
        return lines

    show_delta = report.baseline_enabled and report.baseline_present
    header = (
        "| Threshold | Base | P@K | R@K | F1@K | P_ret (n) "
        "| Hit@K | MRR@K | nDCG@K | Abstain | AvgRet |"
    )
    sep = "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    if show_delta:
        header += " ΔF1@K | ΔnDCG@K |"
        sep += "---:|---:|"
    lines.extend(["", header, sep])
    for entry in report.results:
        block = entry.chunk_level if is_chunk else entry.document_level
        assert block is not None
        p_ret = f"{_fmt_num(block.precision_returned)} ({block.queries_with_results})"
        row = (
            f"| {_fmt_threshold(entry.threshold)} | {'*' if entry.is_baseline else ''} "
            f"| {_fmt_num(block.precision_at_k)} | {_fmt_num(block.recall_at_k)} "
            f"| {_fmt_num(block.f1_at_k)} | {p_ret} "
            f"| {_fmt_num(block.hit_rate_at_k)} | {_fmt_num(block.mrr_at_k)} "
            f"| {_fmt_num(block.ndcg_at_k)} | {_fmt_num(block.abstention_rate)} "
            f"| {block.avg_returned:.2f} |"
        )
        if show_delta:
            deltas = entry.delta_vs_baseline_chunk if is_chunk else entry.delta_vs_baseline_document
            df1 = _fmt_delta(deltas["f1_at_k"] if deltas else None)
            dndcg = _fmt_delta(deltas["ndcg_at_k"] if deltas else None)
            row += f" {df1} | {dndcg} |"
        lines.append(row)
    lines.append("")
    return lines


def format_report_markdown(report: EvaluationReport) -> str:
    """Render a concise, privacy-safe Markdown calibration report."""
    lines = [
        "# RAG Similarity-Threshold Calibration Report",
        "",
        "## Reproducibility Metadata",
        "",
        f"- **Evaluation Timestamp (UTC):** `{report.evaluation_timestamp}`",
        f"- **Dataset ID:** `{report.dataset_id}` (schema v{report.dataset_schema_version})",
        f"- **Dataset SHA-256:** `{report.dataset_sha256}`",
        f"- **Source:** `{report.source}`",
    ]
    if report.snapshots_sha256 is not None:
        lines.append(f"- **Snapshots SHA-256:** `{report.snapshots_sha256}`")
    if report.workspace_id_sha256 is not None:
        lines.append(f"- **Workspace SHA-256:** `{report.workspace_id_sha256}`")
    lines.extend(
        [
            f"- **Mode:** `{report.mode}` | **Execution:** `{report.retrieval_execution_mode}`",
            f"- **Embedding Model:** `{report.embedding_model}` ({report.embedding_dimensions}d)",
            (
                f"- **Top-K:** `{report.top_k}` | **Pool Size:** `{report.candidate_pool_size}`"
                + (f" | **RRF k:** `{report.rrf_k}`" if report.rrf_k is not None else "")
            ),
            f"- **Thresholds:** `{', '.join(_fmt_threshold(t) for t in report.thresholds)}`",
            (
                f"- **Baseline:** enabled=`{str(report.baseline_enabled).lower()}`, "
                f"present=`{str(report.baseline_present).lower()}`, "
                f"threshold=`{report.baseline_threshold}`"
            ),
            "",
        ]
    )

    if report.warnings:
        lines.extend(["## Warnings", ""])
        for warn in report.warnings:
            lines.append(f"- {warn}")
        lines.append("")

    lines.extend(
        _render_granularity_table(
            report,
            granularity="chunk_level",
            title="Chunk-Level Metrics",
        )
    )
    lines.extend(
        _render_granularity_table(
            report,
            granularity="document_level",
            title="Document-Level Metrics",
        )
    )

    if report.negative_query_count > 0:
        lines.extend(
            [
                "## Negative Queries (`expect_empty=true`)",
                "",
                "| Threshold | Evaluated | False Positives | False Positive Rate |",
                "|---:|---:|---:|---:|",
            ]
        )
        for entry in report.results:
            neg = entry.negative_queries
            assert neg is not None
            lines.append(
                f"| {_fmt_threshold(entry.threshold)} | {neg.evaluated_queries} "
                f"| {neg.false_positive_count} | {neg.false_positive_rate:.4f} |"
            )
        lines.append("")

    miss = report.missing_expected
    if miss.checked:
        missing_lines = [
            "## Missing / Inaccessible Expected IDs (Counts Only)",
            "",
            (
                f"- Expected chunks (per-query occurrences): **{miss.expected_chunks_total}** | "
                f"missing/inaccessible: **{miss.missing_or_inaccessible_chunks}** | "
                f"in-workspace out-of-scope: **{miss.in_workspace_out_of_scope_chunks}** | "
                f"in-workspace ineligible: **{miss.in_workspace_ineligible_chunks}**"
            ),
            (
                f"- Expected documents (per-query occurrences): "
                f"**{miss.expected_documents_total}** | "
                f"missing/inaccessible: **{miss.missing_or_inaccessible_documents}** | "
                f"in-workspace out-of-scope: **{miss.in_workspace_out_of_scope_documents}** | "
                f"in-workspace ineligible: **{miss.in_workspace_ineligible_documents}**"
            ),
        ]
    else:
        missing_lines = [
            "## Missing / Inaccessible Expected IDs (Counts Only)",
            "",
            "- Live existence check: **not performed** (snapshot replay mode).",
            (
                f"- Expected chunks (per-query occurrences): **{miss.expected_chunks_total}** | "
                "missing/inaccessible: **not checked** | "
                "in-workspace out-of-scope: **not checked** | "
                "in-workspace ineligible: **not checked**"
            ),
            (
                f"- Expected documents (per-query occurrences): "
                f"**{miss.expected_documents_total}** | "
                "missing/inaccessible: **not checked** | "
                "in-workspace out-of-scope: **not checked** | "
                "in-workspace ineligible: **not checked**"
            ),
        ]
    lines.extend(
        [
            *missing_lines,
            "",
            "## Notes",
            "",
            f"- **HNSW Approximation:** {report.hnsw_approximate_note}",
            f"- **Tenant Isolation:** {report.missing_id_isolation_note}",
            "- **F1 Definition:** `f1_at_k` is the harmonic mean of `precision_at_k` "
            "(`rel / top_k`) and `recall_at_k` (`rel / |G|`); `precision_returned` "
            "(`rel / len(returned)`) is reported separately as a diagnostic only.",
            "",
        ]
    )
    return "\n".join(lines)

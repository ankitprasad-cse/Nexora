"""Deterministic unit tests for Phase 17 M4 RAG similarity-threshold calibration CLI."""

from __future__ import annotations

import io
import json
import math
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.cli.rag_eval import (
    _default_open_live_backend,
    _read_file_bytes,
    _SqlAlchemyLiveEvalBackend,
    run_cli,
)
from app.services.rag_eval_math import (
    DEFAULT_THRESHOLDS,
    EvalMode,
    EvalQuery,
    EvalValidationError,
    KeywordCandidateRecord,
    MissingExpectedCounts,
    QuerySnapshot,
    SemanticCandidateRecord,
    _compute_single_query_ir,
    evaluate_thresholds,
    format_report_json,
    format_report_markdown,
    parse_candidate_snapshots,
    parse_eval_dataset,
    parse_thresholds,
    sha256_bytes,
    sha256_text,
)


def _uid(n: int) -> uuid.UUID:
    return uuid.UUID(f"00000000-0000-0000-0000-{n:012d}")


def _encode(obj: Any) -> bytes:
    return json.dumps(obj, indent=2).encode("utf-8")


def _sample_dataset_dict(queries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dataset_id": "unit-ds-v1",
        "description": "Synthetic test dataset",
        "queries": queries
        if queries is not None
        else [
            {
                "query_id": "q-1",
                "query": "sensitive-raw-query-text-alpha",
                "expected_chunk_ids": [str(_uid(1)), str(_uid(2))],
                "expected_document_ids": [str(_uid(10))],
                "expect_empty": False,
            },
            {
                "query_id": "q-neg-1",
                "query": "unrelated-cafeteria-question-beta",
                "expected_chunk_ids": [],
                "expected_document_ids": [],
                "expect_empty": True,
            },
        ],
    }


def _sample_snapshot_dict(
    dataset_sha256: str,
    *,
    queries: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "snapshot_id": "unit-snap-v1",
        "dataset_id": "unit-ds-v1",
        "dataset_sha256": dataset_sha256,
        "created_at": "2026-12-23T08:00:00Z",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimensions": 1536,
        "candidate_pool_size": 40,
        "min_similarity_floor": 0.10,
        "queries": queries
        if queries is not None
        else [
            {
                "query_id": "q-1",
                "semantic_candidates": [
                    {
                        "chunk_id": str(_uid(99)),
                        "document_id": str(_uid(90)),
                        "rank": 1,
                        "similarity_score": 0.80,
                    },
                    {
                        "chunk_id": str(_uid(1)),
                        "document_id": str(_uid(10)),
                        "rank": 2,
                        "similarity_score": 0.50,
                    },
                    {
                        "chunk_id": str(_uid(3)),
                        "document_id": str(_uid(10)),
                        "rank": 3,
                        "similarity_score": 0.40,
                    },
                ],
                "keyword_candidates": [
                    {
                        "chunk_id": str(_uid(2)),
                        "document_id": str(_uid(10)),
                        "rank": 1,
                        "keyword_score": 0.70,
                    }
                ],
            },
            {
                "query_id": "q-neg-1",
                "semantic_candidates": [
                    {
                        "chunk_id": str(_uid(99)),
                        "document_id": str(_uid(90)),
                        "rank": 1,
                        "similarity_score": 0.25,
                    }
                ],
                "keyword_candidates": [],
            },
        ],
    }
    base.update(overrides)
    return base


# --- 1. Dataset Validation ---


def test_parse_eval_dataset_valid_and_dedup_warning() -> None:
    ds_obj = _sample_dataset_dict(
        [
            {
                "query_id": "q-1",
                "query": "  normalized   question  ",
                "expected_chunk_ids": [str(_uid(1)), str(_uid(1))],
                "expected_document_ids": [str(_uid(10))],
                "expect_empty": False,
                "format": "pdf",
            }
        ]
    )
    dataset, warnings = parse_eval_dataset(_encode(ds_obj))
    assert dataset.dataset_id == "unit-ds-v1"
    assert len(dataset.dataset_sha256) == 64
    assert dataset.queries[0].query == "normalized question"
    assert len(dataset.queries[0].expected_chunk_ids) == 1
    assert any("deduplicated" in w for w in warnings)


def test_parse_eval_dataset_rejects_malformed_inputs_safely() -> None:
    secret_query = "TOP_SECRET_USER_QUESTION_DO_NOT_ECHO"
    bad_cases: list[bytes] = [
        b"{}",
        _encode({**_sample_dataset_dict(), "schema_version": 2}),
        _encode({**_sample_dataset_dict(), "extra_root": True}),
        _encode(_sample_dataset_dict([])),
        _encode(
            _sample_dataset_dict(
                [
                    {
                        "query_id": "dup",
                        "query": secret_query,
                        "expected_chunk_ids": [str(_uid(1))],
                    },
                    {
                        "query_id": "dup",
                        "query": secret_query,
                        "expected_chunk_ids": [str(_uid(2))],
                    },
                ]
            )
        ),
        _encode(
            _sample_dataset_dict(
                [
                    {
                        "query_id": "q-blank",
                        "query": "   ",
                        "expected_chunk_ids": [str(_uid(1))],
                    }
                ]
            )
        ),
        _encode(
            _sample_dataset_dict(
                [
                    {
                        "query_id": "q-bad-uuid",
                        "query": secret_query,
                        "expected_chunk_ids": ["not-a-uuid"],
                    }
                ]
            )
        ),
        _encode(
            _sample_dataset_dict(
                [
                    {
                        "query_id": "q-no-gt",
                        "query": secret_query,
                        "expected_chunk_ids": [],
                        "expected_document_ids": [],
                        "expect_empty": False,
                    }
                ]
            )
        ),
        _encode(
            _sample_dataset_dict(
                [
                    {
                        "query_id": "q-neg-with-gt",
                        "query": secret_query,
                        "expected_chunk_ids": [str(_uid(1))],
                        "expect_empty": True,
                    }
                ]
            )
        ),
        b'{"schema_version": 1, "dataset_id": "d", "queries": [], "x": NaN}',
    ]
    for raw in bad_cases:
        with pytest.raises(EvalValidationError) as exc_info:
            parse_eval_dataset(raw)
        assert secret_query not in str(exc_info.value)


# --- 2. Snapshot Schema & Metadata Validation ---


def test_parse_candidate_snapshots_valid_and_metadata_rules() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap_bytes = _encode(_sample_snapshot_dict(dataset.dataset_sha256))
    snap, warnings = parse_candidate_snapshots(
        snap_bytes,
        dataset=dataset,
        requested_min_threshold=0.15,
    )
    assert snap.snapshot_id == "unit-snap-v1"
    assert snap.snapshots_sha256 == sha256_bytes(snap_bytes)
    assert snap.embedding_dimensions == 1536
    assert snap.candidate_pool_size == 40
    assert warnings == []

    # Invalid metadata and structural cases must all fail safely.
    bad_snapshots: list[bytes] = [
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, schema_version=99)),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256.upper())),
        _encode(_sample_snapshot_dict("abc123")),
        _encode(_sample_snapshot_dict("0" * 64)),  # wrong dataset digest
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, dataset_id="other-ds")),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, created_at="2026-12-23T08:00:00")),
        _encode(
            _sample_snapshot_dict(dataset.dataset_sha256, created_at="2026-12-23T13:30:00+05:30")
        ),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, embedding_dimensions=0)),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, embedding_dimensions=True)),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, candidate_pool_size=0)),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, candidate_pool_size=False)),
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, min_similarity_floor=0.30)),
        # Missing dataset query snapshot.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [],
                        "keyword_candidates": [],
                    }
                ],
            )
        ),
        # Duplicate query_id.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {"query_id": "q-1", "semantic_candidates": [], "keyword_candidates": []},
                    {"query_id": "q-1", "semantic_candidates": [], "keyword_candidates": []},
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Duplicate chunk_id within semantic_candidates.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": 0.9,
                            },
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 2,
                                "similarity_score": 0.8,
                            },
                        ],
                        "keyword_candidates": [],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Rank gap (1, 3).
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": 0.9,
                            },
                            {
                                "chunk_id": str(_uid(2)),
                                "document_id": str(_uid(10)),
                                "rank": 3,
                                "similarity_score": 0.8,
                            },
                        ],
                        "keyword_candidates": [],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Non-monotonic similarity_score vs rank.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": 0.5,
                            },
                            {
                                "chunk_id": str(_uid(2)),
                                "document_id": str(_uid(10)),
                                "rank": 2,
                                "similarity_score": 0.7,
                            },
                        ],
                        "keyword_candidates": [],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Conflicting document_id for overlapping chunk_id across channels.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": 0.9,
                            }
                        ],
                        "keyword_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(11)),
                                "rank": 1,
                                "keyword_score": 0.5,
                            }
                        ],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Boolean score & out-of-range score.
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": True,
                            }
                        ],
                        "keyword_candidates": [],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        _encode(
            _sample_snapshot_dict(
                dataset.dataset_sha256,
                queries=[
                    {
                        "query_id": "q-1",
                        "semantic_candidates": [
                            {
                                "chunk_id": str(_uid(1)),
                                "document_id": str(_uid(10)),
                                "rank": 1,
                                "similarity_score": 1.2,
                            }
                        ],
                        "keyword_candidates": [],
                    },
                    {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
                ],
            )
        ),
        # Non-finite JSON constant in snapshot.
        snap_bytes.replace(b"0.8", b"NaN"),
    ]
    for bad in bad_snapshots:
        with pytest.raises(EvalValidationError):
            parse_candidate_snapshots(
                bad,
                dataset=dataset,
                requested_min_threshold=0.15,
            )


# --- 3. Thresholds, Baseline, F1 Semantics, Granularity & Missing IDs ---


def test_thresholds_and_baseline_handling() -> None:
    default_t, has_base, warnings = parse_thresholds(None, no_baseline=False)
    assert default_t == DEFAULT_THRESHOLDS
    assert 0.35 in default_t and has_base and not warnings

    custom_t, has_base2, warnings2 = parse_thresholds("0.50,0.20,0.50", no_baseline=False)
    # Exact values preserved — 0.35 is NEVER silently inserted.
    assert custom_t == (0.2, 0.5)
    assert not has_base2
    assert any("0.35" in w for w in warnings2)

    suppressed_t, has_base3, warnings3 = parse_thresholds("0.20,0.50", no_baseline=True)
    assert suppressed_t == (0.2, 0.5)
    assert not has_base3
    assert warnings3 == []

    for bad in ("", "0.2,1.5", "-0.1", "abc", "nan", "inf"):
        with pytest.raises(EvalValidationError):
            parse_thresholds(bad)


def test_exact_ir_f1_precision_returned_hybrid_and_doc_dedupe() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap, _ = parse_candidate_snapshots(
        _encode(_sample_snapshot_dict(dataset.dataset_sha256)),
        dataset=dataset,
        requested_min_threshold=0.20,
    )
    t_eval = datetime(2026, 12, 23, 9, 0, 0, tzinfo=UTC)

    # Semantic mode at t=0.60 drops uid(1) (0.50) and uid(3) (0.40), keeping only uid(99).
    # At t=0.35 keeps uid(99), uid(1), uid(3) -> 1 of 2 expected chunks found at rank 2.
    sem_report = evaluate_thresholds(
        dataset=dataset,
        candidates_by_query=snap.queries,
        mode="semantic",
        retrieval_execution_mode="snapshot_replay",
        thresholds=(0.35, 0.60),
        baseline_enabled=True,
        baseline_present=True,
        top_k=4,
        candidate_pool_size=40,
        rrf_k=60,
        embedding_model="gemini-embedding-2",
        embedding_dimensions=1536,
        source="snapshots",
        snapshots_sha256=snap.snapshots_sha256,
        min_queries=1,
        evaluation_timestamp=t_eval,
    )

    at_035 = sem_report.results[0]
    c035 = at_035.chunk_level
    assert c035 is not None
    # P@4 = 1/4 = 0.25, R@4 = 1/2 = 0.50, F1@4 = 2*0.25*0.5/(0.25+0.5) = 1/3.
    # precision_returned = 1/3 (separate diagnostic; NOT used for F1).
    assert math.isclose(c035.precision_at_k, 0.25)
    assert math.isclose(c035.recall_at_k, 0.50)
    assert math.isclose(c035.f1_at_k, (2.0 * 0.25 * 0.50) / (0.25 + 0.50))
    assert c035.precision_returned is not None
    assert math.isclose(c035.precision_returned, 1.0 / 3.0)
    assert math.isclose(c035.mrr_at_k, 0.50)
    idcg_2 = 1.0 / math.log2(2) + 1.0 / math.log2(3)
    assert math.isclose(c035.ndcg_at_k, (1.0 / math.log2(3)) / idcg_2)

    # Doc level deduplicates uid(1) & uid(3) (both doc uid(10)) -> retrieved docs [90, 10].
    d035 = at_035.document_level
    assert d035 is not None
    assert d035.avg_returned == 2.0
    assert math.isclose(d035.precision_at_k, 0.25)
    assert math.isclose(d035.recall_at_k, 1.0)
    assert math.isclose(d035.precision_returned or 0.0, 0.5)

    # Negative query uid(99) has sim=0.25 < 0.35 -> 0 false positives.
    assert at_035.negative_queries is not None
    assert at_035.negative_queries.false_positive_rate == 0.0

    # At t=0.60, uid(1) (0.50) and uid(3) (0.40) are dropped; only uid(99) remains.
    at_060 = sem_report.results[1]
    assert at_060.threshold == 0.60
    assert at_060.is_baseline is False
    c060 = at_060.chunk_level
    assert c060 is not None
    assert c060.precision_at_k == 0.0
    assert c060.recall_at_k == 0.0
    assert c060.f1_at_k == 0.0
    assert c060.precision_returned == 0.0
    assert c060.mrr_at_k == 0.0
    assert c060.ndcg_at_k == 0.0
    assert c060.abstention_rate == 0.0
    assert c060.avg_returned == 1.0

    # Baseline delta checks (0.35 baseline vs itself == 0; 0.60 vs 0.35 is negative).
    assert at_035.delta_vs_baseline_chunk is not None
    assert math.isclose(at_035.delta_vs_baseline_chunk["f1_at_k"] or 0.0, 0.0)
    assert math.isclose(at_035.delta_vs_baseline_chunk["ndcg_at_k"] or 0.0, 0.0)
    assert at_060.delta_vs_baseline_chunk is not None
    assert math.isclose(at_060.delta_vs_baseline_chunk["precision_at_k"] or 0.0, -0.25)
    assert math.isclose(at_060.delta_vs_baseline_chunk["recall_at_k"] or 0.0, -0.50)
    assert math.isclose(
        at_060.delta_vs_baseline_chunk["f1_at_k"] or 0.0,
        -((2.0 * 0.25 * 0.50) / (0.25 + 0.50)),
    )
    assert math.isclose(
        at_060.delta_vs_baseline_chunk["ndcg_at_k"] or 0.0,
        -((1.0 / math.log2(3)) / idcg_2),
    )
    assert at_060.delta_vs_baseline_document is not None
    assert math.isclose(at_060.delta_vs_baseline_document["recall_at_k"] or 0.0, -1.0)

    # Hybrid mode at t=0.90 drops ALL semantic hits, yet preserves keyword-only uid(2)!
    hyb_report = evaluate_thresholds(
        dataset=dataset,
        candidates_by_query=snap.queries,
        mode="hybrid",
        retrieval_execution_mode="snapshot_replay",
        thresholds=(0.90,),
        baseline_enabled=False,
        baseline_present=False,
        top_k=4,
        candidate_pool_size=40,
        rrf_k=60,
        embedding_model="gemini-embedding-2",
        embedding_dimensions=1536,
        source="snapshots",
        snapshots_sha256=snap.snapshots_sha256,
        min_queries=1,
        evaluation_timestamp=t_eval,
    )
    h_chunk = hyb_report.results[0].chunk_level
    assert h_chunk is not None
    assert math.isclose(h_chunk.recall_at_k, 0.50)
    assert math.isclose(h_chunk.mrr_at_k, 1.0)
    assert hyb_report.results[0].delta_vs_baseline_chunk is None


def test_granularity_min_queries_missing_denominator_and_privacy() -> None:
    raw_ws = "99999999-9999-9999-9999-999999999999"
    queries: list[dict[str, Any]] = []
    snap_queries: list[dict[str, Any]] = []

    # 3 chunk-labeled positive queries (meets min_queries=3),
    # 1 doc-labeled positive query (below min_queries=3 -> insufficient_data=True),
    # 2 negative queries (must NOT inflate positive counts).
    for i in range(1, 4):
        queries.append(
            {
                "query_id": f"c-{i}",
                "query": f"PRIVATE_QUERY_{i}",
                "expected_chunk_ids": [str(_uid(i)), str(_uid(500 + i))],
                "expected_document_ids": [],
            }
        )
        snap_queries.append(
            {
                "query_id": f"c-{i}",
                "semantic_candidates": [
                    {
                        "chunk_id": str(_uid(i)),
                        "document_id": str(_uid(100)),
                        "rank": 1,
                        "similarity_score": 0.70,
                    }
                ],
                "keyword_candidates": [],
            }
        )
    queries.append(
        {
            "query_id": "d-1",
            "query": "PRIVATE_DOC_QUERY",
            "expected_chunk_ids": [],
            "expected_document_ids": [str(_uid(200))],
        }
    )
    snap_queries.append(
        {
            "query_id": "d-1",
            "semantic_candidates": [],
            "keyword_candidates": [],
        }
    )
    for j in range(1, 3):
        queries.append(
            {
                "query_id": f"n-{j}",
                "query": f"NEGATIVE_QUERY_{j}",
                "expect_empty": True,
            }
        )
        snap_queries.append(
            {
                "query_id": f"n-{j}",
                "semantic_candidates": [],
                "keyword_candidates": [],
            }
        )

    ds_bytes = _encode(_sample_dataset_dict(queries))
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap, _ = parse_candidate_snapshots(
        _encode(_sample_snapshot_dict(dataset.dataset_sha256, queries=snap_queries)),
        dataset=dataset,
        requested_min_threshold=0.35,
    )
    t_eval = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)
    missing = MissingExpectedCounts(
        expected_chunks_total=6,
        missing_or_inaccessible_chunks=3,
        in_workspace_ineligible_chunks=1,
        expected_documents_total=1,
        missing_or_inaccessible_documents=0,
        in_workspace_ineligible_documents=0,
        per_query_missing_chunks={"c-1": 1, "c-2": 1, "c-3": 1},
    )
    report = evaluate_thresholds(
        dataset=dataset,
        candidates_by_query=snap.queries,
        mode="semantic",
        retrieval_execution_mode="snapshot_replay",
        thresholds=(0.35,),
        baseline_enabled=True,
        baseline_present=True,
        top_k=5,
        candidate_pool_size=40,
        rrf_k=60,
        embedding_model="gemini-embedding-2",
        embedding_dimensions=1536,
        source="postgres",
        workspace_id_sha256=sha256_text(raw_ws),
        min_queries=3,
        missing_expected=missing,
        evaluation_timestamp=t_eval,
    )
    # Chunk has 3 >= 3 (recommendation present); doc has 1 < 3 (recommendation suppressed).
    assert report.chunk_level_evaluated_queries == 3
    assert report.chunk_level_insufficient_data is False
    assert report.chunk_level_recommendation is not None
    assert report.document_level_evaluated_queries == 1
    assert report.document_level_insufficient_data is True
    assert report.document_level_recommendation is None
    assert report.negative_query_count == 2

    # Missing expected IDs stay in denominator (1 retrieved / 2 expected = 0.50 recall).
    c_metrics = report.results[0].chunk_level
    assert c_metrics is not None and math.isclose(c_metrics.recall_at_k, 0.50)

    # Zero retrieved on d-1 -> precision_returned is None (excluded from mean), F1=0.0.
    d_metrics = report.results[0].document_level
    assert d_metrics is not None
    assert d_metrics.precision_returned is None
    assert d_metrics.queries_with_results == 0
    assert d_metrics.f1_at_k == 0.0
    assert d_metrics.abstention_rate == 1.0

    # Privacy checks: zero raw query text, zero raw workspace UUID, zero raw missing UUID lists.
    json_out = format_report_json(report)
    md_out = format_report_markdown(report)
    for rendered in (json_out, md_out):
        assert "PRIVATE_QUERY" not in rendered
        assert "PRIVATE_DOC_QUERY" not in rendered
        assert raw_ws not in rendered
        assert str(_uid(501)) not in rendered
        assert str(_uid(502)) not in rendered
        assert str(_uid(503)) not in rendered
        assert "missing_expected_chunk_ids" not in rendered
        assert "missing_expected_document_ids" not in rendered

    # Deterministic byte-identical rendering.
    assert json_out == format_report_json(report)
    assert md_out == format_report_markdown(report)


# --- 4. CLI Contract, Single-Query Pool vs Per-Threshold SQL, Tenant Scope ---


class _MockLiveBackend:
    embedding_model = "gemini-embedding-2"
    embedding_dimensions = 1536

    def __init__(self, *, missing_counts: MissingExpectedCounts | None = None) -> None:
        self.semantic_calls: list[tuple[str, float, uuid.UUID | None]] = []
        self.keyword_calls: list[str] = []
        self.embed_calls: list[str] = []
        self.verified_collections: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.closed = False
        self._missing = missing_counts or MissingExpectedCounts()

    def verify_collection_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> bool:
        self.verified_collections.append((workspace_id, collection_id))
        return True

    def embed_query(self, query: str) -> list[float]:
        self.embed_calls.append(query)
        return [0.01] * 1536

    def search_semantic(
        self,
        *,
        workspace_id: uuid.UUID,
        query_embedding: list[float],
        limit: int,
        min_similarity: float,
        query: EvalQuery,
    ) -> tuple[SemanticCandidateRecord, ...]:
        self.semantic_calls.append((query.query_id, min_similarity, query.collection_id))
        return (
            SemanticCandidateRecord(
                chunk_id=_uid(1),
                document_id=_uid(10),
                rank=1,
                similarity_score=0.60,
            ),
        )

    def search_keyword(
        self,
        *,
        workspace_id: uuid.UUID,
        query_text: str,
        limit: int,
        query: EvalQuery,
    ) -> tuple[KeywordCandidateRecord, ...]:
        self.keyword_calls.append(query.query_id)
        return ()

    def inspect_missing_expected(
        self,
        *,
        workspace_id: uuid.UUID,
        queries: Sequence[EvalQuery],
        mode: EvalMode = "semantic",
    ) -> MissingExpectedCounts:
        return self._missing

    def close(self) -> None:
        self.closed = True


def test_cli_validate_and_snapshot_evaluate_and_file_outputs() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap_bytes = _encode(_sample_snapshot_dict(dataset.dataset_sha256))
    t_eval = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)

    with tempfile.TemporaryDirectory() as tmp:
        ds_path = Path(tmp) / "eval.json"
        snap_path = Path(tmp) / "snap.json"
        out_json = Path(tmp) / "report.json"
        out_md = Path(tmp) / "report.md"
        ds_path.write_bytes(ds_bytes)
        snap_path.write_bytes(snap_bytes)

        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = run_cli(["validate", "--dataset", str(ds_path)], stdout=stdout, stderr=stderr)
        assert rc == 0 and "VALID dataset_id=unit-ds-v1" in stdout.getvalue()

        stdout2 = io.StringIO()
        stderr2 = io.StringIO()
        rc2 = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--snapshots",
                str(snap_path),
                "--mode",
                "hybrid",
                "--thresholds",
                "0.20,0.35,0.60",
                "--output-json",
                str(out_json),
                "--output-md",
                str(out_md),
            ],
            clock=lambda: t_eval,
            stdout=stdout2,
            stderr=stderr2,
        )
        assert rc2 == 0
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
        assert parsed["metadata"]["source"] == "snapshots"
        assert parsed["metadata"]["snapshots_sha256"] == sha256_bytes(snap_bytes)
        assert parsed["missing_expected"]["checked"] is False
        assert parsed["missing_expected"]["expected_chunks_total"] == 2
        assert parsed["missing_expected"]["expected_documents_total"] == 1
        assert parsed["missing_expected"]["missing_or_inaccessible_chunks"] is None
        assert parsed["missing_expected"]["in_workspace_out_of_scope_chunks"] is None
        assert parsed["missing_expected"]["in_workspace_ineligible_chunks"] is None
        assert "sensitive-raw-query-text-alpha" not in out_json.read_text(encoding="utf-8")
        md_content = out_md.read_text(encoding="utf-8")
        assert "RAG Similarity-Threshold Calibration Report" in md_content
        assert "not performed" in md_content
        assert "not checked" in md_content

        # --per-threshold-sql rejected with --snapshots.
        rc_bad = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--snapshots",
                str(snap_path),
                "--per-threshold-sql",
            ],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_bad == 2


def test_cli_live_single_pool_vs_per_threshold_sql_and_fail_on_missing() -> None:
    col_id = _uid(77)
    ws_id = _uid(88)
    ds_bytes = _encode(
        _sample_dataset_dict(
            [
                {
                    "query_id": "q-live-1",
                    "query": "scoped query",
                    "expected_chunk_ids": [str(_uid(1))],
                    "expected_document_ids": [str(_uid(10))],
                    "collection_id": str(col_id),
                }
            ]
        )
    )
    with tempfile.TemporaryDirectory() as tmp:
        ds_path = Path(tmp) / "live.json"
        ds_path.write_bytes(ds_bytes)

        # Single-query pooling: 1 embed call, 1 semantic SQL call at min(thresholds)=0.20.
        backend_pool = _MockLiveBackend()
        rc_pool = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--workspace-id",
                str(ws_id),
                "--mode",
                "hybrid",
                "--thresholds",
                "0.20,0.35,0.60",
                "--format",
                "json",
            ],
            open_backend=lambda: backend_pool,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_pool == 0
        assert backend_pool.closed
        assert backend_pool.verified_collections == [(ws_id, col_id)]
        assert len(backend_pool.embed_calls) == 1
        assert backend_pool.semantic_calls == [("q-live-1", 0.2, col_id)]
        assert backend_pool.keyword_calls == ["q-live-1"]

        # Per-threshold SQL: 1 embed call, 3 semantic SQL calls (one per threshold).
        backend_per = _MockLiveBackend(
            missing_counts=MissingExpectedCounts(
                expected_chunks_total=1,
                missing_or_inaccessible_chunks=1,
                expected_documents_total=1,
            )
        )
        stderr_per = io.StringIO()
        rc_per = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--workspace-id",
                str(ws_id),
                "--mode",
                "hybrid",
                "--thresholds",
                "0.20,0.35,0.60",
                "--per-threshold-sql",
                "--fail-on-missing",
                "--format",
                "json",
            ],
            open_backend=lambda: backend_per,
            stdout=io.StringIO(),
            stderr=stderr_per,
        )
        assert rc_per == 1
        assert backend_per.closed
        assert len(backend_per.embed_calls) == 1
        assert backend_per.semantic_calls == [
            ("q-live-1", 0.2, col_id),
            ("q-live-1", 0.35, col_id),
            ("q-live-1", 0.6, col_id),
        ]
        assert "fail-on-missing" in stderr_per.getvalue()


# --- 5. Phase 17 M4 Remediation Regression Tests (M1, M2, L1-L12) ---


def test_parse_eval_dataset_rejects_null_expected_lists_but_allows_optional_nulls() -> None:
    # Optional scope filters may be null.
    optional_null_ds = _sample_dataset_dict(
        [
            {
                "query_id": "q-opt",
                "query": "valid question",
                "expected_chunk_ids": [str(_uid(1))],
                "expected_document_ids": [],
                "collection_id": None,
                "document_ids": None,
                "tag_ids": None,
                "format": None,
            }
        ]
    )
    parsed, _ = parse_eval_dataset(_encode(optional_null_ds))
    assert parsed.queries[0].document_ids == ()
    assert parsed.queries[0].tag_ids == ()

    # Explicitly null expected_* lists must be rejected (L2).
    for field_name in ("expected_chunk_ids", "expected_document_ids"):
        bad = _sample_dataset_dict(
            [
                {
                    "query_id": "q-null",
                    "query": "valid question",
                    "expected_chunk_ids": [str(_uid(1))],
                    "expected_document_ids": [str(_uid(10))],
                }
            ]
        )
        bad["queries"][0][field_name] = None
        with pytest.raises(EvalValidationError):
            parse_eval_dataset(_encode(bad))


def test_parse_candidate_snapshots_keyword_score_consistency() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)

    # Inverted keyword_score vs ascending rank must fail (L3).
    inverted = _sample_snapshot_dict(
        dataset.dataset_sha256,
        queries=[
            {
                "query_id": "q-1",
                "semantic_candidates": [],
                "keyword_candidates": [
                    {
                        "chunk_id": str(_uid(1)),
                        "document_id": str(_uid(10)),
                        "rank": 1,
                        "keyword_score": 0.2,
                    },
                    {
                        "chunk_id": str(_uid(2)),
                        "document_id": str(_uid(10)),
                        "rank": 2,
                        "keyword_score": 0.8,
                    },
                ],
            },
            {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
        ],
    )
    with pytest.raises(EvalValidationError):
        parse_candidate_snapshots(_encode(inverted), dataset=dataset, requested_min_threshold=0.35)

    # Mixed null and numeric keyword_score must fail (L3).
    mixed_null = _sample_snapshot_dict(
        dataset.dataset_sha256,
        queries=[
            {
                "query_id": "q-1",
                "semantic_candidates": [],
                "keyword_candidates": [
                    {
                        "chunk_id": str(_uid(1)),
                        "document_id": str(_uid(10)),
                        "rank": 1,
                        "keyword_score": 0.7,
                    },
                    {
                        "chunk_id": str(_uid(2)),
                        "document_id": str(_uid(10)),
                        "rank": 2,
                        "keyword_score": None,
                    },
                ],
            },
            {"query_id": "q-neg-1", "semantic_candidates": [], "keyword_candidates": []},
        ],
    )
    with pytest.raises(EvalValidationError):
        parse_candidate_snapshots(
            _encode(mixed_null),
            dataset=dataset,
            requested_min_threshold=0.35,
        )


def test_float_boundary_thresholds_including_045_and_markdown_precision() -> None:
    ds_bytes = _encode(
        _sample_dataset_dict(
            [
                {
                    "query_id": "q-edge",
                    "query": "boundary test",
                    "expected_chunk_ids": [str(_uid(1))],
                }
            ]
        )
    )
    dataset, _ = parse_eval_dataset(ds_bytes)
    t_eval = datetime(2026, 12, 23, 11, 0, 0, tzinfo=UTC)

    # Simulate SQL cosine distance -> 1.0 - distance rounding below threshold (M2).
    for boundary in (0.1, 0.2, 0.45):
        sql_sim = 1.0 - (1.0 - boundary)
        snap = QuerySnapshot(
            query_id="q-edge",
            semantic_candidates=(
                SemanticCandidateRecord(
                    chunk_id=_uid(1),
                    document_id=_uid(10),
                    rank=1,
                    similarity_score=sql_sim,
                ),
                SemanticCandidateRecord(
                    chunk_id=_uid(2),
                    document_id=_uid(10),
                    rank=2,
                    similarity_score=boundary - 0.001,
                ),
            ),
            keyword_candidates=(),
        )
        # single_query_pool absorbs IEEE-754 rounding without admitting truly below-threshold rows.
        pool_report = evaluate_thresholds(
            dataset=dataset,
            candidates_by_query={"q-edge": snap},
            mode="semantic",
            retrieval_execution_mode="single_query_pool",
            thresholds=(boundary,),
            baseline_enabled=False,
            baseline_present=False,
            top_k=5,
            candidate_pool_size=40,
            rrf_k=60,
            embedding_model="gemini-embedding-2",
            embedding_dimensions=1536,
            source="postgres",
            min_queries=1,
            evaluation_timestamp=t_eval,
        )
        c_pool = pool_report.results[0].chunk_level
        assert c_pool is not None
        assert math.isclose(c_pool.recall_at_k, 1.0)
        assert math.isclose(c_pool.avg_returned, 1.0)

        # per_threshold_sql trusts the SQL-returned candidate set for that exact threshold.
        sql_only = (snap.semantic_candidates[0],)
        per_report = evaluate_thresholds(
            dataset=dataset,
            candidates_by_query={"q-edge": QuerySnapshot("q-edge", (), ())},
            semantic_by_query_threshold={("q-edge", boundary): sql_only},
            mode="semantic",
            retrieval_execution_mode="per_threshold_sql",
            thresholds=(boundary,),
            baseline_enabled=False,
            baseline_present=False,
            top_k=5,
            candidate_pool_size=40,
            rrf_k=60,
            embedding_model="gemini-embedding-2",
            embedding_dimensions=1536,
            source="postgres",
            min_queries=1,
            evaluation_timestamp=t_eval,
        )
        c_per = per_report.results[0].chunk_level
        assert c_per is not None and math.isclose(c_per.recall_at_k, 1.0)

    # Fine-grained custom thresholds preserve exact precision in Markdown (L11).
    md_report = evaluate_thresholds(
        dataset=dataset,
        candidates_by_query={"q-edge": QuerySnapshot("q-edge", (), ())},
        mode="semantic",
        retrieval_execution_mode="snapshot_replay",
        thresholds=(0.351, 0.354),
        baseline_enabled=False,
        baseline_present=False,
        top_k=5,
        candidate_pool_size=40,
        rrf_k=60,
        embedding_model="gemini-embedding-2",
        embedding_dimensions=1536,
        source="snapshots",
        min_queries=1,
        evaluation_timestamp=t_eval,
    )
    md_text = format_report_markdown(md_report)
    assert "0.351" in md_text and "0.354" in md_text


def test_direct_evaluate_thresholds_validation_and_dedupe_guard() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap, _ = parse_candidate_snapshots(
        _encode(_sample_snapshot_dict(dataset.dataset_sha256)),
        dataset=dataset,
        requested_min_threshold=0.15,
    )

    bad_kwargs_list: list[dict[str, Any]] = [
        {"thresholds": (float("nan"),)},
        {"thresholds": (1.2,)},
        {"thresholds": (-0.01,)},
        {"thresholds": (True,)},
        {"embedding_dimensions": 0},
        {"embedding_dimensions": False},
        {"thresholds": (0.20, 0.50), "baseline_present": True},
    ]
    for override in bad_kwargs_list:
        kwargs: dict[str, Any] = {
            "dataset": dataset,
            "candidates_by_query": snap.queries,
            "mode": "semantic",
            "retrieval_execution_mode": "snapshot_replay",
            "thresholds": (0.35,),
            "baseline_enabled": True,
            "baseline_present": False,
            "top_k": 4,
            "candidate_pool_size": 40,
            "rrf_k": 60,
            "embedding_model": "gemini-embedding-2",
            "embedding_dimensions": 1536,
            "source": "snapshots",
        }
        kwargs.update(override)
        with pytest.raises(EvalValidationError):
            evaluate_thresholds(**kwargs)

    # Missing (query_id, threshold) raises EvalValidationError instead of bare KeyError (L7).
    with pytest.raises(EvalValidationError):
        evaluate_thresholds(
            dataset=dataset,
            candidates_by_query=snap.queries,
            semantic_by_query_threshold={("q-1", 0.35): ()},
            mode="semantic",
            retrieval_execution_mode="per_threshold_sql",
            thresholds=(0.35,),
            baseline_enabled=True,
            baseline_present=True,
            top_k=4,
            candidate_pool_size=40,
            rrf_k=60,
            embedding_model="gemini-embedding-2",
            embedding_dimensions=1536,
            source="postgres",
        )

    # Defensive deduplication in _compute_single_query_ir prevents recall/ndcg > 1.0 (L6).
    rel, first_rank, p_k, r_k, _f1, _pr, _hit, _mrr, ndcg = _compute_single_query_ir(
        [_uid(1), _uid(1), _uid(2)],
        frozenset({_uid(1), _uid(2)}),
        top_k=2,
    )
    assert rel == 2 and first_rank == 1
    assert math.isclose(p_k, 1.0) and math.isclose(r_k, 1.0) and math.isclose(ndcg, 1.0)


def test_cli_top_k_limits_dim_mismatch_max_query_chars_and_file_size() -> None:
    ds_bytes = _encode(_sample_dataset_dict())
    dataset, _ = parse_eval_dataset(ds_bytes)
    snap_bytes = _encode(_sample_snapshot_dict(dataset.dataset_sha256, candidate_pool_size=10))
    dim_mismatch_snap = _encode(
        _sample_snapshot_dict(dataset.dataset_sha256, embedding_dimensions=768)
    )

    with tempfile.TemporaryDirectory() as tmp:
        ds_path = Path(tmp) / "eval.json"
        snap_path = Path(tmp) / "snap.json"
        dim_path = Path(tmp) / "dim.json"
        ds_path.write_bytes(ds_bytes)
        snap_path.write_bytes(snap_bytes)
        dim_path.write_bytes(dim_mismatch_snap)

        # Snapshot top_k > candidate_pool_size rejected (L4).
        rc_snap = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--snapshots",
                str(snap_path),
                "--top-k",
                "11",
            ],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_snap == 2

        # Live top_k > MAX_HYBRID_POOL_CAP (250) rejected (L4).
        rc_live = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--workspace-id",
                str(_uid(88)),
                "--top-k",
                "251",
            ],
            open_backend=lambda: _MockLiveBackend(),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_live == 2

        # Snapshot embedding_dimensions mismatch emits warning (L8).
        err_dim = io.StringIO()
        rc_dim = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--snapshots",
                str(dim_path),
                "--format",
                "json",
            ],
            stdout=io.StringIO(),
            stderr=err_dim,
        )
        assert rc_dim == 0
        assert "embedding_dimensions (768)" in err_dim.getvalue()

        # --max-query-chars enforced on evaluate (L10).
        rc_chars = run_cli(
            [
                "evaluate",
                "--dataset",
                str(ds_path),
                "--snapshots",
                str(dim_path),
                "--max-query-chars",
                "5",
            ],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_chars == 2

        # Oversized input file rejected (L10).
        with pytest.raises(EvalValidationError):
            _read_file_bytes(str(ds_path), label="Evaluation dataset", max_bytes=16)


def test_default_open_live_backend_closes_session_on_gemini_init_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    events: list[str] = []

    class _FakeSession:
        def rollback(self) -> None:
            events.append("rollback")

        def close(self) -> None:
            events.append("close")

    fake_config = types.SimpleNamespace(get_settings=lambda: object())
    fake_db = types.SimpleNamespace(get_session_factory=lambda _s: lambda: _FakeSession())

    def _boom(*, settings: Any) -> Any:
        events.append("gemini_init")
        raise RuntimeError("missing GEMINI_API_KEY")

    fake_emb = types.SimpleNamespace(GeminiEmbeddingService=_boom)
    monkeypatch.setitem(__import__("sys").modules, "app.core.config", fake_config)
    monkeypatch.setitem(__import__("sys").modules, "app.db.session", fake_db)
    monkeypatch.setitem(__import__("sys").modules, "app.services.embedding_service", fake_emb)

    with pytest.raises(RuntimeError, match="missing GEMINI_API_KEY"):
        _default_open_live_backend()
    assert events == ["gemini_init", "rollback", "close"]


def test_sqlalchemy_live_backend_read_only_scope_vs_ineligible_and_null_embedding() -> None:
    import types

    pytest.importorskip("sqlalchemy")

    ws_id = _uid(100)
    col_a = _uid(200)
    doc_in_scope = _uid(301)
    doc_out_of_scope = _uid(302)
    doc_unindexed = _uid(303)
    chunk_in_scope = _uid(401)
    chunk_out_of_scope = _uid(402)
    chunk_null_emb = _uid(403)
    chunk_unindexed = _uid(404)
    chunk_other_ws_or_missing = _uid(405)

    # Track SQL statements executed on the mocked session to verify read-only,
    # workspace isolation, embedding IS NOT NULL, and rollback-on-close.
    executed_sql: list[str] = []
    rolled_back = False
    closed = False

    class _FakeResult:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def scalars(self) -> _FakeResult:
            return self

        def all(self) -> list[Any]:
            return list(self._rows)

    class _FakeSession:
        bind = types.SimpleNamespace(dialect=types.SimpleNamespace(name="postgresql"))

        def execute(self, stmt: Any) -> _FakeResult:
            sql_text = str(stmt)
            executed_sql.append(sql_text)
            if "SET TRANSACTION READ ONLY" in sql_text:
                return _FakeResult([])
            # Inspect chunk queries strictly by sequence/predicate signatures.
            if "FROM document_chunks" in sql_text:
                if "JOIN documents" in sql_text and "collection_id" in sql_text:
                    # Step 1: in-scope eligible chunks.
                    if "search_vector IS NOT NULL" in sql_text:
                        return _FakeResult([chunk_in_scope, chunk_null_emb])
                    assert "embedding IS NOT NULL" in sql_text
                    return _FakeResult([chunk_in_scope])
                if "JOIN documents" in sql_text:
                    # Step 3: unscoped eligible chunks (healthy out-of-scope only).
                    if "search_vector IS NOT NULL" not in sql_text:
                        assert "embedding IS NOT NULL" in sql_text
                    return _FakeResult([chunk_out_of_scope])
                # Step 4: remaining in-workspace rows (null emb + unindexed; never other-ws).
                return _FakeResult([chunk_null_emb, chunk_unindexed])
            if "FROM documents" in sql_text:
                if "collection_id" in sql_text and "upload_status" in sql_text:
                    return _FakeResult([doc_in_scope])
                if "upload_status" in sql_text:
                    return _FakeResult([doc_out_of_scope])
                return _FakeResult([doc_unindexed])
            return _FakeResult([])

        def rollback(self) -> None:
            nonlocal rolled_back
            rolled_back = True

        def close(self) -> None:
            nonlocal closed
            closed = True

    settings = types.SimpleNamespace(
        gemini_embedding_model="gemini-embedding-2",
        embedding_dimensions=1536,
    )
    backend = _SqlAlchemyLiveEvalBackend(
        session=_FakeSession(),
        embeddings=object(),
        settings=settings,
    )
    assert executed_sql[0] == "SET TRANSACTION READ ONLY"

    query = EvalQuery(
        query_id="q-scope",
        query="scoped query",
        query_sha256=sha256_text("scoped query"),
        expected_chunk_ids=(
            chunk_in_scope,
            chunk_out_of_scope,
            chunk_null_emb,
            chunk_unindexed,
            chunk_other_ws_or_missing,
        ),
        expected_document_ids=(doc_in_scope, doc_out_of_scope, doc_unindexed),
        collection_id=col_a,
    )

    sem_counts = backend.inspect_missing_expected(
        workspace_id=ws_id,
        queries=(query,),
        mode="semantic",
    )
    assert sem_counts.checked is True
    assert sem_counts.expected_chunks_total == 5
    assert sem_counts.missing_or_inaccessible_chunks == 4
    assert sem_counts.in_workspace_out_of_scope_chunks == 1
    assert sem_counts.in_workspace_ineligible_chunks == 2
    assert sem_counts.expected_documents_total == 3
    assert sem_counts.missing_or_inaccessible_documents == 2
    assert sem_counts.in_workspace_out_of_scope_documents == 1
    assert sem_counts.in_workspace_ineligible_documents == 1

    # Every SELECT statement must include workspace_id scoping and zero writes.
    for sql_text in executed_sql[1:]:
        upper = sql_text.upper()
        assert "INSERT " not in upper and "UPDATE " not in upper and "DELETE " not in upper
        assert "workspace_id" in sql_text

    # Hybrid mode treats chunk_null_emb (with search_vector) as eligible rather than ineligible.
    hyb_counts = backend.inspect_missing_expected(
        workspace_id=ws_id,
        queries=(query,),
        mode="hybrid",
    )
    assert hyb_counts.in_workspace_out_of_scope_chunks == 1
    assert hyb_counts.missing_or_inaccessible_chunks == 3

    backend.close()
    assert rolled_back and closed

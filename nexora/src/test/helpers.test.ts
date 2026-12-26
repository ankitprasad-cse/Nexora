import { AxiosError, AxiosHeaders } from 'axios';
import { describe, expect, it } from 'vitest';
import {
  AI_REQUEST_TIMEOUT_MS,
  DEFAULT_REQUEST_TIMEOUT_MS,
  normalizeApiError,
} from '../lib/api';
import {
  buildGraphQueryString,
  computeDeterministicLayout,
  formatEdgeConfidence,
  formatRelationLabel,
} from '../lib/graphHelpers';
import {
  buildKeywordSearchParams,
  buildVectorSearchPayload,
  parseMinSimilarity,
} from '../lib/searchHelpers';
import {
  clampQuizQuestionCount,
  scoreQuiz,
  studyExcerptTypeLabel,
  validateCompareInput,
} from '../lib/studyToolsHelpers';
import type { KnowledgeEdge, KnowledgeNode, QuizQuestion } from '../types/api';

describe('API error normalization & timeouts', () => {
  it('uses distinct default and AI timeout budgets', () => {
    expect(DEFAULT_REQUEST_TIMEOUT_MS).toBe(15_000);
    expect(AI_REQUEST_TIMEOUT_MS).toBeGreaterThanOrEqual(60_000);
  });

  it('parses Retry-After headers on 429 rate-limit errors', () => {
    const axiosErr = new AxiosError(
      'Too Many Requests',
      'ERR_BAD_REQUEST',
      undefined,
      undefined,
      {
        status: 429,
        statusText: 'Too Many Requests',
        headers: new AxiosHeaders({ 'retry-after': '12' }),
        config: { headers: new AxiosHeaders() },
        data: {
          code: 'RATE_LIMITED',
          message: 'Too many requests.',
          request_id: 'req-429',
        },
      },
    );

    const normalized = normalizeApiError(axiosErr);
    expect(normalized.status).toBe(429);
    expect(normalized.code).toBe('RATE_LIMITED');
    expect(normalized.retryAfterSeconds).toBe(12);
    expect(normalized.requestId).toBe('req-429');
    expect(normalized.message).toContain('12s');
  });

  it('maps timeout and unreachable network errors honestly', () => {
    const timeoutErr = new AxiosError('timeout of 15000ms exceeded', 'ECONNABORTED');
    expect(normalizeApiError(timeoutErr).code).toBe('REQUEST_TIMEOUT');

    const netErr = new AxiosError('Network Error', 'ERR_NETWORK');
    const normalized = normalizeApiError(netErr);
    expect(normalized.code).toBe('BACKEND_UNREACHABLE');
    expect(normalized.message).not.toContain('Phase 4');
  });
});

describe('graphHelpers', () => {
  it('formats verified vs legacy_unverified confidence honestly', () => {
    expect(formatEdgeConfidence(0.84, 'verified')).toBe('84%');
    expect(formatEdgeConfidence(null, 'legacy_unverified')).toBe('Unverified');
    expect(formatEdgeConfidence(0.95, 'legacy_unverified')).toBe('Unverified');
  });

  it('builds graph query strings and deterministic layout', () => {
    const qs = buildGraphQueryString({
      nodeTypes: ['concept', 'technology'],
      includeLegacy: false,
      maxNodes: 80,
    });
    expect(qs).toContain('node_type=concept');
    expect(qs).toContain('node_type=technology');
    expect(qs).toContain('include_legacy=false');
    expect(formatRelationLabel('depends_on')).toBe('depends on');

    const nodes: KnowledgeNode[] = [
      {
        id: 'n1',
        workspace_id: 'w1',
        type: 'concept',
        label: 'Vector Search',
        normalized_label: 'vector search',
        description: null,
        document_id: null,
        mention_count: 2,
        document_count: 1,
      },
      {
        id: 'n2',
        workspace_id: 'w1',
        type: 'technology',
        label: 'pgvector',
        normalized_label: 'pgvector',
        description: null,
        document_id: null,
        mention_count: 3,
        document_count: 1,
      },
    ];
    const edges: KnowledgeEdge[] = [
      {
        id: 'e1',
        workspace_id: 'w1',
        source_node_id: 'n1',
        target_node_id: 'n2',
        relation: 'uses',
        weight: 1.5,
        confidence: 0.9,
        provenance_status: 'verified',
        evidence_count: 2,
        document_count: 1,
      },
    ];
    const layoutA = computeDeterministicLayout(nodes, edges, 800, 600);
    const layoutB = computeDeterministicLayout(nodes, edges, 800, 600);
    expect(layoutA).toEqual(layoutB);
  });
});

describe('searchHelpers & studyToolsHelpers', () => {
  it('serializes repeated keyword query keys and validates similarity', () => {
    const params = buildKeywordSearchParams({
      q: '  rag  ',
      document_id: ['d1', 'd1', 'd2'],
      tag_id: ['t1', 't2'],
    });
    expect(params.get('q')).toBe('rag');
    expect(params.getAll('document_id')).toEqual(['d1', 'd2']);
    expect(params.getAll('tag_id')).toEqual(['t1', 't2']);

    const vec = buildVectorSearchPayload({ query: 'test', min_similarity: 0.4, limit: 10 });
    expect(vec.min_similarity).toBe(0.4);
    expect(parseMinSimilarity('1.5').ok).toBe(false);
    expect(parseMinSimilarity('0.35').ok).toBe(true);
  });

  it('scores quizzes, clamps counts, and validates compare input', () => {
    expect(clampQuizQuestionCount(50)).toBe(15);
    expect(clampQuizQuestionCount(0)).toBe(1);
    expect(validateCompareInput(['d1'], 'Compare these').ok).toBe(false);
    expect(validateCompareInput(['d1', 'd2'], 'Compare these').ok).toBe(true);
    expect(studyExcerptTypeLabel('server_excerpt')).toBe('Server-extracted excerpt');

    const questions: QuizQuestion[] = [
      {
        question: 'Q1',
        options: ['A', 'B', 'C', 'D'],
        correct_index: 2,
        explanation: 'C is right',
        source_citation: {
          source_ref: 'S1',
          chunk_id: 'c1',
          document_id: 'd1',
          document_title: 'Doc 1',
          page_or_slide_number: 1,
          heading_path: null,
          excerpt: 'C is right.',
          excerpt_type: 'verbatim_quote',
        },
      },
    ];
    expect(scoreQuiz(questions, { 0: 2 })).toMatchObject({
      answered: 1,
      correct: 1,
      percentage: 100,
      allAnswered: true,
    });
  });
});

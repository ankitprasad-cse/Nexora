import type { SupportedFormat } from '../types/api';

export type SearchMode = 'hybrid' | 'semantic' | 'keyword';

export const MAX_SEARCH_OFFSET = 200;
export const MAX_SEARCH_DOC_FILTERS = 50;
export const MAX_SEARCH_TAG_FILTERS = 20;
export const MAX_KEYWORD_QUERY_LENGTH = 500;
export const MAX_VECTOR_QUERY_LENGTH = 4000;
export const SEARCH_PAGE_SIZES = [6, 10, 20, 50] as const;

export interface SearchRequestPayload {
  query: string;
  collection_id?: string;
  document_ids?: string[];
  format?: SupportedFormat;
  tag_ids?: string[];
  min_similarity?: number;
  limit?: number;
  offset?: number;
}

export interface KeywordSearchParams {
  q: string;
  collection_id?: string;
  document_id?: string[];
  format?: SupportedFormat;
  tag_id?: string[];
  limit?: number;
  offset?: number;
}

export function dedupeIds(ids: readonly string[] | undefined, max: number): string[] {
  if (!ids || ids.length === 0 || max <= 0) return [];
  const seen = new Set<string>();
  const result: string[] = [];
  for (const raw of ids) {
    const cleaned = raw.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    result.push(cleaned);
    if (result.length >= max) break;
  }
  return result;
}

/**
 * Serializes GET /workspaces/{workspace_id}/search/keyword query params.
 * Uses repeated document_id / tag_id keys so FastAPI parses list parameters
 * instead of Axios's default document_id[] / tag_id[] bracket notation.
 */
export function buildKeywordSearchParams(params: KeywordSearchParams): URLSearchParams {
  const searchParams = new URLSearchParams();
  searchParams.set('q', params.q.trim());

  const collectionId = params.collection_id?.trim();
  if (collectionId) {
    searchParams.set('collection_id', collectionId);
  }

  for (const docId of dedupeIds(params.document_id, MAX_SEARCH_DOC_FILTERS)) {
    searchParams.append('document_id', docId);
  }

  if (params.format) {
    searchParams.set('format', params.format);
  }

  for (const tagId of dedupeIds(params.tag_id, MAX_SEARCH_TAG_FILTERS)) {
    searchParams.append('tag_id', tagId);
  }

  if (typeof params.limit === 'number' && Number.isFinite(params.limit)) {
    searchParams.set('limit', String(Math.trunc(params.limit)));
  }

  if (typeof params.offset === 'number' && Number.isFinite(params.offset) && params.offset >= 0) {
    searchParams.set('offset', String(Math.trunc(params.offset)));
  }

  return searchParams;
}

export function buildVectorSearchPayload(input: SearchRequestPayload): SearchRequestPayload {
  const payload: SearchRequestPayload = {
    query: input.query.trim(),
  };

  const collectionId = input.collection_id?.trim();
  if (collectionId) {
    payload.collection_id = collectionId;
  }

  const documentIds = dedupeIds(input.document_ids, MAX_SEARCH_DOC_FILTERS);
  if (documentIds.length > 0) {
    payload.document_ids = documentIds;
  }

  if (input.format) {
    payload.format = input.format;
  }

  const tagIds = dedupeIds(input.tag_ids, MAX_SEARCH_TAG_FILTERS);
  if (tagIds.length > 0) {
    payload.tag_ids = tagIds;
  }

  if (
    typeof input.min_similarity === 'number' &&
    Number.isFinite(input.min_similarity) &&
    input.min_similarity >= 0 &&
    input.min_similarity <= 1
  ) {
    payload.min_similarity = input.min_similarity;
  }

  if (typeof input.limit === 'number' && Number.isFinite(input.limit)) {
    payload.limit = Math.trunc(input.limit);
  }

  if (typeof input.offset === 'number' && Number.isFinite(input.offset) && input.offset >= 0) {
    payload.offset = Math.trunc(input.offset);
  }

  return payload;
}

export function parseMinSimilarity(
  raw: string,
): { ok: true; value: number | undefined } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: true, value: undefined };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < 0 || num > 1) {
    return { ok: false, error: 'Minimum similarity must be a number between 0.0 and 1.0.' };
  }
  return { ok: true, value: num };
}

export function hasNextSearchPage(totalReturned: number, limit: number, offset: number): boolean {
  return limit > 0 && totalReturned === limit && offset + limit <= MAX_SEARCH_OFFSET;
}

export function hasPreviousSearchPage(offset: number): boolean {
  return offset > 0;
}

export function formatScore(score: number | null): string | null {
  if (score === null || !Number.isFinite(score)) return null;
  return score.toFixed(3);
}

export function isGeminiUnavailableError(code: string, status: number): boolean {
  return code.startsWith('GEMINI_') || status === 503 || status === 429;
}

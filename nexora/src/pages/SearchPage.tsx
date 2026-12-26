import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  FolderOpen,
  RotateCcw,
  Search,
  SlidersHorizontal,
  Tag as TagIcon,
  X,
} from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { ConnectionNotice } from '../components/ui/ConnectionNotice';
import { EmptyState } from '../components/ui/EmptyState';
import { useApp } from '../contexts/AppContext';
import {
  buildVectorSearchPayload,
  formatScore,
  hasNextSearchPage,
  hasPreviousSearchPage,
  isGeminiUnavailableError,
  MAX_KEYWORD_QUERY_LENGTH,
  MAX_SEARCH_DOC_FILTERS,
  MAX_SEARCH_OFFSET,
  MAX_SEARCH_TAG_FILTERS,
  MAX_VECTOR_QUERY_LENGTH,
  parseMinSimilarity,
  SEARCH_PAGE_SIZES,
  type SearchMode,
} from '../lib/searchHelpers';
import {
  collectionsApi,
  documentsApi,
  searchApi,
  tagsApi,
  workspacesApi,
} from '../lib/services';
import type {
  ApiError,
  Collection,
  DocumentRecord,
  RetrievalMatchType,
  RetrievalSearchResponse,
  SupportedFormat,
  Tag,
  Workspace,
} from '../types/api';

interface ActiveSearchSnapshot {
  workspaceId: string;
  mode: SearchMode;
  query: string;
  collectionId: string;
  documentIds: string[];
  format: 'all' | SupportedFormat;
  tagIds: string[];
  minSimilarity: number | undefined;
  limit: number;
  offset: number;
}

const MODE_OPTIONS: ReadonlyArray<{ value: SearchMode; label: string; hint: string }> = [
  {
    value: 'hybrid',
    label: 'Hybrid',
    hint: 'Combines pgvector semantic similarity and PostgreSQL keyword ranking using RRF (k=60).',
  },
  {
    value: 'semantic',
    label: 'Semantic',
    hint: 'Embeds your query with gemini-embedding-2 and ranks matching chunks by cosine similarity.',
  },
  {
    value: 'keyword',
    label: 'Keyword',
    hint: 'Matches exact terms and phrases using PostgreSQL full-text search without Gemini calls.',
  },
];

function matchTypeLabel(type: RetrievalMatchType): string {
  switch (type) {
    case 'hybrid':
      return 'Hybrid match';
    case 'semantic':
      return 'Semantic match';
    case 'keyword':
      return 'Keyword match';
  }
}

function toggleSelection(
  current: string[],
  id: string,
  maxItems: number,
): string[] {
  if (current.includes(id)) {
    return current.filter((item) => item !== id);
  }
  if (current.length >= maxItems) {
    return current;
  }
  return [...current, id];
}

export function SearchPage() {
  const { backendStatus, activeWorkspaceId, setActiveWorkspaceId } = useApp();
  const clerkSession = useClerkSession();

  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [collections, setCollections] = useState<Collection[]>([]);
  const [indexedDocs, setIndexedDocs] = useState<DocumentRecord[]>([]);
  const [tags, setTags] = useState<Tag[]>([]);
  const [loadingMetadata, setLoadingMetadata] = useState(false);
  const [metadataWarning, setMetadataWarning] = useState<string | null>(null);

  const [mode, setMode] = useState<SearchMode>('hybrid');
  const [query, setQuery] = useState('');
  const [collectionId, setCollectionId] = useState('');
  const [documentIds, setDocumentIds] = useState<string[]>([]);
  const [format, setFormat] = useState<'all' | SupportedFormat>('all');
  const [tagIds, setTagIds] = useState<string[]>([]);
  const [minSimilarityInput, setMinSimilarityInput] = useState('');
  const [limit, setLimit] = useState<number>(10);
  const [filtersOpen, setFiltersOpen] = useState(false);

  const [searching, setSearching] = useState(false);
  const [activeSearch, setActiveSearch] = useState<ActiveSearchSnapshot | null>(null);
  const [response, setResponse] = useState<RetrievalSearchResponse | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [validationError, setValidationError] = useState<string | null>(null);

  const requestIdRef = useRef(0);

  const canQueryBackend =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  const selectedWorkspaceId = useMemo(() => {
    if (activeWorkspaceId && workspaces.some((ws) => ws.id === activeWorkspaceId)) {
      return activeWorkspaceId;
    }
    return workspaces[0]?.id ?? activeWorkspaceId ?? null;
  }, [activeWorkspaceId, workspaces]);

  const collectionMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const col of collections) {
      map.set(col.id, col.name);
    }
    return map;
  }, [collections]);

  const activeFilterCount = useMemo(() => {
    let count = 0;
    if (collectionId) count += 1;
    if (format !== 'all') count += 1;
    if (documentIds.length > 0) count += 1;
    if (tagIds.length > 0) count += 1;
    if (mode !== 'keyword' && minSimilarityInput.trim() !== '') count += 1;
    return count;
  }, [collectionId, format, documentIds.length, tagIds.length, mode, minSimilarityInput]);

  useEffect(() => {
    if (!canQueryBackend) {
      setWorkspaces([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      const res = await workspacesApi.list();
      if (cancelled || !res.ok) return;
      setWorkspaces(res.data);
      if (!activeWorkspaceId && res.data[0]) {
        setActiveWorkspaceId(res.data[0].id);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [canQueryBackend, activeWorkspaceId, setActiveWorkspaceId]);

  useEffect(() => {
    // Invalidate any in-flight search response when switching workspaces.
    requestIdRef.current += 1;
    setSearching(false);
    setCollectionId('');
    setDocumentIds([]);
    setFormat('all');
    setTagIds([]);
    setMinSimilarityInput('');
    setActiveSearch(null);
    setResponse(null);
    setError(null);
    setValidationError(null);
    setMetadataWarning(null);

    if (!canQueryBackend || !selectedWorkspaceId) {
      setCollections([]);
      setIndexedDocs([]);
      setTags([]);
      setLoadingMetadata(false);
      return;
    }

    let cancelled = false;
    setLoadingMetadata(true);
    void (async () => {
      const [colRes, docRes, tagRes] = await Promise.all([
        collectionsApi.list(selectedWorkspaceId, { limit: 100 }),
        documentsApi.list(selectedWorkspaceId, {
          upload_status: 'uploaded',
          processing_status: 'indexed',
          sort: 'title',
          limit: 100,
        }),
        tagsApi.list(selectedWorkspaceId, { limit: 200 }),
      ]);
      if (cancelled) return;

      const failedParts: string[] = [];
      if (colRes.ok) {
        setCollections(colRes.data);
      } else {
        setCollections([]);
        failedParts.push('collections');
      }
      if (docRes.ok) {
        setIndexedDocs(docRes.data);
      } else {
        setIndexedDocs([]);
        failedParts.push('documents');
      }
      if (tagRes.ok) {
        setTags(tagRes.data);
      } else {
        setTags([]);
        failedParts.push('tags');
      }
      if (failedParts.length > 0) {
        setMetadataWarning(
          `Could not load filter options for ${failedParts.join(', ')}. Search remains available.`,
        );
      }
      setLoadingMetadata(false);
    })();

    return () => {
      cancelled = true;
    };
  }, [canQueryBackend, selectedWorkspaceId]);

  const executeSearch = useCallback(async (snapshot: ActiveSearchSnapshot) => {
    const requestId = requestIdRef.current + 1;
    requestIdRef.current = requestId;

    setSearching(true);
    setError(null);
    setValidationError(null);
    setActiveSearch(snapshot);

    const fmt = snapshot.format === 'all' ? undefined : snapshot.format;
    const colId = snapshot.collectionId || undefined;

    const result =
      snapshot.mode === 'keyword'
        ? await searchApi.keyword(snapshot.workspaceId, {
            q: snapshot.query,
            collection_id: colId,
            document_id: snapshot.documentIds,
            format: fmt,
            tag_id: snapshot.tagIds,
            limit: snapshot.limit,
            offset: snapshot.offset,
          })
        : snapshot.mode === 'hybrid'
          ? await searchApi.hybrid(
              snapshot.workspaceId,
              buildVectorSearchPayload({
                query: snapshot.query,
                collection_id: colId,
                document_ids: snapshot.documentIds,
                format: fmt,
                tag_ids: snapshot.tagIds,
                min_similarity: snapshot.minSimilarity,
                limit: snapshot.limit,
                offset: snapshot.offset,
              }),
            )
          : await searchApi.semantic(
              snapshot.workspaceId,
              buildVectorSearchPayload({
                query: snapshot.query,
                collection_id: colId,
                document_ids: snapshot.documentIds,
                format: fmt,
                tag_ids: snapshot.tagIds,
                min_similarity: snapshot.minSimilarity,
                limit: snapshot.limit,
                offset: snapshot.offset,
              }),
            );

    if (requestIdRef.current !== requestId) {
      return;
    }

    setSearching(false);

    if (!result.ok) {
      setResponse(null);
      setError(result.error);
      return;
    }

    setResponse(result.data);
  }, []);

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setValidationError(null);
    setError(null);

    const cleanedQuery = query.trim();
    if (!cleanedQuery) {
      setValidationError('Enter a search query first.');
      return;
    }

    const maxLen = mode === 'keyword' ? MAX_KEYWORD_QUERY_LENGTH : MAX_VECTOR_QUERY_LENGTH;
    if (cleanedQuery.length > maxLen) {
      setValidationError(`Query exceeds the ${maxLen}-character limit for ${mode} search.`);
      return;
    }

    if (!selectedWorkspaceId) {
      setResponse(null);
      setValidationError('Select an active workspace before searching.');
      return;
    }

    let parsedMinSim: number | undefined;
    if (mode !== 'keyword') {
      const simResult = parseMinSimilarity(minSimilarityInput);
      if (!simResult.ok) {
        setValidationError(simResult.error);
        return;
      }
      parsedMinSim = simResult.value;
    }

    void executeSearch({
      workspaceId: selectedWorkspaceId,
      mode,
      query: cleanedQuery,
      collectionId,
      documentIds: [...documentIds],
      format,
      tagIds: [...tagIds],
      minSimilarity: parsedMinSim,
      limit,
      offset: 0,
    });
  }

  function handleClearFilters() {
    setCollectionId('');
    setDocumentIds([]);
    setFormat('all');
    setTagIds([]);
    setMinSimilarityInput('');
    setValidationError(null);
  }

  function handlePageChange(nextOffset: number) {
    if (!activeSearch || nextOffset < 0 || nextOffset > MAX_SEARCH_OFFSET) return;
    void executeSearch({ ...activeSearch, offset: nextOffset });
  }

  function handleRetry() {
    if (!activeSearch) return;
    void executeSearch(activeSearch);
  }

  function handleSwitchToKeywordSearch() {
    if (!activeSearch) return;
    const trimmed =
      activeSearch.query.length > MAX_KEYWORD_QUERY_LENGTH
        ? activeSearch.query.slice(0, MAX_KEYWORD_QUERY_LENGTH)
        : activeSearch.query;
    setMode('keyword');
    void executeSearch({
      ...activeSearch,
      mode: 'keyword',
      query: trimmed,
      minSimilarity: undefined,
      offset: 0,
    });
  }

  const activeModeInfo = MODE_OPTIONS.find((item) => item.value === mode) ?? MODE_OPTIONS[0];
  const hasPrev = response ? hasPreviousSearchPage(response.offset) : false;
  const hasNext = response
    ? hasNextSearchPage(response.total_returned, response.limit, response.offset)
    : false;
  const atOffsetCap = Boolean(
    response && response.total_returned === response.limit && response.offset + response.limit > MAX_SEARCH_OFFSET,
  );
  const showKeywordFallbackButton = Boolean(
    error && activeSearch && activeSearch.mode !== 'keyword' && isGeminiUnavailableError(error.code, error.status),
  );

  return (
    <AppShell title="Smart Search" section="Retrieval">
      <div className="space-y-6">
        <ConnectionNotice
          feature="Semantic, keyword, and RRF hybrid search across authorized documents"
          phase="Phases 10 & 13"
        />

        <form
          onSubmit={handleSubmit}
          className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-4"
        >
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="inline-flex items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-1">
              {MODE_OPTIONS.map((item) => (
                <button
                  key={item.value}
                  type="button"
                  onClick={() => {
                    setMode(item.value);
                    setValidationError(null);
                  }}
                  aria-pressed={mode === item.value}
                  className={`min-h-[30px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 ${
                    mode === item.value
                      ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                      : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
                  }`}
                >
                  {item.label}
                </button>
              ))}
            </div>

            {canQueryBackend && workspaces.length > 0 ? (
              <div className="flex items-center gap-2">
                <label
                  htmlFor="search-workspace"
                  className="text-xs text-[var(--nx-text-subtle)] whitespace-nowrap"
                >
                  Workspace
                </label>
                <select
                  id="search-workspace"
                  value={selectedWorkspaceId ?? ''}
                  onChange={(e) => setActiveWorkspaceId(e.target.value || null)}
                  className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                >
                  {workspaces.map((ws) => (
                    <option key={ws.id} value={ws.id}>
                      {ws.name}
                    </option>
                  ))}
                </select>
              </div>
            ) : null}
          </div>

          <div className="flex flex-col gap-3 sm:flex-row">
            <div className="relative flex-1">
              <Search className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--nx-text-subtle)]" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={
                  mode === 'keyword'
                    ? 'Search exact terms, identifiers, or phrases...'
                    : 'Search concepts, definitions, or exact keywords...'
                }
                aria-label="Search query"
                className="min-h-[42px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] pl-10 pr-4 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
              />
            </div>
            <button
              type="submit"
              disabled={searching}
              className="min-h-[42px] rounded-lg bg-[var(--nx-accent)] px-6 py-2 text-sm font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap shrink-0"
            >
              {searching ? 'Searching...' : 'Search'}
            </button>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-[var(--nx-text-subtle)]">{activeModeInfo.hint}</p>

            <div className="flex items-center gap-2">
              {activeFilterCount > 0 ? (
                <button
                  type="button"
                  onClick={handleClearFilters}
                  className="inline-flex min-h-[32px] items-center gap-1 rounded-lg px-2.5 text-xs font-medium text-[var(--nx-text-muted)] transition-colors hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)] whitespace-nowrap"
                >
                  <X className="h-3.5 w-3.5" />
                  Clear filters
                </button>
              ) : null}

              <button
                type="button"
                onClick={() => setFiltersOpen((prev) => !prev)}
                aria-expanded={filtersOpen}
                className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap"
              >
                <SlidersHorizontal className="h-3.5 w-3.5 text-[var(--nx-text-subtle)]" />
                Filters{activeFilterCount > 0 ? ` (${activeFilterCount})` : ''}
              </button>
            </div>
          </div>

          {filtersOpen ? (
            <div className="space-y-4 border-t border-[var(--nx-border)] pt-4">
              {metadataWarning ? (
                <p className="text-xs text-[var(--nx-text-subtle)]">{metadataWarning}</p>
              ) : null}

              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
                <div className="space-y-1.5">
                  <label
                    htmlFor="search-collection"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Collection
                  </label>
                  <select
                    id="search-collection"
                    value={collectionId}
                    onChange={(e) => setCollectionId(e.target.value)}
                    disabled={loadingMetadata}
                    className="min-h-[36px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  >
                    <option value="">All collections</option>
                    {collections.map((col) => (
                      <option key={col.id} value={col.id}>
                        {col.name}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor="search-format"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Format
                  </label>
                  <select
                    id="search-format"
                    value={format}
                    onChange={(e) => setFormat(e.target.value as 'all' | SupportedFormat)}
                    className="min-h-[36px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                  >
                    <option value="all">All formats</option>
                    <option value="pdf">PDF</option>
                    <option value="docx">DOCX</option>
                    <option value="pptx">PPTX</option>
                    <option value="txt">TXT</option>
                    <option value="md">Markdown</option>
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor="search-limit"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Results per page
                  </label>
                  <select
                    id="search-limit"
                    value={limit}
                    onChange={(e) => setLimit(Number(e.target.value))}
                    className="min-h-[36px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                  >
                    {SEARCH_PAGE_SIZES.map((size) => (
                      <option key={size} value={size}>
                        {size} results
                      </option>
                    ))}
                  </select>
                </div>

                {mode !== 'keyword' ? (
                  <div className="space-y-1.5">
                    <label
                      htmlFor="search-min-sim"
                      className="block text-xs font-medium text-[var(--nx-text-muted)]"
                    >
                      Min similarity (0.0–1.0)
                    </label>
                    <input
                      id="search-min-sim"
                      type="number"
                      min="0"
                      max="1"
                      step="0.05"
                      value={minSimilarityInput}
                      onChange={(e) => setMinSimilarityInput(e.target.value)}
                      placeholder="Default (0.35)"
                      className="min-h-[36px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
                    />
                    {mode === 'hybrid' ? (
                      <p className="text-[11px] text-[var(--nx-text-subtle)]">
                        Filters semantic candidates only; keyword matches are preserved.
                      </p>
                    ) : null}
                  </div>
                ) : null}
              </div>

              <div className="grid gap-4 lg:grid-cols-2">
                <fieldset className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3">
                  <legend className="px-1 text-xs font-medium text-[var(--nx-text-muted)]">
                    Documents ({documentIds.length}/{MAX_SEARCH_DOC_FILTERS})
                  </legend>
                  {loadingMetadata ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">Loading documents...</p>
                  ) : indexedDocs.length === 0 ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      {canQueryBackend
                        ? 'No indexed documents available in this workspace.'
                        : 'Connect to FastAPI to load indexed documents.'}
                    </p>
                  ) : (
                    <div className="max-h-36 space-y-1.5 overflow-y-auto pr-1">
                      {indexedDocs.map((doc) => {
                        const checked = documentIds.includes(doc.id);
                        const disabled = !checked && documentIds.length >= MAX_SEARCH_DOC_FILTERS;
                        return (
                          <label
                            key={doc.id}
                            className={`flex items-center gap-2 text-xs ${
                              disabled
                                ? 'cursor-not-allowed text-[var(--nx-text-subtle)] opacity-60'
                                : 'cursor-pointer text-[var(--nx-text)]'
                            }`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={disabled}
                              onChange={() =>
                                setDocumentIds((prev) =>
                                  toggleSelection(prev, doc.id, MAX_SEARCH_DOC_FILTERS),
                                )
                              }
                              className="h-3.5 w-3.5 rounded border-[var(--nx-border)] accent-[var(--nx-accent)]"
                            />
                            <span className="truncate">{doc.title}</span>
                            <span className="ml-auto font-mono text-[10px] text-[var(--nx-text-subtle)] uppercase">
                              {doc.format}
                            </span>
                          </label>
                        );
                      })}
                    </div>
                  )}
                </fieldset>

                <fieldset className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3">
                  <legend className="px-1 text-xs font-medium text-[var(--nx-text-muted)]">
                    Tags ({tagIds.length}/{MAX_SEARCH_TAG_FILTERS})
                  </legend>
                  {loadingMetadata ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">Loading tags...</p>
                  ) : tags.length === 0 ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      {canQueryBackend
                        ? 'No tags in this workspace yet.'
                        : 'Connect to FastAPI to load workspace tags.'}
                    </p>
                  ) : (
                    <div className="flex max-h-36 flex-wrap gap-2 overflow-y-auto pr-1">
                      {tags.map((tag) => {
                        const selected = tagIds.includes(tag.id);
                        const disabled = !selected && tagIds.length >= MAX_SEARCH_TAG_FILTERS;
                        return (
                          <button
                            key={tag.id}
                            type="button"
                            disabled={disabled}
                            aria-pressed={selected}
                            onClick={() =>
                              setTagIds((prev) =>
                                toggleSelection(prev, tag.id, MAX_SEARCH_TAG_FILTERS),
                              )
                            }
                            className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                              selected
                                ? 'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                                : 'border-[var(--nx-border)] bg-[var(--nx-surface)] text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
                            }`}
                          >
                            <TagIcon className="h-3 w-3" />
                            <span>{tag.name}</span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </fieldset>
              </div>
            </div>
          ) : null}

          {validationError ? (
            <p className="text-xs leading-relaxed text-[var(--nx-danger)]" role="alert">
              {validationError}
            </p>
          ) : null}
        </form>

        {error ? (
          <div
            role="alert"
            className="flex flex-col gap-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 sm:flex-row sm:items-center sm:justify-between"
          >
            <div className="flex items-start gap-2.5">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--nx-danger)]" />
              <div className="space-y-1">
                <p className="text-sm font-medium text-[var(--nx-text)]">Search request failed</p>
                <p className="text-xs leading-relaxed text-[var(--nx-danger)]">{error.message}</p>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              {showKeywordFallbackButton ? (
                <button
                  type="button"
                  onClick={handleSwitchToKeywordSearch}
                  className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap"
                >
                  <Search className="h-3.5 w-3.5" />
                  Try keyword search
                </button>
              ) : null}
              <button
                type="button"
                onClick={handleRetry}
                disabled={searching}
                className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg bg-[var(--nx-accent)] px-3.5 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                Retry
              </button>
            </div>
          </div>
        ) : searching && !response ? (
          <div className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-8 text-center text-xs text-[var(--nx-text-subtle)]">
            Searching authorized workspace chunks...
          </div>
        ) : !response ? (
          <EmptyState
            icon={Search}
            title="Search across authorized documents"
            description="Run a hybrid, semantic, or keyword search to find matching document passages with verifiable metadata and honest relevance scores."
          />
        ) : response.results.length === 0 ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-text-subtle)]">
              <span>
                Mode: <span className="font-medium text-[var(--nx-text)] capitalize">{response.mode}</span>
                {' · '}0 results returned
              </span>
              {response.min_similarity_applied !== null ? (
                <span className="font-mono tabular-nums">
                  min_similarity={response.min_similarity_applied.toFixed(2)}
                </span>
              ) : null}
            </div>
            <EmptyState
              icon={Search}
              title="No matching passages found"
              description={
                activeFilterCount > 0 || (response.min_similarity_applied ?? 0) > 0
                  ? 'Try broadening your query, clearing one or more filters, lowering the minimum similarity threshold, or switching to Hybrid search.'
                  : 'Try different wording or switch search mode between Hybrid, Semantic, and Keyword.'
              }
            />
          </div>
        ) : (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-text-subtle)]">
              <span>
                Showing{' '}
                <span className="font-mono tabular-nums text-[var(--nx-text)]">
                  {response.offset + 1}–{response.offset + response.total_returned}
                </span>{' '}
                ({response.total_returned} returned on this page) · Mode:{' '}
                <span className="font-medium text-[var(--nx-text)] capitalize">{response.mode}</span>
              </span>
              <span className="font-mono text-[11px] tabular-nums">
                {response.min_similarity_applied !== null
                  ? `min_sim=${response.min_similarity_applied.toFixed(2)}`
                  : null}
                {response.min_similarity_applied !== null && response.rrf_k !== null ? ' · ' : null}
                {response.rrf_k !== null ? `rrf_k=${response.rrf_k}` : null}
              </span>
            </div>

            <div
              className={`divide-y divide-[var(--nx-border)] rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] transition-opacity ${
                searching ? 'opacity-60' : 'opacity-100'
              }`}
            >
              {response.results.map((item) => {
                const overallScore = formatScore(item.score);
                const semanticScore = formatScore(item.semantic_score);
                const keywordScore = formatScore(item.keyword_score);
                const colName = item.collection_id ? collectionMap.get(item.collection_id) : null;

                return (
                  <article key={item.chunk_id} className="space-y-2.5 px-5 py-4">
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="space-y-1">
                        <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                          {item.document_title}
                        </h3>
                        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--nx-text-subtle)]">
                          <span className="font-mono uppercase">{item.format}</span>
                          {colName ? (
                            <span className="inline-flex items-center gap-1">
                              <FolderOpen className="h-3 w-3" />
                              {colName}
                            </span>
                          ) : null}
                          {item.page_or_slide_number !== null ? (
                            <span>Page/Slide {item.page_or_slide_number}</span>
                          ) : null}
                          <span>Chunk #{item.chunk_index}</span>
                          {item.heading_path ? <span>{item.heading_path}</span> : null}
                        </div>
                      </div>

                      <div className="text-right font-mono text-xs tabular-nums text-[var(--nx-text)]">
                        {overallScore !== null ? <span>Score {overallScore}</span> : null}
                      </div>
                    </div>

                    <p className="whitespace-pre-wrap text-sm leading-relaxed text-[var(--nx-text-muted)]">
                      {item.snippet}
                    </p>

                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--nx-text-subtle)]">
                      <span className="font-medium text-[var(--nx-text-muted)]">
                        {matchTypeLabel(item.match_type)}
                      </span>
                      {semanticScore !== null ? (
                        <span className="font-mono tabular-nums">
                          Semantic: {semanticScore}
                          {item.semantic_rank !== null ? ` (#${item.semantic_rank})` : ''}
                        </span>
                      ) : null}
                      {keywordScore !== null ? (
                        <span className="font-mono tabular-nums">
                          Keyword: {keywordScore}
                          {item.keyword_rank !== null ? ` (#${item.keyword_rank})` : ''}
                        </span>
                      ) : null}
                    </div>
                  </article>
                );
              })}
            </div>

            {hasPrev || hasNext || atOffsetCap ? (
              <div className="flex flex-wrap items-center justify-between gap-3">
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  {atOffsetCap
                    ? `Reached the maximum pagination offset (${MAX_SEARCH_OFFSET}). Narrow your query or add filters to see more matches.`
                    : `Offset ${response.offset} · Page size ${response.limit}`}
                </p>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={!hasPrev || searching}
                    onClick={() => handlePageChange(Math.max(0, response.offset - response.limit))}
                    className="inline-flex min-h-[34px] items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] disabled:opacity-50 whitespace-nowrap"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                    Previous
                  </button>
                  <button
                    type="button"
                    disabled={!hasNext || searching}
                    onClick={() => handlePageChange(response.offset + response.limit)}
                    className="inline-flex min-h-[34px] items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] disabled:opacity-50 whitespace-nowrap"
                  >
                    Next
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        )}
      </div>
    </AppShell>
  );
}

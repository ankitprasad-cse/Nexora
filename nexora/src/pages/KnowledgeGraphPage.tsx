import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
} from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  FileText,
  GitBranch,
  Loader2,
  Minus,
  Network,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  X,
} from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { EmptyState } from '../components/ui/EmptyState';
import { useApp } from '../contexts/AppContext';
import {
  ALL_GRAPH_NODE_TYPES,
  clampGraphZoom,
  computeDeterministicLayout,
  formatEdgeConfidence,
  formatGraphWeight,
  formatRelationLabel,
  getEdgeEndpointOffsets,
  GRAPH_NODE_META,
  matchesNodeFocus,
  truncateNodeLabel,
  type NodePosition,
} from '../lib/graphHelpers';
import { knowledgeGraphApi, workspacesApi } from '../lib/services';
import type {
  ApiError,
  DocumentGraphStatusItem,
  GraphEdgeDetailResponse,
  GraphExtractResponse,
  GraphNodeDetailResponse,
  GraphNodeType,
  KnowledgeEdge,
  KnowledgeGraphPayload,
  KnowledgeNode,
  Workspace,
} from '../types/api';

const CANVAS_WIDTH = 960;
const CANVAS_HEIGHT = 560;
const MAX_RENDER_NODES = 120;
const MAX_RENDER_EDGES = 240;

type Selection =
  | { kind: 'node'; id: string }
  | { kind: 'edge'; id: string }
  | null;

function graphStatusLabel(item: DocumentGraphStatusItem): {
  label: string;
  className: string;
} {
  if (item.is_stale) {
    return {
      label: 'Stale',
      className: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
    };
  }
  switch (item.graph_status) {
    case 'indexed':
      return {
        label: 'Extracted',
        className: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
      };
    case 'failed':
      return {
        label: 'Failed',
        className: 'bg-red-500/15 text-red-300 border-red-500/30',
      };
    default:
      return {
        label: 'Not extracted',
        className: 'bg-[var(--nx-surface-elevated)] text-[var(--nx-text-muted)] border-[var(--nx-border)]',
      };
  }
}

function NodeGlyph({
  node,
  pos,
  isSelected,
  isConnected,
  isHighlighted,
  isDimmed,
  onSelect,
  onDragStart,
}: {
  node: KnowledgeNode;
  pos: NodePosition;
  isSelected: boolean;
  isConnected: boolean;
  isHighlighted: boolean;
  isDimmed: boolean;
  onSelect: () => void;
  onDragStart: (e: ReactMouseEvent) => void;
}) {
  const meta = GRAPH_NODE_META[node.type] ?? GRAPH_NODE_META.other;
  const r = node.type === 'document' ? 19 : 16;
  const strokeColor = isSelected ? '#ffffff' : isHighlighted ? '#facc15' : meta.stroke;
  const strokeWidth = isSelected ? 2.6 : isHighlighted || isConnected ? 2.2 : 1.6;
  const opacity = isDimmed ? 0.25 : 1;

  return (
    <g
      transform={`translate(${pos.x}, ${pos.y})`}
      style={{ opacity, cursor: 'grab' }}
      onMouseDown={onDragStart}
      onClick={(e) => {
        e.stopPropagation();
        onSelect();
      }}
      role="button"
      aria-label={`${meta.label}: ${node.label}`}
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onSelect();
        }
      }}
    >
      {meta.shape === 'rounded' ? (
        <rect
          x={-r}
          y={-r * 0.78}
          width={r * 2}
          height={r * 1.56}
          rx={6}
          fill={meta.fill}
          stroke={strokeColor}
          strokeWidth={strokeWidth}
        />
      ) : meta.shape === 'diamond' ? (
        <polygon
          points={`0,${-r * 1.15} ${r * 1.15},0 0,${r * 1.15} ${-r * 1.15},0`}
          fill={meta.fill}
          stroke={strokeColor}
          strokeWidth={strokeWidth}
        />
      ) : meta.shape === 'hex' ? (
        <polygon
          points={`${r},0 ${r * 0.5},${r * 0.866} ${-r * 0.5},${r * 0.866} ${-r},0 ${-r * 0.5},${-r * 0.866} ${r * 0.5},${-r * 0.866}`}
          fill={meta.fill}
          stroke={strokeColor}
          strokeWidth={strokeWidth}
        />
      ) : (
        <circle r={r} fill={meta.fill} stroke={strokeColor} strokeWidth={strokeWidth} />
      )}
      <text
        y={4}
        textAnchor="middle"
        fontSize={9}
        fontWeight={600}
        fill={meta.badgeText}
        style={{ pointerEvents: 'none', userSelect: 'none' }}
      >
        {meta.label.slice(0, 3).toUpperCase()}
      </text>
      <text
        y={r + 14}
        textAnchor="middle"
        fontSize={10.5}
        fontWeight={isSelected || isHighlighted ? 600 : 500}
        fill={isSelected ? '#ffffff' : 'var(--nx-text)'}
        style={{ pointerEvents: 'none', userSelect: 'none' }}
      >
        {truncateNodeLabel(node.label, 22)}
      </text>
    </g>
  );
}

export function KnowledgeGraphPage() {
  const { activeWorkspaceId, setActiveWorkspaceId } = useApp();
  const { isSignedIn, isLoaded } = useClerkSession();

  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [wsLoading, setWsLoading] = useState(false);

  const [graph, setGraph] = useState<KnowledgeGraphPayload | null>(null);
  const [graphLoading, setGraphLoading] = useState(false);
  const [graphError, setGraphError] = useState<ApiError | null>(null);

  const [docStatuses, setDocStatuses] = useState<DocumentGraphStatusItem[]>([]);
  const [docsLoading, setDocsLoading] = useState(false);
  const [extractingDocId, setExtractingDocId] = useState<string | null>(null);
  const [extractFeedback, setExtractFeedback] = useState<{
    kind: 'success' | 'error';
    message: string;
    warnings?: string[];
  } | null>(null);
  const [showDocumentsPanel, setShowDocumentsPanel] = useState(true);

  const [selectedTypes, setSelectedTypes] = useState<GraphNodeType[]>([]);
  const [documentFilter, setDocumentFilter] = useState('');
  const [relationFilter, setRelationFilter] = useState('');
  const [focusQuery, setFocusQuery] = useState('');
  const [includeDocuments, setIncludeDocuments] = useState(true);
  const [includeLegacy, setIncludeLegacy] = useState(true);

  const [zoom, setZoom] = useState(100);
  const [pan, setPan] = useState<NodePosition>({ x: 0, y: 0 });
  const [manualPositions, setManualPositions] = useState<Record<string, NodePosition>>({});
  const dragRef = useRef<
    | { mode: 'pan'; startX: number; startY: number; origX: number; origY: number }
    | { mode: 'node'; nodeId: string; startX: number; startY: number; origX: number; origY: number }
    | null
  >(null);

  const [selection, setSelection] = useState<Selection>(null);
  const [nodeDetail, setNodeDetail] = useState<GraphNodeDetailResponse | null>(null);
  const [edgeDetail, setEdgeDetail] = useState<GraphEdgeDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  // Load authorized workspaces.
  useEffect(() => {
    if (!isLoaded || !isSignedIn) return;
    let active = true;
    setWsLoading(true);
    workspacesApi
      .list()
      .then((res) => {
        if (!active) return;
        if (res.ok) {
          setWorkspaces(res.data);
          if (!activeWorkspaceId && res.data.length > 0) {
            setActiveWorkspaceId(res.data[0].id);
          } else if (
            activeWorkspaceId &&
            !res.data.some((ws) => ws.id === activeWorkspaceId) &&
            res.data.length > 0
          ) {
            setActiveWorkspaceId(res.data[0].id);
          }
        }
      })
      .finally(() => {
        if (active) setWsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [activeWorkspaceId, isLoaded, isSignedIn, setActiveWorkspaceId]);

  const activeWorkspace = useMemo(
    () => workspaces.find((ws) => ws.id === activeWorkspaceId) ?? null,
    [workspaces, activeWorkspaceId],
  );
  const canExtract =
    activeWorkspace?.role === 'owner' || activeWorkspace?.role === 'editor';

  const loadDocuments = useCallback(async () => {
    if (!activeWorkspaceId || !isSignedIn) return;
    setDocsLoading(true);
    const res = await knowledgeGraphApi.listDocuments(activeWorkspaceId);
    if (res.ok) {
      setDocStatuses(res.data.documents);
    }
    setDocsLoading(false);
  }, [activeWorkspaceId, isSignedIn]);

  const loadGraph = useCallback(async () => {
    if (!activeWorkspaceId || !isSignedIn) return;
    setGraphLoading(true);
    setGraphError(null);
    const res = await knowledgeGraphApi.getGraph(activeWorkspaceId, {
      documentId: documentFilter || undefined,
      nodeTypes: selectedTypes.length > 0 ? selectedTypes : undefined,
      relation: relationFilter || undefined,
      includeDocuments,
      includeLegacy,
      maxNodes: MAX_RENDER_NODES,
      maxEdges: MAX_RENDER_EDGES,
    });
    if (res.ok) {
      setGraph(res.data);
      setManualPositions({});
    } else {
      setGraphError(res.error);
    }
    setGraphLoading(false);
  }, [
    activeWorkspaceId,
    documentFilter,
    includeDocuments,
    includeLegacy,
    isSignedIn,
    relationFilter,
    selectedTypes,
  ]);

  // Reset selections and filters when switching workspace.
  useEffect(() => {
    setSelection(null);
    setNodeDetail(null);
    setEdgeDetail(null);
    setDocumentFilter('');
    setRelationFilter('');
    setExtractFeedback(null);
    setPan({ x: 0, y: 0 });
    setZoom(100);
    setManualPositions({});
  }, [activeWorkspaceId]);

  useEffect(() => {
    void loadGraph();
  }, [loadGraph]);

  useEffect(() => {
    void loadDocuments();
  }, [loadDocuments]);

  // Load node or edge provenance details when selected.
  useEffect(() => {
    if (!activeWorkspaceId || !selection) {
      setNodeDetail(null);
      setEdgeDetail(null);
      setDetailError(null);
      return;
    }
    let active = true;
    setDetailLoading(true);
    setDetailError(null);

    if (selection.kind === 'node') {
      setEdgeDetail(null);
      knowledgeGraphApi
        .getNodeDetail(activeWorkspaceId, selection.id, {
          includeLegacy,
          mentionsLimit: 30,
        })
        .then((res) => {
          if (!active) return;
          if (res.ok) {
            setNodeDetail(res.data);
          } else {
            setNodeDetail(null);
            setDetailError(res.error.message);
          }
        })
        .finally(() => {
          if (active) setDetailLoading(false);
        });
    } else {
      setNodeDetail(null);
      knowledgeGraphApi
        .getEdgeDetail(activeWorkspaceId, selection.id, { evidenceLimit: 30 })
        .then((res) => {
          if (!active) return;
          if (res.ok) {
            setEdgeDetail(res.data);
          } else {
            setEdgeDetail(null);
            setDetailError(res.error.message);
          }
        })
        .finally(() => {
          if (active) setDetailLoading(false);
        });
    }
    return () => {
      active = false;
    };
  }, [activeWorkspaceId, includeLegacy, selection]);

  const handleExtract = useCallback(
    async (docId: string, force: boolean) => {
      if (!activeWorkspaceId) return;
      setExtractingDocId(docId);
      setExtractFeedback(null);
      const res = await knowledgeGraphApi.extractDocument(activeWorkspaceId, docId, force);
      if (res.ok) {
        const d: GraphExtractResponse = res.data;
        setExtractFeedback({
          kind: 'success',
          message: d.skipped
            ? 'Knowledge graph is already up to date for the current document version.'
            : `Extracted ${d.node_count} entities, ${d.edge_count} relationships (${d.mention_count} mentions, ${d.evidence_count} evidence items).`,
          warnings: d.warnings,
        });
        await Promise.all([loadGraph(), loadDocuments()]);
      } else {
        setExtractFeedback({
          kind: 'error',
          message: res.error.message,
        });
        await loadDocuments();
      }
      setExtractingDocId(null);
    },
    [activeWorkspaceId, loadDocuments, loadGraph],
  );

  const toggleType = (type: GraphNodeType) => {
    setSelectedTypes((prev) =>
      prev.includes(type) ? prev.filter((item) => item !== type) : [...prev, type],
    );
  };

  const basePositions = useMemo(
    () =>
      computeDeterministicLayout(
        graph?.nodes ?? [],
        graph?.edges ?? [],
        CANVAS_WIDTH,
        CANVAS_HEIGHT,
      ),
    [graph],
  );

  const positions = useMemo(
    () => ({ ...basePositions, ...manualPositions }),
    [basePositions, manualPositions],
  );

  const focusMatches = useMemo(() => {
    const q = focusQuery.trim();
    if (!q || !graph) return new Set<string>();
    return new Set(graph.nodes.filter((n) => matchesNodeFocus(n, q)).map((n) => n.id));
  }, [focusQuery, graph]);

  const connectedNodeIds = useMemo(() => {
    const ids = new Set<string>();
    if (!selection || !graph) return ids;
    if (selection.kind === 'node') {
      ids.add(selection.id);
      for (const edge of graph.edges) {
        if (edge.source_node_id === selection.id) ids.add(edge.target_node_id);
        if (edge.target_node_id === selection.id) ids.add(edge.source_node_id);
      }
    } else {
      const targetEdge = graph.edges.find((e) => e.id === selection.id);
      if (targetEdge) {
        ids.add(targetEdge.source_node_id);
        ids.add(targetEdge.target_node_id);
      }
    }
    return ids;
  }, [graph, selection]);

  const nodeById = useMemo(
    () => new Map<string, KnowledgeNode>((graph?.nodes ?? []).map((n) => [n.id, n])),
    [graph],
  );

  const onCanvasMouseDown = (e: ReactMouseEvent<SVGSVGElement>) => {
    dragRef.current = {
      mode: 'pan',
      startX: e.clientX,
      startY: e.clientY,
      origX: pan.x,
      origY: pan.y,
    };
  };

  const onNodeMouseDown = (nodeId: string, e: ReactMouseEvent) => {
    e.stopPropagation();
    const pos = positions[nodeId];
    if (!pos) return;
    dragRef.current = {
      mode: 'node',
      nodeId,
      startX: e.clientX,
      startY: e.clientY,
      origX: pos.x,
      origY: pos.y,
    };
  };

  const onMouseMove = (e: ReactMouseEvent<SVGSVGElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    const scale = zoom / 100;
    const dx = e.clientX - drag.startX;
    const dy = e.clientY - drag.startY;
    if (drag.mode === 'pan') {
      setPan({ x: drag.origX + dx, y: drag.origY + dy });
    } else {
      setManualPositions((prev) => ({
        ...prev,
        [drag.nodeId]: {
          x: drag.origX + dx / scale,
          y: drag.origY + dy / scale,
        },
      }));
    }
  };

  const stopDrag = () => {
    dragRef.current = null;
  };

  const resetView = () => {
    setZoom(100);
    setPan({ x: 0, y: 0 });
    setManualPositions({});
  };

  const hasNodes = (graph?.nodes.length ?? 0) > 0;

  return (
    <AppShell
      title="Knowledge Graph"
      section="Visualization"
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setShowDocumentsPanel((v) => !v)}
            className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
          >
            <FileText className="h-3.5 w-3.5" />
            Documents ({docStatuses.length})
          </button>
          <button
            type="button"
            onClick={() => {
              void loadGraph();
              void loadDocuments();
            }}
            disabled={graphLoading || !activeWorkspaceId}
            className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)] disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${graphLoading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
          <div className="flex items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-1">
            <button
              type="button"
              onClick={() => setZoom((z) => clampGraphZoom(z - 15))}
              aria-label="Zoom out"
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
            >
              <Minus className="h-3.5 w-3.5" />
            </button>
            <span className="min-w-[44px] text-center font-mono text-xs tabular-nums text-[var(--nx-text-muted)]">
              {zoom}%
            </span>
            <button
              type="button"
              onClick={() => setZoom((z) => clampGraphZoom(z + 15))}
              aria-label="Zoom in"
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
            >
              <Plus className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={resetView}
              aria-label="Reset view"
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      }
    >
      <div className="space-y-4">
        {/* Workspace status & summary bar */}
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] px-4 py-3">
          <div className="flex flex-wrap items-center gap-3">
            <span className="text-xs font-medium uppercase tracking-wide text-[var(--nx-text-subtle)]">
              Workspace
            </span>
            {wsLoading ? (
              <Loader2 className="h-4 w-4 animate-spin text-[var(--nx-text-muted)]" />
            ) : workspaces.length > 0 ? (
              <select
                value={activeWorkspaceId ?? ''}
                onChange={(e) => setActiveWorkspaceId(e.target.value)}
                aria-label="Select workspace"
                className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
              >
                {workspaces.map((ws) => (
                  <option key={ws.id} value={ws.id}>
                    {ws.name} ({ws.role})
                  </option>
                ))}
              </select>
            ) : (
              <span className="text-sm text-[var(--nx-text-muted)]">No workspace selected</span>
            )}
          </div>

          {graph && (
            <div className="flex flex-wrap items-center gap-4 text-xs text-[var(--nx-text-muted)]">
              <span>
                <strong className="font-mono text-[var(--nx-text)]">{graph.nodes.length}</strong> /{' '}
                {graph.total_nodes} nodes
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-0.5 w-4 rounded bg-[var(--nx-accent)]" />
                <strong className="font-mono text-[var(--nx-text)]">
                  {graph.verified_edge_count}
                </strong>{' '}
                verified
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-0 w-4 border-t border-dashed border-amber-400/80" />
                <strong className="font-mono text-[var(--nx-text)]">
                  {graph.legacy_edge_count}
                </strong>{' '}
                legacy (unverified)
              </span>
            </div>
          )}
        </div>

        {/* Truncation warning */}
        {graph?.truncated && (
          <div className="flex items-center gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
            <AlertTriangle className="h-4 w-4 shrink-0 text-amber-300" />
            <span>
              Showing a capped slice of {graph.nodes.length} of {graph.total_nodes} nodes and{' '}
              {graph.edges.length} of {graph.total_edges} edges for interactive performance. Apply
              document, type, or relation filters to inspect specific subgraphs.
            </span>
          </div>
        )}

        {/* Filter bar */}
        <div className="space-y-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={() => setSelectedTypes([])}
              className={`min-h-[28px] rounded-md border px-2.5 text-xs font-medium transition-colors ${
                selectedTypes.length === 0
                  ? 'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                  : 'border-[var(--nx-border)] bg-[var(--nx-bg)] text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
              }`}
            >
              All types
            </button>
            {ALL_GRAPH_NODE_TYPES.map((type) => {
              const meta = GRAPH_NODE_META[type];
              const active = selectedTypes.includes(type);
              const count = graph?.counts_by_type[type] ?? 0;
              return (
                <button
                  key={type}
                  type="button"
                  onClick={() => toggleType(type)}
                  className={`inline-flex min-h-[28px] items-center gap-1.5 rounded-md border px-2.5 text-xs font-medium transition-colors ${
                    active
                      ? 'border-white/40 text-white'
                      : 'border-[var(--nx-border)] bg-[var(--nx-bg)] text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
                  }`}
                  style={active ? { backgroundColor: meta.badgeBg, color: meta.badgeText } : undefined}
                >
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: meta.stroke }}
                  />
                  {meta.plural}
                  <span className="font-mono text-[10px] opacity-75">{count}</span>
                </button>
              );
            })}
          </div>

          <div className="flex flex-col gap-2.5 lg:flex-row lg:items-center lg:justify-between">
            <div className="flex flex-wrap items-center gap-2">
              <select
                value={documentFilter}
                onChange={(e) => setDocumentFilter(e.target.value)}
                aria-label="Filter by document"
                className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
              >
                <option value="">All documents</option>
                {docStatuses.map((doc) => (
                  <option key={doc.document_id} value={doc.document_id}>
                    {doc.title}
                  </option>
                ))}
              </select>

              <select
                value={relationFilter}
                onChange={(e) => setRelationFilter(e.target.value)}
                aria-label="Filter by relationship"
                className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
              >
                <option value="">All relationships</option>
                {(graph?.available_relations ?? []).map((rel) => (
                  <option key={rel} value={rel}>
                    {formatRelationLabel(rel)}
                  </option>
                ))}
              </select>

              <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 py-1.5 text-xs text-[var(--nx-text-muted)]">
                <input
                  type="checkbox"
                  checked={includeDocuments}
                  onChange={(e) => setIncludeDocuments(e.target.checked)}
                  className="accent-[var(--nx-accent)]"
                />
                Show documents
              </label>

              <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 py-1.5 text-xs text-[var(--nx-text-muted)]">
                <input
                  type="checkbox"
                  checked={includeLegacy}
                  onChange={(e) => setIncludeLegacy(e.target.checked)}
                  className="accent-[var(--nx-accent)]"
                />
                Show legacy (unverified)
              </label>
            </div>

            <input
              type="search"
              value={focusQuery}
              onChange={(e) => setFocusQuery(e.target.value)}
              placeholder="Highlight entity or document..."
              aria-label="Highlight graph node"
              className="min-h-[34px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none lg:w-64"
            />
          </div>
        </div>

        {/* Document extraction panel */}
        {showDocumentsPanel && (
          <div className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-4">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-[var(--nx-text)]">
                  Indexed Documents & Graph Extraction
                </h2>
                <p className="text-xs text-[var(--nx-text-muted)]">
                  {canExtract
                    ? 'Extract or reprocess grounded entities and chunk-backed relationships from indexed workspace documents.'
                    : 'Viewer access is read-only. Editors and owners can extract or reprocess document graphs.'}
                </p>
              </div>
              {docsLoading && <Loader2 className="h-4 w-4 animate-spin text-[var(--nx-text-muted)]" />}
            </div>

            {extractFeedback && (
              <div
                className={`mb-3 flex items-start gap-2 rounded-lg border px-3 py-2 text-xs ${
                  extractFeedback.kind === 'success'
                    ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-200'
                    : 'border-red-500/30 bg-red-500/10 text-red-200'
                }`}
              >
                {extractFeedback.kind === 'success' ? (
                  <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                ) : (
                  <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                )}
                <div className="space-y-1">
                  <p>{extractFeedback.message}</p>
                  {extractFeedback.warnings && extractFeedback.warnings.length > 0 && (
                    <ul className="list-disc pl-4 opacity-90">
                      {extractFeedback.warnings.map((w, idx) => (
                        <li key={idx}>{w}</li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}

            {docStatuses.length === 0 ? (
              <p className="text-xs text-[var(--nx-text-subtle)]">
                No indexed documents are available in this workspace yet. Upload and index documents
                in Knowledge Library first.
              </p>
            ) : (
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {docStatuses.map((doc) => {
                  const status = graphStatusLabel(doc);
                  const isBusy = extractingDocId === doc.document_id;
                  return (
                    <div
                      key={doc.document_id}
                      className="flex flex-col justify-between gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3"
                    >
                      <div className="space-y-1.5">
                        <div className="flex items-start justify-between gap-2">
                          <span className="line-clamp-1 text-xs font-medium text-[var(--nx-text)]">
                            {doc.title}
                          </span>
                          <span
                            className={`shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-medium ${status.className}`}
                          >
                            {status.label}
                          </span>
                        </div>
                        <p className="text-[11px] text-[var(--nx-text-subtle)]">
                          {doc.mention_count} mentions · {doc.edge_evidence_count} evidence links
                        </p>
                        {doc.graph_last_error && (
                          <p className="line-clamp-2 text-[11px] text-red-300">
                            {doc.graph_last_error}
                          </p>
                        )}
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          onClick={() => setDocumentFilter(doc.document_id)}
                          className="min-h-[28px] rounded border border-[var(--nx-border)] px-2 text-[11px] text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
                        >
                          Filter
                        </button>
                        {canExtract && (
                          <button
                            type="button"
                            disabled={isBusy || extractingDocId !== null}
                            onClick={() =>
                              void handleExtract(
                                doc.document_id,
                                doc.graph_status === 'indexed' && !doc.is_stale,
                              )
                            }
                            className="inline-flex min-h-[28px] items-center gap-1 rounded bg-[var(--nx-accent)] px-2.5 text-[11px] font-medium text-white hover:opacity-90 disabled:opacity-50"
                          >
                            {isBusy ? (
                              <Loader2 className="h-3 w-3 animate-spin" />
                            ) : (
                              <Sparkles className="h-3 w-3" />
                            )}
                            {doc.graph_status === 'indexed' && !doc.is_stale
                              ? 'Reprocess'
                              : 'Extract'}
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {/* Main graph canvas + provenance inspector */}
        <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_360px]">
          <div className="relative min-h-[520px] overflow-hidden rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
            {graphError ? (
              <div className="flex h-full min-h-[520px] flex-col items-center justify-center gap-3 p-8 text-center">
                <AlertCircle className="h-8 w-8 text-[var(--nx-danger)]" />
                <div className="space-y-1">
                  <p className="text-sm font-medium text-[var(--nx-text)]">
                    Could not load knowledge graph
                  </p>
                  <p className="max-w-md text-xs text-[var(--nx-text-muted)]">
                    {graphError.message}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void loadGraph()}
                  className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                >
                  <RefreshCw className="h-3.5 w-3.5" />
                  Retry
                </button>
              </div>
            ) : graphLoading && !hasNodes ? (
              <div className="flex h-full min-h-[520px] items-center justify-center gap-2 text-sm text-[var(--nx-text-muted)]">
                <Loader2 className="h-5 w-5 animate-spin" />
                Loading knowledge graph...
              </div>
            ) : !hasNodes ? (
              <div className="flex h-full min-h-[520px] items-center justify-center p-8">
                <EmptyState
                  icon={Network}
                  title="No extracted graph entities yet"
                  description="No synthetic nodes are rendered. Extract an indexed document above to build grounded entities, relationships, and chunk-level provenance."
                />
              </div>
            ) : (
              <svg
                viewBox={`0 0 ${CANVAS_WIDTH} ${CANVAS_HEIGHT}`}
                className="h-[560px] w-full select-none bg-[radial-gradient(circle_at_center,rgba(99,102,241,0.06),transparent_68%)]"
                onMouseDown={onCanvasMouseDown}
                onMouseMove={onMouseMove}
                onMouseUp={stopDrag}
                onMouseLeave={stopDrag}
                onClick={() => setSelection(null)}
              >
                <defs>
                  <marker
                    id="nx-arrow-verified"
                    viewBox="0 0 10 10"
                    refX="8"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="rgba(129, 140, 248, 0.85)" />
                  </marker>
                  <marker
                    id="nx-arrow-legacy"
                    viewBox="0 0 10 10"
                    refX="8"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="rgba(251, 191, 36, 0.72)" />
                  </marker>
                </defs>

                <g
                  transform={`translate(${pan.x}, ${pan.y}) translate(${CANVAS_WIDTH / 2}, ${CANVAS_HEIGHT / 2}) scale(${zoom / 100}) translate(${-CANVAS_WIDTH / 2}, ${-CANVAS_HEIGHT / 2})`}
                >
                  {/* Edges */}
                  {(graph?.edges ?? []).map((edge: KnowledgeEdge) => {
                    const srcPos = positions[edge.source_node_id];
                    const tgtPos = positions[edge.target_node_id];
                    if (!srcPos || !tgtPos) return null;
                    const srcNode = nodeById.get(edge.source_node_id);
                    const tgtNode = nodeById.get(edge.target_node_id);
                    const { x1, y1, x2, y2, mx, my } = getEdgeEndpointOffsets(
                      srcPos,
                      tgtPos,
                      srcNode?.type === 'document' ? 22 : 18,
                      tgtNode?.type === 'document' ? 22 : 18,
                    );
                    const isLegacy = edge.provenance_status === 'legacy_unverified';
                    const isSelected = selection?.kind === 'edge' && selection.id === edge.id;
                    const isConnected =
                      selection?.kind === 'node' &&
                      (edge.source_node_id === selection.id ||
                        edge.target_node_id === selection.id);
                    const isDimmed = selection !== null && !isSelected && !isConnected;

                    return (
                      <g
                        key={edge.id}
                        style={{ opacity: isDimmed ? 0.16 : 1, cursor: 'pointer' }}
                        onClick={(e) => {
                          e.stopPropagation();
                          setSelection({ kind: 'edge', id: edge.id });
                        }}
                      >
                        <line
                          x1={x1}
                          y1={y1}
                          x2={x2}
                          y2={y2}
                          stroke={
                            isSelected
                              ? '#ffffff'
                              : isLegacy
                                ? 'rgba(251, 191, 36, 0.72)'
                                : 'rgba(129, 140, 248, 0.72)'
                          }
                          strokeWidth={
                            isSelected
                              ? 2.8
                              : Math.min(3.2, 1.3 + Math.sqrt(Math.max(0.5, edge.weight)) * 0.45)
                          }
                          strokeDasharray={isLegacy ? '5 4' : undefined}
                          markerEnd={
                            isLegacy ? 'url(#nx-arrow-legacy)' : 'url(#nx-arrow-verified)'
                          }
                        />
                        {(isSelected || isConnected || (graph?.edges.length ?? 0) <= 36) && (
                          <text
                            x={mx}
                            y={my - 4}
                            textAnchor="middle"
                            fontSize={9}
                            fill={isLegacy ? '#fcd34d' : 'var(--nx-text-muted)'}
                            style={{ pointerEvents: 'none', userSelect: 'none' }}
                          >
                            {isLegacy
                              ? `${formatRelationLabel(edge.relation)} (legacy)`
                              : formatRelationLabel(edge.relation)}
                          </text>
                        )}
                      </g>
                    );
                  })}

                  {/* Nodes */}
                  {(graph?.nodes ?? []).map((node) => {
                    const pos = positions[node.id];
                    if (!pos) return null;
                    const isSelected = selection?.kind === 'node' && selection.id === node.id;
                    const isConnected = connectedNodeIds.has(node.id);
                    const isHighlighted = focusMatches.has(node.id);
                    const isDimmed =
                      (selection !== null && !isConnected) ||
                      (focusMatches.size > 0 && !isHighlighted && !isSelected);
                    return (
                      <NodeGlyph
                        key={node.id}
                        node={node}
                        pos={pos}
                        isSelected={isSelected}
                        isConnected={isConnected}
                        isHighlighted={isHighlighted}
                        isDimmed={isDimmed}
                        onSelect={() => setSelection({ kind: 'node', id: node.id })}
                        onDragStart={(e) => onNodeMouseDown(node.id, e)}
                      />
                    );
                  })}
                </g>
              </svg>
            )}
          </div>

          {/* Inspector Drawer */}
          <aside className="flex max-h-[560px] flex-col rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
            <div className="flex items-center justify-between border-b border-[var(--nx-border)] px-4 py-3">
              <div className="flex items-center gap-2 text-sm font-semibold text-[var(--nx-text)]">
                <GitBranch className="h-4 w-4 text-[var(--nx-accent)]" />
                {selection?.kind === 'edge'
                  ? 'Relationship Details'
                  : selection?.kind === 'node'
                    ? 'Entity Details'
                    : 'Provenance Inspector'}
              </div>
              {selection && (
                <button
                  type="button"
                  onClick={() => setSelection(null)}
                  aria-label="Clear selection"
                  className="rounded p-1 text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
                >
                  <X className="h-4 w-4" />
                </button>
              )}
            </div>

            <div className="flex-1 overflow-y-auto p-4 text-xs">
              {!selection ? (
                <div className="flex h-full min-h-[220px] flex-col items-center justify-center gap-2 text-center text-[var(--nx-text-muted)]">
                  <Network className="h-7 w-7 opacity-40" />
                  <p>Select any node or edge to explore connected entities and source excerpts.</p>
                </div>
              ) : detailLoading ? (
                <div className="flex items-center gap-2 text-[var(--nx-text-muted)]">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Loading verified provenance...
                </div>
              ) : detailError ? (
                <div className="rounded-lg border border-red-500/30 bg-red-500/10 p-3 text-red-200">
                  {detailError}
                </div>
              ) : nodeDetail ? (
                <div className="space-y-4">
                  <div className="space-y-1.5">
                    <span
                      className="inline-block rounded px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide"
                      style={{
                        backgroundColor: GRAPH_NODE_META[nodeDetail.node.type].badgeBg,
                        color: GRAPH_NODE_META[nodeDetail.node.type].badgeText,
                      }}
                    >
                      {GRAPH_NODE_META[nodeDetail.node.type].label}
                    </span>
                    <h3 className="text-base font-semibold text-[var(--nx-text)]">
                      {nodeDetail.node.label}
                    </h3>
                    {nodeDetail.node.description && (
                      <p className="leading-relaxed text-[var(--nx-text-muted)]">
                        {nodeDetail.node.description}
                      </p>
                    )}
                    <p className="font-mono text-[11px] text-[var(--nx-text-subtle)]">
                      {nodeDetail.node.mention_count} chunk mentions ·{' '}
                      {nodeDetail.node.document_count} documents
                    </p>
                  </div>

                  <div className="space-y-2">
                    <h4 className="font-semibold text-[var(--nx-text)]">
                      Connected Relationships ({nodeDetail.connected_edges.length})
                    </h4>
                    {nodeDetail.connected_edges.length === 0 ? (
                      <p className="text-[var(--nx-text-subtle)]">No visible relationships.</p>
                    ) : (
                      <div className="space-y-1.5">
                        {nodeDetail.connected_edges.map((edge) => {
                          const isOut = edge.source_node_id === nodeDetail.node.id;
                          const otherId = isOut ? edge.target_node_id : edge.source_node_id;
                          const other = nodeDetail.neighbors.find((n) => n.id === otherId);
                          const isLegacy = edge.provenance_status === 'legacy_unverified';
                          return (
                            <div
                              key={edge.id}
                              className="flex flex-col gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <button
                                  type="button"
                                  onClick={() => setSelection({ kind: 'edge', id: edge.id })}
                                  className="text-left font-medium text-[var(--nx-text)] hover:text-[var(--nx-accent)]"
                                >
                                  {formatRelationLabel(edge.relation)}
                                </button>
                                <span
                                  className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                    isLegacy
                                      ? 'bg-amber-500/15 text-amber-300'
                                      : 'bg-emerald-500/15 text-emerald-300'
                                  }`}
                                >
                                  {isLegacy
                                    ? 'Legacy'
                                    : formatEdgeConfidence(edge.confidence, edge.provenance_status)}
                                </span>
                              </div>
                              {other && (
                                <button
                                  type="button"
                                  onClick={() => setSelection({ kind: 'node', id: other.id })}
                                  className="inline-flex items-center gap-1 text-[11px] text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]"
                                >
                                  <ArrowRight className="h-3 w-3 shrink-0" />
                                  {isOut ? 'to' : 'from'} {other.label}
                                </button>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  <div className="space-y-2">
                    <h4 className="font-semibold text-[var(--nx-text)]">
                      Source Mentions ({nodeDetail.mentions_total})
                    </h4>
                    {nodeDetail.mentions.length === 0 ? (
                      <p className="text-[var(--nx-text-subtle)]">
                        No chunk-level mentions stored for this node.
                      </p>
                    ) : (
                      <div className="space-y-2">
                        {nodeDetail.mentions.map((m) => (
                          <div
                            key={m.id}
                            className="space-y-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2.5"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="line-clamp-1 font-medium text-[var(--nx-text)]">
                                {m.document_title}
                              </span>
                              <span className="shrink-0 font-mono text-[10px] text-[var(--nx-text-subtle)]">
                                {Math.round(m.confidence * 100)}%
                              </span>
                            </div>
                            <blockquote className="border-l-2 border-[var(--nx-accent)]/60 pl-2 leading-relaxed text-[var(--nx-text-muted)]">
                              {m.excerpt}
                            </blockquote>
                            <p className="text-[10px] text-[var(--nx-text-subtle)]">
                              Chunk #{m.chunk_index + 1}
                              {m.page_or_slide_number !== null
                                ? ` · Page/Slide ${m.page_or_slide_number}`
                                : ''}
                              {' · '}
                              {m.excerpt_type === 'verbatim_quote'
                                ? 'Verbatim quote'
                                : 'Server excerpt'}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              ) : edgeDetail ? (
                <div className="space-y-4">
                  <div className="space-y-2">
                    <span
                      className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                        edgeDetail.edge.provenance_status === 'legacy_unverified'
                          ? 'bg-amber-500/15 text-amber-300'
                          : 'bg-emerald-500/15 text-emerald-300'
                      }`}
                    >
                      {edgeDetail.edge.provenance_status === 'legacy_unverified' && (
                        <ShieldAlert className="h-3 w-3" />
                      )}
                      {edgeDetail.edge.provenance_status === 'legacy_unverified'
                        ? 'Legacy (unverified)'
                        : 'Verified evidence'}
                    </span>

                    <div className="flex flex-wrap items-center gap-1.5 text-sm font-semibold text-[var(--nx-text)]">
                      <button
                        type="button"
                        onClick={() =>
                          setSelection({ kind: 'node', id: edgeDetail.source_node.id })
                        }
                        className="underline decoration-dotted hover:text-[var(--nx-accent)]"
                      >
                        {edgeDetail.source_node.label}
                      </button>
                      <ArrowRight className="h-3.5 w-3.5 text-[var(--nx-text-subtle)]" />
                      <span className="font-mono text-xs text-[var(--nx-accent)]">
                        {formatRelationLabel(edgeDetail.edge.relation)}
                      </span>
                      <ArrowRight className="h-3.5 w-3.5 text-[var(--nx-text-subtle)]" />
                      <button
                        type="button"
                        onClick={() =>
                          setSelection({ kind: 'node', id: edgeDetail.target_node.id })
                        }
                        className="underline decoration-dotted hover:text-[var(--nx-accent)]"
                      >
                        {edgeDetail.target_node.label}
                      </button>
                    </div>

                    <div className="grid grid-cols-3 gap-2 pt-1 text-center">
                      <div className="rounded border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2">
                        <div className="text-[10px] text-[var(--nx-text-subtle)]">Confidence</div>
                        <div className="font-mono text-xs font-semibold text-[var(--nx-text)]">
                          {formatEdgeConfidence(
                            edgeDetail.edge.confidence,
                            edgeDetail.edge.provenance_status,
                          )}
                        </div>
                      </div>
                      <div className="rounded border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2">
                        <div className="text-[10px] text-[var(--nx-text-subtle)]">Weight</div>
                        <div className="font-mono text-xs font-semibold text-[var(--nx-text)]">
                          {formatGraphWeight(edgeDetail.edge.weight)}
                        </div>
                      </div>
                      <div className="rounded border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2">
                        <div className="text-[10px] text-[var(--nx-text-subtle)]">Evidence</div>
                        <div className="font-mono text-xs font-semibold text-[var(--nx-text)]">
                          {edgeDetail.evidence_total}
                        </div>
                      </div>
                    </div>
                  </div>

                  {edgeDetail.edge.provenance_status === 'legacy_unverified' ? (
                    <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-amber-200">
                      This relationship was migrated from a pre-Phase 15 schema without chunk-level
                      provenance. No excerpts are fabricated. Re-extract the source document to
                      replace or verify this link.
                    </div>
                  ) : (
                    <div className="space-y-2">
                      <h4 className="font-semibold text-[var(--nx-text)]">
                        Supporting Evidence ({edgeDetail.evidence_total})
                      </h4>
                      {edgeDetail.evidence.map((ev) => (
                        <div
                          key={ev.id}
                          className="space-y-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-2.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="line-clamp-1 font-medium text-[var(--nx-text)]">
                              {ev.document_title}
                            </span>
                            <span className="shrink-0 font-mono text-[10px] text-[var(--nx-text-subtle)]">
                              {Math.round(ev.confidence * 100)}%
                            </span>
                          </div>
                          <blockquote className="border-l-2 border-emerald-400/60 pl-2 leading-relaxed text-[var(--nx-text-muted)]">
                            {ev.excerpt}
                          </blockquote>
                          <p className="text-[10px] text-[var(--nx-text-subtle)]">
                            Chunk #{ev.chunk_index + 1}
                            {ev.page_or_slide_number !== null
                              ? ` · Page/Slide ${ev.page_or_slide_number}`
                              : ''}
                            {' · '}
                            {ev.excerpt_type === 'verbatim_quote'
                              ? 'Verbatim quote'
                              : 'Server excerpt'}
                          </p>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ) : null}
            </div>
          </aside>
        </div>
      </div>
    </AppShell>
  );
}

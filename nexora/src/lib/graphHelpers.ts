import type {
  EdgeProvenanceStatus,
  GraphNodeType,
  KnowledgeEdge,
  KnowledgeNode,
} from '../types/api';

export interface GraphFilterOptions {
  documentId?: string;
  nodeTypes?: GraphNodeType[];
  relation?: string;
  q?: string;
  includeDocuments?: boolean;
  includeLegacy?: boolean;
  maxNodes?: number;
  maxEdges?: number;
}

export interface GraphNodeMeta {
  label: string;
  plural: string;
  fill: string;
  stroke: string;
  badgeBg: string;
  badgeText: string;
  shape: 'circle' | 'rounded' | 'diamond' | 'hex';
}

export const ALL_GRAPH_NODE_TYPES: readonly GraphNodeType[] = [
  'concept',
  'topic',
  'technology',
  'person',
  'organization',
  'location',
  'document',
  'other',
] as const;

export const GRAPH_NODE_META: Record<GraphNodeType, GraphNodeMeta> = {
  concept: {
    label: 'Concept',
    plural: 'Concepts',
    fill: '#1f2937',
    stroke: '#818cf8',
    badgeBg: 'rgba(129, 140, 248, 0.14)',
    badgeText: '#a5b4fc',
    shape: 'circle',
  },
  topic: {
    label: 'Topic',
    plural: 'Topics',
    fill: '#1f2937',
    stroke: '#38bdf8',
    badgeBg: 'rgba(56, 189, 248, 0.14)',
    badgeText: '#7dd3fc',
    shape: 'circle',
  },
  technology: {
    label: 'Technology',
    plural: 'Technologies',
    fill: '#1e293b',
    stroke: '#34d399',
    badgeBg: 'rgba(52, 211, 153, 0.14)',
    badgeText: '#6ee7b7',
    shape: 'hex',
  },
  person: {
    label: 'Person',
    plural: 'People',
    fill: '#26202c',
    stroke: '#f472b6',
    badgeBg: 'rgba(244, 114, 182, 0.14)',
    badgeText: '#f9a8d4',
    shape: 'circle',
  },
  organization: {
    label: 'Organization',
    plural: 'Organizations',
    fill: '#29241d',
    stroke: '#fbbf24',
    badgeBg: 'rgba(251, 191, 36, 0.14)',
    badgeText: '#fcd34d',
    shape: 'rounded',
  },
  location: {
    label: 'Location',
    plural: 'Locations',
    fill: '#1f2928',
    stroke: '#2dd4bf',
    badgeBg: 'rgba(45, 212, 191, 0.14)',
    badgeText: '#5eead4',
    shape: 'diamond',
  },
  document: {
    label: 'Document',
    plural: 'Documents',
    fill: '#252630',
    stroke: '#94a3b8',
    badgeBg: 'rgba(148, 163, 184, 0.16)',
    badgeText: '#cbd5e1',
    shape: 'rounded',
  },
  other: {
    label: 'Other',
    plural: 'Other',
    fill: '#222227',
    stroke: '#a1a1aa',
    badgeBg: 'rgba(161, 161, 170, 0.14)',
    badgeText: '#d4d4d8',
    shape: 'circle',
  },
};

export const MIN_GRAPH_ZOOM = 50;
export const MAX_GRAPH_ZOOM = 200;

export function clampGraphZoom(zoom: number): number {
  if (!Number.isFinite(zoom)) return 100;
  return Math.min(MAX_GRAPH_ZOOM, Math.max(MIN_GRAPH_ZOOM, Math.round(zoom)));
}

export function formatRelationLabel(relation: string): string {
  const cleaned = relation.trim().replace(/_/g, ' ').replace(/\s+/g, ' ');
  return cleaned || 'related to';
}

export function formatEdgeConfidence(
  confidence: number | null,
  status: EdgeProvenanceStatus,
): string {
  if (status === 'legacy_unverified' || confidence === null || !Number.isFinite(confidence)) {
    return 'Unverified';
  }
  return `${Math.round(confidence * 100)}%`;
}

export function formatGraphWeight(weight: number): string {
  if (!Number.isFinite(weight)) return '1.00';
  return weight.toFixed(2);
}

export function buildGraphQueryString(options: GraphFilterOptions = {}): string {
  const params = new URLSearchParams();
  if (options.documentId) {
    params.set('document_id', options.documentId);
  }
  if (options.nodeTypes && options.nodeTypes.length > 0) {
    for (const nodeType of options.nodeTypes) {
      params.append('node_type', nodeType);
    }
  }
  if (options.relation && options.relation.trim()) {
    params.set('relation', options.relation.trim());
  }
  if (options.q && options.q.trim()) {
    params.set('q', options.q.trim());
  }
  if (options.includeDocuments !== undefined) {
    params.set('include_documents', String(options.includeDocuments));
  }
  if (options.includeLegacy !== undefined) {
    params.set('include_legacy', String(options.includeLegacy));
  }
  if (options.maxNodes !== undefined) {
    params.set('max_nodes', String(options.maxNodes));
  }
  if (options.maxEdges !== undefined) {
    params.set('max_edges', String(options.maxEdges));
  }
  const qs = params.toString();
  return qs ? `?${qs}` : '';
}

export function truncateNodeLabel(label: string, maxChars = 22): string {
  const trimmed = label.trim();
  if (trimmed.length <= maxChars) return trimmed;
  return `${trimmed.slice(0, Math.max(4, maxChars - 1)).trimEnd()}…`;
}

export function matchesNodeFocus(node: KnowledgeNode, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return false;
  return (
    node.label.toLowerCase().includes(q) ||
    node.normalized_label.toLowerCase().includes(q) ||
    node.type.toLowerCase().includes(q)
  );
}

export interface NodePosition {
  x: number;
  y: number;
}

function stableHash(input: string): number {
  let hash = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

/**
 * Deterministic radial-cluster layout with bounded repulsion/attraction iterations.
 * Never calls Math.random() so identical inputs always yield identical coordinates.
 */
export function computeDeterministicLayout(
  nodes: readonly KnowledgeNode[],
  edges: readonly KnowledgeEdge[],
  width: number,
  height: number,
): Record<string, NodePosition> {
  const positions: Record<string, NodePosition> = {};
  if (nodes.length === 0) return positions;

  const cx = width / 2;
  const cy = height / 2;
  const minDim = Math.min(width, height);
  const typeIndex = new Map<GraphNodeType, number>(
    ALL_GRAPH_NODE_TYPES.map((t, idx) => [t, idx]),
  );

  // Initial deterministic cluster ring placement grouped by entity type.
  const sorted = [...nodes].sort((a, b) => {
    const tiA = typeIndex.get(a.type) ?? 99;
    const tiB = typeIndex.get(b.type) ?? 99;
    if (tiA !== tiB) return tiA - tiB;
    return a.normalized_label.localeCompare(b.normalized_label) || a.id.localeCompare(b.id);
  });

  const baseRadius = Math.max(90, minDim * 0.34);
  for (let i = 0; i < sorted.length; i += 1) {
    const node = sorted[i];
    const angle = (2 * Math.PI * i) / sorted.length - Math.PI / 2;
    const jitter = ((stableHash(node.id) % 100) / 100 - 0.5) * 28;
    const r = sorted.length === 1 ? 0 : node.type === 'document' ? baseRadius * 1.12 : baseRadius * 0.85;
    positions[node.id] = {
      x: cx + (r + jitter) * Math.cos(angle),
      y: cy + (r + jitter) * Math.sin(angle),
    };
  }

  if (sorted.length <= 1) return positions;

  const dispX: Record<string, number> = {};
  const dispY: Record<string, number> = {};
  const ids = sorted.map((n) => n.id);
  const idSet = new Set(ids);
  const validEdges = edges.filter((e) => idSet.has(e.source_node_id) && idSet.has(e.target_node_id));
  const area = width * height;
  const k = Math.max(60, Math.sqrt(area / sorted.length) * 0.72);
  const iterations = sorted.length > 120 ? 32 : 55;
  const margin = 56;

  for (let step = 0; step < iterations; step += 1) {
    for (const id of ids) {
      dispX[id] = 0;
      dispY[id] = 0;
    }

    // Repulsive force between node pairs.
    for (let i = 0; i < ids.length; i += 1) {
      const aId = ids[i];
      const pa = positions[aId];
      for (let j = i + 1; j < ids.length; j += 1) {
        const bId = ids[j];
        const pb = positions[bId];
        let dx = pa.x - pb.x;
        let dy = pa.y - pb.y;
        let dist = Math.hypot(dx, dy);
        if (dist < 0.01) {
          dx = (stableHash(`${aId}:${bId}`) % 7) - 3 || 1;
          dy = 1;
          dist = Math.hypot(dx, dy);
        }
        const force = (k * k) / dist;
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        dispX[aId] += fx;
        dispY[aId] += fy;
        dispX[bId] -= fx;
        dispY[bId] -= fy;
      }
    }

    // Attractive force along edges.
    for (const edge of validEdges) {
      const ps = positions[edge.source_node_id];
      const pt = positions[edge.target_node_id];
      const dx = ps.x - pt.x;
      const dy = ps.y - pt.y;
      const dist = Math.max(0.01, Math.hypot(dx, dy));
      const weightBoost = Math.min(1.8, Math.max(0.7, Math.sqrt(edge.weight || 1)));
      const force = ((dist * dist) / k) * 0.45 * weightBoost;
      const fx = (dx / dist) * force;
      const fy = (dy / dist) * force;
      dispX[edge.source_node_id] -= fx;
      dispY[edge.source_node_id] -= fy;
      dispX[edge.target_node_id] += fx;
      dispY[edge.target_node_id] += fy;
    }

    // Mild gravity pulling disconnected components back toward center.
    const maxStep = Math.max(4, (1 - step / iterations) * 32);
    for (const id of ids) {
      const pos = positions[id];
      dispX[id] += (cx - pos.x) * 0.04;
      dispY[id] += (cy - pos.y) * 0.04;
      const d = Math.hypot(dispX[id], dispY[id]);
      if (d > 0.01) {
        const limited = Math.min(d, maxStep);
        pos.x = Math.min(width - margin, Math.max(margin, pos.x + (dispX[id] / d) * limited));
        pos.y = Math.min(height - margin, Math.max(margin, pos.y + (dispY[id] / d) * limited));
      }
    }
  }

  return positions;
}

export function getEdgeEndpointOffsets(
  source: NodePosition,
  target: NodePosition,
  sourceRadius: number,
  targetRadius: number,
): { x1: number; y1: number; x2: number; y2: number; mx: number; my: number } {
  const dx = target.x - source.x;
  const dy = target.y - source.y;
  const dist = Math.max(1, Math.hypot(dx, dy));
  const ux = dx / dist;
  const uy = dy / dist;
  const x1 = source.x + ux * sourceRadius;
  const y1 = source.y + uy * sourceRadius;
  const x2 = target.x - ux * targetRadius;
  const y2 = target.y - uy * targetRadius;
  return {
    x1,
    y1,
    x2,
    y2,
    mx: (x1 + x2) / 2,
    my: (y1 + y2) / 2,
  };
}

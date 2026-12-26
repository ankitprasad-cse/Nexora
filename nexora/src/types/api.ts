export type WorkspaceType = 'private' | 'shared';
export type WorkspaceRole = 'owner' | 'editor' | 'viewer';
export type DocumentUploadStatus = 'awaiting_upload' | 'uploaded' | 'failed';
export type ProcessingStatus = 'pending' | 'extracting' | 'embedding' | 'indexed' | 'failed';
export type ChatMode = 'knowledge' | 'general';
export type SupportedFormat = 'pdf' | 'docx' | 'pptx' | 'txt' | 'md';
export type GraphNodeType =
  | 'concept'
  | 'topic'
  | 'document'
  | 'person'
  | 'organization'
  | 'technology'
  | 'location'
  | 'other';
export type EdgeProvenanceStatus = 'verified' | 'legacy_unverified';
export type GraphExcerptType = 'verbatim_quote' | 'server_excerpt';
export type DocumentGraphStatus = 'none' | 'indexed' | 'stale' | 'failed';

export interface ApiError {
  status: number;
  code: string;
  message: string;
  requestId?: string;
  retryAfterSeconds?: number;
}

export interface HealthResponse {
  status: 'ok' | 'degraded';
  service: string;
  version: string;
  environment?: string;
  database?: 'connected' | 'unreachable' | 'unconfigured';
  timestamp: string;
}

export interface UserProfile {
  id: string;
  clerk_user_id: string;
  email: string;
  full_name: string | null;
  avatar_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface Workspace {
  id: string;
  name: string;
  description: string | null;
  type: WorkspaceType;
  owner_id: string;
  role: WorkspaceRole;
  document_count: number;
  member_count: number;
  created_at: string;
  updated_at: string;
}

export interface WorkspaceMember {
  user_id: string;
  email: string;
  full_name: string | null;
  avatar_url: string | null;
  role: WorkspaceRole;
  joined_at: string;
}

export interface Collection {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  document_count: number;
  created_at: string;
  updated_at: string;
}

export interface Tag {
  id: string;
  workspace_id: string;
  name: string;
}

export interface DocumentProcessingJob {
  id: string;
  document_id: string;
  status: ProcessingStatus;
  attempt_count: number;
  max_attempts: number;
  lease_generation: number;
  lease_expires_at: string | null;
  is_lease_expired: boolean;
  next_retry_at: string | null;
  warnings: string[];
  last_error: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
}

export interface DocumentRecord {
  id: string;
  workspace_id: string;
  collection_id: string | null;
  uploaded_by: string | null;
  title: string;
  original_filename: string;
  format: SupportedFormat;
  mime_type: string;
  size_bytes: number;
  upload_status: DocumentUploadStatus;
  storage_verified: boolean;
  sha256_checksum: string | null;
  indexed_sha256: string | null;
  uploaded_at: string | null;
  processing_status: ProcessingStatus;
  chunk_count: number;
  last_error: string | null;
  tags?: Tag[];
  latest_job?: DocumentProcessingJob | null;
  created_at: string;
  updated_at: string;
}

export interface DocumentStatusResponse {
  document_id: string;
  workspace_id: string;
  upload_status: DocumentUploadStatus;
  storage_verified: boolean;
  processing_status: ProcessingStatus;
  chunk_count: number;
  sha256_checksum: string | null;
  indexed_sha256: string | null;
  last_error: string | null;
  latest_job: DocumentProcessingJob | null;
}

export interface DocumentUploadUrlResponse {
  document: DocumentRecord;
  upload_url: string;
  method: 'PUT';
  required_headers: Record<string, string>;
  expires_in_seconds: number;
}

export interface DocumentDownloadUrlResponse {
  document_id: string;
  download_url: string;
  filename: string;
  expires_in_seconds: number;
}

export interface StaleCleanupResponse {
  deleted_count: number;
  r2_objects_deleted: number;
  deleted_document_ids: string[];
}

export type ExcerptType = 'verbatim_quote' | 'server_excerpt' | 'stored_snapshot';

export interface MessageSource {
  id: string;
  document_id: string | null;
  document_title: string;
  chunk_id: string | null;
  page_or_slide_number: number | null;
  heading_path: string | null;
  excerpt: string;
  excerpt_type: ExcerptType;
  similarity_score: number;
}

export interface ChatMessage {
  id: string;
  conversation_id: string;
  role: 'user' | 'assistant';
  content: string;
  insufficient_evidence: boolean;
  sources: MessageSource[];
  created_at: string;
}

export interface Conversation {
  id: string;
  workspace_id: string;
  user_id: string;
  mode: ChatMode;
  scope_document_id: string | null;
  scope_collection_id: string | null;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface ChatTurnResponse {
  conversation: Conversation;
  user_message: ChatMessage;
  assistant_message: ChatMessage;
}

export interface ConversationDetailResponse {
  conversation: Conversation;
  messages: ChatMessage[];
}

export type RetrievalMatchType = 'semantic' | 'keyword' | 'hybrid';

export interface RetrievalResultItem {
  chunk_id: string;
  document_id: string;
  document_title: string;
  collection_id: string | null;
  format: SupportedFormat;
  chunk_index: number;
  page_or_slide_number: number | null;
  heading_path: string | null;
  snippet: string;
  score: number;
  semantic_score: number | null;
  keyword_score: number | null;
  semantic_rank: number | null;
  keyword_rank: number | null;
  match_type: RetrievalMatchType;
}

export interface RetrievalSearchResponse {
  mode: RetrievalMatchType;
  workspace_id: string;
  query: string;
  total_returned: number;
  limit: number;
  offset: number;
  min_similarity_applied: number | null;
  rrf_k: number | null;
  results: RetrievalResultItem[];
}

export type SearchResult = RetrievalResultItem;

export interface KnowledgeNode {
  id: string;
  workspace_id: string;
  type: GraphNodeType;
  label: string;
  normalized_label: string;
  description: string | null;
  document_id: string | null;
  mention_count: number;
  document_count: number;
}

export interface KnowledgeEdge {
  id: string;
  workspace_id: string;
  source_node_id: string;
  target_node_id: string;
  relation: string;
  weight: number;
  confidence: number | null;
  provenance_status: EdgeProvenanceStatus;
  evidence_count: number;
  document_count: number;
}

export interface KnowledgeGraphPayload {
  workspace_id: string;
  nodes: KnowledgeNode[];
  edges: KnowledgeEdge[];
  total_nodes: number;
  total_edges: number;
  verified_edge_count: number;
  legacy_edge_count: number;
  truncated: boolean;
  available_relations: string[];
  counts_by_type: Record<string, number>;
}

export interface NodeMention {
  id: string;
  node_id: string;
  document_id: string;
  document_title: string;
  chunk_id: string;
  chunk_index: number;
  page_or_slide_number: number | null;
  heading_path: string | null;
  excerpt: string;
  excerpt_type: GraphExcerptType;
  confidence: number;
  source_sha256: string | null;
}

export interface EdgeEvidence {
  id: string;
  edge_id: string;
  document_id: string;
  document_title: string;
  chunk_id: string;
  chunk_index: number;
  page_or_slide_number: number | null;
  heading_path: string | null;
  excerpt: string;
  excerpt_type: GraphExcerptType;
  confidence: number;
  source_sha256: string | null;
}

export interface GraphNodeDetailResponse {
  node: KnowledgeNode;
  connected_edges: KnowledgeEdge[];
  neighbors: KnowledgeNode[];
  edges_truncated: boolean;
  mentions: NodeMention[];
  mentions_total: number;
  mentions_limit: number;
  mentions_offset: number;
}

export interface GraphEdgeDetailResponse {
  edge: KnowledgeEdge;
  source_node: KnowledgeNode;
  target_node: KnowledgeNode;
  evidence: EdgeEvidence[];
  evidence_total: number;
  evidence_limit: number;
  evidence_offset: number;
}

export interface DocumentGraphStatusItem {
  document_id: string;
  title: string;
  processing_status: string;
  indexed_sha256: string | null;
  graph_status: DocumentGraphStatus;
  graph_indexed_sha256: string | null;
  graph_extracted_at: string | null;
  graph_last_error: string | null;
  is_stale: boolean;
  mention_count: number;
  edge_evidence_count: number;
}

export interface DocumentGraphStatusListResponse {
  workspace_id: string;
  documents: DocumentGraphStatusItem[];
}

export interface GraphExtractResponse {
  workspace_id: string;
  document_id: string;
  status: DocumentGraphStatus;
  skipped: boolean;
  model: string | null;
  source_sha256: string | null;
  node_count: number;
  edge_count: number;
  mention_count: number;
  evidence_count: number;
  warnings: string[];
}

export interface GeminiStatusResponse {
  configured: boolean;
  default_model: string;
  default_model_status: 'configured_unverified' | 'unconfigured';
  complex_model: string;
  complex_model_status: 'configured_unverified' | 'unconfigured';
  complex_model_policy: 'explicit_opt_in';
  embedding_model: string;
  embedding_dimensions: number;
  store_default: boolean;
  sdk_version: string | null;
  sdk_recommended_baseline: string;
  sdk_meets_baseline: boolean;
  sdk_supports_interactions: boolean;
  probe_cooldown_seconds: number;
  probe_rate_limit_scope: 'per_process';
  checked_at: string;
}

export interface GeminiProbeRequest {
  include_complex_model?: boolean;
  include_embedding?: boolean;
}

export interface GeminiProbeTargetResult {
  target: 'default_generation' | 'complex_generation' | 'embedding';
  model: string;
  status: 'verified' | 'failed' | 'skipped';
  latency_ms: number | null;
  verified_dimensions: number | null;
  error_code: string | null;
  http_status: number | null;
  message: string | null;
}

export interface GeminiProbeResponse {
  workspace_id: string;
  probe_rate_limit_scope: 'per_process';
  cooldown_seconds: number;
  probed_at: string;
  results: GeminiProbeTargetResult[];
}

export type QuizDifficulty = 'easy' | 'medium' | 'hard';
export type ComparisonGapKind = 'missing' | 'conflicting';

export interface StudyCitation {
  source_ref: string;
  chunk_id: string;
  document_id: string;
  document_title: string;
  page_or_slide_number: number | null;
  heading_path: string | null;
  excerpt: string;
  excerpt_type: 'verbatim_quote' | 'server_excerpt';
}

export interface DocumentCoverage {
  document_id: string;
  document_title: string;
  included_chunks: number;
  total_chunks: number;
  truncated: boolean;
}

export interface DocumentSummaryResponse {
  workspace_id: string;
  document_id: string;
  document_title: string;
  model: string;
  summary: string;
  key_points: string[];
  takeaways: string[];
  insufficient_evidence: boolean;
  coverage: DocumentCoverage;
  citations: StudyCitation[];
}

export interface QuizQuestion {
  question: string;
  options: string[];
  correct_index: number;
  explanation: string;
  source_citation: StudyCitation;
}

export interface QuizGenerationResponse {
  workspace_id: string;
  document_id: string;
  document_title: string;
  model: string;
  difficulty: QuizDifficulty;
  requested_count: number;
  returned_count: number;
  insufficient_evidence: boolean;
  notice: string | null;
  coverage: DocumentCoverage;
  questions: QuizQuestion[];
}

export interface ComparisonSimilarityItem {
  point: string;
  citations: StudyCitation[];
}

export interface ComparisonDocumentFinding {
  document_id: string;
  document_title: string;
  detail: string;
  citations: StudyCitation[];
}

export interface ComparisonDifferenceItem {
  aspect: string;
  findings: ComparisonDocumentFinding[];
}

export interface ComparisonGapItem {
  topic: string;
  kind: ComparisonGapKind;
  detail: string;
  affected_document_ids: string[];
  citations: StudyCitation[];
}

export interface DocumentComparisonResponse {
  workspace_id: string;
  model: string;
  overview: string;
  insufficient_evidence: boolean;
  similarities: ComparisonSimilarityItem[];
  differences: ComparisonDifferenceItem[];
  missing_or_conflicting: ComparisonGapItem[];
  coverage: DocumentCoverage[];
  citations: StudyCitation[];
}


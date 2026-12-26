import axios from 'axios';
import { AI_REQUEST_TIMEOUT_MS, apiClient, normalizeApiError } from './api';
import type {
  ApiError,
  ChatMode,
  ChatTurnResponse,
  Collection,
  Conversation,
  ConversationDetailResponse,
  DocumentComparisonResponse,
  DocumentDownloadUrlResponse,
  DocumentRecord,
  DocumentStatusResponse,
  DocumentSummaryResponse,
  DocumentUploadStatus,
  DocumentUploadUrlResponse,
  DocumentGraphStatusListResponse,
  GeminiProbeRequest,
  GeminiProbeResponse,
  GeminiStatusResponse,
  GraphEdgeDetailResponse,
  GraphExtractResponse,
  GraphNodeDetailResponse,
  KnowledgeGraphPayload,
  ProcessingStatus,
  QuizDifficulty,
  QuizGenerationResponse,
  RetrievalSearchResponse,
  StaleCleanupResponse,
  SupportedFormat,
  Tag,
  UserProfile,
  Workspace,
  WorkspaceMember,
  WorkspaceRole,
  WorkspaceType,
} from '../types/api';
import {
  buildGraphQueryString,
  type GraphFilterOptions,
} from './graphHelpers';
import {
  buildKeywordSearchParams,
  type KeywordSearchParams,
  type SearchRequestPayload,
} from './searchHelpers';

export type { GraphFilterOptions, KeywordSearchParams, SearchRequestPayload };

export type ApiResult<T> =
  | { ok: true; data: T }
  | { ok: false; error: ApiError };

async function request<T>(fn: () => Promise<{ data: T }>): Promise<ApiResult<T>> {
  try {
    const response = await fn();
    return { ok: true, data: response.data };
  } catch (err) {
    return { ok: false, error: normalizeApiError(err) };
  }
}

export const usersApi = {
  getMe: () => request<UserProfile>(() => apiClient.get('/users/me')),
  updateMe: (payload: { full_name?: string }) =>
    request<UserProfile>(() => apiClient.patch('/users/me', payload)),
};

export interface InvitationCreated {
  id: string;
  workspace_id: string;
  email: string;
  role: WorkspaceRole;
  expires_at: string;
  invitation_token: string;
  message: string;
}

export interface InvitationAccepted {
  workspace_id: string;
  role: WorkspaceRole;
  message: string;
}

export const workspacesApi = {
  list: () => request<Workspace[]>(() => apiClient.get('/workspaces')),
  get: (workspaceId: string) =>
    request<Workspace>(() => apiClient.get(`/workspaces/${workspaceId}`)),
  create: (payload: { name: string; description?: string; type: WorkspaceType }) =>
    request<Workspace>(() => apiClient.post('/workspaces', payload)),
  update: (workspaceId: string, payload: { name?: string; description?: string }) =>
    request<Workspace>(() => apiClient.patch(`/workspaces/${workspaceId}`, payload)),
  remove: (workspaceId: string) =>
    request<void>(() => apiClient.delete(`/workspaces/${workspaceId}`)),
  listMembers: (workspaceId: string) =>
    request<WorkspaceMember[]>(() => apiClient.get(`/workspaces/${workspaceId}/members`)),
  invite: (
    workspaceId: string,
    payload: { email: string; role: Exclude<WorkspaceRole, 'owner'>; expires_in_hours?: number },
  ) =>
    request<InvitationCreated>(() => apiClient.post(`/workspaces/${workspaceId}/invite`, payload)),
  updateMemberRole: (workspaceId: string, userId: string, role: WorkspaceRole) =>
    request<WorkspaceMember>(() =>
      apiClient.patch(`/workspaces/${workspaceId}/members/${userId}`, { role }),
    ),
  removeMember: (workspaceId: string, userId: string) =>
    request<void>(() => apiClient.delete(`/workspaces/${workspaceId}/members/${userId}`)),
};

export const invitationsApi = {
  accept: (token: string) =>
    request<InvitationAccepted>(() => apiClient.post('/invitations/accept', { token })),
};

export const collectionsApi = {
  list: (workspaceId: string, params?: { limit?: number; offset?: number }) =>
    request<Collection[]>(() =>
      apiClient.get(`/workspaces/${workspaceId}/collections`, { params }),
    ),
  get: (workspaceId: string, collectionId: string) =>
    request<Collection>(() =>
      apiClient.get(`/workspaces/${workspaceId}/collections/${collectionId}`),
    ),
  create: (workspaceId: string, payload: { name: string; description?: string }) =>
    request<Collection>(() =>
      apiClient.post(`/workspaces/${workspaceId}/collections`, payload),
    ),
  update: (
    workspaceId: string,
    collectionId: string,
    payload: { name?: string; description?: string | null },
  ) =>
    request<Collection>(() =>
      apiClient.patch(`/workspaces/${workspaceId}/collections/${collectionId}`, payload),
    ),
  remove: (workspaceId: string, collectionId: string) =>
    request<void>(() =>
      apiClient.delete(`/workspaces/${workspaceId}/collections/${collectionId}`),
    ),
};

export const tagsApi = {
  list: (workspaceId: string, params?: { limit?: number; offset?: number }) =>
    request<Tag[]>(() => apiClient.get(`/workspaces/${workspaceId}/tags`, { params })),
};

export interface ListDocumentsParams {
  collection_id?: string;
  format?: SupportedFormat;
  upload_status?: DocumentUploadStatus;
  processing_status?: ProcessingStatus;
  q?: string;
  sort?: 'recent' | 'title' | 'size';
  limit?: number;
  offset?: number;
}

export interface RequestUploadUrlPayload {
  filename: string;
  content_type: string;
  size_bytes: number;
  title?: string;
  collection_id?: string;
}

export async function uploadToPresignedUrl(
  uploadUrl: string,
  file: File,
  requiredHeaders: Record<string, string>,
  onProgress?: (percent: number) => void,
): Promise<ApiResult<void>> {
  try {
    // Use bare axios so the Clerk Authorization header is NOT sent to Cloudflare R2.
    await axios.put(uploadUrl, file, {
      headers: requiredHeaders,
      onUploadProgress: (event) => {
        if (!onProgress) return;
        const total = event.total || file.size;
        if (total > 0) {
          onProgress(Math.min(100, Math.round((event.loaded / total) * 100)));
        }
      },
    });
    return { ok: true, data: undefined };
  } catch {
    return {
      ok: false,
      error: {
        status: 0,
        code: 'R2_UPLOAD_FAILED',
        message:
          'Direct upload to Cloudflare R2 failed. Check bucket CORS settings or retry the upload.',
      },
    };
  }
}

export const documentsApi = {
  createUploadUrl: (workspaceId: string, payload: RequestUploadUrlPayload) =>
    request<DocumentUploadUrlResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/documents/upload-url`, payload),
    ),
  confirmUpload: (workspaceId: string, documentId: string) =>
    request<DocumentRecord>(() =>
      apiClient.post(`/workspaces/${workspaceId}/documents/${documentId}/confirm`),
    ),
  list: (workspaceId: string, params?: ListDocumentsParams) =>
    request<DocumentRecord[]>(() =>
      apiClient.get(`/workspaces/${workspaceId}/documents`, { params }),
    ),
  get: (workspaceId: string, documentId: string) =>
    request<DocumentRecord>(() =>
      apiClient.get(`/workspaces/${workspaceId}/documents/${documentId}`),
    ),
  getDownloadUrl: (workspaceId: string, documentId: string) =>
    request<DocumentDownloadUrlResponse>(() =>
      apiClient.get(`/workspaces/${workspaceId}/documents/${documentId}/download-url`),
    ),
  update: (
    workspaceId: string,
    documentId: string,
    payload: { title?: string; collection_id?: string | null },
  ) =>
    request<DocumentRecord>(() =>
      apiClient.patch(`/workspaces/${workspaceId}/documents/${documentId}`, payload),
    ),
  retryUpload: (workspaceId: string, documentId: string) =>
    request<DocumentUploadUrlResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/documents/${documentId}/retry-upload`),
    ),
  getStatus: (workspaceId: string, documentId: string) =>
    request<DocumentStatusResponse>(() =>
      apiClient.get(`/workspaces/${workspaceId}/documents/${documentId}/status`),
    ),
  retryIngestion: (workspaceId: string, documentId: string) =>
    request<DocumentStatusResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/documents/${documentId}/retry`),
    ),
  remove: (workspaceId: string, documentId: string) =>
    request<void>(() => apiClient.delete(`/workspaces/${workspaceId}/documents/${documentId}`)),
  cleanupStale: (workspaceId: string) =>
    request<StaleCleanupResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/documents/cleanup-stale`),
    ),
};

export interface SendChatPayload {
  mode: ChatMode;
  message: string;
  conversation_id?: string;
  scope_document_id?: string;
  scope_collection_id?: string;
}

export const chatApi = {
  send: (workspaceId: string, payload: SendChatPayload) =>
    request<ChatTurnResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/chat`, payload, {
        timeout: AI_REQUEST_TIMEOUT_MS,
      }),
    ),
  listHistory: (
    workspaceId: string,
    params?: { mode?: ChatMode; limit?: number; offset?: number },
  ) =>
    request<Conversation[]>(() =>
      apiClient.get(`/workspaces/${workspaceId}/chat/history`, { params }),
    ),
  getConversation: (workspaceId: string, conversationId: string) =>
    request<ConversationDetailResponse>(() =>
      apiClient.get(`/workspaces/${workspaceId}/chat/${conversationId}`),
    ),
  remove: (workspaceId: string, conversationId: string) =>
    request<void>(() =>
      apiClient.delete(`/workspaces/${workspaceId}/chat/${conversationId}`),
    ),
};

export const aiToolsApi = {
  summarize: (
    workspaceId: string,
    documentId: string,
    payload?: { focus?: string },
  ) =>
    request<DocumentSummaryResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/ai/summarize/${documentId}`, payload ?? {}, {
        timeout: AI_REQUEST_TIMEOUT_MS,
      }),
    ),
  generateQuiz: (
    workspaceId: string,
    documentId: string,
    payload: { question_count?: number; difficulty?: QuizDifficulty; focus?: string } = {},
  ) =>
    request<QuizGenerationResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/ai/generate-quiz/${documentId}`, payload, {
        timeout: AI_REQUEST_TIMEOUT_MS,
      }),
    ),
  compare: (
    workspaceId: string,
    payload: { document_ids: string[]; prompt: string; use_complex_model?: boolean },
  ) =>
    request<DocumentComparisonResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/ai/compare`, payload, {
        timeout: AI_REQUEST_TIMEOUT_MS,
      }),
    ),
};

export const searchApi = {
  semantic: (workspaceId: string, payload: SearchRequestPayload) =>
    request<RetrievalSearchResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/search/semantic`, payload),
    ),
  hybrid: (workspaceId: string, payload: SearchRequestPayload) =>
    request<RetrievalSearchResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/search/hybrid`, payload),
    ),
  keyword: (workspaceId: string, params: KeywordSearchParams) =>
    request<RetrievalSearchResponse>(() =>
      apiClient.get(`/workspaces/${workspaceId}/search/keyword`, {
        params: buildKeywordSearchParams(params),
      }),
    ),
};

export const knowledgeGraphApi = {
  getGraph: (workspaceId: string, options?: GraphFilterOptions) =>
    request<KnowledgeGraphPayload>(() => {
      const qs = buildGraphQueryString(options);
      return apiClient.get(`/workspaces/${workspaceId}/knowledge-graph${qs}`);
    }),
  listDocuments: (workspaceId: string) =>
    request<DocumentGraphStatusListResponse>(() =>
      apiClient.get(`/workspaces/${workspaceId}/knowledge-graph/documents`),
    ),
  getNodeDetail: (
    workspaceId: string,
    nodeId: string,
    options?: { includeLegacy?: boolean; mentionsLimit?: number; mentionsOffset?: number },
  ) =>
    request<GraphNodeDetailResponse>(() => {
      const params = new URLSearchParams();
      if (options?.includeLegacy !== undefined) {
        params.set('include_legacy', String(options.includeLegacy));
      }
      if (options?.mentionsLimit !== undefined) {
        params.set('mentions_limit', String(options.mentionsLimit));
      }
      if (options?.mentionsOffset !== undefined) {
        params.set('mentions_offset', String(options.mentionsOffset));
      }
      const qs = params.toString();
      return apiClient.get(
        `/workspaces/${workspaceId}/knowledge-graph/nodes/${nodeId}${qs ? `?${qs}` : ''}`,
      );
    }),
  getEdgeDetail: (
    workspaceId: string,
    edgeId: string,
    options?: { evidenceLimit?: number; evidenceOffset?: number },
  ) =>
    request<GraphEdgeDetailResponse>(() => {
      const params = new URLSearchParams();
      if (options?.evidenceLimit !== undefined) {
        params.set('evidence_limit', String(options.evidenceLimit));
      }
      if (options?.evidenceOffset !== undefined) {
        params.set('evidence_offset', String(options.evidenceOffset));
      }
      const qs = params.toString();
      return apiClient.get(
        `/workspaces/${workspaceId}/knowledge-graph/edges/${edgeId}${qs ? `?${qs}` : ''}`,
      );
    }),
  extractDocument: (workspaceId: string, documentId: string, force = false) =>
    request<GraphExtractResponse>(() =>
      apiClient.post(
        `/workspaces/${workspaceId}/knowledge-graph/documents/${documentId}/extract`,
        { force },
        { timeout: AI_REQUEST_TIMEOUT_MS },
      ),
    ),
};

export const aiApi = {
  getStatus: () => request<GeminiStatusResponse>(() => apiClient.get('/ai/status')),
  probe: (workspaceId: string, payload: GeminiProbeRequest) =>
    request<GeminiProbeResponse>(() =>
      apiClient.post(`/workspaces/${workspaceId}/ai/probe`, payload, {
        timeout: AI_REQUEST_TIMEOUT_MS,
      }),
    ),
};

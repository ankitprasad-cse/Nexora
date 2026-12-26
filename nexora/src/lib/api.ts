import axios, { AxiosError, type AxiosInstance } from 'axios';
import { frontendEnv } from './env';
import type { ApiError, HealthResponse } from '../types/api';

type TokenProvider = () => Promise<string | null>;

let tokenProvider: TokenProvider | null = null;

/**
 * Registers the Clerk session token getter (wired in Phase 6 once Clerk is configured).
 */
export function setAuthTokenProvider(provider: TokenProvider | null): void {
  tokenProvider = provider;
}

export const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;
export const AI_REQUEST_TIMEOUT_MS = 65_000;

export const apiClient: AxiosInstance = axios.create({
  baseURL: frontendEnv.apiBaseUrl,
  timeout: DEFAULT_REQUEST_TIMEOUT_MS,
  headers: {
    Accept: 'application/json',
  },
});

apiClient.interceptors.request.use(async (config) => {
  if (tokenProvider) {
    const token = await tokenProvider();
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
  }
  return config;
});

interface FastApiErrorBody {
  detail?: string | { message?: string; code?: string };
  message?: string;
  code?: string;
  request_id?: string;
}

function parseRetryAfterHeader(headers: unknown): number | undefined {
  if (!headers || typeof headers !== 'object') return undefined;
  const record = headers as Record<string, unknown>;
  const raw = record['retry-after'] ?? record['Retry-After'];
  if (typeof raw !== 'string' && typeof raw !== 'number') return undefined;
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed <= 0) return undefined;
  return Math.ceil(parsed);
}

export function normalizeApiError(error: unknown): ApiError {
  if (axios.isAxiosError(error)) {
    const axiosErr = error as AxiosError<FastApiErrorBody>;
    const status = axiosErr.response?.status ?? 0;
    const data = axiosErr.response?.data;

    if (status === 0) {
      const isTimeout = axiosErr.code === 'ECONNABORTED';
      return {
        status: 0,
        code: isTimeout ? 'REQUEST_TIMEOUT' : 'BACKEND_UNREACHABLE',
        message: isTimeout
          ? 'The request timed out before the server responded. Please retry.'
          : `Cannot reach the Nexora API server at ${frontendEnv.apiBaseUrl}. Verify the backend is running and reachable.`,
      };
    }

    const detail = data?.detail;
    const retryAfterSeconds =
      status === 429 ? parseRetryAfterHeader(axiosErr.response?.headers) : undefined;
    const baseMessage =
      typeof detail === 'string'
        ? detail
        : detail?.message || data?.message || axiosErr.message || 'Request failed.';
    const message =
      status === 429 && retryAfterSeconds && !baseMessage.toLowerCase().includes('second')
        ? `${baseMessage} Try again in ${retryAfterSeconds}s.`
        : baseMessage;

    const code =
      (typeof detail === 'object' ? detail?.code : undefined) ||
      data?.code ||
      `HTTP_${status}`;

    return {
      status,
      code,
      message,
      requestId: data?.request_id,
      ...(retryAfterSeconds !== undefined ? { retryAfterSeconds } : {}),
    };
  }

  return {
    status: 0,
    code: 'UNKNOWN_ERROR',
    message: error instanceof Error ? error.message : 'An unexpected error occurred.',
  };
}

/**
 * Performs a real HTTP check against the configured FastAPI /api/v1/health endpoint.
 * Never returns simulated or mock health responses.
 */
export async function checkBackendHealth(): Promise<{
  connected: boolean;
  data?: HealthResponse;
  error?: ApiError;
}> {
  try {
    const response = await apiClient.get<HealthResponse>('/health', { timeout: 5_000 });
    return { connected: true, data: response.data };
  } catch (err) {
    return { connected: false, error: normalizeApiError(err) };
  }
}

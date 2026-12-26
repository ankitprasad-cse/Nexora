export interface FrontendEnv {
  apiBaseUrl: string;
  clerkPublishableKey: string;
  maxUploadMb: number;
  isClerkConfigured: boolean;
  isApiBaseConfigured: boolean;
}

const rawApiBase = (import.meta.env.VITE_API_BASE_URL ?? '').trim().replace(/\/+$/, '');
const rawClerkKey = (import.meta.env.VITE_CLERK_PUBLISHABLE_KEY ?? '').trim();
const parsedUploadMb = Number(import.meta.env.VITE_MAX_UPLOAD_MB ?? 25);

const PLACEHOLDER_CLERK_PREFIX = 'pk_test_replace_with';

export const frontendEnv: FrontendEnv = {
  apiBaseUrl: rawApiBase || 'http://localhost:8000/api/v1',
  clerkPublishableKey: rawClerkKey,
  maxUploadMb: Number.isFinite(parsedUploadMb) && parsedUploadMb > 0 ? parsedUploadMb : 25,
  isClerkConfigured:
    rawClerkKey.startsWith('pk_') && !rawClerkKey.startsWith(PLACEHOLDER_CLERK_PREFIX),
  isApiBaseConfigured: rawApiBase.length > 0,
};

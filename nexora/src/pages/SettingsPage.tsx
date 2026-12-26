import { useEffect, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { Moon, RefreshCw, Sun } from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { useApp } from '../contexts/AppContext';
import { useTheme } from '../contexts/ThemeContext';
import { frontendEnv } from '../lib/env';
import { aiApi, usersApi, workspacesApi } from '../lib/services';
import type {
  GeminiProbeResponse,
  GeminiStatusResponse,
  UserProfile,
  Workspace,
} from '../types/api';

type SettingsTab = 'profile' | 'preferences' | 'privacy' | 'workspaces' | 'security';

const TABS: Array<{ id: SettingsTab; label: string }> = [
  { id: 'profile', label: 'Profile' },
  { id: 'preferences', label: 'Preferences' },
  { id: 'privacy', label: 'Privacy' },
  { id: 'workspaces', label: 'Workspaces' },
  { id: 'security', label: 'Security' },
];

export function SettingsPage() {
  const [activeTab, setActiveTab] = useState<SettingsTab>('preferences');
  const { theme, setTheme } = useTheme();
  const { backendStatus, refreshBackendStatus } = useApp();
  const clerkSession = useClerkSession();

  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [profileLoading, setProfileLoading] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [fullNameDraft, setFullNameDraft] = useState('');
  const [profileNotice, setProfileNotice] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const [aiStatus, setAiStatus] = useState<GeminiStatusResponse | null>(null);
  const [aiLoading, setAiLoading] = useState(false);
  const [aiError, setAiError] = useState<string | null>(null);
  const [ownedWorkspaces, setOwnedWorkspaces] = useState<Workspace[]>([]);
  const [probeWorkspaceId, setProbeWorkspaceId] = useState('');
  const [probeEmbedding, setProbeEmbedding] = useState(true);
  const [probeComplexModel, setProbeComplexModel] = useState(false);
  const [probing, setProbing] = useState(false);
  const [probeError, setProbeError] = useState<string | null>(null);
  const [probeResult, setProbeResult] = useState<GeminiProbeResponse | null>(null);

  const canQueryAccount =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  useEffect(() => {
    if (activeTab !== 'profile' || !canQueryAccount) return;
    let cancelled = false;
    setProfileLoading(true);
    setProfileError(null);
    void usersApi.getMe().then((result) => {
      if (cancelled) return;
      setProfileLoading(false);
      if (result.ok) {
        setProfile(result.data);
        setFullNameDraft(result.data.full_name ?? '');
      } else {
        setProfileError(result.error.message);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeTab, canQueryAccount]);

  useEffect(() => {
    if (activeTab !== 'security' || !canQueryAccount) return;
    let cancelled = false;
    setAiLoading(true);
    setAiError(null);
    void Promise.all([aiApi.getStatus(), workspacesApi.list()]).then(([statusRes, wsRes]) => {
      if (cancelled) return;
      setAiLoading(false);
      if (statusRes.ok) {
        setAiStatus(statusRes.data);
      } else {
        setAiError(
          statusRes.error.requestId
            ? `${statusRes.error.message} (request_id: ${statusRes.error.requestId})`
            : statusRes.error.message,
        );
      }
      if (wsRes.ok) {
        const owners = wsRes.data.filter((ws) => ws.role === 'owner');
        setOwnedWorkspaces(owners);
        setProbeWorkspaceId((prev) =>
          prev && owners.some((ws) => ws.id === prev) ? prev : (owners[0]?.id ?? ''),
        );
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeTab, canQueryAccount]);

  async function handleRunAiProbe() {
    if (!probeWorkspaceId) return;
    setProbing(true);
    setProbeError(null);
    setProbeResult(null);
    const result = await aiApi.probe(probeWorkspaceId, {
      include_embedding: probeEmbedding,
      include_complex_model: probeComplexModel,
    });
    setProbing(false);
    if (!result.ok) {
      setProbeError(
        result.error.requestId
          ? `${result.error.code}: ${result.error.message} (request_id: ${result.error.requestId})`
          : `${result.error.code}: ${result.error.message}`,
      );
      return;
    }
    setProbeResult(result.data);
  }

  async function handleRefreshAiStatus() {
    if (!canQueryAccount) return;
    setAiLoading(true);
    setAiError(null);
    const res = await aiApi.getStatus();
    setAiLoading(false);
    if (res.ok) {
      setAiStatus(res.data);
    } else {
      setAiError(
        res.error.requestId
          ? `${res.error.message} (request_id: ${res.error.requestId})`
          : res.error.message,
      );
    }
  }

  async function handleSaveProfile(event: FormEvent) {
    event.preventDefault();
    setProfileNotice(null);
    setProfileError(null);
    if (!fullNameDraft.trim()) {
      setProfileError('Display name cannot be blank.');
      return;
    }
    setSaving(true);
    const result = await usersApi.updateMe({ full_name: fullNameDraft.trim() });
    setSaving(false);
    if (!result.ok) {
      setProfileError(result.error.message);
      return;
    }
    setProfile(result.data);
    setProfileNotice('Profile saved to PostgreSQL.');
  }

  return (
    <AppShell title="Settings" section="Account">
      <div className="space-y-6">
        <div
          className="flex flex-wrap items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-1"
          role="tablist"
          aria-label="Settings sections"
        >
          {TABS.map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={activeTab === tab.id}
              onClick={() => setActiveTab(tab.id)}
              className={`min-h-[34px] rounded-md px-3.5 py-1.5 text-xs font-medium transition-colors whitespace-nowrap shrink-0 ${
                activeTab === tab.id
                  ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                  : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <section className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-6 space-y-6">
          {activeTab === 'profile' ? (
            <div className="space-y-4">
              <div className="space-y-1">
                <h2 className="text-base font-semibold text-[var(--nx-text)]">Profile management</h2>
                <p className="text-sm text-[var(--nx-text-subtle)]">
                  Verified Clerk identities sync into Nexora&apos;s PostgreSQL{' '}
                  <span className="font-mono">users</span> table on first API call and via Svix
                  webhooks.
                </p>
              </div>

              {!clerkSession.isConfigured ? (
                <p className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4 text-xs text-[var(--nx-text-muted)]">
                  Clerk is not configured in this environment. Set{' '}
                  <span className="font-mono">VITE_CLERK_PUBLISHABLE_KEY</span> in{' '}
                  <span className="font-mono">.env.local</span> and{' '}
                  <span className="font-mono">CLERK_SECRET_KEY</span> in{' '}
                  <span className="font-mono">backend/.env</span>.
                </p>
              ) : !clerkSession.isSignedIn ? (
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4 text-xs text-[var(--nx-text-muted)]">
                  <span>Sign in with Clerk to load and update your synced Nexora profile.</span>
                  <Link
                    to="/login"
                    className="inline-flex min-h-[34px] items-center rounded-lg bg-[var(--nx-accent)] px-3.5 py-1.5 font-medium text-white hover:bg-[var(--nx-accent-hover)]"
                  >
                    Sign in
                  </Link>
                </div>
              ) : !canQueryAccount ? (
                <p className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4 text-xs text-[var(--nx-text-muted)]">
                  Signed in as <span className="font-medium text-[var(--nx-text)]">{clerkSession.email}</span>.
                  Connect FastAPI and Neon PostgreSQL to view and edit the synced database profile.
                </p>
              ) : profileLoading ? (
                <p className="text-xs text-[var(--nx-text-subtle)]">Loading profile from FastAPI...</p>
              ) : (
                <form onSubmit={(e) => void handleSaveProfile(e)} className="max-w-md space-y-4">
                  <div className="space-y-1">
                    <span className="block text-xs font-medium text-[var(--nx-text-muted)]">
                      Email (managed by Clerk)
                    </span>
                    <p className="font-mono text-xs text-[var(--nx-text)]">
                      {profile?.email ?? clerkSession.email ?? '—'}
                    </p>
                  </div>
                  <div className="space-y-1.5">
                    <label
                      htmlFor="profile-fullname"
                      className="block text-xs font-medium text-[var(--nx-text-muted)]"
                    >
                      Display name
                    </label>
                    <input
                      id="profile-fullname"
                      type="text"
                      value={fullNameDraft}
                      onChange={(e) => setFullNameDraft(e.target.value)}
                      className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                    />
                  </div>
                  {profileError ? (
                    <p className="text-xs text-[var(--nx-danger)]" role="alert">
                      {profileError}
                    </p>
                  ) : null}
                  {profileNotice ? (
                    <p className="text-xs text-[var(--nx-success)]" role="status">
                      {profileNotice}
                    </p>
                  ) : null}
                  <button
                    type="submit"
                    disabled={saving}
                    className="inline-flex min-h-[38px] items-center rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
                  >
                    {saving ? 'Saving...' : 'Save profile'}
                  </button>
                </form>
              )}
            </div>
          ) : null}

          {activeTab === 'preferences' ? (
            <div className="space-y-5">
              <div className="space-y-1">
                <h2 className="text-base font-semibold text-[var(--nx-text)]">Appearance</h2>
                <p className="text-sm text-[var(--nx-text-subtle)]">
                  Preference is saved locally in your browser via localStorage.
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-3">
                <button
                  type="button"
                  onClick={() => setTheme('dark')}
                  className={`inline-flex min-h-[42px] items-center gap-2 rounded-lg border px-4 py-2 text-sm font-medium transition-colors ${
                    theme === 'dark'
                      ? 'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                      : 'border-[var(--nx-border)] text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)]'
                  }`}
                >
                  <Moon className="h-4 w-4" />
                  Dark mode
                </button>
                <button
                  type="button"
                  onClick={() => setTheme('light')}
                  className={`inline-flex min-h-[42px] items-center gap-2 rounded-lg border px-4 py-2 text-sm font-medium transition-colors ${
                    theme === 'light'
                      ? 'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                      : 'border-[var(--nx-border)] text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)]'
                  }`}
                >
                  <Sun className="h-4 w-4" />
                  Light mode
                </button>
              </div>
            </div>
          ) : null}

          {activeTab === 'privacy' ? (
            <div className="space-y-3">
              <h2 className="text-base font-semibold text-[var(--nx-text)]">Privacy controls</h2>
              <ul className="space-y-2 text-sm leading-relaxed text-[var(--nx-text-muted)]">
                <li>Private workspaces are strictly isolated to their verified owner.</li>
                <li>General AI Chat never queries or injects private document chunks.</li>
                <li>Original files stay inside a private Cloudflare R2 bucket behind presigned URLs.</li>
                <li>Gemini API calls execute server-side only inside Python FastAPI.</li>
                <li>Invitation tokens are stored strictly as SHA-256 hashes in PostgreSQL.</li>
              </ul>
            </div>
          ) : null}

          {activeTab === 'workspaces' ? (
            <div className="space-y-3">
              <h2 className="text-base font-semibold text-[var(--nx-text)]">Workspace management</h2>
              <p className="text-sm text-[var(--nx-text-muted)]">
                Create private or shared workspaces, invite collaborators, accept invitations, and
                inspect the RBAC matrix from the Workspaces page.
              </p>
              <Link
                to="/workspaces"
                className="inline-flex min-h-[38px] items-center rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
              >
                Open Workspaces
              </Link>
            </div>
          ) : null}

          {activeTab === 'security' ? (
            <div className="space-y-5">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="space-y-1">
                  <h2 className="text-base font-semibold text-[var(--nx-text)]">
                    Security & runtime status
                  </h2>
                  <p className="text-xs text-[var(--nx-text-subtle)]">
                    FastAPI base URL: <span className="font-mono">{frontendEnv.apiBaseUrl}</span>
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void refreshBackendStatus()}
                  disabled={backendStatus.loading}
                  className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3.5 py-1.5 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)] disabled:opacity-60 whitespace-nowrap shrink-0"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${backendStatus.loading ? 'animate-spin' : ''}`} />
                  Check health
                </button>
              </div>

              <div className="divide-y divide-[var(--nx-border)] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] text-xs">
                <div className="flex items-center justify-between px-4 py-3">
                  <span className="text-[var(--nx-text-muted)]">Clerk auth</span>
                  <span
                    className={
                      clerkSession.isConfigured
                        ? clerkSession.isSignedIn
                          ? 'font-medium text-[var(--nx-success)]'
                          : 'font-medium text-[var(--nx-text)]'
                        : 'font-medium text-[var(--nx-warning)]'
                    }
                  >
                    {clerkSession.isConfigured
                      ? clerkSession.isSignedIn
                        ? 'Signed in'
                        : 'Configured · signed out'
                      : 'Unconfigured'}
                  </span>
                </div>
                <div className="flex items-center justify-between px-4 py-3">
                  <span className="text-[var(--nx-text-muted)]">FastAPI connection</span>
                  <span
                    className={
                      backendStatus.connected && backendStatus.data?.database === 'connected'
                        ? 'font-medium text-[var(--nx-success)]'
                        : 'font-medium text-[var(--nx-warning)]'
                    }
                  >
                    {backendStatus.connected
                      ? backendStatus.data?.database === 'connected'
                        ? 'Connected (API & DB)'
                        : `API running · DB ${backendStatus.data?.database ?? 'unconfigured'}`
                      : 'Disconnected'}
                  </span>
                </div>
                <div className="flex items-center justify-between px-4 py-3">
                  <span className="text-[var(--nx-text-muted)]">Max upload size</span>
                  <span className="font-mono tabular-nums text-[var(--nx-text)]">
                    {frontendEnv.maxUploadMb} MB
                  </span>
                </div>
                <div className="flex items-center justify-between gap-4 px-4 py-3">
                  <span className="text-[var(--nx-text-muted)]">Ingestion recovery</span>
                  <span className="text-right text-[var(--nx-text-subtle)]">
                    Post-commit BackgroundTasks + PostgreSQL SKIP LOCKED recovery sweeper
                  </span>
                </div>
              </div>

              <div className="space-y-4 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4">
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                  <div className="space-y-0.5">
                    <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                      Gemini AI integration
                    </h3>
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      Server-side Interactions API and 1,536-dim embeddings. Keys live exclusively in
                      backend/.env.
                    </p>
                  </div>
                  {canQueryAccount ? (
                    <button
                      type="button"
                      onClick={() => void handleRefreshAiStatus()}
                      disabled={aiLoading}
                      className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3 py-1 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)] disabled:opacity-60 whitespace-nowrap shrink-0"
                    >
                      <RefreshCw className={`h-3 w-3 ${aiLoading ? 'animate-spin' : ''}`} />
                      Refresh status
                    </button>
                  ) : null}
                </div>

                {!canQueryAccount ? (
                  <p className="text-xs text-[var(--nx-text-muted)]">
                    Sign in with Clerk and connect FastAPI + Neon PostgreSQL to view authenticated
                    Gemini model posture and run OWNER-gated connectivity probes.
                  </p>
                ) : aiLoading && !aiStatus ? (
                  <p className="text-xs text-[var(--nx-text-subtle)]">Loading AI status...</p>
                ) : aiError ? (
                  <p className="text-xs text-[var(--nx-danger)]" role="alert">
                    {aiError}
                  </p>
                ) : aiStatus ? (
                  <>
                    <div className="divide-y divide-[var(--nx-border)] rounded-md border border-[var(--nx-border)] bg-[var(--nx-surface)] text-xs">
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">API configuration</span>
                        <span
                          className={
                            aiStatus.configured
                              ? 'font-medium text-[var(--nx-success)]'
                              : 'font-medium text-[var(--nx-warning)]'
                          }
                        >
                          {aiStatus.configured ? 'Configured' : 'Unconfigured'}
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">Default model</span>
                        <span className="font-mono text-[var(--nx-text)]">
                          {aiStatus.default_model}{' '}
                          <span className="font-sans text-[var(--nx-text-subtle)]">
                            ({aiStatus.default_model_status === 'configured_unverified'
                              ? 'unverified until probed'
                              : 'unconfigured'})
                          </span>
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">Complex model (opt-in)</span>
                        <span className="font-mono text-[var(--nx-text)]">
                          {aiStatus.complex_model}{' '}
                          <span className="font-sans text-[var(--nx-warning)]">
                            ({aiStatus.complex_model_status === 'configured_unverified'
                              ? 'configured · unverified'
                              : 'unconfigured'})
                          </span>
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">Embedding model</span>
                        <span className="font-mono tabular-nums text-[var(--nx-text)]">
                          {aiStatus.embedding_model} · {aiStatus.embedding_dimensions} dims
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">google-genai SDK</span>
                        <span
                          className={
                            aiStatus.sdk_supports_interactions && aiStatus.sdk_meets_baseline
                              ? 'font-mono text-[var(--nx-success)]'
                              : 'font-mono text-[var(--nx-warning)]'
                          }
                        >
                          {aiStatus.sdk_version ?? 'not installed'} (baseline{' '}
                          {aiStatus.sdk_recommended_baseline})
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">Interaction storage</span>
                        <span className="font-mono text-[var(--nx-text)]">
                          store: {String(aiStatus.store_default)}
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                        <span className="text-[var(--nx-text-muted)]">Probe cooldown scope</span>
                        <span className="text-right text-[var(--nx-text-subtle)]">
                          {aiStatus.probe_cooldown_seconds}s · per-process only (not deployment-wide)
                        </span>
                      </div>
                    </div>

                    {ownedWorkspaces.length > 0 ? (
                      <div className="space-y-3 border-t border-[var(--nx-border)] pt-3">
                        <div className="flex flex-wrap items-end gap-3">
                          <label className="space-y-1 text-xs text-[var(--nx-text-muted)]">
                            <span className="block">Workspace (OWNER role)</span>
                            <select
                              value={probeWorkspaceId}
                              onChange={(e) => setProbeWorkspaceId(e.target.value)}
                              className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                            >
                              {ownedWorkspaces.map((ws) => (
                                <option key={ws.id} value={ws.id}>
                                  {ws.name}
                                </option>
                              ))}
                            </select>
                          </label>
                          <button
                            type="button"
                            onClick={() => void handleRunAiProbe()}
                            disabled={probing || !probeWorkspaceId}
                            className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg bg-[var(--nx-accent)] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
                          >
                            {probing ? 'Running probe...' : 'Run live probe'}
                          </button>
                        </div>

                        <div className="flex flex-wrap gap-4 text-xs text-[var(--nx-text-muted)]">
                          <label className="inline-flex items-center gap-2">
                            <input
                              type="checkbox"
                              checked={probeEmbedding}
                              onChange={(e) => setProbeEmbedding(e.target.checked)}
                              className="accent-[var(--nx-accent)]"
                            />
                            Include {aiStatus.embedding_model} query check
                          </label>
                          <label className="inline-flex items-center gap-2">
                            <input
                              type="checkbox"
                              checked={probeComplexModel}
                              onChange={(e) => setProbeComplexModel(e.target.checked)}
                              className="accent-[var(--nx-accent)]"
                            />
                            Include explicit {aiStatus.complex_model} probe (paid/eligible tier)
                          </label>
                        </div>

                        {probeError ? (
                          <p className="text-xs text-[var(--nx-danger)]" role="alert">
                            {probeError}
                          </p>
                        ) : null}

                        {probeResult ? (
                          <div className="divide-y divide-[var(--nx-border)] rounded-md border border-[var(--nx-border)] bg-[var(--nx-surface)] text-xs">
                            {probeResult.results.map((item) => (
                              <div
                                key={item.target}
                                className="flex flex-col gap-1 px-3.5 py-2.5 sm:flex-row sm:items-center sm:justify-between"
                              >
                                <div className="space-y-0.5">
                                  <span className="font-mono text-[var(--nx-text)]">
                                    {item.model}
                                  </span>
                                  {item.message ? (
                                    <p className="text-[var(--nx-text-subtle)]">{item.message}</p>
                                  ) : null}
                                </div>
                                <div className="flex items-center gap-3 whitespace-nowrap">
                                  {item.verified_dimensions ? (
                                    <span className="font-mono tabular-nums text-[var(--nx-text-subtle)]">
                                      {item.verified_dimensions}d
                                    </span>
                                  ) : null}
                                  {item.latency_ms !== null ? (
                                    <span className="font-mono tabular-nums text-[var(--nx-text-subtle)]">
                                      {item.latency_ms} ms
                                    </span>
                                  ) : null}
                                  <span
                                    className={
                                      item.status === 'verified'
                                        ? 'font-medium text-[var(--nx-success)]'
                                        : item.status === 'failed'
                                          ? 'font-medium text-[var(--nx-danger)]'
                                          : 'font-medium text-[var(--nx-text-muted)]'
                                    }
                                  >
                                    {item.status === 'verified'
                                      ? 'Verified'
                                      : item.status === 'failed'
                                        ? `Failed${item.error_code ? ` · ${item.error_code}` : ''}${item.http_status ? ` (${item.http_status})` : ''}`
                                        : 'Skipped'}
                                  </span>
                                </div>
                              </div>
                            ))}
                          </div>
                        ) : null}
                      </div>
                    ) : (
                      <p className="text-xs text-[var(--nx-text-subtle)]">
                        Workspace OWNER role is required to trigger live Gemini connectivity probes.
                      </p>
                    )}
                  </>
                ) : null}
              </div>
            </div>
          ) : null}
        </section>
      </div>
    </AppShell>
  );
}

import { useCallback, useEffect, useMemo, useState, type ChangeEvent, type FormEvent } from 'react';
import {
  AlertTriangle,
  BookOpen,
  Download,
  Info,
  Pencil,
  RefreshCw,
  Search,
  Trash2,
  Upload,
} from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { ConnectionNotice } from '../components/ui/ConnectionNotice';
import { EmptyState } from '../components/ui/EmptyState';
import { Modal } from '../components/ui/Modal';
import { useApp } from '../contexts/AppContext';
import { frontendEnv } from '../lib/env';
import {
  documentsApi,
  uploadToPresignedUrl,
  usersApi,
  workspacesApi,
} from '../lib/services';
import type {
  DocumentRecord,
  SupportedFormat,
  Workspace,
} from '../types/api';

const FORMAT_TABS: Array<{ value: 'all' | SupportedFormat; label: string }> = [
  { value: 'all', label: 'All' },
  { value: 'pdf', label: 'PDF' },
  { value: 'docx', label: 'DOCX' },
  { value: 'pptx', label: 'PPTX' },
  { value: 'txt', label: 'TXT' },
  { value: 'md', label: 'Markdown' },
];

const EXTENSION_MIME_MAP: Record<string, string> = {
  '.pdf': 'application/pdf',
  '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  '.txt': 'text/plain',
  '.md': 'text/markdown',
};

const ACCEPTED_EXTENSIONS = Object.keys(EXTENSION_MIME_MAP);

type UploadStage = 'idle' | 'signing' | 'uploading' | 'verifying' | 'done' | 'failed';

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function getFileExtension(filename: string): string {
  const idx = filename.lastIndexOf('.');
  return idx >= 0 ? filename.slice(idx).toLowerCase() : '';
}

function resolveCanonicalMime(file: File): string {
  const ext = getFileExtension(file.name);
  return EXTENSION_MIME_MAP[ext] ?? (file.type || 'application/octet-stream');
}

function isJobActive(doc: DocumentRecord): boolean {
  if (!doc.storage_verified || doc.upload_status !== 'uploaded') return false;
  return (
    doc.processing_status === 'pending' ||
    doc.processing_status === 'extracting' ||
    doc.processing_status === 'embedding'
  );
}

function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

function documentStatusLabel(doc: DocumentRecord): string {
  if (doc.upload_status === 'awaiting_upload') return 'Awaiting upload';
  if (doc.upload_status === 'failed') return 'Upload failed';
  if (doc.processing_status === 'indexed') {
    return `Indexed · ${doc.chunk_count} chunk${doc.chunk_count === 1 ? '' : 's'}`;
  }
  if (doc.processing_status === 'extracting') return 'Extracting text…';
  if (doc.processing_status === 'embedding') return 'Generating embeddings…';
  if (doc.processing_status === 'failed') return 'Indexing failed';
  if (doc.latest_job?.next_retry_at) return 'Retry scheduled';
  return 'Queued for indexing';
}

function documentStatusTone(doc: DocumentRecord): string {
  if (doc.upload_status === 'failed' || doc.processing_status === 'failed') {
    return 'text-[var(--nx-danger)]';
  }
  if (doc.upload_status === 'uploaded' && doc.processing_status === 'indexed') {
    return 'text-[var(--nx-success)]';
  }
  if (isJobActive(doc)) return 'text-[var(--nx-accent)]';
  return 'text-[var(--nx-text-muted)]';
}

export function KnowledgePage() {
  const { backendStatus } = useApp();
  const clerkSession = useClerkSession();

  const canQueryApi =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  const [currentUserId, setCurrentUserId] = useState<string | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string>('');
  const [documents, setDocuments] = useState<DocumentRecord[]>([]);
  const [loadingDocs, setLoadingDocs] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);
  const [pageNotice, setPageNotice] = useState<string | null>(null);

  const [query, setQuery] = useState('');
  const [formatFilter, setFormatFilter] = useState<'all' | SupportedFormat>('all');
  const [sortBy, setSortBy] = useState<'recent' | 'title' | 'size'>('recent');

  // Upload / Retry modal state
  const [uploadOpen, setUploadOpen] = useState(false);
  const [retryDoc, setRetryDoc] = useState<DocumentRecord | null>(null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [docTitle, setDocTitle] = useState('');
  const [uploadStage, setUploadStage] = useState<UploadStage>('idle');
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadMessage, setUploadMessage] = useState<string | null>(null);

  // Rename modal state
  const [renameTarget, setRenameTarget] = useState<DocumentRecord | null>(null);
  const [renameTitle, setRenameTitle] = useState('');
  const [renameError, setRenameError] = useState<string | null>(null);
  const [renaming, setRenaming] = useState(false);

  // Delete modal state
  const [deleteTarget, setDeleteTarget] = useState<DocumentRecord | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);

  // Job details modal state
  const [statusTarget, setStatusTarget] = useState<DocumentRecord | null>(null);
  const [retryingIngestionId, setRetryingIngestionId] = useState<string | null>(null);

  const [cleaningStale, setCleaningStale] = useState(false);

  const activeWorkspace = useMemo(
    () => workspaces.find((ws) => ws.id === selectedWorkspaceId) ?? null,
    [workspaces, selectedWorkspaceId],
  );

  const canUpload = activeWorkspace ? activeWorkspace.role !== 'viewer' : false;
  const isOwner = activeWorkspace?.role === 'owner';

  const canDeleteDocument = useCallback(
    (doc: DocumentRecord) => {
      if (!activeWorkspace) return false;
      if (activeWorkspace.role === 'owner') return true;
      return (
        activeWorkspace.role === 'editor' &&
        currentUserId !== null &&
        doc.uploaded_by === currentUserId
      );
    },
    [activeWorkspace, currentUserId],
  );

  const loadContext = useCallback(async () => {
    if (!canQueryApi) return;
    setPageError(null);
    const [meRes, wsRes] = await Promise.all([usersApi.getMe(), workspacesApi.list()]);
    if (meRes.ok) {
      setCurrentUserId(meRes.data.id);
    }
    if (!wsRes.ok) {
      setPageError(wsRes.error.message);
      return;
    }
    setWorkspaces(wsRes.data);
    setSelectedWorkspaceId((prev) =>
      prev && wsRes.data.some((ws) => ws.id === prev) ? prev : (wsRes.data[0]?.id ?? ''),
    );
  }, [canQueryApi]);

  const loadDocuments = useCallback(async () => {
    if (!canQueryApi || !selectedWorkspaceId) {
      setDocuments([]);
      return;
    }
    setLoadingDocs(true);
    setPageError(null);
    const res = await documentsApi.list(selectedWorkspaceId, {
      format: formatFilter === 'all' ? undefined : formatFilter,
      q: query.trim() || undefined,
      sort: sortBy,
    });
    setLoadingDocs(false);
    if (!res.ok) {
      setPageError(res.error.message);
      return;
    }
    setDocuments(res.data);
  }, [canQueryApi, selectedWorkspaceId, formatFilter, query, sortBy]);

  useEffect(() => {
    void loadContext();
  }, [loadContext]);

  useEffect(() => {
    void loadDocuments();
  }, [loadDocuments]);

  // Poll every 3 seconds ONLY while at least one verified document is actively ingesting.
  const hasActiveJobs = useMemo(() => documents.some(isJobActive), [documents]);
  useEffect(() => {
    if (!canQueryApi || !selectedWorkspaceId || !hasActiveJobs) return;
    const timer = window.setInterval(() => {
      void loadDocuments();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [canQueryApi, selectedWorkspaceId, hasActiveJobs, loadDocuments]);

  function openNewUploadModal() {
    setRetryDoc(null);
    setSelectedFile(null);
    setDocTitle('');
    setUploadStage('idle');
    setUploadProgress(0);
    setUploadError(null);
    setUploadMessage(null);
    setUploadOpen(true);
  }

  function openRetryUploadModal(doc: DocumentRecord) {
    setRetryDoc(doc);
    setSelectedFile(null);
    setDocTitle(doc.title);
    setUploadStage('idle');
    setUploadProgress(0);
    setUploadError(null);
    setUploadMessage(null);
    setUploadOpen(true);
  }

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    setUploadError(null);
    setUploadMessage(null);
    setUploadStage('idle');
    setUploadProgress(0);

    const file = event.target.files?.[0] ?? null;
    if (!file) {
      setSelectedFile(null);
      return;
    }

    const ext = getFileExtension(file.name);
    if (!ACCEPTED_EXTENSIONS.includes(ext)) {
      setSelectedFile(null);
      setUploadError(
        'Unsupported file type. Allowed formats: PDF, DOCX, PPTX, TXT, and Markdown.',
      );
      return;
    }

    if (file.size <= 0) {
      setSelectedFile(null);
      setUploadError('File cannot be empty.');
      return;
    }

    const maxBytes = frontendEnv.maxUploadMb * 1024 * 1024;
    if (file.size > maxBytes) {
      setSelectedFile(null);
      setUploadError(`File exceeds the ${frontendEnv.maxUploadMb} MB limit.`);
      return;
    }

    if (retryDoc && ext !== `.${retryDoc.format}`) {
      setSelectedFile(null);
      setUploadError(
        `Please select a .${retryDoc.format.toUpperCase()} file matching "${retryDoc.title}".`,
      );
      return;
    }

    setSelectedFile(file);
    if (!retryDoc && !docTitle.trim()) {
      setDocTitle(file.name.replace(/\.[^.]+$/, ''));
    }
  }

  async function handleUploadSubmit(event: FormEvent) {
    event.preventDefault();
    setUploadError(null);
    setUploadMessage(null);

    if (!selectedFile) {
      setUploadError('Choose a PDF, DOCX, PPTX, TXT, or Markdown file first.');
      return;
    }
    if (!canQueryApi || !selectedWorkspaceId) {
      setUploadError(
        'Connect FastAPI, Neon PostgreSQL, Clerk, and Cloudflare R2 before uploading files.',
      );
      return;
    }

    setUploadStage('signing');
    setUploadProgress(0);

    const initResult = retryDoc
      ? await documentsApi.retryUpload(selectedWorkspaceId, retryDoc.id)
      : await documentsApi.createUploadUrl(selectedWorkspaceId, {
          filename: selectedFile.name,
          content_type: resolveCanonicalMime(selectedFile),
          size_bytes: selectedFile.size,
          title: docTitle.trim() || undefined,
        });

    if (!initResult.ok) {
      setUploadStage('failed');
      setUploadError(initResult.error.message);
      return;
    }

    const { document: pendingDoc, upload_url, required_headers } = initResult.data;

    setUploadStage('uploading');
    const putResult = await uploadToPresignedUrl(
      upload_url,
      selectedFile,
      required_headers,
      (percent) => setUploadProgress(percent),
    );
    if (!putResult.ok) {
      setUploadStage('failed');
      setUploadError(putResult.error.message);
      await loadDocuments();
      return;
    }

    setUploadProgress(100);
    setUploadStage('verifying');
    const confirmResult = await documentsApi.confirmUpload(selectedWorkspaceId, pendingDoc.id);
    if (!confirmResult.ok) {
      setUploadStage('failed');
      setUploadError(confirmResult.error.message);
      await loadDocuments();
      return;
    }

    setUploadStage('done');
    setUploadMessage(
      `Verified and stored "${confirmResult.data.title}" (${formatBytes(confirmResult.data.size_bytes)}). Indexing has been queued automatically.`,
    );
    setSelectedFile(null);
    setRetryDoc(null);
    setDocTitle('');
    await loadDocuments();
  }

  async function handleRetryIngestion(doc: DocumentRecord) {
    if (!selectedWorkspaceId) return;
    setPageError(null);
    setPageNotice(null);
    setRetryingIngestionId(doc.id);
    const res = await documentsApi.retryIngestion(selectedWorkspaceId, doc.id);
    setRetryingIngestionId(null);
    if (!res.ok) {
      setPageError(res.error.message);
      return;
    }
    setPageNotice(`Queued a fresh indexing job for "${doc.title}".`);
    setStatusTarget((prev) =>
      prev && prev.id === doc.id
        ? {
            ...prev,
            processing_status: res.data.processing_status,
            chunk_count: res.data.chunk_count,
            last_error: res.data.last_error,
            latest_job: res.data.latest_job,
          }
        : prev,
    );
    await loadDocuments();
  }

  async function handleDownload(doc: DocumentRecord) {
    if (!selectedWorkspaceId) return;
    setPageError(null);
    const res = await documentsApi.getDownloadUrl(selectedWorkspaceId, doc.id);
    if (!res.ok) {
      setPageError(res.error.message);
      return;
    }
    const anchor = document.createElement('a');
    anchor.href = res.data.download_url;
    anchor.download = res.data.filename;
    anchor.rel = 'noopener noreferrer';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  async function handleRenameSubmit(event: FormEvent) {
    event.preventDefault();
    if (!renameTarget || !selectedWorkspaceId) return;
    const trimmed = renameTitle.trim();
    if (!trimmed) {
      setRenameError('Document title cannot be blank.');
      return;
    }
    setRenaming(true);
    setRenameError(null);
    const res = await documentsApi.update(selectedWorkspaceId, renameTarget.id, {
      title: trimmed,
    });
    setRenaming(false);
    if (!res.ok) {
      setRenameError(res.error.message);
      return;
    }
    setRenameTarget(null);
    await loadDocuments();
  }

  async function handleConfirmDelete() {
    if (!deleteTarget || !selectedWorkspaceId) return;
    setDeleting(true);
    setDeleteError(null);
    const res = await documentsApi.remove(selectedWorkspaceId, deleteTarget.id);
    setDeleting(false);
    if (!res.ok) {
      setDeleteError(res.error.message);
      return;
    }
    setDeleteTarget(null);
    setPageNotice(`Deleted "${deleteTarget.title}".`);
    await loadDocuments();
  }

  async function handleCleanupStale() {
    if (!selectedWorkspaceId) return;
    setCleaningStale(true);
    setPageError(null);
    setPageNotice(null);
    const res = await documentsApi.cleanupStale(selectedWorkspaceId);
    setCleaningStale(false);
    if (!res.ok) {
      setPageError(res.error.message);
      return;
    }
    setPageNotice(
      res.data.deleted_count > 0
        ? `Removed ${res.data.deleted_count} expired upload record(s) and ${res.data.r2_objects_deleted} R2 object(s).`
        : 'No expired pending uploads found.',
    );
    await loadDocuments();
  }

  const busyUploading =
    uploadStage === 'signing' || uploadStage === 'uploading' || uploadStage === 'verifying';

  const stageLabel: Record<UploadStage, string> = {
    idle: '',
    signing: 'Requesting secure upload URL…',
    uploading: `Uploading to private R2… ${uploadProgress}%`,
    verifying: 'Verifying file signature and SHA-256…',
    done: 'Stored and verified',
    failed: 'Upload failed',
  };

  return (
    <AppShell
      title="My Knowledge"
      section="Library"
      actions={
        <div className="flex items-center gap-2">
          {canQueryApi && isOwner ? (
            <button
              type="button"
              onClick={() => void handleCleanupStale()}
              disabled={cleaningStale}
              className="inline-flex min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3.5 py-2 text-xs font-medium text-[var(--nx-text-muted)] transition-colors hover:text-[var(--nx-text)] disabled:opacity-60 whitespace-nowrap shrink-0"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${cleaningStale ? 'animate-spin' : ''}`} />
              Clean stale uploads
            </button>
          ) : null}
          <button
            type="button"
            onClick={openNewUploadModal}
            disabled={canQueryApi && !canUpload}
            title={
              canQueryApi && !canUpload
                ? 'Viewers cannot upload documents in this workspace.'
                : undefined
            }
            className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-50 whitespace-nowrap shrink-0"
          >
            <Upload className="h-3.5 w-3.5" />
            Upload document
          </button>
        </div>
      }
    >
      <div className="space-y-6">
        {!canQueryApi ? (
          <ConnectionNotice
            feature="Private Cloudflare R2 uploads, presigned URLs & server-side verification"
            phase="Phase 7"
          />
        ) : null}

        {pageError ? (
          <div className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-4 py-3 text-xs text-[var(--nx-danger)]">
            {pageError}
          </div>
        ) : null}

        {pageNotice ? (
          <div className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-4 py-3 text-xs text-[var(--nx-success)]">
            {pageNotice}
          </div>
        ) : null}

        {/* Toolbar */}
        <div className="flex flex-col gap-4 xl:flex-row xl:items-center xl:justify-between">
          <div className="flex flex-wrap items-center gap-3">
            {canQueryApi && workspaces.length > 0 ? (
              <select
                value={selectedWorkspaceId}
                onChange={(e) => setSelectedWorkspaceId(e.target.value)}
                aria-label="Active workspace"
                className="min-h-[38px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
              >
                {workspaces.map((ws) => (
                  <option key={ws.id} value={ws.id}>
                    {ws.name} ({ws.role})
                  </option>
                ))}
              </select>
            ) : null}

            <div className="flex flex-wrap items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-1">
              {FORMAT_TABS.map((tab) => (
                <button
                  key={tab.value}
                  type="button"
                  onClick={() => setFormatFilter(tab.value)}
                  className={`min-h-[32px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 ${
                    formatFilter === tab.value
                      ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                      : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>

          <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
            <div className="relative flex-1 sm:w-64">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--nx-text-subtle)]" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Filter by title..."
                aria-label="Filter documents by title"
                className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] pl-9 pr-3 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
              />
            </div>

            <select
              value={sortBy}
              onChange={(e) => setSortBy(e.target.value as 'recent' | 'title' | 'size')}
              aria-label="Sort documents"
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            >
              <option value="recent">Sort: Most recent</option>
              <option value="title">Sort: Title (A–Z)</option>
              <option value="size">Sort: File size</option>
            </select>
          </div>
        </div>

        {/* Table or Empty state */}
        {loadingDocs ? (
          <div className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] px-6 py-12 text-center text-sm text-[var(--nx-text-muted)]">
            Loading documents…
          </div>
        ) : documents.length === 0 ? (
          <EmptyState
            icon={BookOpen}
            title={
              canQueryApi
                ? 'No documents in this workspace yet'
                : 'No documents loaded'
            }
            description={
              canQueryApi
                ? 'Upload a PDF, DOCX, PPTX, TXT, or Markdown file directly to private Cloudflare R2 storage with server-side signature and SHA-256 verification.'
                : 'Supported formats: PDF, DOCX, PPTX, TXT, and Markdown. Connect Clerk, FastAPI, Neon PostgreSQL, and Cloudflare R2 to store and verify documents.'
            }
            action={
              <button
                type="button"
                onClick={openNewUploadModal}
                disabled={canQueryApi && !canUpload}
                className="inline-flex min-h-[40px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-50"
              >
                <Upload className="h-3.5 w-3.5" />
                {canQueryApi ? 'Upload document' : 'Test upload validation'}
              </button>
            }
          />
        ) : (
          <div className="overflow-x-auto rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-[var(--nx-border)] text-xs text-[var(--nx-text-subtle)]">
                  <th className="px-5 py-3 font-medium">Title</th>
                  <th className="px-5 py-3 font-medium">Format</th>
                  <th className="px-5 py-3 font-medium text-right">Size</th>
                  <th className="px-5 py-3 font-medium">Status</th>
                  <th className="px-5 py-3 font-medium text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--nx-border)]">
                {documents.map((doc) => {
                  const warnings = doc.latest_job?.warnings ?? [];
                  const canRetryIndex =
                    canUpload &&
                    doc.storage_verified &&
                    doc.upload_status === 'uploaded' &&
                    (!isJobActive(doc) || Boolean(doc.latest_job?.is_lease_expired));
                  return (
                  <tr key={doc.id} className="hover:bg-[var(--nx-surface-elevated)]/60">
                    <td className="px-5 py-3">
                      <div className="font-medium text-[var(--nx-text)]">{doc.title}</div>
                      <div className="font-mono text-xs text-[var(--nx-text-subtle)]">
                        {doc.original_filename}
                      </div>
                      {doc.last_error ? (
                        <div className="mt-1 text-xs text-[var(--nx-danger)]">{doc.last_error}</div>
                      ) : null}
                      {warnings.length > 0 ? (
                        <div className="mt-1 flex items-start gap-1.5 text-xs text-amber-400">
                          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                          <span>{warnings[0]}</span>
                        </div>
                      ) : null}
                    </td>
                    <td className="px-5 py-3 font-mono text-xs uppercase text-[var(--nx-text-subtle)]">
                      {doc.format}
                    </td>
                    <td className="px-5 py-3 text-right font-mono text-xs tabular-nums text-[var(--nx-text-subtle)]">
                      {formatBytes(doc.size_bytes)}
                    </td>
                    <td className="px-5 py-3 text-xs">
                      <button
                        type="button"
                        onClick={() => setStatusTarget(doc)}
                        className={`inline-flex items-center gap-1.5 font-medium hover:underline ${documentStatusTone(doc)}`}
                      >
                        <span className="tabular-nums">{documentStatusLabel(doc)}</span>
                        <Info className="h-3.5 w-3.5 opacity-70" />
                      </button>
                      {doc.latest_job && doc.latest_job.next_retry_at && isJobActive(doc) ? (
                        <div className="mt-0.5 font-mono text-[11px] tabular-nums text-[var(--nx-text-subtle)]">
                          Next retry: {formatShortTime(doc.latest_job.next_retry_at)}
                        </div>
                      ) : null}
                    </td>
                    <td className="px-5 py-3 text-right">
                      <div className="inline-flex items-center gap-1">
                        {doc.storage_verified ? (
                          <button
                            type="button"
                            onClick={() => void handleDownload(doc)}
                            aria-label={`Download ${doc.title}`}
                            title="Download original file"
                            className="rounded-md p-1.5 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
                          >
                            <Download className="h-3.5 w-3.5" />
                          </button>
                        ) : null}
                        {canUpload && doc.upload_status !== 'uploaded' ? (
                          <button
                            type="button"
                            onClick={() => openRetryUploadModal(doc)}
                            aria-label={`Retry upload ${doc.title}`}
                            title="Retry upload"
                            className="rounded-md p-1.5 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-accent)]"
                          >
                            <RefreshCw className="h-3.5 w-3.5" />
                          </button>
                        ) : null}
                        {canRetryIndex ? (
                          <button
                            type="button"
                            onClick={() => void handleRetryIngestion(doc)}
                            disabled={retryingIngestionId === doc.id}
                            aria-label={`Retry indexing ${doc.title}`}
                            title={
                              doc.processing_status === 'indexed'
                                ? 'Re-index document'
                                : 'Retry indexing'
                            }
                            className="rounded-md p-1.5 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-accent)] disabled:opacity-50"
                          >
                            <RefreshCw
                              className={`h-3.5 w-3.5 ${
                                retryingIngestionId === doc.id ? 'animate-spin' : ''
                              }`}
                            />
                          </button>
                        ) : null}
                        {canUpload ? (
                          <button
                            type="button"
                            onClick={() => {
                              setRenameTarget(doc);
                              setRenameTitle(doc.title);
                              setRenameError(null);
                            }}
                            aria-label={`Rename ${doc.title}`}
                            title="Rename document"
                            className="rounded-md p-1.5 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </button>
                        ) : null}
                        {canDeleteDocument(doc) ? (
                          <button
                            type="button"
                            onClick={() => {
                              setDeleteTarget(doc);
                              setDeleteError(null);
                            }}
                            aria-label={`Delete ${doc.title}`}
                            title="Delete document"
                            className="rounded-md p-1.5 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-danger)]"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        <p className="text-xs leading-relaxed text-[var(--nx-text-subtle)]">
          Verified files in private Cloudflare R2 are parsed, chunked (500 tokens / 80 overlap),
          embedded with Gemini Embedding 2 (1,536 dimensions), and stored in PostgreSQL{' '}
          <span className="font-mono">pgvector</span> with durable job recovery and lease fencing.
        </p>
      </div>

      {/* Upload / Retry Modal */}
      <Modal
        open={uploadOpen}
        onClose={() => {
          if (!busyUploading) setUploadOpen(false);
        }}
        title={retryDoc ? `Retry upload: ${retryDoc.title}` : 'Upload document'}
        description={`PDF, DOCX, PPTX, TXT, or Markdown · Max ${frontendEnv.maxUploadMb} MB. Uploaded directly to private Cloudflare R2 and verified server-side.`}
      >
        <form onSubmit={(e) => void handleUploadSubmit(e)} className="space-y-4">
          <div className="space-y-1.5">
            <label
              htmlFor="upload-file"
              className="block text-xs font-medium text-[var(--nx-text-muted)]"
            >
              Document file
            </label>
            <input
              id="upload-file"
              type="file"
              accept={retryDoc ? `.${retryDoc.format}` : '.pdf,.docx,.pptx,.txt,.md'}
              onChange={handleFileChange}
              disabled={busyUploading}
              className="block w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 py-2 text-xs text-[var(--nx-text-muted)] file:mr-3 file:rounded-md file:border-0 file:bg-[var(--nx-surface-elevated)] file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-[var(--nx-text)]"
            />
            {selectedFile ? (
              <p className="font-mono text-xs tabular-nums text-[var(--nx-text-subtle)]">
                Selected: {selectedFile.name} · {formatBytes(selectedFile.size)}
              </p>
            ) : null}
          </div>

          {!retryDoc ? (
            <div className="space-y-1.5">
              <label
                htmlFor="upload-title"
                className="block text-xs font-medium text-[var(--nx-text-muted)]"
              >
                Display title
              </label>
              <input
                id="upload-title"
                type="text"
                value={docTitle}
                onChange={(e) => setDocTitle(e.target.value)}
                disabled={busyUploading}
                placeholder="e.g., Operating Systems — Unit 2 Notes"
                className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
              />
            </div>
          ) : null}

          {uploadStage !== 'idle' ? (
            <div className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3">
              <div className="flex items-center justify-between text-xs">
                <span className="text-[var(--nx-text-muted)]">{stageLabel[uploadStage]}</span>
                <span className="font-mono tabular-nums text-[var(--nx-text-subtle)]">
                  {uploadStage === 'verifying' || uploadStage === 'done'
                    ? '100%'
                    : `${uploadProgress}%`}
                </span>
              </div>
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--nx-surface-elevated)]">
                <div
                  className={`h-full transition-all duration-150 ${
                    uploadStage === 'failed'
                      ? 'bg-[var(--nx-danger)]'
                      : uploadStage === 'done'
                        ? 'bg-[var(--nx-success)]'
                        : 'bg-[var(--nx-accent)]'
                  }`}
                  style={{
                    width: `${
                      uploadStage === 'signing'
                        ? 10
                        : uploadStage === 'verifying' || uploadStage === 'done'
                          ? 100
                          : uploadProgress
                    }%`,
                  }}
                />
              </div>
            </div>
          ) : null}

          {uploadError ? (
            <p className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs leading-relaxed text-[var(--nx-danger)]">
              {uploadError}
            </p>
          ) : null}

          {uploadMessage ? (
            <p className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs leading-relaxed text-[var(--nx-success)]">
              {uploadMessage}
            </p>
          ) : null}

          <div className="flex items-center justify-end gap-3 pt-2">
            <button
              type="button"
              onClick={() => setUploadOpen(false)}
              disabled={busyUploading}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)] disabled:opacity-60"
            >
              {uploadStage === 'done' ? 'Close' : 'Cancel'}
            </button>
            <button
              type="submit"
              disabled={busyUploading}
              className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
            >
              {busyUploading ? 'Processing…' : retryDoc ? 'Retry upload' : 'Upload & verify'}
            </button>
          </div>
        </form>
      </Modal>

      {/* Rename Modal */}
      <Modal
        open={renameTarget !== null}
        onClose={() => {
          if (!renaming) setRenameTarget(null);
        }}
        title="Rename document"
        description="Update the display title shown in your workspace library."
      >
        <form onSubmit={(e) => void handleRenameSubmit(e)} className="space-y-4">
          <input
            type="text"
            value={renameTitle}
            onChange={(e) => setRenameTitle(e.target.value)}
            maxLength={300}
            className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
          />
          {renameError ? (
            <p className="text-xs text-[var(--nx-danger)]">{renameError}</p>
          ) : null}
          <div className="flex items-center justify-end gap-3">
            <button
              type="button"
              onClick={() => setRenameTarget(null)}
              disabled={renaming}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={renaming}
              className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
            >
              {renaming ? 'Saving…' : 'Save title'}
            </button>
          </div>
        </form>
      </Modal>

      {/* Delete Confirmation Modal */}
      <Modal
        open={deleteTarget !== null}
        onClose={() => {
          if (!deleting) setDeleteTarget(null);
        }}
        title="Delete document"
        description="This permanently removes the file from private Cloudflare R2 storage and deletes its metadata from PostgreSQL."
      >
        <div className="space-y-4">
          <p className="text-sm text-[var(--nx-text-muted)]">
            Delete <span className="font-medium text-[var(--nx-text)]">{deleteTarget?.title}</span>?
            This action cannot be undone.
          </p>
          {deleteError ? (
            <p className="text-xs text-[var(--nx-danger)]">{deleteError}</p>
          ) : null}
          <div className="flex items-center justify-end gap-3">
            <button
              type="button"
              onClick={() => setDeleteTarget(null)}
              disabled={deleting}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void handleConfirmDelete()}
              disabled={deleting}
              className="min-h-[38px] rounded-lg bg-[var(--nx-danger)] px-4 py-2 text-xs font-medium text-white hover:opacity-90 disabled:opacity-60"
            >
              {deleting ? 'Deleting…' : 'Delete document'}
            </button>
          </div>
        </div>
      </Modal>

      {/* Ingestion Job Details Modal */}
      <Modal
        open={statusTarget !== null}
        onClose={() => setStatusTarget(null)}
        title={statusTarget ? `Ingestion status: ${statusTarget.title}` : 'Ingestion status'}
        description="Live job tracking backed by Neon PostgreSQL with fenced worker leases."
      >
        {statusTarget ? (
          <div className="space-y-4 text-xs">
            <dl className="grid grid-cols-2 gap-3 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3.5">
              <div>
                <dt className="text-[var(--nx-text-subtle)]">State</dt>
                <dd className={`mt-0.5 font-medium ${documentStatusTone(statusTarget)}`}>
                  {documentStatusLabel(statusTarget)}
                </dd>
              </div>
              <div>
                <dt className="text-[var(--nx-text-subtle)]">Indexed chunks</dt>
                <dd className="mt-0.5 font-mono tabular-nums text-[var(--nx-text)]">
                  {statusTarget.chunk_count}
                </dd>
              </div>
              <div>
                <dt className="text-[var(--nx-text-subtle)]">Attempts</dt>
                <dd className="mt-0.5 font-mono tabular-nums text-[var(--nx-text)]">
                  {statusTarget.latest_job
                    ? `${statusTarget.latest_job.attempt_count} / ${statusTarget.latest_job.max_attempts}`
                    : '—'}
                </dd>
              </div>
              <div>
                <dt className="text-[var(--nx-text-subtle)]">Lease generation</dt>
                <dd className="mt-0.5 font-mono tabular-nums text-[var(--nx-text)]">
                  {statusTarget.latest_job ? `#${statusTarget.latest_job.lease_generation}` : '—'}
                  {statusTarget.latest_job?.is_lease_expired ? ' (expired)' : ''}
                </dd>
              </div>
              <div>
                <dt className="text-[var(--nx-text-subtle)]">Started</dt>
                <dd className="mt-0.5 font-mono tabular-nums text-[var(--nx-text-muted)]">
                  {formatShortTime(statusTarget.latest_job?.started_at)}
                </dd>
              </div>
              <div>
                <dt className="text-[var(--nx-text-subtle)]">Completed</dt>
                <dd className="mt-0.5 font-mono tabular-nums text-[var(--nx-text-muted)]">
                  {formatShortTime(statusTarget.latest_job?.completed_at)}
                </dd>
              </div>
            </dl>

            {statusTarget.latest_job?.next_retry_at ? (
              <p className="text-[var(--nx-text-muted)]">
                Next automatic retry:{' '}
                <span className="font-mono tabular-nums text-[var(--nx-text)]">
                  {formatShortTime(statusTarget.latest_job.next_retry_at)}
                </span>
              </p>
            ) : null}

            {(statusTarget.latest_job?.warnings ?? []).length > 0 ? (
              <div className="space-y-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-amber-400">
                {(statusTarget.latest_job?.warnings ?? []).map((warning) => (
                  <p key={warning} className="leading-relaxed">
                    {warning}
                  </p>
                ))}
              </div>
            ) : null}

            {statusTarget.last_error ? (
              <div className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 leading-relaxed text-[var(--nx-danger)]">
                {statusTarget.last_error}
              </div>
            ) : null}

            <div className="flex items-center justify-end gap-3 pt-1">
              <button
                type="button"
                onClick={() => setStatusTarget(null)}
                className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
              >
                Close
              </button>
              {canUpload &&
              statusTarget.storage_verified &&
              statusTarget.upload_status === 'uploaded' &&
              (!isJobActive(statusTarget) || Boolean(statusTarget.latest_job?.is_lease_expired)) ? (
                <button
                  type="button"
                  onClick={() => void handleRetryIngestion(statusTarget)}
                  disabled={retryingIngestionId === statusTarget.id}
                  className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
                >
                  {retryingIngestionId === statusTarget.id
                    ? 'Queueing…'
                    : statusTarget.processing_status === 'indexed'
                      ? 'Re-index document'
                      : 'Retry indexing'}
                </button>
              ) : null}
            </div>
          </div>
        ) : null}
      </Modal>
    </AppShell>
  );
}

import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Activity, BookOpen, FolderKanban, MessageSquare, Upload } from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { ConnectionNotice } from '../components/ui/ConnectionNotice';
import { EmptyState } from '../components/ui/EmptyState';
import { useApp } from '../contexts/AppContext';
import { chatApi, documentsApi, workspacesApi } from '../lib/services';
import type { Conversation, DocumentRecord, Workspace } from '../types/api';

export function DashboardPage() {
  const { backendStatus } = useApp();
  const clerkSession = useClerkSession();
  const [documents, setDocuments] = useState<DocumentRecord[]>([]);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);

  const dbConnected =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  useEffect(() => {
    if (!dbConnected) {
      setDocuments([]);
      setWorkspaces([]);
      setConversations([]);
      return;
    }

    let cancelled = false;
    void (async () => {
      const wsRes = await workspacesApi.list();
      if (cancelled) return;
      if (wsRes.ok) {
        setWorkspaces(wsRes.data);
        const primaryWorkspace = wsRes.data[0];
        if (primaryWorkspace) {
          const [docsRes, chatRes] = await Promise.all([
            documentsApi.list(primaryWorkspace.id, { sort: 'recent' }),
            chatApi.listHistory(primaryWorkspace.id, { limit: 20 }),
          ]);
          if (cancelled) return;
          if (docsRes.ok) setDocuments(docsRes.data);
          if (chatRes.ok) setConversations(chatRes.data);
        } else {
          setDocuments([]);
          setConversations([]);
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [dbConnected]);

  const metrics = [
    {
      label: 'Total documents',
      value: dbConnected ? String(documents.length) : '—',
      note: dbConnected ? 'Authorized scope' : 'Awaiting FastAPI & DB',
    },
    {
      label: 'Workspaces',
      value: dbConnected ? String(workspaces.length) : '—',
      note: dbConnected ? 'Private & shared' : 'Awaiting Phase 6',
    },
    {
      label: 'Recent conversations',
      value: dbConnected ? String(conversations.length) : '—',
      note: dbConnected ? 'Knowledge & general' : 'Awaiting Phases 11–12',
    },
    {
      label: 'Indexed chunks',
      value: dbConnected
        ? String(documents.reduce((acc, doc) => acc + doc.chunk_count, 0))
        : '—',
      note: dbConnected ? 'pgvector(1536)' : 'Awaiting Phase 10',
    },
  ];

  return (
    <AppShell
      title="Dashboard"
      section="Overview"
      actions={
        <>
          <Link
            to="/knowledge"
            className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] whitespace-nowrap shrink-0"
          >
            <Upload className="h-3.5 w-3.5" />
            Upload document
          </Link>
        </>
      }
    >
      <div className="space-y-8">
        <section className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <div className="space-y-1">
            <h2 className="text-2xl font-semibold tracking-tight text-[var(--nx-text)]">
              Welcome to Nexora
            </h2>
            <p className="text-sm text-[var(--nx-text-subtle)]">
              Your Knowledge. Beyond Limits. Overview of your workspaces, documents, and AI
              activity.
            </p>
          </div>
          <Link
            to="/assistant"
            className="inline-flex min-h-[38px] items-center gap-2 self-start rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap shrink-0 sm:self-auto"
          >
            <MessageSquare className="h-3.5 w-3.5" />
            Open AI Assistant
          </Link>
        </section>

        <ConnectionNotice feature="Live workspace data" phase="Phase 4–6" />

        <section className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {metrics.map((metric) => (
            <div
              key={metric.label}
              className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-1.5"
            >
              <p className="text-xs font-medium text-[var(--nx-text-subtle)]">{metric.label}</p>
              <p className="font-mono text-2xl font-semibold tabular-nums text-[var(--nx-text)]">
                {metric.value}
              </p>
              <p className="text-xs text-[var(--nx-text-subtle)]">{metric.note}</p>
            </div>
          ))}
        </section>

        <div className="grid gap-6 lg:grid-cols-2">
          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-base font-semibold text-[var(--nx-text)]">Recent documents</h3>
              <Link
                to="/knowledge"
                className="text-xs font-medium text-[var(--nx-accent)] hover:underline"
              >
                View library
              </Link>
            </div>
            <EmptyState
              icon={BookOpen}
              title="No documents loaded"
              description={
                backendStatus.connected
                  ? 'Upload your first PDF, DOCX, PPTX, TXT, or Markdown file to begin indexing.'
                  : 'Connect your FastAPI backend and Cloudflare R2 storage to display uploaded documents here.'
              }
              action={
                <Link
                  to="/knowledge"
                  className="inline-flex min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                >
                  Go to My Knowledge
                </Link>
              }
            />
          </section>

          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-base font-semibold text-[var(--nx-text)]">
                Recent conversations
              </h3>
              <Link
                to="/assistant"
                className="text-xs font-medium text-[var(--nx-accent)] hover:underline"
              >
                Start chat
              </Link>
            </div>
            <EmptyState
              icon={MessageSquare}
              title="No conversations yet"
              description={
                backendStatus.connected
                  ? 'Start a knowledge-based chat grounded in documents or an isolated general AI chat.'
                  : 'Conversation history is stored in Neon PostgreSQL and becomes available once the backend is running.'
              }
              action={
                <Link
                  to="/assistant"
                  className="inline-flex min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                >
                  Open AI Assistant
                </Link>
              }
            />
          </section>
        </div>

        <div className="grid gap-6 lg:grid-cols-2">
          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-base font-semibold text-[var(--nx-text)]">Workspace overview</h3>
              <Link
                to="/workspaces"
                className="text-xs font-medium text-[var(--nx-accent)] hover:underline"
              >
                Manage workspaces
              </Link>
            </div>
            <EmptyState
              icon={FolderKanban}
              title="No workspaces connected"
              description="Private and shared workspaces with OWNER, EDITOR, and VIEWER roles will appear after Phase 6."
            />
          </section>

          <section className="space-y-3">
            <h3 className="text-base font-semibold text-[var(--nx-text)]">Recent activity</h3>
            <EmptyState
              icon={Activity}
              title="No activity recorded"
              description="Uploads, processing status changes, invitations, and role updates are recorded in the activity_logs audit table."
            />
          </section>
        </div>
      </div>
    </AppShell>
  );
}

import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import {
  AlertCircle,
  BookOpen,
  FileText,
  GitCompare,
  ListChecks,
  Plus,
  RefreshCw,
  Send,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import {
  StudyToolsPanel,
  type StudyToolTab,
} from '../components/assistant/StudyToolsPanel';
import { AppShell } from '../components/layout/AppShell';
import { ConnectionNotice } from '../components/ui/ConnectionNotice';
import { EmptyState } from '../components/ui/EmptyState';
import { useApp } from '../contexts/AppContext';
import { chatApi, collectionsApi, documentsApi, workspacesApi } from '../lib/services';
import type {
  ChatMessage,
  ChatMode,
  Collection,
  Conversation,
  DocumentRecord,
  ExcerptType,
  Workspace,
} from '../types/api';

const STUDY_TOOLS: ReadonlyArray<{
  id: StudyToolTab;
  title: string;
  endpoint: string;
  description: string;
  icon: typeof FileText;
}> = [
  {
    id: 'summarize',
    title: 'Document Summary',
    endpoint: 'POST /workspaces/{id}/ai/summarize/{document_id}',
    description:
      'Extract executive summary, key points, and takeaways grounded in an indexed document.',
    icon: FileText,
  },
  {
    id: 'quiz',
    title: 'Quiz Generator',
    endpoint: 'POST /workspaces/{id}/ai/generate-quiz/{document_id}',
    description:
      'Generate multiple-choice questions with answers and explanations grounded in your notes.',
    icon: ListChecks,
  },
  {
    id: 'compare',
    title: 'Document Comparison',
    endpoint: 'POST /workspaces/{id}/ai/compare',
    description:
      'Compare similarities, differences, and gaps across 2–5 indexed workspace documents.',
    icon: GitCompare,
  },
];

function excerptTypeLabel(type: ExcerptType): string {
  switch (type) {
    case 'verbatim_quote':
      return 'Verbatim quote';
    case 'server_excerpt':
      return 'Server-extracted excerpt';
    case 'stored_snapshot':
      return 'Saved source excerpt';
  }
}

export function AssistantPage() {
  const { backendStatus, activeWorkspaceId, setActiveWorkspaceId } = useApp();
  const clerkSession = useClerkSession();

  const [mode, setMode] = useState<ChatMode>('knowledge');
  const [activeView, setActiveView] = useState<'knowledge' | 'general' | 'tools'>('knowledge');
  const [activeStudyTool, setActiveStudyTool] = useState<StudyToolTab>('summarize');
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [collections, setCollections] = useState<Collection[]>([]);
  const [indexedDocs, setIndexedDocs] = useState<DocumentRecord[]>([]);
  const [history, setHistory] = useState<Conversation[]>([]);

  const [activeConversation, setActiveConversation] = useState<Conversation | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loadingThread, setLoadingThread] = useState(false);

  const [scopeKind, setScopeKind] = useState<'workspace' | 'collection' | 'document'>('workspace');
  const [scopeId, setScopeId] = useState('');

  const [prompt, setPrompt] = useState('');
  const [sending, setSending] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [conflictRefreshId, setConflictRefreshId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const canQueryBackend =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  const selectedWorkspaceId = useMemo(() => {
    if (activeWorkspaceId && workspaces.some((ws) => ws.id === activeWorkspaceId)) {
      return activeWorkspaceId;
    }
    return workspaces[0]?.id ?? null;
  }, [activeWorkspaceId, workspaces]);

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

  const loadWorkspaceData = useCallback(
    async (workspaceId: string, activeMode: ChatMode, isCancelled: () => boolean) => {
      if (activeMode === 'general') {
        setCollections([]);
        setIndexedDocs([]);
        const histRes = await chatApi.listHistory(workspaceId, { mode: 'general', limit: 50 });
        if (isCancelled()) return;
        if (histRes.ok) setHistory(histRes.data);
        return;
      }

      const [colRes, docRes, histRes] = await Promise.all([
        collectionsApi.list(workspaceId, { limit: 100 }),
        documentsApi.list(workspaceId, {
          upload_status: 'uploaded',
          processing_status: 'indexed',
          sort: 'title',
          limit: 100,
        }),
        chatApi.listHistory(workspaceId, { mode: 'knowledge', limit: 50 }),
      ]);
      if (isCancelled()) return;
      if (colRes.ok) setCollections(colRes.data);
      if (docRes.ok) setIndexedDocs(docRes.data);
      if (histRes.ok) setHistory(histRes.data);
    },
    [],
  );

  useEffect(() => {
    setActiveConversation(null);
    setMessages([]);
    setFeedback(null);
    setConflictRefreshId(null);
    setConfirmDeleteId(null);
    setScopeKind('workspace');
    setScopeId('');

    if (!canQueryBackend || !selectedWorkspaceId) {
      setCollections([]);
      setIndexedDocs([]);
      setHistory([]);
      return;
    }

    let cancelled = false;
    void loadWorkspaceData(selectedWorkspaceId, mode, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [canQueryBackend, selectedWorkspaceId, mode, loadWorkspaceData]);

  const openConversation = useCallback(
    async (conversationId: string) => {
      if (!selectedWorkspaceId) return;
      setLoadingThread(true);
      setFeedback(null);
      setConflictRefreshId(null);
      const res = await chatApi.getConversation(selectedWorkspaceId, conversationId);
      setLoadingThread(false);
      if (!res.ok) {
        setFeedback(res.error.message);
        return;
      }
      if (res.data.conversation.mode !== mode) {
        setFeedback('That conversation belongs to a different chat mode.');
        return;
      }
      setActiveConversation(res.data.conversation);
      setMessages(res.data.messages);
      if (res.data.conversation.mode === 'knowledge') {
        if (res.data.conversation.scope_collection_id) {
          setScopeKind('collection');
          setScopeId(res.data.conversation.scope_collection_id);
        } else if (res.data.conversation.scope_document_id) {
          setScopeKind('document');
          setScopeId(res.data.conversation.scope_document_id);
        } else {
          setScopeKind('workspace');
          setScopeId('');
        }
      } else {
        setScopeKind('workspace');
        setScopeId('');
      }
    },
    [selectedWorkspaceId, mode],
  );

  function startNewConversation() {
    setActiveConversation(null);
    setMessages([]);
    setFeedback(null);
    setConflictRefreshId(null);
    setConfirmDeleteId(null);
    setScopeKind('workspace');
    setScopeId('');
  }

  async function handleDeleteConversation(conversationId: string) {
    if (!selectedWorkspaceId) return;
    setDeletingId(conversationId);
    setFeedback(null);
    const res = await chatApi.remove(selectedWorkspaceId, conversationId);
    setDeletingId(null);
    setConfirmDeleteId(null);
    if (!res.ok) {
      setFeedback(res.error.message);
      return;
    }
    setHistory((prev) => prev.filter((item) => item.id !== conversationId));
    if (activeConversation?.id === conversationId) {
      startNewConversation();
    }
  }

  async function handleSend(event: FormEvent) {
    event.preventDefault();
    setFeedback(null);
    setConflictRefreshId(null);

    if (!selectedWorkspaceId) {
      setFeedback('Connect to FastAPI and select an authorized workspace before sending.');
      return;
    }

    const cleaned = prompt.trim();
    if (!cleaned) {
      setFeedback('Enter a question before sending.');
      return;
    }

    if (mode === 'knowledge' && !activeConversation && scopeKind !== 'workspace' && !scopeId) {
      setFeedback(
        scopeKind === 'collection'
          ? 'Select a collection or switch scope back to the entire workspace.'
          : 'Select an indexed document or switch scope back to the entire workspace.',
      );
      return;
    }

    setSending(true);
    const res = await chatApi.send(
      selectedWorkspaceId,
      mode === 'general'
        ? {
            mode: 'general',
            message: cleaned,
            conversation_id: activeConversation?.id,
          }
        : {
            mode: 'knowledge',
            message: cleaned,
            conversation_id: activeConversation?.id,
            scope_collection_id:
              !activeConversation && scopeKind === 'collection' ? scopeId : undefined,
            scope_document_id:
              !activeConversation && scopeKind === 'document' ? scopeId : undefined,
          },
    );
    setSending(false);

    if (!res.ok) {
      setFeedback(res.error.message);
      if (
        res.error.status === 409 &&
        res.error.code === 'CONVERSATION_MODIFIED_RETRY' &&
        activeConversation
      ) {
        setConflictRefreshId(activeConversation.id);
      }
      return;
    }

    setPrompt('');
    setActiveConversation(res.data.conversation);
    setMessages((prev) => [...prev, res.data.user_message, res.data.assistant_message]);
    setHistory((prev) => {
      const rest = prev.filter((item) => item.id !== res.data.conversation.id);
      return [res.data.conversation, ...rest];
    });
  }

  const activeScopeLabel = useMemo(() => {
    if (!activeConversation || activeConversation.mode !== 'knowledge') return null;
    if (activeConversation.scope_collection_id) {
      const col = collections.find((item) => item.id === activeConversation.scope_collection_id);
      return col ? `Collection: ${col.name}` : 'Scoped to collection';
    }
    if (activeConversation.scope_document_id) {
      const doc = indexedDocs.find((item) => item.id === activeConversation.scope_document_id);
      return doc ? `Document: ${doc.title}` : 'Scoped to document';
    }
    return 'Entire workspace';
  }, [activeConversation, collections, indexedDocs]);

  return (
    <AppShell
      title="AI Assistant"
      section="Intelligence"
      actions={
        <div
          className="inline-flex items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-1"
          role="tablist"
          aria-label="Chat mode"
        >
          <button
            type="button"
            role="tab"
            disabled={sending}
            aria-selected={activeView === 'knowledge'}
            onClick={() => {
              setMode('knowledge');
              setActiveView('knowledge');
              setFeedback(null);
              setConflictRefreshId(null);
            }}
            className={`min-h-[30px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 disabled:opacity-60 ${
              activeView === 'knowledge'
                ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
            }`}
          >
            Knowledge Chat
          </button>
          <button
            type="button"
            role="tab"
            disabled={sending}
            aria-selected={activeView === 'general'}
            onClick={() => {
              setMode('general');
              setActiveView('general');
              setFeedback(null);
              setConflictRefreshId(null);
            }}
            className={`min-h-[30px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 disabled:opacity-60 ${
              activeView === 'general'
                ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
            }`}
          >
            General AI Chat
          </button>
          <button
            type="button"
            role="tab"
            disabled={sending}
            aria-selected={activeView === 'tools'}
            onClick={() => {
              setActiveView('tools');
              setFeedback(null);
              setConflictRefreshId(null);
            }}
            className={`min-h-[30px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 disabled:opacity-60 ${
              activeView === 'tools'
                ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
            }`}
          >
            Study Tools
          </button>
        </div>
      }
    >
      <div className="space-y-6">
        <ConnectionNotice
          feature={
            activeView === 'tools'
              ? 'Grounded Summarization, Quiz Generator & Multi-Document Comparison'
              : mode === 'knowledge'
                ? 'Grounded RAG chat & citations (gemini-helium + gemini-embedding-2)'
                : 'Isolated General AI Chat (gemini-helium — zero retrieval)'
          }
          phase={activeView === 'tools' ? 'Phase 14' : mode === 'knowledge' ? 'Phase 11' : 'Phase 12'}
        />

        {activeView === 'tools' ? (
          <StudyToolsPanel
            workspaceId={selectedWorkspaceId}
            workspaces={workspaces}
            onWorkspaceChange={setActiveWorkspaceId}
            canQueryBackend={canQueryBackend}
            activeTool={activeStudyTool}
            onToolChange={setActiveStudyTool}
          />
        ) : (
        <div className="grid gap-6 lg:grid-cols-12">
          {/* Chat main pane */}
          <section className="flex flex-col rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] lg:col-span-8">
            <div className="flex flex-col gap-3 border-b border-[var(--nx-border)] px-5 py-4">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="space-y-0.5">
                  <h2 className="text-sm font-semibold text-[var(--nx-text)]">
                    {mode === 'knowledge' ? 'Knowledge-Based Chat' : 'General AI Chat'}
                  </h2>
                  <p className="text-xs text-[var(--nx-text-subtle)]">
                    {mode === 'knowledge'
                      ? 'Retrieves authorized pgvector chunks first and cites verified sources.'
                      : 'Isolated from private documents — zero retrieval, search, or citations.'}
                  </p>
                </div>

                {canQueryBackend && workspaces.length > 0 ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <select
                      value={selectedWorkspaceId ?? ''}
                      onChange={(e) => setActiveWorkspaceId(e.target.value || null)}
                      aria-label="Workspace"
                      className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                    >
                      {workspaces.map((ws) => (
                        <option key={ws.id} value={ws.id}>
                          {ws.name}
                        </option>
                      ))}
                    </select>
                    {activeConversation ? (
                      <button
                        type="button"
                        onClick={startNewConversation}
                        className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-2.5 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap shrink-0"
                      >
                        <Plus className="h-3.5 w-3.5" />
                        New chat
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>

              {mode === 'knowledge' ? (
                <div className="flex flex-wrap items-center gap-2">
                  {activeConversation ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      Thread scope:{' '}
                      <span className="font-medium text-[var(--nx-text)]">{activeScopeLabel}</span>
                    </p>
                  ) : (
                    <>
                      <select
                        value={scopeKind}
                        onChange={(e) => {
                          setScopeKind(e.target.value as 'workspace' | 'collection' | 'document');
                          setScopeId('');
                        }}
                        aria-label="Retrieval scope"
                        className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                      >
                        <option value="workspace">Scope: Entire workspace</option>
                        <option value="collection">Scope: Collection</option>
                        <option value="document">Scope: Single document</option>
                      </select>

                      {scopeKind === 'collection' ? (
                        <select
                          value={scopeId}
                          onChange={(e) => setScopeId(e.target.value)}
                          aria-label="Select collection"
                          className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                        >
                          <option value="">Select collection...</option>
                          {collections.map((col) => (
                            <option key={col.id} value={col.id}>
                              {col.name}
                            </option>
                          ))}
                        </select>
                      ) : null}

                      {scopeKind === 'document' ? (
                        <select
                          value={scopeId}
                          onChange={(e) => setScopeId(e.target.value)}
                          aria-label="Select indexed document"
                          className="min-h-[34px] max-w-[260px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
                        >
                          <option value="">Select indexed document...</option>
                          {indexedDocs.map((doc) => (
                            <option key={doc.id} value={doc.id}>
                              {doc.title}
                            </option>
                          ))}
                        </select>
                      ) : null}
                    </>
                  )}
                </div>
              ) : (
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  General mode has no access to workspace documents, collections, search, or
                  citations. Switch to Knowledge Chat to ask grounded questions about your files.
                </p>
              )}
            </div>

            <div className="flex min-h-[360px] flex-1 flex-col p-5">
              {loadingThread ? (
                <div className="flex flex-1 items-center justify-center text-xs text-[var(--nx-text-subtle)]">
                  Loading conversation...
                </div>
              ) : messages.length === 0 ? (
                <div className="flex flex-1 items-center justify-center">
                  <EmptyState
                    icon={mode === 'knowledge' ? BookOpen : Sparkles}
                    title={
                      mode === 'knowledge'
                        ? 'No grounded conversation active'
                        : 'No general conversation active'
                    }
                    description={
                      mode === 'knowledge'
                        ? canQueryBackend
                          ? 'Ask a question to retrieve authorized document chunks and return verified citations—or an explicit notice when evidence is insufficient.'
                          : 'When connected to FastAPI and Neon pgvector, answers include document title, page or slide number, and excerpt—or state clearly when evidence is insufficient.'
                        : 'Ask general learning, coding, reasoning, or writing questions directly. This mode never searches or reads your uploaded documents.'
                    }
                  />
                </div>
              ) : (
                <div className="space-y-4">
                  {messages.map((msg) => (
                    <article
                      key={msg.id}
                      className={`rounded-xl border p-4 space-y-3 ${
                        msg.role === 'user'
                          ? 'ml-auto max-w-[85%] border-[var(--nx-border)] bg-[var(--nx-bg)]'
                          : 'border-[var(--nx-border)] bg-[var(--nx-surface-elevated)]'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2 text-[11px] font-medium text-[var(--nx-text-subtle)]">
                        <span>
                          {msg.role === 'user'
                            ? 'You'
                            : mode === 'knowledge'
                              ? 'Nexora Knowledge Assistant'
                              : 'Nexora General Assistant'}
                        </span>
                        <span>
                          {new Date(msg.created_at).toLocaleTimeString([], {
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                        </span>
                      </div>

                      <p className="whitespace-pre-wrap text-sm leading-relaxed text-[var(--nx-text)]">
                        {msg.content}
                      </p>

                      {mode === 'knowledge' && msg.role === 'assistant' && msg.insufficient_evidence ? (
                        <div className="flex items-start gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3 text-xs text-[var(--nx-text-muted)]">
                          <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--nx-text-subtle)]" />
                          <span>
                            Insufficient evidence in the selected scope. No factual citations were
                            attached to this reply.
                          </span>
                        </div>
                      ) : null}

                      {mode === 'knowledge' && msg.sources.length > 0 ? (
                        <div className="space-y-2 border-t border-[var(--nx-border)] pt-3">
                          <p className="text-[11px] font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                            Sources ({msg.sources.length})
                          </p>
                          <div className="grid gap-2">
                            {msg.sources.map((src, idx) => (
                              <div
                                key={src.id}
                                className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3 space-y-1.5"
                              >
                                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                                  <span className="font-medium text-[var(--nx-text)]">
                                    [S{idx + 1}] {src.document_title}
                                  </span>
                                  <span className="font-mono text-[11px] text-[var(--nx-text-subtle)]">
                                    Score {src.similarity_score.toFixed(2)}
                                  </span>
                                </div>
                                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--nx-text-subtle)]">
                                  {src.page_or_slide_number !== null ? (
                                    <span>Page/Slide {src.page_or_slide_number}</span>
                                  ) : null}
                                  {src.heading_path ? <span>{src.heading_path}</span> : null}
                                  <span>{excerptTypeLabel(src.excerpt_type)}</span>
                                </div>
                                <p className="whitespace-pre-wrap text-xs leading-relaxed text-[var(--nx-text-muted)]">
                                  {src.excerpt}
                                </p>
                              </div>
                            ))}
                          </div>
                        </div>
                      ) : null}
                    </article>
                  ))}
                </div>
              )}
            </div>

            <form
              onSubmit={(e) => void handleSend(e)}
              className="space-y-2.5 border-t border-[var(--nx-border)] p-4"
            >
              {feedback ? (
                <div
                  className="flex flex-wrap items-center justify-between gap-2 text-xs leading-relaxed text-[var(--nx-danger)]"
                  role="alert"
                >
                  <span>{feedback}</span>
                  {conflictRefreshId ? (
                    <button
                      type="button"
                      onClick={() => void openConversation(conflictRefreshId)}
                      className="inline-flex items-center gap-1 rounded-md border border-[var(--nx-border)] px-2.5 py-1 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                    >
                      <RefreshCw className="h-3 w-3" />
                      Refresh conversation
                    </button>
                  ) : null}
                </div>
              ) : null}

              <div className="flex items-end gap-3">
                <textarea
                  rows={2}
                  value={prompt}
                  disabled={sending}
                  onChange={(e) => setPrompt(e.target.value)}
                  placeholder={
                    mode === 'knowledge'
                      ? 'Ask a question about your authorized documents...'
                      : 'Ask any general learning, coding, or writing question...'
                  }
                  className="flex-1 resize-none rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 py-2.5 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                />
                <button
                  type="submit"
                  disabled={sending}
                  className="inline-flex min-h-[42px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 py-2.5 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap shrink-0"
                >
                  <Send className="h-3.5 w-3.5" />
                  {sending ? 'Sending...' : 'Send'}
                </button>
              </div>
            </form>
          </section>

          {/* History + Study Tools sidebar */}
          <aside className="space-y-4 lg:col-span-4">
            <div className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                  {mode === 'knowledge' ? 'Recent knowledge chats' : 'Recent general chats'}
                </h3>
                {canQueryBackend && selectedWorkspaceId ? (
                  <button
                    type="button"
                    onClick={startNewConversation}
                    className="text-xs font-medium text-[var(--nx-accent)] hover:underline"
                  >
                    New
                  </button>
                ) : null}
              </div>

              {!canQueryBackend ? (
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  Sign in and connect to FastAPI to load your workspace conversation history.
                </p>
              ) : history.length === 0 ? (
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  {mode === 'knowledge'
                    ? 'No knowledge conversations in this workspace yet.'
                    : 'No general conversations in this workspace yet.'}
                </p>
              ) : (
                <div className="divide-y divide-[var(--nx-border)]">
                  {history.map((conv) => (
                    <div key={conv.id} className="space-y-2 py-2.5 first:pt-0 last:pb-0">
                      <div className="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => void openConversation(conv.id)}
                          className={`text-left text-xs leading-snug transition-colors ${
                            activeConversation?.id === conv.id
                              ? 'font-semibold text-[var(--nx-accent)]'
                              : 'font-medium text-[var(--nx-text)] hover:text-[var(--nx-accent)]'
                          }`}
                        >
                          {conv.title}
                        </button>
                        <button
                          type="button"
                          aria-label={`Delete conversation ${conv.title}`}
                          onClick={() =>
                            setConfirmDeleteId((curr) => (curr === conv.id ? null : conv.id))
                          }
                          className="rounded p-1 text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-danger)] shrink-0"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>

                      {confirmDeleteId === conv.id ? (
                        <div className="flex items-center justify-end gap-2">
                          <span className="mr-auto text-[11px] text-[var(--nx-text-subtle)]">
                            Delete this thread?
                          </span>
                          <button
                            type="button"
                            onClick={() => setConfirmDeleteId(null)}
                            className="rounded px-2 py-1 text-[11px] font-medium text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)]"
                          >
                            Cancel
                          </button>
                          <button
                            type="button"
                            disabled={deletingId === conv.id}
                            onClick={() => void handleDeleteConversation(conv.id)}
                            className="rounded bg-[var(--nx-danger)] px-2 py-1 text-[11px] font-medium text-white disabled:opacity-60"
                          >
                            {deletingId === conv.id ? 'Deleting...' : 'Delete'}
                          </button>
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-4">
              <div className="space-y-1">
                <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                  Document AI tools
                </h3>
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  Open grounded study tools for your indexed workspace documents.
                </p>
              </div>

              <div className="divide-y divide-[var(--nx-border)]">
                {STUDY_TOOLS.map(({ id, title, endpoint, description, icon: Icon }) => (
                  <button
                    key={id}
                    type="button"
                    disabled={sending}
                    onClick={() => {
                      setActiveStudyTool(id);
                      setActiveView('tools');
                    }}
                    className="block w-full space-y-1.5 py-3.5 text-left transition-colors first:pt-0 last:pb-0 hover:opacity-85 disabled:opacity-60"
                  >
                    <div className="flex items-center gap-2 text-sm font-medium text-[var(--nx-text)]">
                      <Icon className="h-4 w-4 text-[var(--nx-accent)] shrink-0" />
                      <span>{title}</span>
                    </div>
                    <p className="text-xs leading-relaxed text-[var(--nx-text-subtle)]">
                      {description}
                    </p>
                    <p className="font-mono text-[11px] text-[var(--nx-text-subtle)]">{endpoint}</p>
                  </button>
                ))}
              </div>
            </div>
          </aside>
        </div>
        )}
      </div>
    </AppShell>
  );
}

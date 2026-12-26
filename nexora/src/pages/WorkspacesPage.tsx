import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { FolderKanban, KeyRound, Plus, Trash2, UserPlus, Users } from 'lucide-react';
import { useClerkSession } from '../components/auth/ClerkAuthBridge';
import { AppShell } from '../components/layout/AppShell';
import { ConnectionNotice } from '../components/ui/ConnectionNotice';
import { EmptyState } from '../components/ui/EmptyState';
import { Modal } from '../components/ui/Modal';
import { useApp } from '../contexts/AppContext';
import { invitationsApi, workspacesApi } from '../lib/services';
import type {
  Workspace,
  WorkspaceMember,
  WorkspaceRole,
  WorkspaceType,
} from '../types/api';

const RBAC_MATRIX = [
  {
    capability: 'View documents & metadata',
    owner: 'Allowed',
    editor: 'Allowed',
    viewer: 'Allowed',
  },
  {
    capability: 'Use Knowledge-Based AI Chat & search',
    owner: 'Allowed',
    editor: 'Allowed',
    viewer: 'Allowed',
  },
  {
    capability: 'Upload, rename & organize documents',
    owner: 'Allowed',
    editor: 'Allowed',
    viewer: 'Denied',
  },
  {
    capability: 'Invite members & change roles',
    owner: 'Allowed',
    editor: 'Denied',
    viewer: 'Denied',
  },
  {
    capability: 'Delete workspace',
    owner: 'Allowed',
    editor: 'Denied',
    viewer: 'Denied',
  },
];

export function WorkspacesPage() {
  const { backendStatus } = useApp();
  const clerkSession = useClerkSession();

  const canQueryApi =
    clerkSession.isConfigured &&
    clerkSession.isSignedIn &&
    backendStatus.connected &&
    backendStatus.data?.database === 'connected';

  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [members, setMembers] = useState<WorkspaceMember[]>([]);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingMembers, setLoadingMembers] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);

  const [filterType, setFilterType] = useState<'all' | WorkspaceType>('all');
  const [createOpen, setCreateOpen] = useState(false);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [acceptOpen, setAcceptOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Workspace | null>(null);

  const [wsName, setWsName] = useState('');
  const [wsDescription, setWsDescription] = useState('');
  const [wsType, setWsType] = useState<WorkspaceType>('private');
  const [wsFeedback, setWsFeedback] = useState<{ kind: 'error' | 'ok'; text: string } | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const [inviteEmail, setInviteEmail] = useState('');
  const [inviteRole, setInviteRole] = useState<Exclude<WorkspaceRole, 'owner'>>('viewer');
  const [inviteFeedback, setInviteFeedback] = useState<{ kind: 'error' | 'ok'; text: string } | null>(
    null,
  );
  const [generatedToken, setGeneratedToken] = useState<string | null>(null);

  const [acceptToken, setAcceptToken] = useState('');
  const [acceptFeedback, setAcceptFeedback] = useState<{ kind: 'error' | 'ok'; text: string } | null>(
    null,
  );

  const loadWorkspaces = useCallback(async () => {
    if (!canQueryApi) return;
    setLoadingList(true);
    setPageError(null);
    const result = await workspacesApi.list();
    setLoadingList(false);
    if (!result.ok) {
      setPageError(result.error.message);
      return;
    }
    setWorkspaces(result.data);
    setSelectedId((prev) =>
      prev && result.data.some((w) => w.id === prev) ? prev : (result.data[0]?.id ?? null),
    );
  }, [canQueryApi]);

  const loadMembers = useCallback(
    async (workspaceId: string) => {
      if (!canQueryApi) return;
      setLoadingMembers(true);
      const result = await workspacesApi.listMembers(workspaceId);
      setLoadingMembers(false);
      if (result.ok) {
        setMembers(result.data);
      } else {
        setMembers([]);
        setPageError(result.error.message);
      }
    },
    [canQueryApi],
  );

  useEffect(() => {
    void loadWorkspaces();
  }, [loadWorkspaces]);

  useEffect(() => {
    if (!selectedId || !canQueryApi) {
      setMembers([]);
      return;
    }
    void loadMembers(selectedId);
  }, [selectedId, canQueryApi, loadMembers]);

  const selectedWorkspace = workspaces.find((ws) => ws.id === selectedId) ?? null;

  async function handleCreateWorkspace(event: FormEvent) {
    event.preventDefault();
    setWsFeedback(null);
    if (wsName.trim().length < 2) {
      setWsFeedback({ kind: 'error', text: 'Workspace name must be at least 2 characters.' });
      return;
    }

    setSubmitting(true);
    const result = await workspacesApi.create({
      name: wsName.trim(),
      description: wsDescription.trim() || undefined,
      type: wsType,
    });
    setSubmitting(false);

    if (!result.ok) {
      setWsFeedback({ kind: 'error', text: result.error.message });
      return;
    }

    setWsFeedback({ kind: 'ok', text: `Created workspace "${result.data.name}".` });
    setWsName('');
    setWsDescription('');
    setWorkspaces((prev) => [result.data, ...prev]);
    setSelectedId(result.data.id);
  }

  async function handleInviteMember(event: FormEvent) {
    event.preventDefault();
    setInviteFeedback(null);
    setGeneratedToken(null);
    if (!inviteEmail.includes('@') || !inviteEmail.includes('.')) {
      setInviteFeedback({ kind: 'error', text: 'Please enter a valid collaborator email address.' });
      return;
    }
    if (!selectedWorkspace) {
      setInviteFeedback({
        kind: 'error',
        text: 'Select a shared workspace after connecting Clerk, FastAPI, and Neon PostgreSQL.',
      });
      return;
    }

    setSubmitting(true);
    const result = await workspacesApi.invite(selectedWorkspace.id, {
      email: inviteEmail.trim(),
      role: inviteRole,
    });
    setSubmitting(false);

    if (!result.ok) {
      setInviteFeedback({ kind: 'error', text: result.error.message });
      return;
    }

    setInviteFeedback({ kind: 'ok', text: result.data.message });
    setGeneratedToken(result.data.invitation_token);
    setInviteEmail('');
  }

  async function handleAcceptInvitation(event: FormEvent) {
    event.preventDefault();
    setAcceptFeedback(null);
    if (acceptToken.trim().length < 16) {
      setAcceptFeedback({ kind: 'error', text: 'Enter a valid invitation token.' });
      return;
    }
    setSubmitting(true);
    const result = await invitationsApi.accept(acceptToken.trim());
    setSubmitting(false);
    if (!result.ok) {
      setAcceptFeedback({ kind: 'error', text: result.error.message });
      return;
    }
    setAcceptFeedback({ kind: 'ok', text: result.data.message });
    setAcceptToken('');
    await loadWorkspaces();
    setSelectedId(result.data.workspace_id);
  }

  async function handleRoleChange(userId: string, newRole: WorkspaceRole) {
    if (!selectedWorkspace) return;
    setPageError(null);
    const result = await workspacesApi.updateMemberRole(selectedWorkspace.id, userId, newRole);
    if (!result.ok) {
      setPageError(result.error.message);
      return;
    }
    setMembers((prev) => prev.map((m) => (m.user_id === userId ? result.data : m)));
  }

  async function handleRemoveMember(userId: string) {
    if (!selectedWorkspace) return;
    setPageError(null);
    const result = await workspacesApi.removeMember(selectedWorkspace.id, userId);
    if (!result.ok) {
      setPageError(result.error.message);
      return;
    }
    setMembers((prev) => prev.filter((m) => m.user_id !== userId));
    await loadWorkspaces();
  }

  async function handleDeleteWorkspace() {
    if (!deleteTarget) return;
    setSubmitting(true);
    setPageError(null);
    const result = await workspacesApi.remove(deleteTarget.id);
    setSubmitting(false);
    if (!result.ok) {
      setPageError(result.error.message);
      setDeleteTarget(null);
      return;
    }
    const deletedId = deleteTarget.id;
    setDeleteTarget(null);
    setWorkspaces((prev) => prev.filter((w) => w.id !== deletedId));
    if (selectedId === deletedId) {
      setSelectedId(null);
      setMembers([]);
    }
  }

  const filtered = workspaces.filter((ws) => (filterType === 'all' ? true : ws.type === filterType));

  return (
    <AppShell
      title="Workspaces"
      section="Collaboration"
      actions={
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => {
              setAcceptFeedback(null);
              setAcceptOpen(true);
            }}
            className="hidden min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] px-3.5 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap shrink-0 md:inline-flex"
          >
            <KeyRound className="h-3.5 w-3.5" />
            Accept invite
          </button>
          <button
            type="button"
            onClick={() => {
              setInviteFeedback(null);
              setGeneratedToken(null);
              setInviteOpen(true);
            }}
            className="hidden min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] px-3.5 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap shrink-0 sm:inline-flex"
          >
            <UserPlus className="h-3.5 w-3.5" />
            Invite
          </button>
          <button
            type="button"
            onClick={() => {
              setWsFeedback(null);
              setCreateOpen(true);
            }}
            className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] whitespace-nowrap shrink-0"
          >
            <Plus className="h-3.5 w-3.5" />
            New workspace
          </button>
        </div>
      }
    >
      <div className="space-y-8">
        {!canQueryApi ? (
          <ConnectionNotice
            feature="Workspaces, Clerk auth, invitations & RBAC enforcement"
            phase="Phase 6"
          />
        ) : null}

        {pageError ? (
          <p
            className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-4 py-3 text-xs text-[var(--nx-danger)]"
            role="alert"
          >
            {pageError}
          </p>
        ) : null}

        <div className="flex items-center justify-between gap-4">
          <div className="inline-flex items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-1">
            {(
              [
                { value: 'all', label: 'All' },
                { value: 'private', label: 'Private' },
                { value: 'shared', label: 'Shared' },
              ] as const
            ).map((tab) => (
              <button
                key={tab.value}
                type="button"
                onClick={() => setFilterType(tab.value)}
                className={`min-h-[32px] rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 ${
                  filterType === tab.value
                    ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                    : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>

        {loadingList ? (
          <p className="text-xs text-[var(--nx-text-subtle)]">Loading workspaces...</p>
        ) : filtered.length === 0 ? (
          <EmptyState
            icon={FolderKanban}
            title="No workspaces loaded"
            description="Private workspaces belong solely to their owner. Shared workspaces support hashed invitations and role-based access (OWNER, EDITOR, VIEWER) enforced on every FastAPI route."
            action={
              <button
                type="button"
                onClick={() => setCreateOpen(true)}
                className="inline-flex min-h-[38px] items-center gap-2 rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
              >
                <Plus className="h-3.5 w-3.5" />
                Open create workspace form
              </button>
            }
          />
        ) : (
          <div className="grid gap-6 lg:grid-cols-12">
            <div className="space-y-2 lg:col-span-5">
              {filtered.map((ws) => {
                const isSelected = ws.id === selectedId;
                return (
                  <button
                    key={ws.id}
                    type="button"
                    onClick={() => setSelectedId(ws.id)}
                    className={`w-full rounded-xl border p-4 text-left transition-colors ${
                      isSelected
                        ? 'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)]/40'
                        : 'border-[var(--nx-border)] bg-[var(--nx-surface)] hover:bg-[var(--nx-surface-elevated)]'
                    }`}
                  >
                    <div className="flex items-start justify-between gap-3">
                      <span className="truncate font-semibold text-sm text-[var(--nx-text)]">
                        {ws.name}
                      </span>
                      <span className="font-mono text-[11px] uppercase text-[var(--nx-text-subtle)] shrink-0">
                        {ws.type} · {ws.role}
                      </span>
                    </div>
                    {ws.description ? (
                      <p className="mt-1 line-clamp-2 text-xs text-[var(--nx-text-muted)]">
                        {ws.description}
                      </p>
                    ) : null}
                    <p className="mt-3 font-mono text-[11px] tabular-nums text-[var(--nx-text-subtle)]">
                      {ws.member_count} members · {ws.document_count} docs
                    </p>
                  </button>
                );
              })}
            </div>

            {selectedWorkspace ? (
              <section className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-4 lg:col-span-7">
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--nx-border)] pb-4">
                  <div className="space-y-1">
                    <h2 className="text-base font-semibold text-[var(--nx-text)]">
                      {selectedWorkspace.name}
                    </h2>
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      Your role:{' '}
                      <span className="font-mono uppercase text-[var(--nx-text)]">
                        {selectedWorkspace.role}
                      </span>
                    </p>
                  </div>
                  {selectedWorkspace.role === 'owner' ? (
                    <div className="flex items-center gap-2">
                      {selectedWorkspace.type === 'shared' ? (
                        <button
                          type="button"
                          onClick={() => {
                            setInviteFeedback(null);
                            setGeneratedToken(null);
                            setInviteOpen(true);
                          }}
                          className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3 py-1.5 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                        >
                          <UserPlus className="h-3.5 w-3.5" />
                          Invite
                        </button>
                      ) : null}
                      <button
                        type="button"
                        onClick={() => setDeleteTarget(selectedWorkspace)}
                        className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3 py-1.5 text-xs font-medium text-[var(--nx-danger)] hover:bg-[var(--nx-surface-elevated)]"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                        Delete
                      </button>
                    </div>
                  ) : null}
                </div>

                <div className="space-y-2">
                  <div className="flex items-center gap-2 text-xs font-medium text-[var(--nx-text-muted)]">
                    <Users className="h-3.5 w-3.5" />
                    Members ({members.length})
                  </div>
                  {loadingMembers ? (
                    <p className="text-xs text-[var(--nx-text-subtle)]">Loading members...</p>
                  ) : (
                    <div className="divide-y divide-[var(--nx-border)] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)]">
                      {members.map((member) => (
                        <div
                          key={member.user_id}
                          className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-xs"
                        >
                          <div className="min-w-0">
                            <p className="truncate font-medium text-[var(--nx-text)]">
                              {member.full_name || member.email}
                            </p>
                            <p className="truncate text-[var(--nx-text-subtle)]">{member.email}</p>
                          </div>
                          <div className="flex items-center gap-2">
                            {selectedWorkspace.role === 'owner' ? (
                              <>
                                <select
                                  aria-label={`Role for ${member.email}`}
                                  value={member.role}
                                  onChange={(e) =>
                                    void handleRoleChange(
                                      member.user_id,
                                      e.target.value as WorkspaceRole,
                                    )
                                  }
                                  className="min-h-[30px] rounded-md border border-[var(--nx-border)] bg-[var(--nx-surface)] px-2 text-xs text-[var(--nx-text)]"
                                >
                                  <option value="owner">owner</option>
                                  <option value="editor">editor</option>
                                  <option value="viewer">viewer</option>
                                </select>
                                <button
                                  type="button"
                                  onClick={() => void handleRemoveMember(member.user_id)}
                                  className="text-[var(--nx-danger)] hover:underline"
                                >
                                  Remove
                                </button>
                              </>
                            ) : (
                              <span className="font-mono uppercase text-[var(--nx-text-subtle)]">
                                {member.role}
                              </span>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </section>
            ) : null}
          </div>
        )}

        <section className="space-y-3">
          <div className="space-y-1">
            <h2 className="text-base font-semibold text-[var(--nx-text)]">
              Role permissions matrix
            </h2>
            <p className="text-xs text-[var(--nx-text-subtle)]">
              Enforced server-side inside FastAPI dependencies before querying PostgreSQL, pgvector,
              or Cloudflare R2.
            </p>
          </div>
          <div className="overflow-x-auto rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-[var(--nx-border)] text-xs text-[var(--nx-text-subtle)]">
                  <th className="px-5 py-3 font-medium">Action</th>
                  <th className="px-5 py-3 font-medium">Owner</th>
                  <th className="px-5 py-3 font-medium">Editor</th>
                  <th className="px-5 py-3 font-medium">Viewer</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--nx-border)]">
                {RBAC_MATRIX.map((row) => (
                  <tr key={row.capability}>
                    <td className="px-5 py-3 text-[var(--nx-text)]">{row.capability}</td>
                    <td className="px-5 py-3 text-xs font-medium text-[var(--nx-success)]">
                      {row.owner}
                    </td>
                    <td
                      className={`px-5 py-3 text-xs font-medium ${
                        row.editor === 'Allowed'
                          ? 'text-[var(--nx-success)]'
                          : 'text-[var(--nx-text-subtle)]'
                      }`}
                    >
                      {row.editor}
                    </td>
                    <td
                      className={`px-5 py-3 text-xs font-medium ${
                        row.viewer === 'Allowed'
                          ? 'text-[var(--nx-success)]'
                          : 'text-[var(--nx-text-subtle)]'
                      }`}
                    >
                      {row.viewer}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <Modal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="Create workspace"
        description="Calls POST /api/v1/workspaces. Owner is always derived from your verified Clerk JWT."
      >
        <form onSubmit={(e) => void handleCreateWorkspace(e)} className="space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="ws-name" className="block text-xs font-medium text-[var(--nx-text-muted)]">
              Workspace name
            </label>
            <input
              id="ws-name"
              type="text"
              value={wsName}
              onChange={(e) => setWsName(e.target.value)}
              placeholder="e.g., Semester 2 AI Notes"
              className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            />
          </div>

          <div className="space-y-1.5">
            <label htmlFor="ws-type" className="block text-xs font-medium text-[var(--nx-text-muted)]">
              Workspace type
            </label>
            <select
              id="ws-type"
              value={wsType}
              onChange={(e) => setWsType(e.target.value as WorkspaceType)}
              className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            >
              <option value="private">Private (only me)</option>
              <option value="shared">Shared (collaborative team)</option>
            </select>
          </div>

          <div className="space-y-1.5">
            <label htmlFor="ws-desc" className="block text-xs font-medium text-[var(--nx-text-muted)]">
              Description (optional)
            </label>
            <textarea
              id="ws-desc"
              rows={2}
              value={wsDescription}
              onChange={(e) => setWsDescription(e.target.value)}
              className="w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            />
          </div>

          {wsFeedback ? (
            <p
              className={`rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs ${
                wsFeedback.kind === 'error' ? 'text-[var(--nx-danger)]' : 'text-[var(--nx-success)]'
              }`}
            >
              {wsFeedback.text}
            </p>
          ) : null}

          <div className="flex justify-end gap-3 pt-2">
            <button
              type="button"
              onClick={() => setCreateOpen(false)}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
            >
              {submitting ? 'Creating...' : 'Create workspace'}
            </button>
          </div>
        </form>
      </Modal>

      <Modal
        open={inviteOpen}
        onClose={() => setInviteOpen(false)}
        title="Invite member"
        description="Generates an expiring, SHA-256-hashed invitation token inside FastAPI."
      >
        <form onSubmit={(e) => void handleInviteMember(e)} className="space-y-4">
          <div className="space-y-1.5">
            <label
              htmlFor="invite-email"
              className="block text-xs font-medium text-[var(--nx-text-muted)]"
            >
              Collaborator email
            </label>
            <input
              id="invite-email"
              type="email"
              value={inviteEmail}
              onChange={(e) => setInviteEmail(e.target.value)}
              placeholder="teammate@university.edu"
              className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            />
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="invite-role"
              className="block text-xs font-medium text-[var(--nx-text-muted)]"
            >
              Role
            </label>
            <select
              id="invite-role"
              value={inviteRole}
              onChange={(e) => setInviteRole(e.target.value as Exclude<WorkspaceRole, 'owner'>)}
              className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-sm text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            >
              <option value="viewer">Viewer (read-only + permitted AI features)</option>
              <option value="editor">Editor (upload & edit content)</option>
            </select>
          </div>

          {inviteFeedback ? (
            <p
              className={`rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs ${
                inviteFeedback.kind === 'error'
                  ? 'text-[var(--nx-danger)]'
                  : 'text-[var(--nx-success)]'
              }`}
            >
              {inviteFeedback.text}
            </p>
          ) : null}

          {generatedToken ? (
            <div className="space-y-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs">
              <span className="font-medium text-[var(--nx-text)]">
                One-time invitation token (only its SHA-256 hash is stored):
              </span>
              <p className="break-all font-mono text-[11px] text-[var(--nx-accent)]">
                {generatedToken}
              </p>
            </div>
          ) : null}

          <div className="flex justify-end gap-3 pt-2">
            <button
              type="button"
              onClick={() => setInviteOpen(false)}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
            >
              Close
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
            >
              Send invitation
            </button>
          </div>
        </form>
      </Modal>

      <Modal
        open={acceptOpen}
        onClose={() => setAcceptOpen(false)}
        title="Accept workspace invitation"
        description="Calls POST /api/v1/invitations/accept using your verified Clerk email."
      >
        <form onSubmit={(e) => void handleAcceptInvitation(e)} className="space-y-4">
          <div className="space-y-1.5">
            <label
              htmlFor="accept-token"
              className="block text-xs font-medium text-[var(--nx-text-muted)]"
            >
              Invitation token
            </label>
            <input
              id="accept-token"
              type="text"
              value={acceptToken}
              onChange={(e) => setAcceptToken(e.target.value)}
              placeholder="Paste token from workspace owner"
              className="min-h-[40px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 font-mono text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
            />
          </div>

          {acceptFeedback ? (
            <p
              className={`rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs ${
                acceptFeedback.kind === 'error'
                  ? 'text-[var(--nx-danger)]'
                  : 'text-[var(--nx-success)]'
              }`}
            >
              {acceptFeedback.text}
            </p>
          ) : null}

          <div className="flex justify-end gap-3 pt-2">
            <button
              type="button"
              onClick={() => setAcceptOpen(false)}
              className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
            >
              Close
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="min-h-[38px] rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--nx-accent-hover)] disabled:opacity-60"
            >
              Accept invitation
            </button>
          </div>
        </form>
      </Modal>

      <Modal
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        title="Delete workspace"
        description={
          deleteTarget
            ? `Permanently delete "${deleteTarget.name}" and its memberships?`
            : undefined
        }
      >
        <div className="flex justify-end gap-3 pt-2">
          <button
            type="button"
            onClick={() => setDeleteTarget(null)}
            className="min-h-[38px] rounded-lg border border-[var(--nx-border)] px-4 py-2 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={() => void handleDeleteWorkspace()}
            className="min-h-[38px] rounded-lg bg-[var(--nx-danger)] px-4 py-2 text-xs font-medium text-white hover:opacity-90 disabled:opacity-60"
          >
            {submitting ? 'Deleting...' : 'Delete workspace'}
          </button>
        </div>
      </Modal>
    </AppShell>
  );
}

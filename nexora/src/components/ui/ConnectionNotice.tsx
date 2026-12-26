import { RefreshCw, Unplug, CheckCircle2 } from 'lucide-react';
import { useApp } from '../../contexts/AppContext';
import { frontendEnv } from '../../lib/env';

interface ConnectionNoticeProps {
  feature: string;
  phase: string;
  compact?: boolean;
}

export function ConnectionNotice({ feature, phase, compact = false }: ConnectionNoticeProps) {
  const { backendStatus, refreshBackendStatus } = useApp();

  if (backendStatus.connected) {
    const dbStatus = backendStatus.data?.database;
    const isFullyConnected = dbStatus === 'connected';

    if (isFullyConnected) {
      if (compact) return null;
      return (
        <div className="flex flex-col gap-2 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] px-4 py-3 text-xs sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-center gap-2 text-[var(--nx-success)]">
            <CheckCircle2 className="h-4 w-4 shrink-0" />
            <span className="font-medium">
              FastAPI and database connected ({frontendEnv.apiBaseUrl})
            </span>
          </div>
          <button
            type="button"
            onClick={() => void refreshBackendStatus()}
            className="inline-flex items-center gap-1.5 text-[var(--nx-text-subtle)] transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Recheck
          </button>
        </div>
      );
    }

    return (
      <div
        className={`flex flex-col gap-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] sm:flex-row sm:items-center sm:justify-between ${
          compact ? 'px-4 py-3' : 'px-5 py-4'
        }`}
      >
        <div className="flex items-start gap-3">
          <Unplug className="mt-0.5 h-4 w-4 shrink-0 text-[var(--nx-warning)]" />
          <div className="space-y-0.5">
            <p className="text-sm font-medium text-[var(--nx-text)]">
              FastAPI running · Database {dbStatus ?? 'unconfigured'} ({feature})
            </p>
            <p className="text-xs leading-relaxed text-[var(--nx-text-subtle)]">
              The Phase 4 API responded at {frontendEnv.apiBaseUrl}, but Neon PostgreSQL is not
              connected yet ({phase}). No mock data is shown in place of real records.
            </p>
          </div>
        </div>

        <button
          type="button"
          onClick={() => void refreshBackendStatus()}
          disabled={backendStatus.loading}
          className="inline-flex min-h-[36px] items-center justify-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3.5 py-1.5 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] disabled:opacity-60 whitespace-nowrap shrink-0"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${backendStatus.loading ? 'animate-spin' : ''}`} />
          Recheck
        </button>
      </div>
    );
  }

  return (
    <div
      className={`flex flex-col gap-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] sm:flex-row sm:items-center sm:justify-between ${
        compact ? 'px-4 py-3' : 'px-5 py-4'
      }`}
    >
      <div className="flex items-start gap-3">
        <Unplug className="mt-0.5 h-4 w-4 shrink-0 text-[var(--nx-warning)]" />
        <div className="space-y-0.5">
          <p className="text-sm font-medium text-[var(--nx-text)]">
            {feature} not connected yet · Scheduled for {phase}
          </p>
          <p className="text-xs leading-relaxed text-[var(--nx-text-subtle)]">
            {backendStatus.loading
              ? `Checking FastAPI at ${frontendEnv.apiBaseUrl}...`
              : `No live FastAPI server responded at ${frontendEnv.apiBaseUrl}. No mock data is shown in place of real records.`}
          </p>
        </div>
      </div>

      <button
        type="button"
        onClick={() => void refreshBackendStatus()}
        disabled={backendStatus.loading}
        className="inline-flex min-h-[36px] items-center justify-center gap-1.5 rounded-lg border border-[var(--nx-border)] px-3.5 py-1.5 text-xs font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] disabled:opacity-60 whitespace-nowrap shrink-0"
      >
        <RefreshCw className={`h-3.5 w-3.5 ${backendStatus.loading ? 'animate-spin' : ''}`} />
        {backendStatus.loading ? 'Checking' : 'Retry connection'}
      </button>
    </div>
  );
}

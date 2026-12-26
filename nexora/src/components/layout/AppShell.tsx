import { useEffect, type ReactNode } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';
import {
  BookOpen,
  FolderKanban,
  LayoutDashboard,
  LogIn,
  Menu,
  MessageSquare,
  Moon,
  Network,
  RefreshCw,
  Search,
  Settings,
  Sun,
  X,
} from 'lucide-react';
import { ClerkUserButton, useClerkSession } from '../auth/ClerkAuthBridge';
import { useApp } from '../../contexts/AppContext';
import { useTheme } from '../../contexts/ThemeContext';

const NAV_ITEMS = [
  { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
  { to: '/knowledge', label: 'My Knowledge', icon: BookOpen },
  { to: '/workspaces', label: 'Workspaces', icon: FolderKanban },
  { to: '/assistant', label: 'AI Assistant', icon: MessageSquare },
  { to: '/search', label: 'Smart Search', icon: Search },
  { to: '/knowledge-graph', label: 'Knowledge Graph', icon: Network },
  { to: '/settings', label: 'Settings', icon: Settings },
];

interface AppShellProps {
  title: string;
  section?: string;
  actions?: ReactNode;
  children: ReactNode;
}

export function AppShell({ title, section = 'Workspace', actions, children }: AppShellProps) {
  const { theme, toggleTheme } = useTheme();
  const { backendStatus, refreshBackendStatus, mobileNavOpen, setMobileNavOpen } = useApp();
  const clerkSession = useClerkSession();
  const location = useLocation();

  useEffect(() => {
    setMobileNavOpen(false);
  }, [location.pathname, setMobileNavOpen]);

  const sidebarContent = (
    <div className="flex h-full flex-col justify-between bg-[var(--nx-surface)]">
      <div>
        <div className="flex h-16 items-center justify-between border-b border-[var(--nx-border)] px-5">
          <Link
            to="/"
            className="font-['Plus_Jakarta_Sans'] text-lg font-semibold tracking-tight text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            Nexora
          </Link>
          <button
            type="button"
            onClick={() => setMobileNavOpen(false)}
            aria-label="Close navigation"
            className="flex h-9 w-9 items-center justify-center rounded-lg text-[var(--nx-text-subtle)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)] lg:hidden"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <nav aria-label="Primary navigation" className="space-y-1 p-3">
          {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              className={({ isActive }) =>
                `flex min-h-[40px] items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors whitespace-nowrap shrink-0 ${
                  isActive
                    ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                    : 'text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]'
                }`
              }
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className="truncate">{label}</span>
            </NavLink>
          ))}
        </nav>
      </div>

      <div className="space-y-3 border-t border-[var(--nx-border)] p-4">
        <div className="flex items-center justify-between gap-2 text-xs">
          <span
            className={`font-medium ${
              backendStatus.connected && backendStatus.data?.database === 'connected'
                ? 'text-[var(--nx-success)]'
                : backendStatus.connected
                  ? 'text-[var(--nx-warning)]'
                  : 'text-[var(--nx-text-subtle)]'
            }`}
          >
            {backendStatus.loading
              ? 'Checking API...'
              : backendStatus.connected
                ? backendStatus.data?.database === 'connected'
                  ? 'API & DB connected'
                  : `API up · DB ${backendStatus.data?.database ?? 'unconfigured'}`
                : 'API disconnected'}
          </span>
          <button
            type="button"
            onClick={() => void refreshBackendStatus()}
            aria-label="Recheck FastAPI backend"
            className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--nx-text-subtle)] transition-colors hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${backendStatus.loading ? 'animate-spin' : ''}`} />
          </button>
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-[var(--nx-border)] pt-3">
          {clerkSession.isConfigured && clerkSession.isSignedIn ? (
            <div className="flex min-w-0 items-center gap-2.5">
              <ClerkUserButton />
              <span className="truncate text-xs font-medium text-[var(--nx-text-muted)]">
                {clerkSession.fullName || clerkSession.email || 'Signed in'}
              </span>
            </div>
          ) : (
            <Link
              to="/login"
              className="inline-flex items-center gap-2 text-xs font-medium text-[var(--nx-text-muted)] transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
            >
              <LogIn className="h-3.5 w-3.5" />
              {clerkSession.isConfigured ? 'Sign in' : 'Sign in (Clerk unset)'}
            </Link>
          )}
          <button
            type="button"
            onClick={toggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
            className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--nx-border)] text-[var(--nx-text-muted)] transition-colors hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)] shrink-0"
          >
            {theme === 'dark' ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
          </button>
        </div>
      </div>
    </div>
  );

  return (
    <div className="flex min-h-screen bg-[var(--nx-bg)] text-[var(--nx-text)]">
      {/* Desktop persistent sidebar */}
      <aside className="hidden w-[248px] shrink-0 border-r border-[var(--nx-border)] lg:sticky lg:top-0 lg:block lg:h-screen">
        {sidebarContent}
      </aside>

      {/* Mobile drawer overlay */}
      {mobileNavOpen ? (
        <div
          className="fixed inset-0 z-40 flex bg-slate-950/60 backdrop-blur-[2px] lg:hidden"
          onClick={(e) => {
            if (e.target === e.currentTarget) setMobileNavOpen(false);
          }}
        >
          <aside className="h-full w-[264px] border-r border-[var(--nx-border)] bg-[var(--nx-surface)] shadow-xl">
            {sidebarContent}
          </aside>
        </div>
      ) : null}

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-16 items-center justify-between gap-4 border-b border-[var(--nx-border)] bg-[var(--nx-bg)]/95 px-4 backdrop-blur-sm sm:px-6 lg:px-8">
          <div className="flex min-w-0 items-center gap-3">
            <button
              type="button"
              onClick={() => setMobileNavOpen(true)}
              aria-label="Open navigation menu"
              className="flex h-10 w-10 items-center justify-center rounded-lg border border-[var(--nx-border)] text-[var(--nx-text-muted)] hover:bg-[var(--nx-surface-elevated)] hover:text-[var(--nx-text)] lg:hidden shrink-0"
            >
              <Menu className="h-4 w-4" />
            </button>
            <div className="flex min-w-0 items-center gap-2 text-sm">
              <span className="hidden text-[var(--nx-text-subtle)] sm:inline whitespace-nowrap">
                {section}
              </span>
              <span className="hidden text-[var(--nx-text-subtle)] sm:inline" aria-hidden="true">
                /
              </span>
              <h1 className="truncate font-['Plus_Jakarta_Sans'] text-base font-semibold text-[var(--nx-text)]">
                {title}
              </h1>
            </div>
          </div>

          {actions ? <div className="flex items-center gap-2.5 shrink-0">{actions}</div> : null}
        </header>

        <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
          {children}
        </main>
      </div>
    </div>
  );
}

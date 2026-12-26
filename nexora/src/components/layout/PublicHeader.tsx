import { Link } from 'react-router-dom';

export function PublicHeader() {
  return (
    <header className="sticky top-0 z-30 border-b border-[var(--nx-border)] bg-[var(--nx-bg)]/95 backdrop-blur-sm">
      <div className="mx-auto flex h-16 max-w-6xl items-center justify-between gap-8 px-6">
        <Link
          to="/"
          className="font-['Plus_Jakarta_Sans'] text-lg font-semibold tracking-tight text-[var(--nx-text)] whitespace-nowrap shrink-0"
        >
          Nexora
        </Link>

        <nav className="hidden items-center gap-7 text-sm font-medium text-[var(--nx-text-muted)] md:flex">
          <a
            href="#capabilities"
            className="transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            Capabilities
          </a>
          <a
            href="#workflow"
            className="transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            Workflow
          </a>
          <a
            href="#security"
            className="transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            Security
          </a>
          <Link
            to="/dashboard"
            className="transition-colors hover:text-[var(--nx-text)] whitespace-nowrap shrink-0"
          >
            Workspace
          </Link>
        </nav>

        <Link
          to="/login"
          className="inline-flex min-h-[38px] items-center rounded-lg bg-[var(--nx-accent)] px-4 py-2 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] whitespace-nowrap shrink-0"
        >
          Sign in
        </Link>
      </div>
    </header>
  );
}

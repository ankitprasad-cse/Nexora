import { useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { SignIn, SignUp } from '@clerk/clerk-react';
import { ArrowLeft, ShieldAlert } from 'lucide-react';
import { frontendEnv } from '../lib/env';

interface AuthPageProps {
  mode: 'login' | 'register';
}

export function AuthPage({ mode }: AuthPageProps) {
  const isRegister = mode === 'register';
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setNotice(null);

    if (isRegister && fullName.trim().length < 2) {
      setError('Please enter your full name (at least 2 characters).');
      return;
    }
    if (!email.includes('@') || !email.includes('.')) {
      setError('Please enter a valid email address.');
      return;
    }
    if (password.length < 8) {
      setError('Password must be at least 8 characters.');
      return;
    }

    setNotice(
      'Clerk is not configured in this environment. Set VITE_CLERK_PUBLISHABLE_KEY in .env.local and CLERK_SECRET_KEY in backend/.env to enable real authentication.',
    );
  }

  return (
    <div className="flex min-h-screen flex-col bg-[var(--nx-bg)] text-[var(--nx-text)]">
      <div className="mx-auto flex w-full max-w-6xl items-center justify-between px-6 py-5">
        <Link
          to="/"
          className="inline-flex items-center gap-2 text-sm text-[var(--nx-text-muted)] transition-colors hover:text-[var(--nx-text)]"
        >
          <ArrowLeft className="h-4 w-4" />
          Back to Nexora
        </Link>
        <Link
          to="/"
          className="font-['Plus_Jakarta_Sans'] text-lg font-semibold tracking-tight text-[var(--nx-text)]"
        >
          Nexora
        </Link>
      </div>

      <main className="flex flex-1 items-center justify-center px-6 py-10">
        {frontendEnv.isClerkConfigured ? (
          <div className="flex w-full max-w-md flex-col items-center gap-5">
            {isRegister ? (
              <SignUp
                routing="hash"
                signInUrl="/login"
                fallbackRedirectUrl="/dashboard"
              />
            ) : (
              <SignIn
                routing="hash"
                signUpUrl="/register"
                fallbackRedirectUrl="/dashboard"
              />
            )}
            <Link
              to="/dashboard"
              className="text-xs text-[var(--nx-text-subtle)] hover:text-[var(--nx-text)]"
            >
              Return to workspace shell
            </Link>
          </div>
        ) : (
          <div className="w-full max-w-md space-y-6 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-7 sm:p-8">
            <div className="space-y-1.5">
              <h1 className="text-2xl font-semibold tracking-tight text-[var(--nx-text)]">
                {isRegister ? 'Create your Nexora account' : 'Sign in to Nexora'}
              </h1>
              <p className="text-sm text-[var(--nx-text-subtle)]">
                {isRegister
                  ? 'Start with a private workspace powered by Clerk authentication.'
                  : 'Access your private and shared knowledge workspaces.'}
              </p>
            </div>

            <div className="flex items-start gap-2.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface-elevated)] p-3.5 text-xs leading-relaxed text-[var(--nx-text-muted)]">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-[var(--nx-warning)]" />
              <span>
                Clerk integration is ready, but{' '}
                <span className="font-mono">VITE_CLERK_PUBLISHABLE_KEY</span> is not configured in
                this environment. This fallback form validates inputs locally and never fakes a
                session or stores passwords.
              </span>
            </div>

            <form onSubmit={handleSubmit} className="space-y-4" noValidate>
              {isRegister ? (
                <div className="space-y-1.5">
                  <label
                    htmlFor="auth-fullname"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Full name
                  </label>
                  <input
                    id="auth-fullname"
                    type="text"
                    autoComplete="name"
                    value={fullName}
                    onChange={(e) => setFullName(e.target.value)}
                    placeholder="Alex Sharma"
                    className="min-h-[42px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
                  />
                </div>
              ) : null}

              <div className="space-y-1.5">
                <label
                  htmlFor="auth-email"
                  className="block text-xs font-medium text-[var(--nx-text-muted)]"
                >
                  Email address
                </label>
                <input
                  id="auth-email"
                  type="email"
                  autoComplete="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="you@university.edu"
                  className="min-h-[42px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
                />
              </div>

              <div className="space-y-1.5">
                <label
                  htmlFor="auth-password"
                  className="block text-xs font-medium text-[var(--nx-text-muted)]"
                >
                  Password
                </label>
                <input
                  id="auth-password"
                  type="password"
                  autoComplete={isRegister ? 'new-password' : 'current-password'}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="At least 8 characters"
                  className="min-h-[42px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3.5 text-sm text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none"
                />
              </div>

              {error ? (
                <p className="text-xs font-medium text-[var(--nx-danger)]" role="alert">
                  {error}
                </p>
              ) : null}

              {notice ? (
                <p
                  className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs leading-relaxed text-[var(--nx-text-muted)]"
                  role="status"
                >
                  {notice}
                </p>
              ) : null}

              <button
                type="submit"
                className="min-h-[42px] w-full rounded-lg bg-[var(--nx-accent)] px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)]"
              >
                {isRegister ? 'Continue with Clerk' : 'Sign in with Clerk'}
              </button>
            </form>

            <div className="flex flex-col gap-2 border-t border-[var(--nx-border)] pt-4 text-center text-xs text-[var(--nx-text-subtle)]">
              <p>
                {isRegister ? 'Already have an account? ' : 'New to Nexora? '}
                <Link
                  to={isRegister ? '/login' : '/register'}
                  className="font-medium text-[var(--nx-accent)] hover:underline"
                >
                  {isRegister ? 'Sign in' : 'Create an account'}
                </Link>
              </p>
              <Link to="/dashboard" className="hover:text-[var(--nx-text)]">
                Preview disconnected workspace shell
              </Link>
            </div>
          </div>
        )}
      </main>
    </div>
  );
}

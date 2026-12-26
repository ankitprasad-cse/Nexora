import { useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, FileText, Layers, Lock, Moon, Sun } from 'lucide-react';
import { PublicHeader } from '../components/layout/PublicHeader';
import { useTheme } from '../contexts/ThemeContext';

const HERO_IMAGE = '/src/assets/images/nexora_hero_library_1797660723642.jpg';

const CAPABILITIES = [
  {
    number: '01',
    title: 'Multi-Format Document Library',
    description:
      'Upload PDF, DOCX, PPTX, TXT, and Markdown files into Cloudflare R2 with server-side validation, persistent processing jobs, and retry controls.',
  },
  {
    number: '02',
    title: 'Citation-Grounded Knowledge Chat',
    description:
      'Ask questions scoped to a document, collection, or authorized workspace. Responses retrieve pgvector chunks and return page or slide references.',
  },
  {
    number: '03',
    title: 'Isolated General AI Mode',
    description:
      'Switch cleanly to general-purpose learning without querying private documents or mixing chat histories across modes.',
  },
  {
    number: '04',
    title: 'Hybrid Search and Study Tools',
    description:
      'Combine semantic vector search and keyword matching, generate summaries and quizzes, compare multiple sources, and inspect your knowledge graph.',
  },
];

const PIPELINE_STEPS = [
  { label: '01. Upload & Validate', detail: 'Extension, MIME signature, and size checked before storage.' },
  { label: '02. Store in R2', detail: 'Original files stay private behind short-lived presigned URLs.' },
  { label: '03. Parse & Chunk', detail: 'Extract text with page, slide, and heading metadata intact.' },
  { label: '04. Embed & Index', detail: '1,536-dim gemini-embedding-2 vectors stored in Neon pgvector.' },
];

export function LandingPage() {
  const { theme, toggleTheme } = useTheme();
  const [imageError, setImageError] = useState(false);

  return (
    <div className="min-h-screen bg-[var(--nx-bg)] text-[var(--nx-text)]">
      <PublicHeader />

      <main>
        {/* Hero */}
        <section className="mx-auto max-w-6xl px-6 py-16 lg:py-20">
          <div className="grid items-stretch gap-10 lg:grid-cols-12 lg:gap-12">
            <div className="flex flex-col justify-center space-y-6 lg:col-span-6">
              <p className="text-sm font-medium text-[var(--nx-accent)]">
                Your Knowledge. Beyond Limits.
              </p>
              <h1 className="text-4xl font-semibold leading-[1.12] tracking-tight text-[var(--nx-text)] sm:text-5xl">
                A grounded workspace for your documents and research.
              </h1>
              <p className="max-w-xl text-base leading-relaxed text-[var(--nx-text-muted)]">
                Nexora organizes notes, papers, and slide decks into private or shared workspaces
                backed by Python FastAPI, Neon PostgreSQL with pgvector, Clerk authentication,
                Cloudflare R2 storage, and Google Gemini.
              </p>
              <div className="flex flex-wrap items-center gap-4 pt-2">
                <Link
                  to="/dashboard"
                  className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-6 py-2.5 text-sm font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] whitespace-nowrap shrink-0"
                >
                  Open workspace shell
                  <ArrowRight className="h-4 w-4" />
                </Link>
                <Link
                  to="/register"
                  className="inline-flex min-h-[44px] items-center rounded-lg border border-[var(--nx-border)] px-6 py-2.5 text-sm font-medium text-[var(--nx-text)] transition-colors hover:bg-[var(--nx-surface-elevated)] whitespace-nowrap shrink-0"
                >
                  Create account
                </Link>
              </div>
              <p className="text-xs text-[var(--nx-text-subtle)]">
                PDF · DOCX · PPTX · TXT · Markdown
              </p>
            </div>

            <div className="lg:col-span-6">
              <div className="relative h-full min-h-[260px] overflow-hidden rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
                {!imageError ? (
                  <img
                    src={HERO_IMAGE}
                    alt="Minimalist research desk with layered smoked-glass document dividers at twilight"
                    referrerPolicy="no-referrer"
                    onError={() => setImageError(true)}
                    className="h-full w-full object-cover"
                  />
                ) : (
                  <div className="flex h-full w-full flex-col items-center justify-center gap-3 bg-gradient-to-br from-[#0f172a] via-[#121a30] to-[#1e1b4b] p-8 text-center">
                    <Layers className="h-10 w-10 text-[#a78bfa]" />
                    <p className="text-sm font-medium text-slate-200">
                      Structured knowledge retrieval
                    </p>
                  </div>
                )}
              </div>
            </div>
          </div>
        </section>

        {/* Capabilities */}
        <section id="capabilities" className="border-t border-[var(--nx-border)]">
          <div className="mx-auto max-w-6xl px-6 py-16 lg:py-20 space-y-10">
            <div className="max-w-2xl space-y-2">
              <h2 className="text-3xl font-semibold tracking-tight text-[var(--nx-text)]">
                Built for accurate retrieval, not guesswork
              </h2>
              <p className="text-base text-[var(--nx-text-muted)]">
                Every workflow keeps document sources, workspace boundaries, and model modes
                explicit.
              </p>
            </div>

            <div className="grid gap-x-10 gap-y-10 md:grid-cols-2">
              {CAPABILITIES.map((item) => (
                <div
                  key={item.number}
                  className="space-y-2.5 border-t border-[var(--nx-border)] pt-6"
                >
                  <p className="font-mono text-xs tabular-nums text-[var(--nx-accent)]">
                    {item.number}
                  </p>
                  <h3 className="text-lg font-semibold text-[var(--nx-text)]">{item.title}</h3>
                  <p className="text-sm leading-relaxed text-[var(--nx-text-muted)]">
                    {item.description}
                  </p>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* Workflow */}
        <section id="workflow" className="border-t border-[var(--nx-border)] bg-[var(--nx-surface)]/50">
          <div className="mx-auto max-w-6xl px-6 py-16 lg:py-20 space-y-10">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
              <div className="max-w-2xl space-y-2">
                <h2 className="text-3xl font-semibold tracking-tight text-[var(--nx-text)]">
                  Ingestion pipeline
                </h2>
                <p className="text-base text-[var(--nx-text-muted)]">
                  Each uploaded file moves through tracked, retryable stages before answering
                  questions.
                </p>
              </div>
              <FileText className="hidden h-6 w-6 text-[var(--nx-text-subtle)] sm:block" />
            </div>

            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              {PIPELINE_STEPS.map((step) => (
                <div
                  key={step.label}
                  className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] p-5 space-y-2"
                >
                  <h3 className="text-sm font-semibold text-[var(--nx-text)]">{step.label}</h3>
                  <p className="text-xs leading-relaxed text-[var(--nx-text-subtle)]">
                    {step.detail}
                  </p>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* Security */}
        <section id="security" className="border-t border-[var(--nx-border)]">
          <div className="mx-auto grid max-w-6xl gap-10 px-6 py-16 lg:grid-cols-12 lg:py-20">
            <div className="space-y-3 lg:col-span-5">
              <Lock className="h-5 w-5 text-[var(--nx-accent)]" />
              <h2 className="text-3xl font-semibold tracking-tight text-[var(--nx-text)]">
                Workspace isolation enforced on the server
              </h2>
              <p className="text-sm leading-relaxed text-[var(--nx-text-muted)]">
                Frontend UI controls never replace backend authorization. Every planned FastAPI
                endpoint verifies Clerk JWT signatures and active workspace membership before
                touching PostgreSQL, pgvector, or Cloudflare R2.
              </p>
            </div>
            <div className="divide-y divide-[var(--nx-border)] rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)] lg:col-span-7">
              <div className="px-6 py-4">
                <p className="text-sm font-medium text-[var(--nx-text)]">Private & shared RBAC</p>
                <p className="mt-1 text-xs text-[var(--nx-text-subtle)]">
                  Explicit OWNER, EDITOR, and VIEWER roles verified on every workspace route.
                </p>
              </div>
              <div className="px-6 py-4">
                <p className="text-sm font-medium text-[var(--nx-text)]">Server-side Gemini keys</p>
                <p className="mt-1 text-xs text-[var(--nx-text-subtle)]">
                  Model calls use verified active IDs (gemini-helium and gemini-embedding-2) solely
                  inside FastAPI.
                </p>
              </div>
              <div className="px-6 py-4">
                <p className="text-sm font-medium text-[var(--nx-text)]">Prompt-injection defense</p>
                <p className="mt-1 text-xs text-[var(--nx-text-subtle)]">
                  Retrieved document excerpts are delimited strictly as untrusted reference text,
                  never as system instructions.
                </p>
              </div>
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-[var(--nx-border)]">
        <div className="mx-auto flex max-w-6xl flex-col gap-4 px-6 py-8 text-xs text-[var(--nx-text-subtle)] sm:flex-row sm:items-center sm:justify-between">
          <span>Nexora · Your Knowledge. Beyond Limits.</span>
          <div className="flex flex-wrap items-center gap-6">
            <Link to="/login" className="hover:text-[var(--nx-text)]">
              Sign in
            </Link>
            <Link to="/dashboard" className="hover:text-[var(--nx-text)]">
              Workspace
            </Link>
            <button
              type="button"
              onClick={toggleTheme}
              className="inline-flex items-center gap-1.5 hover:text-[var(--nx-text)]"
            >
              {theme === 'dark' ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
              {theme === 'dark' ? 'Light theme' : 'Dark theme'}
            </button>
          </div>
        </div>
      </footer>
    </div>
  );
}

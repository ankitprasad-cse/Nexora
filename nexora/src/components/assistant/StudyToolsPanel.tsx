import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  FileText,
  GitCompare,
  ListChecks,
  RotateCcw,
  XCircle,
} from 'lucide-react';
import { EmptyState } from '../ui/EmptyState';
import { aiToolsApi, documentsApi } from '../../lib/services';
import {
  clampQuizQuestionCount,
  formatCoverageLabel,
  MAX_COMPARE_DOCS,
  MAX_COMPARE_PROMPT_CHARS,
  MAX_FOCUS_CHARS,
  MAX_QUIZ_QUESTIONS,
  MIN_QUIZ_QUESTIONS,
  scoreQuiz,
  studyExcerptTypeLabel,
  toggleCompareDocument,
  validateCompareInput,
} from '../../lib/studyToolsHelpers';
import type {
  DocumentComparisonResponse,
  DocumentRecord,
  DocumentSummaryResponse,
  QuizDifficulty,
  QuizGenerationResponse,
  StudyCitation,
  Workspace,
} from '../../types/api';

export type StudyToolTab = 'summarize' | 'quiz' | 'compare';

interface StudyToolsPanelProps {
  workspaceId: string | null;
  workspaces: Workspace[];
  onWorkspaceChange: (workspaceId: string | null) => void;
  canQueryBackend: boolean;
  activeTool: StudyToolTab;
  onToolChange: (tool: StudyToolTab) => void;
}

const OPTION_LETTERS = ['A', 'B', 'C', 'D'] as const;

function CitationCard({ citation }: { citation: StudyCitation }) {
  return (
    <div className="rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3 space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="font-medium text-[var(--nx-text)]">
          [{citation.source_ref}] {citation.document_title}
        </span>
        <span className="text-[11px] text-[var(--nx-text-subtle)]">
          {studyExcerptTypeLabel(citation.excerpt_type)}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-[var(--nx-text-subtle)]">
        {citation.page_or_slide_number !== null ? (
          <span>Page/Slide {citation.page_or_slide_number}</span>
        ) : null}
        {citation.heading_path ? <span>{citation.heading_path}</span> : null}
      </div>
      <p className="whitespace-pre-wrap text-xs leading-relaxed text-[var(--nx-text-muted)]">
        {citation.excerpt}
      </p>
    </div>
  );
}

export function StudyToolsPanel({
  workspaceId,
  workspaces,
  onWorkspaceChange,
  canQueryBackend,
  activeTool,
  onToolChange,
}: StudyToolsPanelProps) {
  const [indexedDocs, setIndexedDocs] = useState<DocumentRecord[]>([]);
  const [loadingDocs, setLoadingDocs] = useState(false);
  const [docsError, setDocsError] = useState<string | null>(null);

  // Summary state
  const [summaryDocId, setSummaryDocId] = useState('');
  const [summaryFocus, setSummaryFocus] = useState('');
  const [summarizing, setSummarizing] = useState(false);
  const [summaryResult, setSummaryResult] = useState<DocumentSummaryResponse | null>(null);
  const [summaryError, setSummaryError] = useState<string | null>(null);

  // Quiz state
  const [quizDocId, setQuizDocId] = useState('');
  const [quizCount, setQuizCount] = useState(5);
  const [quizDifficulty, setQuizDifficulty] = useState<QuizDifficulty>('medium');
  const [quizFocus, setQuizFocus] = useState('');
  const [generatingQuiz, setGeneratingQuiz] = useState(false);
  const [quizResult, setQuizResult] = useState<QuizGenerationResponse | null>(null);
  const [quizError, setQuizError] = useState<string | null>(null);
  const [selectedAnswers, setSelectedAnswers] = useState<Record<number, number>>({});
  const [quizSubmitted, setQuizSubmitted] = useState(false);

  // Compare state
  const [compareDocIds, setCompareDocIds] = useState<string[]>([]);
  const [comparePrompt, setComparePrompt] = useState('');
  const [useComplexModel, setUseComplexModel] = useState(false);
  const [comparing, setComparing] = useState(false);
  const [compareResult, setCompareResult] = useState<DocumentComparisonResponse | null>(null);
  const [compareError, setCompareError] = useState<string | null>(null);

  const reqSeqRef = useRef(0);

  const docTitleById = useMemo(() => {
    const map = new Map<string, string>();
    for (const doc of indexedDocs) {
      map.set(doc.id, doc.title);
    }
    return map;
  }, [indexedDocs]);

  useEffect(() => {
    // Invalidate in-flight study requests when workspace changes.
    reqSeqRef.current += 1;
    setSummarizing(false);
    setGeneratingQuiz(false);
    setComparing(false);
    setSummaryDocId('');
    setSummaryResult(null);
    setSummaryError(null);
    setQuizDocId('');
    setQuizResult(null);
    setQuizError(null);
    setSelectedAnswers({});
    setQuizSubmitted(false);
    setCompareDocIds([]);
    setCompareResult(null);
    setCompareError(null);
    setDocsError(null);

    if (!canQueryBackend || !workspaceId) {
      setIndexedDocs([]);
      setLoadingDocs(false);
      return;
    }

    let cancelled = false;
    setLoadingDocs(true);
    void (async () => {
      const res = await documentsApi.list(workspaceId, {
        upload_status: 'uploaded',
        processing_status: 'indexed',
        sort: 'title',
        limit: 100,
      });
      if (cancelled) return;
      setLoadingDocs(false);
      if (!res.ok) {
        setIndexedDocs([]);
        setDocsError(res.error.message);
        return;
      }
      setIndexedDocs(res.data);
    })();

    return () => {
      cancelled = true;
    };
  }, [canQueryBackend, workspaceId]);

  const handleSummarize = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      setSummaryError(null);
      if (!workspaceId) {
        setSummaryError('Connect to FastAPI and select an authorized workspace first.');
        return;
      }
      if (!summaryDocId) {
        setSummaryError('Select an indexed document to summarize.');
        return;
      }
      const seq = reqSeqRef.current + 1;
      reqSeqRef.current = seq;
      setSummarizing(true);
      const focus = summaryFocus.trim();
      const res = await aiToolsApi.summarize(
        workspaceId,
        summaryDocId,
        focus ? { focus } : undefined,
      );
      if (reqSeqRef.current !== seq) return;
      setSummarizing(false);
      if (!res.ok) {
        setSummaryResult(null);
        setSummaryError(res.error.message);
        return;
      }
      setSummaryResult(res.data);
    },
    [workspaceId, summaryDocId, summaryFocus],
  );

  const handleGenerateQuiz = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      setQuizError(null);
      if (!workspaceId) {
        setQuizError('Connect to FastAPI and select an authorized workspace first.');
        return;
      }
      if (!quizDocId) {
        setQuizError('Select an indexed document to generate a quiz.');
        return;
      }
      const seq = reqSeqRef.current + 1;
      reqSeqRef.current = seq;
      setGeneratingQuiz(true);
      setSelectedAnswers({});
      setQuizSubmitted(false);
      const focus = quizFocus.trim();
      const res = await aiToolsApi.generateQuiz(workspaceId, quizDocId, {
        question_count: clampQuizQuestionCount(quizCount),
        difficulty: quizDifficulty,
        focus: focus || undefined,
      });
      if (reqSeqRef.current !== seq) return;
      setGeneratingQuiz(false);
      if (!res.ok) {
        setQuizResult(null);
        setQuizError(res.error.message);
        return;
      }
      setQuizResult(res.data);
    },
    [workspaceId, quizDocId, quizCount, quizDifficulty, quizFocus],
  );

  const handleCompare = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      setCompareError(null);
      if (!workspaceId) {
        setCompareError('Connect to FastAPI and select an authorized workspace first.');
        return;
      }
      const validation = validateCompareInput(compareDocIds, comparePrompt);
      if (!validation.ok) {
        setCompareError(validation.error);
        return;
      }
      const seq = reqSeqRef.current + 1;
      reqSeqRef.current = seq;
      setComparing(true);
      const res = await aiToolsApi.compare(workspaceId, {
        document_ids: compareDocIds,
        prompt: validation.cleanedPrompt,
        use_complex_model: useComplexModel,
      });
      if (reqSeqRef.current !== seq) return;
      setComparing(false);
      if (!res.ok) {
        setCompareResult(null);
        setCompareError(res.error.message);
        return;
      }
      setCompareResult(res.data);
    },
    [workspaceId, compareDocIds, comparePrompt, useComplexModel],
  );

  const quizScore = useMemo(
    () => (quizResult ? scoreQuiz(quizResult.questions, selectedAnswers) : null),
    [quizResult, selectedAnswers],
  );

  return (
    <section className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-surface)]">
      <div className="flex flex-col gap-3 border-b border-[var(--nx-border)] px-5 py-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="inline-flex flex-wrap items-center gap-1 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-1">
          {(
            [
              { id: 'summarize', label: 'Summarization', icon: FileText },
              { id: 'quiz', label: 'Quiz Generator', icon: ListChecks },
              { id: 'compare', label: 'Compare Documents', icon: GitCompare },
            ] as const
          ).map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => onToolChange(id)}
              aria-pressed={activeTool === id}
              className={`inline-flex min-h-[32px] items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors whitespace-nowrap shrink-0 ${
                activeTool === id
                  ? 'bg-[var(--nx-accent-soft)] text-[var(--nx-accent)]'
                  : 'text-[var(--nx-text-muted)] hover:text-[var(--nx-text)]'
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          ))}
        </div>

        {canQueryBackend && workspaces.length > 0 ? (
          <select
            value={workspaceId ?? ''}
            onChange={(e) => onWorkspaceChange(e.target.value || null)}
            aria-label="Workspace"
            className="min-h-[34px] rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-2.5 text-xs font-medium text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none"
          >
            {workspaces.map((ws) => (
              <option key={ws.id} value={ws.id}>
                {ws.name}
              </option>
            ))}
          </select>
        ) : null}
      </div>

      <div className="p-5 space-y-5">
        {docsError ? (
          <p className="text-xs text-[var(--nx-danger)]" role="alert">
            Could not load indexed documents: {docsError}
          </p>
        ) : null}

        {activeTool === 'summarize' ? (
          <div className="space-y-5">
            <form onSubmit={(e) => void handleSummarize(e)} className="space-y-4">
              <div className="grid gap-4 md:grid-cols-2">
                <div className="space-y-1.5">
                  <label
                    htmlFor="summary-doc"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Indexed document
                  </label>
                  <select
                    id="summary-doc"
                    value={summaryDocId}
                    disabled={loadingDocs || summarizing}
                    onChange={(e) => setSummaryDocId(e.target.value)}
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  >
                    <option value="">
                      {loadingDocs ? 'Loading documents...' : 'Select an indexed document...'}
                    </option>
                    {indexedDocs.map((doc) => (
                      <option key={doc.id} value={doc.id}>
                        {doc.title} ({doc.format.toUpperCase()})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor="summary-focus"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Optional focus
                  </label>
                  <input
                    id="summary-focus"
                    type="text"
                    maxLength={MAX_FOCUS_CHARS}
                    value={summaryFocus}
                    disabled={summarizing}
                    onChange={(e) => setSummaryFocus(e.target.value)}
                    placeholder="e.g., key findings, methodology, or risks..."
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  />
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3">
                <p className="text-xs text-[var(--nx-text-subtle)]">
                  Generates a structured, source-grounded summary strictly from authorized chunks.
                </p>
                <button
                  type="submit"
                  disabled={summarizing}
                  className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap"
                >
                  <FileText className="h-3.5 w-3.5" />
                  {summarizing ? 'Summarizing...' : 'Generate summary'}
                </button>
              </div>

              {summaryError ? (
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-danger)]" role="alert">
                  <span>{summaryError}</span>
                  {summaryDocId ? (
                    <button
                      type="button"
                      onClick={() => void handleSummarize()}
                      className="inline-flex items-center gap-1 rounded-md border border-[var(--nx-border)] px-2.5 py-1 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                    >
                      <RotateCcw className="h-3 w-3" />
                      Retry
                    </button>
                  ) : null}
                </div>
              ) : null}
            </form>

            {!summaryResult ? (
              <EmptyState
                icon={FileText}
                title="No document summary generated"
                description={
                  canQueryBackend
                    ? 'Select an indexed document above to produce a grounded summary, key points, takeaways, and verifiable excerpts.'
                    : 'Sign in and connect to FastAPI to summarize indexed workspace documents.'
                }
              />
            ) : (
              <div className="space-y-5 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-bg)] p-5">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--nx-border)] pb-3">
                  <div>
                    <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                      {summaryResult.document_title}
                    </h3>
                    <p className="text-[11px] text-[var(--nx-text-subtle)]">
                      Coverage: {formatCoverageLabel(summaryResult.coverage)} · Model:{' '}
                      <span className="font-mono">{summaryResult.model}</span>
                    </p>
                  </div>
                </div>

                {summaryResult.insufficient_evidence ? (
                  <div className="flex items-start gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3 text-xs text-[var(--nx-text-muted)]">
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--nx-text-subtle)]" />
                    <span>{summaryResult.summary}</span>
                  </div>
                ) : (
                  <>
                    <div className="space-y-1.5">
                      <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                        Summary
                      </h4>
                      <p className="whitespace-pre-wrap text-sm leading-relaxed text-[var(--nx-text)]">
                        {summaryResult.summary}
                      </p>
                    </div>

                    {summaryResult.key_points.length > 0 ? (
                      <div className="space-y-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Key points
                        </h4>
                        <ul className="list-disc space-y-1.5 pl-5 text-sm leading-relaxed text-[var(--nx-text-muted)]">
                          {summaryResult.key_points.map((pt, idx) => (
                            <li key={idx}>{pt}</li>
                          ))}
                        </ul>
                      </div>
                    ) : null}

                    {summaryResult.takeaways.length > 0 ? (
                      <div className="space-y-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Takeaways
                        </h4>
                        <ul className="list-disc space-y-1.5 pl-5 text-sm leading-relaxed text-[var(--nx-text-muted)]">
                          {summaryResult.takeaways.map((item, idx) => (
                            <li key={idx}>{item}</li>
                          ))}
                        </ul>
                      </div>
                    ) : null}

                    {summaryResult.citations.length > 0 ? (
                      <div className="space-y-2 border-t border-[var(--nx-border)] pt-4">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Sources ({summaryResult.citations.length})
                        </h4>
                        <div className="grid gap-2">
                          {summaryResult.citations.map((cit) => (
                            <CitationCard key={cit.chunk_id} citation={cit} />
                          ))}
                        </div>
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            )}
          </div>
        ) : activeTool === 'quiz' ? (
          <div className="space-y-5">
            <form onSubmit={(e) => void handleGenerateQuiz(e)} className="space-y-4">
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
                <div className="space-y-1.5 sm:col-span-2">
                  <label
                    htmlFor="quiz-doc"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Indexed document
                  </label>
                  <select
                    id="quiz-doc"
                    value={quizDocId}
                    disabled={loadingDocs || generatingQuiz}
                    onChange={(e) => setQuizDocId(e.target.value)}
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  >
                    <option value="">
                      {loadingDocs ? 'Loading documents...' : 'Select an indexed document...'}
                    </option>
                    {indexedDocs.map((doc) => (
                      <option key={doc.id} value={doc.id}>
                        {doc.title} ({doc.format.toUpperCase()})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor="quiz-count"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Questions ({MIN_QUIZ_QUESTIONS}–{MAX_QUIZ_QUESTIONS})
                  </label>
                  <input
                    id="quiz-count"
                    type="number"
                    min={MIN_QUIZ_QUESTIONS}
                    max={MAX_QUIZ_QUESTIONS}
                    value={quizCount}
                    disabled={generatingQuiz}
                    onChange={(e) => setQuizCount(Number(e.target.value))}
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  />
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor="quiz-difficulty"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Difficulty
                  </label>
                  <select
                    id="quiz-difficulty"
                    value={quizDifficulty}
                    disabled={generatingQuiz}
                    onChange={(e) => setQuizDifficulty(e.target.value as QuizDifficulty)}
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  >
                    <option value="easy">Easy</option>
                    <option value="medium">Medium</option>
                    <option value="hard">Hard</option>
                  </select>
                </div>
              </div>

              <div className="grid gap-3 sm:grid-cols-[1fr_auto] sm:items-end">
                <div className="space-y-1.5">
                  <label
                    htmlFor="quiz-focus"
                    className="block text-xs font-medium text-[var(--nx-text-muted)]"
                  >
                    Optional topic focus
                  </label>
                  <input
                    id="quiz-focus"
                    type="text"
                    maxLength={MAX_FOCUS_CHARS}
                    value={quizFocus}
                    disabled={generatingQuiz}
                    onChange={(e) => setQuizFocus(e.target.value)}
                    placeholder="e.g., definitions, equations, or chapter 3 concepts..."
                    className="min-h-[38px] w-full rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 text-xs text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                  />
                </div>
                <button
                  type="submit"
                  disabled={generatingQuiz}
                  className="inline-flex min-h-[38px] items-center justify-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap"
                >
                  <ListChecks className="h-3.5 w-3.5" />
                  {generatingQuiz ? 'Generating...' : 'Generate quiz'}
                </button>
              </div>

              {quizError ? (
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-danger)]" role="alert">
                  <span>{quizError}</span>
                  {quizDocId ? (
                    <button
                      type="button"
                      onClick={() => void handleGenerateQuiz()}
                      className="inline-flex items-center gap-1 rounded-md border border-[var(--nx-border)] px-2.5 py-1 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                    >
                      <RotateCcw className="h-3 w-3" />
                      Retry
                    </button>
                  ) : null}
                </div>
              ) : null}
            </form>

            {!quizResult ? (
              <EmptyState
                icon={ListChecks}
                title="No quiz generated yet"
                description={
                  canQueryBackend
                    ? 'Pick an indexed document, question count, and difficulty to build a grounded interactive quiz.'
                    : 'Sign in and connect to FastAPI to generate quizzes from your documents.'
                }
              />
            ) : quizResult.insufficient_evidence ? (
              <div className="flex items-start gap-2 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4 text-xs text-[var(--nx-text-muted)]">
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--nx-text-subtle)]" />
                <span>
                  {quizResult.notice ??
                    'Insufficient evidence to generate grounded quiz questions from this document.'}
                </span>
              </div>
            ) : (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-text-subtle)]">
                  <span>
                    <span className="font-semibold text-[var(--nx-text)]">
                      {quizResult.document_title}
                    </span>
                    {' · '}
                    {quizResult.returned_count} question(s) · {quizResult.difficulty} ·{' '}
                    {formatCoverageLabel(quizResult.coverage)}
                  </span>
                  <span className="font-mono text-[11px]">{quizResult.model}</span>
                </div>

                {quizResult.notice ? (
                  <div className="flex items-start gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3 text-xs text-[var(--nx-text-muted)]">
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--nx-text-subtle)]" />
                    <span>{quizResult.notice}</span>
                  </div>
                ) : null}

                {quizSubmitted && quizScore ? (
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4">
                    <div className="space-y-0.5">
                      <p className="text-sm font-semibold text-[var(--nx-text)]">
                        Score: {quizScore.correct} / {quizScore.total} ({quizScore.percentage}%)
                      </p>
                      <p className="text-xs text-[var(--nx-text-subtle)]">
                        {quizScore.answered} of {quizScore.total} questions answered. Review source
                        explanations below.
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedAnswers({});
                        setQuizSubmitted(false);
                      }}
                      className="inline-flex min-h-[34px] items-center gap-1.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] px-3 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      Retake quiz
                    </button>
                  </div>
                ) : null}

                <div className="space-y-4">
                  {quizResult.questions.map((q, qIdx) => {
                    const picked = selectedAnswers[qIdx];
                    const isCorrect = picked === q.correct_index;

                    return (
                      <article
                        key={qIdx}
                        className="rounded-xl border border-[var(--nx-border)] bg-[var(--nx-bg)] p-4 space-y-3"
                      >
                        <div className="flex items-start justify-between gap-3">
                          <h3 className="text-sm font-medium text-[var(--nx-text)]">
                            {qIdx + 1}. {q.question}
                          </h3>
                          {quizSubmitted ? (
                            isCorrect ? (
                              <span className="inline-flex items-center gap-1 text-xs font-medium text-[var(--nx-accent)] shrink-0">
                                <CheckCircle2 className="h-4 w-4" />
                                Correct
                              </span>
                            ) : (
                              <span className="inline-flex items-center gap-1 text-xs font-medium text-[var(--nx-danger)] shrink-0">
                                <XCircle className="h-4 w-4" />
                                Incorrect
                              </span>
                            )
                          ) : null}
                        </div>

                        <div className="grid gap-2">
                          {q.options.map((opt, oIdx) => {
                            const selected = picked === oIdx;
                            const isAnswer = oIdx === q.correct_index;
                            let borderClass =
                              'border-[var(--nx-border)] bg-[var(--nx-surface)] text-[var(--nx-text)]';
                            if (!quizSubmitted && selected) {
                              borderClass =
                                'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-text)]';
                            } else if (quizSubmitted && isAnswer) {
                              borderClass =
                                'border-[var(--nx-accent)] bg-[var(--nx-accent-soft)] text-[var(--nx-text)]';
                            } else if (quizSubmitted && selected && !isAnswer) {
                              borderClass =
                                'border-[var(--nx-danger)] bg-[var(--nx-surface)] text-[var(--nx-danger)]';
                            }

                            return (
                              <button
                                key={oIdx}
                                type="button"
                                disabled={quizSubmitted}
                                aria-pressed={selected}
                                onClick={() =>
                                  setSelectedAnswers((prev) => ({ ...prev, [qIdx]: oIdx }))
                                }
                                className={`flex w-full items-start gap-2.5 rounded-lg border px-3 py-2 text-left text-xs leading-relaxed transition-colors disabled:cursor-default ${borderClass}`}
                              >
                                <span className="font-mono font-semibold shrink-0">
                                  {OPTION_LETTERS[oIdx]}.
                                </span>
                                <span className="flex-1">{opt}</span>
                                {quizSubmitted && isAnswer ? (
                                  <span className="text-[11px] font-medium text-[var(--nx-accent)] shrink-0">
                                    Answer
                                  </span>
                                ) : quizSubmitted && selected && !isAnswer ? (
                                  <span className="text-[11px] font-medium text-[var(--nx-danger)] shrink-0">
                                    Your choice
                                  </span>
                                ) : null}
                              </button>
                            );
                          })}
                        </div>

                        {quizSubmitted ? (
                          <div className="space-y-2 border-t border-[var(--nx-border)] pt-3">
                            <p className="text-xs leading-relaxed text-[var(--nx-text-muted)]">
                              <span className="font-semibold text-[var(--nx-text)]">
                                Explanation:
                              </span>{' '}
                              {q.explanation}
                            </p>
                            <CitationCard citation={q.source_citation} />
                          </div>
                        ) : null}
                      </article>
                    );
                  })}
                </div>

                {!quizSubmitted && quizScore ? (
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <p className="text-xs text-[var(--nx-text-subtle)]">
                      {quizScore.answered} of {quizScore.total} answered
                    </p>
                    <button
                      type="button"
                      disabled={quizScore.answered === 0}
                      onClick={() => setQuizSubmitted(true)}
                      className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-5 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-50 whitespace-nowrap"
                    >
                      <CheckCircle2 className="h-3.5 w-3.5" />
                      Check answers
                    </button>
                  </div>
                ) : null}
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-5">
            <form onSubmit={(e) => void handleCompare(e)} className="space-y-4">
              <fieldset className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3">
                <legend className="px-1 text-xs font-medium text-[var(--nx-text-muted)]">
                  Select 2–{MAX_COMPARE_DOCS} indexed documents ({compareDocIds.length}/
                  {MAX_COMPARE_DOCS})
                </legend>
                {loadingDocs ? (
                  <p className="text-xs text-[var(--nx-text-subtle)]">Loading documents...</p>
                ) : indexedDocs.length === 0 ? (
                  <p className="text-xs text-[var(--nx-text-subtle)]">
                    {canQueryBackend
                      ? 'No indexed documents available in this workspace.'
                      : 'Sign in and connect to FastAPI to load indexed documents.'}
                  </p>
                ) : (
                  <div className="max-h-40 space-y-1.5 overflow-y-auto pr-1">
                    {indexedDocs.map((doc) => {
                      const checked = compareDocIds.includes(doc.id);
                      const disabled =
                        comparing || (!checked && compareDocIds.length >= MAX_COMPARE_DOCS);
                      return (
                        <label
                          key={doc.id}
                          className={`flex items-center gap-2 text-xs ${
                            disabled
                              ? 'cursor-not-allowed text-[var(--nx-text-subtle)] opacity-60'
                              : 'cursor-pointer text-[var(--nx-text)]'
                          }`}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={disabled}
                            onChange={() =>
                              setCompareDocIds((prev) =>
                                toggleCompareDocument(prev, doc.id, MAX_COMPARE_DOCS),
                              )
                            }
                            className="h-3.5 w-3.5 rounded border-[var(--nx-border)] accent-[var(--nx-accent)]"
                          />
                          <span className="truncate">{doc.title}</span>
                          <span className="ml-auto font-mono text-[10px] uppercase text-[var(--nx-text-subtle)]">
                            {doc.format}
                          </span>
                        </label>
                      );
                    })}
                  </div>
                )}
              </fieldset>

              <div className="space-y-1.5">
                <label
                  htmlFor="compare-prompt"
                  className="block text-xs font-medium text-[var(--nx-text-muted)]"
                >
                  Comparison question or focus
                </label>
                <textarea
                  id="compare-prompt"
                  rows={2}
                  maxLength={MAX_COMPARE_PROMPT_CHARS}
                  value={comparePrompt}
                  disabled={comparing}
                  onChange={(e) => setComparePrompt(e.target.value)}
                  placeholder="Compare methodology, conclusions, assumptions, and missing details..."
                  className="w-full resize-none rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] px-3 py-2 text-xs text-[var(--nx-text)] placeholder:text-[var(--nx-text-subtle)] focus:border-[var(--nx-accent)] focus:outline-none disabled:opacity-60"
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3">
                <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[var(--nx-text-muted)]">
                  <input
                    type="checkbox"
                    checked={useComplexModel}
                    disabled={comparing}
                    onChange={(e) => setUseComplexModel(e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-[var(--nx-border)] accent-[var(--nx-accent)]"
                  />
                  <span>Use complex model (gemini-4-neon; explicit opt-in, no fallback)</span>
                </label>

                <button
                  type="submit"
                  disabled={comparing}
                  className="inline-flex min-h-[38px] items-center gap-2 rounded-lg bg-[var(--nx-accent)] px-4 text-xs font-medium text-white transition-colors hover:bg-[var(--nx-accent-hover)] disabled:opacity-60 whitespace-nowrap"
                >
                  <GitCompare className="h-3.5 w-3.5" />
                  {comparing ? 'Comparing...' : 'Compare documents'}
                </button>
              </div>

              {compareError ? (
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--nx-danger)]" role="alert">
                  <span>{compareError}</span>
                  {compareDocIds.length >= 2 && comparePrompt.trim() ? (
                    <button
                      type="button"
                      onClick={() => void handleCompare()}
                      className="inline-flex items-center gap-1 rounded-md border border-[var(--nx-border)] px-2.5 py-1 text-xs font-medium text-[var(--nx-text)] hover:bg-[var(--nx-surface-elevated)]"
                    >
                      <RotateCcw className="h-3 w-3" />
                      Retry
                    </button>
                  ) : null}
                </div>
              ) : null}
            </form>

            {!compareResult ? (
              <EmptyState
                icon={GitCompare}
                title="No document comparison yet"
                description={
                  canQueryBackend
                    ? 'Select 2–5 indexed documents and describe what to compare to see similarities, differences, and missing or conflicting details.'
                    : 'Sign in and connect to FastAPI to compare authorized workspace documents.'
                }
              />
            ) : (
              <div className="space-y-5 rounded-xl border border-[var(--nx-border)] bg-[var(--nx-bg)] p-5">
                <div className="space-y-2 border-b border-[var(--nx-border)] pb-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-sm font-semibold text-[var(--nx-text)]">
                      Comparison overview
                    </h3>
                    <span className="font-mono text-[11px] text-[var(--nx-text-subtle)]">
                      {compareResult.model}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[var(--nx-text-subtle)]">
                    {compareResult.coverage.map((cov) => (
                      <span key={cov.document_id}>
                        <span className="font-medium text-[var(--nx-text-muted)]">
                          {cov.document_title}:
                        </span>{' '}
                        {formatCoverageLabel(cov)}
                      </span>
                    ))}
                  </div>
                </div>

                {compareResult.insufficient_evidence ? (
                  <div className="flex items-start gap-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3 text-xs text-[var(--nx-text-muted)]">
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--nx-text-subtle)]" />
                    <span>{compareResult.overview}</span>
                  </div>
                ) : (
                  <>
                    <p className="whitespace-pre-wrap text-sm leading-relaxed text-[var(--nx-text)]">
                      {compareResult.overview}
                    </p>

                    {compareResult.similarities.length > 0 ? (
                      <div className="space-y-3">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Similarities ({compareResult.similarities.length})
                        </h4>
                        <div className="space-y-3">
                          {compareResult.similarities.map((item, idx) => (
                            <div
                              key={idx}
                              className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3"
                            >
                              <p className="text-sm text-[var(--nx-text)]">{item.point}</p>
                              <div className="grid gap-2">
                                {item.citations.map((cit) => (
                                  <CitationCard key={cit.chunk_id} citation={cit} />
                                ))}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    ) : null}

                    {compareResult.differences.length > 0 ? (
                      <div className="space-y-3">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Differences ({compareResult.differences.length})
                        </h4>
                        <div className="space-y-3">
                          {compareResult.differences.map((diff, idx) => (
                            <div
                              key={idx}
                              className="space-y-2.5 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3.5"
                            >
                              <h5 className="text-sm font-semibold text-[var(--nx-text)]">
                                {diff.aspect}
                              </h5>
                              <div className="grid gap-3 md:grid-cols-2">
                                {diff.findings.map((finding, fIdx) => (
                                  <div
                                    key={`${finding.document_id}-${fIdx}`}
                                    className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-bg)] p-3"
                                  >
                                    <p className="text-xs font-semibold text-[var(--nx-text)]">
                                      {finding.document_title}
                                    </p>
                                    <p className="text-xs leading-relaxed text-[var(--nx-text-muted)]">
                                      {finding.detail}
                                    </p>
                                    <div className="grid gap-2">
                                      {finding.citations.map((cit) => (
                                        <CitationCard key={cit.chunk_id} citation={cit} />
                                      ))}
                                    </div>
                                  </div>
                                ))}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    ) : null}

                    {compareResult.missing_or_conflicting.length > 0 ? (
                      <div className="space-y-3">
                        <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--nx-text-subtle)]">
                          Missing or conflicting information (
                          {compareResult.missing_or_conflicting.length})
                        </h4>
                        <div className="space-y-3">
                          {compareResult.missing_or_conflicting.map((gap, idx) => (
                            <div
                              key={idx}
                              className="space-y-2 rounded-lg border border-[var(--nx-border)] bg-[var(--nx-surface)] p-3.5"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <span className="text-sm font-medium text-[var(--nx-text)]">
                                  {gap.topic}
                                </span>
                                <span className="text-[11px] font-semibold uppercase text-[var(--nx-text-muted)]">
                                  {gap.kind === 'conflicting' ? 'Conflicting' : 'Missing'}
                                </span>
                              </div>
                              <p className="text-xs leading-relaxed text-[var(--nx-text-muted)]">
                                {gap.detail}
                              </p>
                              {gap.affected_document_ids.length > 0 ? (
                                <p className="text-[11px] text-[var(--nx-text-subtle)]">
                                  Affected:{' '}
                                  {gap.affected_document_ids
                                    .map((id) => docTitleById.get(id) ?? id)
                                    .join(', ')}
                                </p>
                              ) : null}
                              {gap.citations.length > 0 ? (
                                <div className="grid gap-2">
                                  {gap.citations.map((cit) => (
                                    <CitationCard key={cit.chunk_id} citation={cit} />
                                  ))}
                                </div>
                              ) : null}
                            </div>
                          ))}
                        </div>
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}

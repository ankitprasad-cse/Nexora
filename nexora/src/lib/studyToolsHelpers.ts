import type {
  DocumentCoverage,
  ExcerptType,
  QuizQuestion,
} from '../types/api';

export const MIN_QUIZ_QUESTIONS = 1;
export const MAX_QUIZ_QUESTIONS = 15;
export const MIN_COMPARE_DOCS = 2;
export const MAX_COMPARE_DOCS = 5;
export const MAX_FOCUS_CHARS = 500;
export const MAX_COMPARE_PROMPT_CHARS = 2000;

export interface QuizScoreSummary {
  answered: number;
  total: number;
  correct: number;
  percentage: number;
  allAnswered: boolean;
}

export function clampQuizQuestionCount(raw: number): number {
  if (!Number.isFinite(raw)) return 5;
  const rounded = Math.trunc(raw);
  if (rounded < MIN_QUIZ_QUESTIONS) return MIN_QUIZ_QUESTIONS;
  if (rounded > MAX_QUIZ_QUESTIONS) return MAX_QUIZ_QUESTIONS;
  return rounded;
}

export function toggleCompareDocument(
  selected: readonly string[],
  documentId: string,
  maxDocs = MAX_COMPARE_DOCS,
): string[] {
  if (selected.includes(documentId)) {
    return selected.filter((id) => id !== documentId);
  }
  if (selected.length >= maxDocs) {
    return [...selected];
  }
  return [...selected, documentId];
}

export function validateCompareInput(
  selectedIds: readonly string[],
  prompt: string,
): { ok: true; cleanedPrompt: string } | { ok: false; error: string } {
  const unique = Array.from(new Set(selectedIds.filter(Boolean)));
  if (unique.length < MIN_COMPARE_DOCS) {
    return {
      ok: false,
      error: `Select at least ${MIN_COMPARE_DOCS} indexed documents to compare.`,
    };
  }
  if (unique.length > MAX_COMPARE_DOCS) {
    return {
      ok: false,
      error: `Select at most ${MAX_COMPARE_DOCS} documents per comparison.`,
    };
  }
  const cleanedPrompt = prompt.trim();
  if (!cleanedPrompt) {
    return { ok: false, error: 'Enter a comparison question or focus first.' };
  }
  if (cleanedPrompt.length > MAX_COMPARE_PROMPT_CHARS) {
    return {
      ok: false,
      error: `Comparison prompt exceeds the ${MAX_COMPARE_PROMPT_CHARS}-character limit.`,
    };
  }
  return { ok: true, cleanedPrompt };
}

export function scoreQuiz(
  questions: readonly QuizQuestion[],
  answers: Readonly<Record<number, number>>,
): QuizScoreSummary {
  const total = questions.length;
  let answered = 0;
  let correct = 0;

  for (let i = 0; i < total; i += 1) {
    const picked = answers[i];
    if (typeof picked === 'number' && Number.isInteger(picked) && picked >= 0 && picked <= 3) {
      answered += 1;
      if (picked === questions[i].correct_index) {
        correct += 1;
      }
    }
  }

  return {
    answered,
    total,
    correct,
    percentage: total > 0 ? Math.round((correct / total) * 100) : 0,
    allAnswered: total > 0 && answered === total,
  };
}

export function formatCoverageLabel(coverage: DocumentCoverage): string {
  const base = `${coverage.included_chunks}/${coverage.total_chunks} chunks`;
  return coverage.truncated ? `${base} (evenly sampled)` : base;
}

export function studyExcerptTypeLabel(type: ExcerptType): string {
  switch (type) {
    case 'verbatim_quote':
      return 'Verbatim quote';
    case 'server_excerpt':
      return 'Server-extracted excerpt';
    case 'stored_snapshot':
      return 'Saved source excerpt';
  }
}

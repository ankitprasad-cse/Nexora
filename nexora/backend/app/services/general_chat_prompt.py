"""Pure stdlib prompt assembly and output validation for isolated General AI Chat.

General AI Chat is strictly decoupled from document retrieval, embeddings, chunks,
and citation verification. Prompts NEVER contain ``<untrusted_context>`` blocks,
document metadata, or citation schemas.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from app.services.rag_grounding import (
    HistoryTurn,
    sanitize_delimiters,
    sanitize_plain_text,
)

_OPEN_UNTRUSTED_RE = re.compile(r"<\s*untrusted_context\b[^>]*>", re.IGNORECASE)


def _sanitize_general_text(text: str) -> str:
    return _OPEN_UNTRUSTED_RE.sub("[untrusted_context]", sanitize_delimiters(text))


GENERAL_SYSTEM_INSTRUCTION = (
    "You are Nexora's General AI Assistant operating in isolated General Chat mode.\n"
    "1. You have NO access to the user's private workspace documents, collections, "
    "or knowledge base in this mode.\n"
    "2. Answer general learning, coding, reasoning, and writing questions directly "
    "and helpfully in clear plain text.\n"
    "3. Never claim to have searched or read the user's uploaded files, and never "
    "fabricate document citations or source labels such as [S1].\n"
    "4. If the user asks specifically about their private uploaded documents, remind "
    "them to switch to Knowledge Chat mode."
)


def build_general_prompt(
    *,
    question: str,
    history: Sequence[HistoryTurn],
    max_history_turns: int = 6,
    max_history_chars_per_turn: int = 800,
) -> str:
    """Build an isolated conversational prompt with zero document or RAG context."""
    sections: list[str] = []

    if max_history_turns > 0 and history:
        recent = history[-(max_history_turns * 2) :]
        lines = [
            '<conversation_history authoritative="false">',
            "Prior messages in this general chat (conversational context only):",
        ]
        for turn in recent:
            role_label = "USER" if turn.role == "user" else "ASSISTANT"
            snippet = _sanitize_general_text(turn.content)
            if len(snippet) > max_history_chars_per_turn:
                snippet = snippet[: max_history_chars_per_turn - 3].rstrip() + "..."
            lines.append(f"{role_label}: {snippet}")
        lines.append("</conversation_history>")
        sections.append("\n".join(lines))

    sections.append(
        "<current_question>\n" + _sanitize_general_text(question) + "\n</current_question>"
    )
    sections.append("Respond clearly in plain text.")
    return "\n\n".join(sections)


def validate_general_answer(raw_text: object) -> str:
    """Validate and sanitize a plain-text model response.

    Raises ``ValueError`` for non-string or empty/whitespace-only responses so callers
    can map malformed outputs deterministically to HTTP ``502 GEMINI_INVALID_OUTPUT``.
    """
    if not isinstance(raw_text, str):
        raise ValueError("General chat model response must be a string.")
    cleaned = sanitize_plain_text(raw_text)
    if not cleaned:
        raise ValueError("General chat model response cannot be empty.")
    return cleaned

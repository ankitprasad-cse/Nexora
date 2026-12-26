"""Domain enum definitions shared across ORM models and PostgreSQL enum types."""

from __future__ import annotations

from enum import Enum


class WorkspaceType(str, Enum):
    PRIVATE = "private"
    SHARED = "shared"


class WorkspaceRole(str, Enum):
    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"


class DocumentFormat(str, Enum):
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"
    TXT = "txt"
    MD = "md"


class DocumentUploadStatus(str, Enum):
    AWAITING_UPLOAD = "awaiting_upload"
    UPLOADED = "uploaded"
    FAILED = "failed"


class ProcessingStatus(str, Enum):
    PENDING = "pending"
    EXTRACTING = "extracting"
    EMBEDDING = "embedding"
    INDEXED = "indexed"
    FAILED = "failed"


class ChatMode(str, Enum):
    KNOWLEDGE = "knowledge"
    GENERAL = "general"


class MessageRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"


class GraphNodeType(str, Enum):
    CONCEPT = "concept"
    TOPIC = "topic"
    DOCUMENT = "document"
    PERSON = "person"
    ORGANIZATION = "organization"
    TECHNOLOGY = "technology"
    LOCATION = "location"
    OTHER = "other"

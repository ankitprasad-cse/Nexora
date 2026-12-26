"""Central registry exporting all 23 Nexora SQLAlchemy ORM models and enums.

Importing ``app.models`` ensures ``Base.metadata`` contains the full schema for
Alembic autogenerate and test inspection.
"""

from app.models.chat import Conversation, Message, MessageSource
from app.models.enums import (
    ChatMode,
    DocumentFormat,
    DocumentUploadStatus,
    GraphNodeType,
    MessageRole,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.graph_and_audit import (
    ActivityLog,
    KnowledgeEdge,
    KnowledgeEdgeEvidence,
    KnowledgeNode,
    KnowledgeNodeMention,
)
from app.models.identity import Invitation, User, WebhookEvent, Workspace, WorkspaceMember
from app.models.knowledge import (
    EMBEDDING_DIMENSIONS,
    Collection,
    Document,
    DocumentChunk,
    DocumentProcessingJob,
    DocumentTag,
    Tag,
)
from app.models.reliability import (
    PendingStorageDeletion,
    RateLimitAdmission,
    RateLimitKeyHit,
    RateLimitTierState,
)

__all__ = [
    "EMBEDDING_DIMENSIONS",
    "ActivityLog",
    "ChatMode",
    "Collection",
    "Conversation",
    "Document",
    "DocumentChunk",
    "DocumentFormat",
    "DocumentProcessingJob",
    "DocumentTag",
    "DocumentUploadStatus",
    "GraphNodeType",
    "Invitation",
    "KnowledgeEdge",
    "KnowledgeEdgeEvidence",
    "KnowledgeNode",
    "KnowledgeNodeMention",
    "Message",
    "MessageRole",
    "MessageSource",
    "PendingStorageDeletion",
    "ProcessingStatus",
    "RateLimitAdmission",
    "RateLimitKeyHit",
    "RateLimitTierState",
    "Tag",
    "User",
    "WebhookEvent",
    "Workspace",
    "WorkspaceMember",
    "WorkspaceRole",
    "WorkspaceType",
]

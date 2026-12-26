"""Shared FastAPI dependencies for configuration, DB sessions, auth, and workspace RBAC."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core.client_ip import resolve_client_ip
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    ForbiddenWorkspaceError,
    RateLimitExceededError,
    ServiceUnavailableError,
)
from app.core.logging import request_id_var
from app.core.rate_limiter import RateLimiterRegistry
from app.core.rate_limiter_pg import PostgresRateLimiterRegistry
from app.core.security import verify_clerk_request
from app.db.session import get_session_factory
from app.models.enums import WorkspaceRole
from app.models.identity import User
from app.repositories.identity import WorkspaceMemberRepository
from app.services.ai_diagnostics_service import AiDiagnosticsService
from app.services.auth_service import AuthSyncService
from app.services.chat_service import KnowledgeChatService
from app.services.collection_service import CollectionService
from app.services.document_service import DocumentService
from app.services.embedding_service import GeminiEmbeddingService
from app.services.gemini_generation_service import GeminiGenerationService
from app.services.general_chat_service import GeneralChatService
from app.services.health_service import HealthService
from app.services.knowledge_graph_service import KnowledgeGraphService
from app.services.r2_storage import R2StorageService
from app.services.retrieval_service import RetrievalService
from app.services.study_tools_service import (
    DocumentComparisonService,
    QuizGeneratorService,
    SummarizationService,
)
from app.services.workspace_service import WorkspaceService

SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_request_id() -> str:
    """Expose the active correlation ID to endpoint handlers if needed."""
    return request_id_var.get()


def get_db(settings: SettingsDep) -> Generator[Session, None, None]:
    """Yield a SQLAlchemy session, returning HTTP 503 if Neon is not configured yet."""
    factory = get_session_factory(settings)
    if factory is None:
        raise ServiceUnavailableError(
            "Neon PostgreSQL is not configured. Set a valid DATABASE_URL in backend/.env.",
            code="DATABASE_UNCONFIGURED",
        )

    session = factory()
    try:
        yield session
    finally:
        session.close()


DbSessionDep = Annotated[Session, Depends(get_db)]


def get_health_service(settings: SettingsDep) -> HealthService:
    """Provide HealthService configured with the active Settings object."""
    return HealthService(settings=settings)


HealthServiceDep = Annotated[HealthService, Depends(get_health_service)]


def get_auth_sync_service(db: DbSessionDep, settings: SettingsDep) -> AuthSyncService:
    return AuthSyncService(session=db, settings=settings)


AuthSyncServiceDep = Annotated[AuthSyncService, Depends(get_auth_sync_service)]


def get_workspace_service(db: DbSessionDep, settings: SettingsDep) -> WorkspaceService:
    return WorkspaceService(session=db, settings=settings)


WorkspaceServiceDep = Annotated[WorkspaceService, Depends(get_workspace_service)]


def get_r2_storage(settings: SettingsDep) -> R2StorageService:
    return R2StorageService(settings=settings)


R2StorageDep = Annotated[R2StorageService, Depends(get_r2_storage)]


def get_document_service(
    db: DbSessionDep,
    r2_storage: R2StorageDep,
    settings: SettingsDep,
) -> DocumentService:
    return DocumentService(session=db, r2_storage=r2_storage, settings=settings)


DocumentServiceDep = Annotated[DocumentService, Depends(get_document_service)]


def get_collection_service(db: DbSessionDep, settings: SettingsDep) -> CollectionService:
    return CollectionService(session=db, settings=settings)


CollectionServiceDep = Annotated[CollectionService, Depends(get_collection_service)]


def get_gemini_embedding_service(settings: SettingsDep) -> GeminiEmbeddingService:
    return GeminiEmbeddingService(settings=settings)


GeminiEmbeddingServiceDep = Annotated[
    GeminiEmbeddingService,
    Depends(get_gemini_embedding_service),
]


def get_retrieval_service(
    db: DbSessionDep,
    embeddings: GeminiEmbeddingServiceDep,
    settings: SettingsDep,
) -> RetrievalService:
    return RetrievalService(
        session=db,
        embedding_service=embeddings,
        settings=settings,
    )


RetrievalServiceDep = Annotated[RetrievalService, Depends(get_retrieval_service)]


def get_gemini_generation_service(settings: SettingsDep) -> GeminiGenerationService:
    return GeminiGenerationService(settings=settings)


GeminiGenerationServiceDep = Annotated[
    GeminiGenerationService,
    Depends(get_gemini_generation_service),
]


def get_ai_diagnostics_service(
    settings: SettingsDep,
    generation: GeminiGenerationServiceDep,
    embeddings: GeminiEmbeddingServiceDep,
) -> AiDiagnosticsService:
    return AiDiagnosticsService(
        settings=settings,
        generation_service=generation,
        embedding_service=embeddings,
    )


AiDiagnosticsServiceDep = Annotated[
    AiDiagnosticsService,
    Depends(get_ai_diagnostics_service),
]


def get_knowledge_chat_service(
    db: DbSessionDep,
    retrieval: RetrievalServiceDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> KnowledgeChatService:
    return KnowledgeChatService(
        session=db,
        retrieval_service=retrieval,
        generation_service=generation,
        settings=settings,
    )


KnowledgeChatServiceDep = Annotated[
    KnowledgeChatService,
    Depends(get_knowledge_chat_service),
]


def get_general_chat_service(
    db: DbSessionDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> GeneralChatService:
    return GeneralChatService(
        session=db,
        generation_service=generation,
        settings=settings,
    )


GeneralChatServiceDep = Annotated[
    GeneralChatService,
    Depends(get_general_chat_service),
]


def get_summarization_service(
    db: DbSessionDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> SummarizationService:
    return SummarizationService(
        session=db,
        generation_service=generation,
        settings=settings,
    )


SummarizationServiceDep = Annotated[
    SummarizationService,
    Depends(get_summarization_service),
]


def get_quiz_generator_service(
    db: DbSessionDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> QuizGeneratorService:
    return QuizGeneratorService(
        session=db,
        generation_service=generation,
        settings=settings,
    )


QuizGeneratorServiceDep = Annotated[
    QuizGeneratorService,
    Depends(get_quiz_generator_service),
]


def get_document_comparison_service(
    db: DbSessionDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> DocumentComparisonService:
    return DocumentComparisonService(
        session=db,
        generation_service=generation,
        settings=settings,
    )


DocumentComparisonServiceDep = Annotated[
    DocumentComparisonService,
    Depends(get_document_comparison_service),
]


def get_knowledge_graph_service(
    db: DbSessionDep,
    generation: GeminiGenerationServiceDep,
    settings: SettingsDep,
) -> KnowledgeGraphService:
    return KnowledgeGraphService(
        session=db,
        generation_service=generation,
        settings=settings,
    )


KnowledgeGraphServiceDep = Annotated[
    KnowledgeGraphService,
    Depends(get_knowledge_graph_service),
]


def get_current_user(
    request: Request,
    settings: SettingsDep,
) -> Generator[User, None, None]:
    """Verify Clerk JWT (JWKS) BEFORE acquiring a DB session, then sync the Nexora User.

    Never trusts any user_id supplied in query params or JSON bodies, and never opens a
    PostgreSQL connection for unauthenticated or invalid requests.
    """
    identity = verify_clerk_request(request, settings)
    factory = get_session_factory(settings)
    if factory is None:
        raise ServiceUnavailableError(
            "Neon PostgreSQL is not configured. Set a valid DATABASE_URL in backend/.env.",
            code="DATABASE_UNCONFIGURED",
        )
    session = factory()
    try:
        auth_service = AuthSyncService(session=session, settings=settings)
        yield auth_service.sync_authenticated_user(identity)
    finally:
        session.close()


CurrentUserDep = Annotated[User, Depends(get_current_user)]


@dataclass(frozen=True)
class WorkspaceAccess:
    """Verified tenant authorization context attached to protected workspace routes."""

    workspace_id: uuid.UUID
    user: User
    role: WorkspaceRole


def require_workspace_role(
    *allowed_roles: WorkspaceRole,
) -> Callable[[uuid.UUID, User, Session], WorkspaceAccess]:
    """Build a FastAPI dependency enforcing active workspace membership and role."""

    allowed = frozenset(allowed_roles)

    def _dependency(
        workspace_id: uuid.UUID,
        current_user: CurrentUserDep,
        db: DbSessionDep,
    ) -> WorkspaceAccess:
        members = WorkspaceMemberRepository(db)
        membership = members.get_membership(
            workspace_id=workspace_id,
            user_id=current_user.id,
        )
        if membership is None:
            raise ForbiddenWorkspaceError("You are not a member of this workspace.")
        if allowed and membership.role not in allowed:
            raise ForbiddenWorkspaceError(
                "Your role in this workspace does not permit this action."
            )
        return WorkspaceAccess(
            workspace_id=workspace_id,
            user=current_user,
            role=membership.role,
        )

    return _dependency


ViewerAccessDep = Annotated[
    WorkspaceAccess,
    Depends(
        require_workspace_role(
            WorkspaceRole.VIEWER,
            WorkspaceRole.EDITOR,
            WorkspaceRole.OWNER,
        )
    ),
]
EditorAccessDep = Annotated[
    WorkspaceAccess,
    Depends(require_workspace_role(WorkspaceRole.EDITOR, WorkspaceRole.OWNER)),
]
OwnerAccessDep = Annotated[
    WorkspaceAccess,
    Depends(require_workspace_role(WorkspaceRole.OWNER)),
]


RateLimiterBackend = RateLimiterRegistry | PostgresRateLimiterRegistry


def build_rate_limiter_registry(settings: Settings) -> RateLimiterBackend:
    """Create five independent tier limiters backed by memory or shared Neon PostgreSQL."""
    if settings.rate_limit_backend == "postgres":
        return PostgresRateLimiterRegistry.from_settings(
            settings,
            session_factory_provider=lambda: get_session_factory(settings),
        )
    # Option A: memory backend shares invite_max_keys across user/ip scopes;
    # RATE_LIMIT_INVITE_{USER,IP}_MAX_KEYS apply on RATE_LIMIT_BACKEND=postgres.
    return RateLimiterRegistry(
        ai_limit=settings.rate_limit_ai_per_window,
        ai_window_seconds=settings.rate_limit_ai_window_seconds,
        ai_global_limit=settings.rate_limit_ai_global_limit,
        ai_max_keys=settings.rate_limit_ai_max_keys,
        invite_user_limit=settings.rate_limit_invite_user_limit,
        invite_ip_limit=settings.rate_limit_invite_ip_limit,
        invite_window_seconds=settings.rate_limit_invite_window_seconds,
        invite_global_limit=settings.rate_limit_invite_global_limit,
        invite_max_keys=settings.rate_limit_invite_max_keys,
        webhook_ip_limit=settings.rate_limit_webhook_ip_limit,
        webhook_window_seconds=settings.rate_limit_webhook_window_seconds,
        webhook_global_limit=settings.rate_limit_webhook_global_limit,
        webhook_max_keys=settings.rate_limit_webhook_max_keys,
        compute_limit=settings.rate_limit_compute_per_window,
        compute_window_seconds=settings.rate_limit_compute_window_seconds,
        compute_global_limit=settings.rate_limit_compute_global_limit,
        compute_max_keys=settings.rate_limit_compute_max_keys,
        general_limit=settings.rate_limit_general_per_window,
        general_window_seconds=settings.rate_limit_general_window_seconds,
        general_global_limit=settings.rate_limit_general_global_limit,
        general_max_keys=settings.rate_limit_general_max_keys,
    )


def get_rate_limiters(request: Request, settings: SettingsDep) -> RateLimiterBackend:
    registry = getattr(request.app.state, "rate_limiters", None)
    if not isinstance(registry, (RateLimiterRegistry, PostgresRateLimiterRegistry)):
        registry = build_rate_limiter_registry(settings)
        request.app.state.rate_limiters = registry
    return registry


def _direct_client_ip(request: Request, settings: Settings | None = None) -> str:
    """Resolve client IP deterministically, trusting X-Forwarded-For only from trusted CIDRs."""
    client = request.client
    peer_host = client.host if client is not None else None
    if settings is None:
        return resolve_client_ip(peer_host, (), ())
    return resolve_client_ip(
        peer_host,
        request.headers.getlist("x-forwarded-for"),
        settings.trusted_proxy_network_list,
        max_hops=settings.trusted_proxy_max_xff_hops,
        max_bytes=settings.trusted_proxy_max_xff_bytes,
    )


def _apply_decision(request: Request, decision_headers: dict[str, str], allowed: bool) -> None:
    request.state.rate_limit_headers = decision_headers
    if not allowed:
        raise RateLimitExceededError(
            "Too many requests. Please wait before retrying.",
            headers=decision_headers,
        )


def enforce_ai_rate_limit(
    request: Request,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> None:
    if not settings.rate_limit_enabled:
        return
    registry = get_rate_limiters(request, settings)
    decision = registry.tier_a_ai.check(f"user:{current_user.id}")
    _apply_decision(request, decision.to_headers(), decision.allowed)


def enforce_invite_rate_limit(
    request: Request,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> None:
    """Enforce Tier B1 independent invitation limiter (atomic dual-key user + IP)."""
    if not settings.rate_limit_enabled:
        return
    registry = get_rate_limiters(request, settings)
    decision = registry.check_invitation_accept(
        user_id=str(current_user.id),
        client_ip=_direct_client_ip(request, settings),
    )
    _apply_decision(request, decision.to_headers(), decision.allowed)


def enforce_webhook_rate_limit(
    request: Request,
    settings: SettingsDep,
) -> None:
    """Enforce Tier B2 independent Clerk webhook limiter (trusted-proxy aware)."""
    if not settings.rate_limit_enabled:
        return
    registry = get_rate_limiters(request, settings)
    decision = registry.check_webhook(client_ip=_direct_client_ip(request, settings))
    _apply_decision(request, decision.to_headers(), decision.allowed)


def enforce_compute_rate_limit(
    request: Request,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> None:
    if not settings.rate_limit_enabled:
        return
    registry = get_rate_limiters(request, settings)
    decision = registry.tier_c_compute.check(f"user:{current_user.id}")
    _apply_decision(request, decision.to_headers(), decision.allowed)


def enforce_general_rate_limit(
    request: Request,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> None:
    if not settings.rate_limit_enabled:
        return
    registry = get_rate_limiters(request, settings)
    decision = registry.tier_d_general.check(f"user:{current_user.id}")
    _apply_decision(request, decision.to_headers(), decision.allowed)


AiRateLimitDep = Annotated[None, Depends(enforce_ai_rate_limit)]
InviteRateLimitDep = Annotated[None, Depends(enforce_invite_rate_limit)]
WebhookRateLimitDep = Annotated[None, Depends(enforce_webhook_rate_limit)]
ComputeRateLimitDep = Annotated[None, Depends(enforce_compute_rate_limit)]
GeneralRateLimitDep = Annotated[None, Depends(enforce_general_rate_limit)]

"""Clerk-to-PostgreSQL user synchronization and atomic idempotent webhook processing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ForbiddenWorkspaceError
from app.core.security import VerifiedClerkIdentity, fetch_clerk_user_profile
from app.models.enums import WorkspaceType
from app.models.identity import User
from app.repositories.identity import (
    ActivityLogRepository,
    UserRepository,
    WebhookEventRepository,
    WorkspaceRepository,
)
from app.services.base import BaseService

logger = logging.getLogger("nexora.auth")


class AuthSyncService(BaseService):
    """Synchronizes verified Clerk users into Nexora's ``users`` table idempotently."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self.session = session
        self.users = UserRepository(session)
        self.workspaces = WorkspaceRepository(session)
        self.audit = ActivityLogRepository(session)
        self.webhook_events = WebhookEventRepository(session)

    def sync_authenticated_user(self, identity: VerifiedClerkIdentity) -> User:
        """Return the local active User for a verified Clerk JWT, provisioning on first login."""
        user = self.users.get_by_clerk_id(identity.clerk_user_id)
        if user is not None:
            if not user.is_active:
                raise ForbiddenWorkspaceError("This account has been deactivated.")
            return user

        email = identity.email
        full_name = identity.full_name
        avatar_url = identity.avatar_url

        if not email:
            profile = fetch_clerk_user_profile(identity.clerk_user_id, self.settings)
            email = profile["email"]
            full_name = full_name or profile["full_name"]
            avatar_url = avatar_url or profile["avatar_url"]

        if not email:
            raise AuthenticationError(
                "Verified Clerk account does not expose a primary email address.",
                code="AUTH_EMAIL_REQUIRED",
            )

        user = self.users.create_user(
            clerk_user_id=identity.clerk_user_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_url,
        )

        # Provision an isolated Private Workspace for every brand-new user atomically.
        ws, _membership = self.workspaces.create_with_owner(
            owner_id=user.id,
            name="My Private Workspace",
            workspace_type=WorkspaceType.PRIVATE,
            description="Personal workspace accessible only to you.",
        )
        self.audit.record(
            workspace_id=ws.id,
            actor_user_id=user.id,
            action="workspace.auto_created",
            resource_type="workspace",
            resource_id=ws.id,
            metadata={"type": WorkspaceType.PRIVATE.value},
        )
        try:
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            existing = self.users.get_by_clerk_id(identity.clerk_user_id)
            if existing is not None:
                if not existing.is_active:
                    raise ForbiddenWorkspaceError("This account has been deactivated.") from None
                return existing
            raise AuthenticationError(
                "An account with this email already exists under another identity.",
                code="AUTH_EMAIL_CONFLICT",
            ) from None

        self.session.refresh(user)
        logger.info("Provisioned new Nexora user and default private workspace")
        return user

    def update_user_profile(self, user: User, *, full_name: str) -> User:
        user.full_name = full_name
        self.session.commit()
        self.session.refresh(user)
        return user

    def process_clerk_webhook(
        self,
        event: dict[str, Any],
        *,
        event_id: str,
        provider: str = "clerk",
    ) -> str:
        """Process a verified Clerk webhook atomically with persistent event deduplication.

        The ``webhook_events`` claim and user mutation share a single DB transaction:
        - Duplicate ``(provider, event_id)`` returns ``"duplicate_ignored"`` immediately.
        - Any unexpected failure rolls back BOTH rows so Svix can safely retry later.
        - Out-of-order ``user.updated`` events older than ``users.clerk_updated_at`` are ignored.
        - Delayed ``user.created`` events never overwrite an existing user profile.
        """
        cleaned_event_id = event_id.strip()
        if not cleaned_event_id:
            raise ValueError("Webhook event_id (svix-id) must not be empty.")

        event_type = str(event.get("type") or "").strip() or "unknown"
        data = event.get("data")
        event_occurred_at = (
            _parse_clerk_timestamp(data.get("updated_at") or data.get("created_at"))
            if isinstance(data, dict)
            else None
        )

        # Step 1: Atomically claim (provider, event_id) inside the active transaction.
        claimed = self.webhook_events.claim_event(
            provider=provider,
            event_id=cleaned_event_id,
            event_type=event_type,
            event_occurred_at=event_occurred_at,
        )
        if not claimed:
            self.session.rollback()
            return "duplicate_ignored"

        # Step 2: Apply domain mutation in the SAME transaction. Any unhandled error rolls
        # back both the mutation and the webhook_events claim so Svix retries execute cleanly.
        try:
            outcome = self._apply_clerk_event(
                event_type=event_type,
                data=data,
                event_occurred_at=event_occurred_at,
            )
            self.session.commit()
            return outcome
        except IntegrityError:
            self.session.rollback()
            return self._resolve_integrity_conflict(
                provider=provider,
                event_id=cleaned_event_id,
                event_type=event_type,
                event_occurred_at=event_occurred_at,
                data=data,
            )
        except Exception:
            self.session.rollback()
            raise

    def _apply_clerk_event(
        self,
        *,
        event_type: str,
        data: Any,
        event_occurred_at: datetime | None,
    ) -> str:
        if not isinstance(data, dict):
            return "ignored"

        clerk_user_id = str(data.get("id") or "").strip()
        if not clerk_user_id:
            return "ignored"

        if event_type == "user.deleted":
            existing = self.users.get_by_clerk_id_for_update(clerk_user_id)
            if existing is not None and existing.is_active:
                existing.is_active = False
                if event_occurred_at is not None and _is_newer_or_unset(
                    existing.clerk_updated_at, event_occurred_at
                ):
                    existing.clerk_updated_at = event_occurred_at
                return "user_deactivated"
            return "already_deactivated" if existing is not None else "user_not_found"

        if event_type == "user.created":
            existing = self.users.get_by_clerk_id_for_update(clerk_user_id)
            if existing is not None:
                # Never allow a delayed user.created retry to overwrite a newer profile.
                return "user_already_exists"
            return self._provision_user_from_webhook(
                clerk_user_id=clerk_user_id,
                data=data,
                event_occurred_at=event_occurred_at,
            )

        if event_type == "user.updated":
            existing = self.users.get_by_clerk_id_for_update(clerk_user_id)
            if existing is None:
                return self._provision_user_from_webhook(
                    clerk_user_id=clerk_user_id,
                    data=data,
                    event_occurred_at=event_occurred_at,
                )

            if not _is_newer_or_unset(existing.clerk_updated_at, event_occurred_at):
                return "stale_event_ignored"

            email = _extract_webhook_email(data)
            if email:
                existing.email = email

            if "first_name" in data or "last_name" in data:
                first = str(data.get("first_name") or "").strip()
                last = str(data.get("last_name") or "").strip()
                full_name = f"{first} {last}".strip() or None
                if full_name is not None:
                    existing.full_name = full_name

            # Only touch avatar_url when explicitly provided in the webhook payload.
            if "image_url" in data:
                raw_avatar = data.get("image_url")
                existing.avatar_url = str(raw_avatar).strip() if raw_avatar else None

            if event_occurred_at is not None:
                existing.clerk_updated_at = event_occurred_at

            return "user_updated"

        return "ignored"

    def _provision_user_from_webhook(
        self,
        *,
        clerk_user_id: str,
        data: dict[str, Any],
        event_occurred_at: datetime | None,
    ) -> str:
        email = _extract_webhook_email(data)
        if not email:
            return "ignored_missing_email"

        first = str(data.get("first_name") or "").strip()
        last = str(data.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip() or None
        raw_avatar = data.get("image_url")
        avatar_url = str(raw_avatar).strip() if raw_avatar else None

        user = self.users.create_user(
            clerk_user_id=clerk_user_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_url,
            clerk_updated_at=event_occurred_at,
        )
        ws, _ = self.workspaces.create_with_owner(
            owner_id=user.id,
            name="My Private Workspace",
            workspace_type=WorkspaceType.PRIVATE,
            description="Personal workspace accessible only to you.",
        )
        self.audit.record(
            workspace_id=ws.id,
            actor_user_id=user.id,
            action="workspace.auto_created",
            resource_type="workspace",
            resource_id=ws.id,
            metadata={"source": "clerk_webhook"},
        )
        return "user_created"

    def _resolve_integrity_conflict(
        self,
        *,
        provider: str,
        event_id: str,
        event_type: str,
        event_occurred_at: datetime | None,
        data: Any,
    ) -> str:
        """Record terminal conflicts (concurrent provision or email collision) without 500s."""
        clerk_user_id = str(data.get("id") or "").strip() if isinstance(data, dict) else ""
        existing_same = self.users.get_by_clerk_id(clerk_user_id) if clerk_user_id else None
        claimed = self.webhook_events.claim_event(
            provider=provider,
            event_id=event_id,
            event_type=event_type,
            event_occurred_at=event_occurred_at,
        )
        if not claimed:
            self.session.rollback()
            return "duplicate_ignored"
        self.session.commit()
        if existing_same is not None:
            return "user_already_exists"
        logger.warning("Clerk webhook email collision recorded and ignored")
        return "ignored_email_conflict"


def _is_newer_or_unset(
    current_ts: datetime | None,
    incoming_ts: datetime | None,
) -> bool:
    """Return True if incoming event timestamp is strictly newer or either side is unset."""
    if current_ts is None or incoming_ts is None:
        return True
    cur = current_ts if current_ts.tzinfo else current_ts.replace(tzinfo=UTC)
    inc = incoming_ts if incoming_ts.tzinfo else incoming_ts.replace(tzinfo=UTC)
    return inc > cur


def _parse_clerk_timestamp(value: Any) -> datetime | None:
    """Parse Clerk epoch-millisecond or ISO-8601 timestamps into timezone-aware UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        # Clerk sends epoch milliseconds (e.g. 1734567890123); handle seconds defensively too.
        seconds = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, tz=UTC)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _extract_webhook_email(data: dict[str, Any]) -> str | None:
    primary_id = data.get("primary_email_address_id")
    addresses = data.get("email_addresses")
    if not isinstance(addresses, list):
        return None
    fallback: str | None = None
    for item in addresses:
        if not isinstance(item, dict):
            continue
        addr = str(item.get("email_address") or "").strip().lower()
        if not addr:
            continue
        if primary_id and item.get("id") == primary_id:
            return addr
        if fallback is None:
            fallback = addr
    return fallback

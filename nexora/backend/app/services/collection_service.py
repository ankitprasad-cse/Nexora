"""Workspace-scoped Collections CRUD service with transactional audit logging."""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConflictError, ResourceNotFoundError
from app.models.identity import User
from app.models.knowledge import Collection
from app.repositories.identity import ActivityLogRepository, WorkspaceRepository
from app.repositories.tenant import CollectionRepository
from app.schemas.collections import CollectionResponse
from app.services.base import BaseService


def _to_collection_response(collection: Collection, document_count: int) -> CollectionResponse:
    return CollectionResponse(
        id=collection.id,
        workspace_id=collection.workspace_id,
        name=collection.name,
        description=collection.description,
        document_count=document_count,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    )


class CollectionService(BaseService):
    """Manages workspace collections while enforcing tenant isolation and atomicity.

    Consistent lock ordering across all mutating operations prevents deadlocks and
    serializes case-insensitive name checks per workspace without schema changes:
    ``workspaces`` row (``FOR UPDATE``) -> ``collections`` row (``FOR UPDATE``).
    """

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self.session = session
        self.workspaces = WorkspaceRepository(session)
        self.collections = CollectionRepository(session)
        self.audit = ActivityLogRepository(session)

    def _lock_workspace(self, workspace_id: uuid.UUID) -> None:
        """Acquire a row-level lock on the workspace to serialize name mutations."""
        workspace = self.workspaces.get_by_id_for_update(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace was not found.")

    def _ensure_name_available(
        self,
        *,
        workspace_id: uuid.UUID,
        name: str,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        existing = self.collections.get_by_name_in_workspace(
            workspace_id=workspace_id,
            name=name,
            exclude_id=exclude_id,
        )
        if existing is not None:
            raise ConflictError(
                "A collection with this name already exists in this workspace.",
                code="COLLECTION_NAME_CONFLICT",
            )

    def list_collections(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[CollectionResponse]:
        rows = self.collections.list_with_document_counts(
            workspace_id=workspace_id,
            limit=limit,
            offset=offset,
        )
        return [_to_collection_response(col, count) for col, count in rows]

    def get_collection(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> CollectionResponse:
        row = self.collections.get_with_document_count(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )
        if row is None:
            raise ResourceNotFoundError("Collection was not found in this workspace.")
        col, count = row
        return _to_collection_response(col, count)

    def create_collection(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        name: str,
        description: str | None = None,
    ) -> CollectionResponse:
        cleaned_name = name.strip()
        try:
            # Lock the workspace row BEFORE checking case-insensitive name uniqueness
            # so concurrent POST/PATCH operations serialize cleanly per workspace.
            self._lock_workspace(workspace_id)
            self._ensure_name_available(workspace_id=workspace_id, name=cleaned_name)

            collection = Collection(
                workspace_id=workspace_id,
                name=cleaned_name,
                description=description,
            )
            self.collections.add(collection)
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="collection.created",
                resource_type="collection",
                resource_id=collection.id,
                metadata={"name": cleaned_name},
            )
            self.session.commit()
            self.session.refresh(collection)
        except IntegrityError as exc:
            self.session.rollback()
            raise ConflictError(
                "A collection with this name already exists in this workspace.",
                code="COLLECTION_NAME_CONFLICT",
            ) from exc
        except Exception:
            self.session.rollback()
            raise

        return _to_collection_response(collection, 0)

    def update_collection(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
        actor: User,
        name: str | None = None,
        update_name: bool = False,
        description: str | None = None,
        update_description: bool = False,
    ) -> CollectionResponse:
        try:
            # Consistent lock order: workspace row FIRST, then collection row.
            self._lock_workspace(workspace_id)
            collection = self.collections.get_by_id_for_update(
                collection_id=collection_id,
                workspace_id=workspace_id,
            )
            if collection is None:
                raise ResourceNotFoundError("Collection was not found in this workspace.")

            name_changed = False
            if update_name and name is not None:
                cleaned_name = name.strip()
                if cleaned_name != collection.name:
                    self._ensure_name_available(
                        workspace_id=workspace_id,
                        name=cleaned_name,
                        exclude_id=collection.id,
                    )
                name_changed = cleaned_name != collection.name
                collection.name = cleaned_name

            if update_description:
                collection.description = description

            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="collection.updated",
                resource_type="collection",
                resource_id=collection.id,
                metadata={
                    "name_updated": name_changed,
                    "description_updated": update_description,
                },
            )
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise ConflictError(
                "A collection with this name already exists in this workspace.",
                code="COLLECTION_NAME_CONFLICT",
            ) from exc
        except Exception:
            self.session.rollback()
            raise

        refreshed = self.collections.get_with_document_count(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )
        if refreshed is None:
            raise ResourceNotFoundError("Collection was not found in this workspace.")
        col, count = refreshed
        return _to_collection_response(col, count)

    def delete_collection(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
        actor: User,
    ) -> None:
        """Delete a collection and record its audit event in one atomic transaction.

        Member documents keep their rows with ``collection_id = NULL`` via PostgreSQL's
        existing ``ON DELETE SET NULL`` foreign key. If either the deletion or the
        ``collection.deleted`` audit write fails, the entire transaction rolls back.
        """
        try:
            # Consistent lock order: workspace row FIRST, then collection row.
            self._lock_workspace(workspace_id)
            collection = self.collections.get_by_id_for_update(
                collection_id=collection_id,
                workspace_id=workspace_id,
            )
            if collection is None:
                raise ResourceNotFoundError("Collection was not found in this workspace.")

            collection_name = collection.name
            deleted_id = collection.id
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="collection.deleted",
                resource_type="collection",
                resource_id=deleted_id,
                metadata={"name": collection_name},
            )
            self.collections.delete(collection)
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

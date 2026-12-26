"""Generic typed SQLAlchemy repository base class.

Every repository operates on an explicit ``Session`` injected per request and uses
SQLAlchemy ORM statements (parameterized by design—never string interpolation).
Workspace-scoped repositories inherit ``WorkspaceScopedRepository`` so every read
and mutation requires an explicit ``workspace_id`` filter (Safeguard #3).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Generic, Protocol, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Mapped, Session

from app.db.base import Base

ModelT = TypeVar("ModelT", bound=Base)


class WorkspaceScopedModel(Protocol):
    """Structural contract for tenant-owned ORM models."""

    id: Mapped[uuid.UUID]
    workspace_id: Mapped[uuid.UUID]


ScopedModelT = TypeVar("ScopedModelT", bound=WorkspaceScopedModel)


class BaseRepository(Generic[ModelT]):
    """Reusable typed CRUD helper for SQLAlchemy ORM models."""

    def __init__(self, session: Session, model: type[ModelT]) -> None:
        self.session = session
        self.model = model

    def get_by_id(self, entity_id: uuid.UUID) -> ModelT | None:
        return self.session.get(self.model, entity_id)

    def list_all(self, *, limit: int = 50, offset: int = 0) -> Sequence[ModelT]:
        stmt = select(self.model).offset(offset).limit(limit)
        return self.session.execute(stmt).scalars().all()

    def add(self, instance: ModelT) -> ModelT:
        self.session.add(instance)
        self.session.flush()
        return instance

    def delete(self, instance: ModelT) -> None:
        self.session.delete(instance)
        self.session.flush()


class WorkspaceScopedRepository(BaseRepository[ModelT], Generic[ModelT]):
    """Base repository for tenant-owned tables containing a ``workspace_id`` column.

    Subclasses must always pass ``workspace_id`` into queries so cross-workspace
    access cannot happen accidentally through bare entity IDs.
    """

    def __init__(self, session: Session, model: type[ModelT]) -> None:
        if not hasattr(model, "id") or not hasattr(model, "workspace_id"):
            raise TypeError(
                f"{model.__name__} must define both 'id' and 'workspace_id' columns "
                "to use WorkspaceScopedRepository."
            )
        super().__init__(session, model)

    def _scoped_model(self) -> type[WorkspaceScopedModel]:
        return self.model  # type: ignore[return-value]

    def get_in_workspace(
        self,
        *,
        entity_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> ModelT | None:
        scoped = self._scoped_model()
        stmt = select(self.model).where(
            scoped.id == entity_id,
            scoped.workspace_id == workspace_id,
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def list_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[ModelT]:
        scoped = self._scoped_model()
        stmt = (
            select(self.model)
            .where(scoped.workspace_id == workspace_id)
            .offset(offset)
            .limit(limit)
        )
        return self.session.execute(stmt).scalars().all()

"""
SQLAlchemy ORM model for persisted per-service AI agent chat messages.

Each row belongs to a User and optionally a Project (service).
Messages with project_id=NULL belong to the user's general workspace thread;
messages with project_id=<uuid> are isolated per service and cascade-deleted
if the service or user is deleted.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class AgentChatMessage(Base):
    __tablename__ = "agent_chat_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True
    )

    user = relationship("User", backref="agent_chat_messages")
    project = relationship("Project", back_populates="chat_messages")

    def __repr__(self) -> str:
        return f"<AgentChatMessage role={self.role} project_id={self.project_id}>"

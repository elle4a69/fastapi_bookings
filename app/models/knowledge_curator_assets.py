"""Tenant-scoped Knowledge Curator asset and integrity audit models (Port 4A).

- ``KnowledgeFile`` stores tenant/provider-scoped UTF-8 text reference files
  (Markdown, plain text, JSON, JSONL, CSV) with strict filename & 2 MiB size validation.
- ``KnowledgeAuditIssue`` stores persisted findings from the 11-check Knowledge
  Integrity Audit along with optimistic revision fingerprints (`record_revisions_json`)
  so stale resolutions fail closed with HTTP 409 Conflict.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""
    return datetime.now(timezone.utc)


class KnowledgeFile(Base):
    """Tenant/provider-scoped knowledge text asset managed in Knowledge Curator."""

    __tablename__ = "knowledge_files"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "provider_id",
            "filename",
            name="uq_knowledge_files_tenant_provider_filename",
        ),
        Index(
            "ix_knowledge_files_tenant_provider",
            "tenant_id",
            "provider_id",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    filename = Column(String(128), nullable=False)
    content = Column(Text, nullable=False)
    content_type = Column(
        String(64),
        default="text/markdown",
        server_default="text/markdown",
        nullable=False,
    )
    size_bytes = Column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    content_hash = Column(String(64), nullable=False)
    created_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )

    tenant = relationship("Tenant")
    provider = relationship("Provider")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    updated_by = relationship("User", foreign_keys=[updated_by_user_id])

    def __repr__(self) -> str:
        return (
            f"<KnowledgeFile id={self.id} tenant_id={self.tenant_id} "
            f"filename='{self.filename}' size_bytes={self.size_bytes}>"
        )


class KnowledgeAuditIssue(Base):
    """Persisted Knowledge Integrity Audit finding with optimistic concurrency guard."""

    __tablename__ = "knowledge_audit_issues"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'resolved', 'dismissed')",
            name="ck_knowledge_audit_issues_status",
        ),
        CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_knowledge_audit_issues_severity",
        ),
        Index(
            "ix_knowledge_audit_issues_tenant_status",
            "tenant_id",
            "status",
            "created_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    run_id = Column(String(64), nullable=False, index=True)
    issue_type = Column(String(64), nullable=False)
    severity = Column(
        String(16),
        default="medium",
        server_default="medium",
        nullable=False,
    )
    status = Column(
        String(24),
        default="open",
        server_default="open",
        nullable=False,
        index=True,
    )
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    record_ids_json = Column(JSON, default=list, nullable=False)
    record_revisions_json = Column(JSON, default=dict, nullable=False)
    recommended_action = Column(String(64), nullable=True)
    owner_question = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    resolution_action = Column(String(64), nullable=True)
    resolution_notes = Column(Text, nullable=True)
    resolved_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )

    tenant = relationship("Tenant")
    provider = relationship("Provider")
    resolved_by = relationship("User", foreign_keys=[resolved_by_user_id])

    def __repr__(self) -> str:
        return (
            f"<KnowledgeAuditIssue id={self.id} tenant_id={self.tenant_id} "
            f"type='{self.issue_type}' status='{self.status}'>"
        )

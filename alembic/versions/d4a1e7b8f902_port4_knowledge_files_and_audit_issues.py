"""port4_knowledge_files_and_audit_issues

Revision ID: d4a1e7b8f902
Revises: c5f9a1b3d076
Create Date: 2026-12-13 06:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d4a1e7b8f902"
down_revision: Union[str, Sequence[str], None] = "c5f9a1b3d076"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_files",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("providers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("filename", sa.String(length=128), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "content_type",
            sa.String(length=64),
            nullable=False,
            server_default="text/markdown",
        ),
        sa.Column(
            "size_bytes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "provider_id",
            "filename",
            name="uq_knowledge_files_tenant_provider_filename",
        ),
    )
    op.create_index("ix_knowledge_files_id", "knowledge_files", ["id"])
    op.create_index("ix_knowledge_files_tenant_id", "knowledge_files", ["tenant_id"])
    op.create_index("ix_knowledge_files_provider_id", "knowledge_files", ["provider_id"])
    op.create_index(
        "ix_knowledge_files_tenant_provider",
        "knowledge_files",
        ["tenant_id", "provider_id"],
    )

    op.create_table(
        "knowledge_audit_issues",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("providers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("issue_type", sa.String(length=64), nullable=False),
        sa.Column(
            "severity",
            sa.String(length=16),
            nullable=False,
            server_default="medium",
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="open",
        ),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("record_ids_json", sa.JSON(), nullable=False),
        sa.Column("record_revisions_json", sa.JSON(), nullable=False),
        sa.Column("recommended_action", sa.String(length=64), nullable=True),
        sa.Column("owner_question", sa.Text(), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("resolution_action", sa.String(length=64), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column(
            "resolved_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'resolved', 'dismissed')",
            name="ck_knowledge_audit_issues_status",
        ),
        sa.CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_knowledge_audit_issues_severity",
        ),
    )
    op.create_index("ix_knowledge_audit_issues_id", "knowledge_audit_issues", ["id"])
    op.create_index(
        "ix_knowledge_audit_issues_tenant_id", "knowledge_audit_issues", ["tenant_id"]
    )
    op.create_index(
        "ix_knowledge_audit_issues_provider_id", "knowledge_audit_issues", ["provider_id"]
    )
    op.create_index(
        "ix_knowledge_audit_issues_run_id", "knowledge_audit_issues", ["run_id"]
    )
    op.create_index(
        "ix_knowledge_audit_issues_status", "knowledge_audit_issues", ["status"]
    )
    op.create_index(
        "ix_knowledge_audit_issues_tenant_status",
        "knowledge_audit_issues",
        ["tenant_id", "status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_audit_issues_tenant_status", table_name="knowledge_audit_issues"
    )
    op.drop_index("ix_knowledge_audit_issues_status", table_name="knowledge_audit_issues")
    op.drop_index("ix_knowledge_audit_issues_run_id", table_name="knowledge_audit_issues")
    op.drop_index(
        "ix_knowledge_audit_issues_provider_id", table_name="knowledge_audit_issues"
    )
    op.drop_index(
        "ix_knowledge_audit_issues_tenant_id", table_name="knowledge_audit_issues"
    )
    op.drop_index("ix_knowledge_audit_issues_id", table_name="knowledge_audit_issues")
    op.drop_table("knowledge_audit_issues")

    op.drop_index("ix_knowledge_files_tenant_provider", table_name="knowledge_files")
    op.drop_index("ix_knowledge_files_provider_id", table_name="knowledge_files")
    op.drop_index("ix_knowledge_files_tenant_id", table_name="knowledge_files")
    op.drop_index("ix_knowledge_files_id", table_name="knowledge_files")
    op.drop_table("knowledge_files")

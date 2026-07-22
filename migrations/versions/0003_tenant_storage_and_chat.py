"""Add tenant boundaries, object storage keys, and durable chat sessions."""

from alembic import op
import sqlalchemy as sa


revision = "0003_tenant_storage_and_chat"
down_revision = "0002_job_leases_and_embedding_metadata"
branch_labels = None
depends_on = None


JOB_COLUMNS = [
    sa.Column("tenant_id", sa.String(120), nullable=False, server_default="default"),
    sa.Column("created_by", sa.String(200), nullable=False, server_default="local-user"),
    sa.Column("source_object_key", sa.Text(), nullable=True),
    sa.Column("output_pdf_object_key", sa.Text(), nullable=True),
    sa.Column("output_markdown_object_key", sa.Text(), nullable=True),
    sa.Column("release_report_object_key", sa.Text(), nullable=True),
]


def _add_missing_columns(table: str, columns: list[sa.Column]) -> None:
    existing = {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


def _ensure_index(table: str, name: str, columns: list[str]) -> None:
    existing = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, columns)


def upgrade() -> None:
    _add_missing_columns("translation_jobs", JOB_COLUMNS)
    _ensure_index("translation_jobs", "ix_translation_jobs_tenant_id", ["tenant_id"])
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("translation_jobs")}
    if "ux_translation_jobs_idempotency_key" in indexes:
        op.drop_index("ux_translation_jobs_idempotency_key", table_name="translation_jobs")
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("translation_jobs")}
    if "uq_translation_jobs_tenant_idempotency" not in indexes:
        op.create_index(
            "uq_translation_jobs_tenant_idempotency", "translation_jobs",
            ["tenant_id", "idempotency_key"], unique=True,
        )
    _add_missing_columns(
        "document_chunks",
        [sa.Column("tenant_id", sa.String(120), nullable=False, server_default="default")],
    )
    _ensure_index("document_chunks", "ix_document_chunks_tenant_id", ["tenant_id"])
    inspector = sa.inspect(op.get_bind())
    if "chat_sessions" not in inspector.get_table_names():
        op.create_table(
            "chat_sessions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.String(120), nullable=False),
            sa.Column("created_by", sa.String(200), nullable=False),
            sa.Column("job_id", sa.String(36), sa.ForeignKey("translation_jobs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("title", sa.String(240), nullable=False, server_default="Document chat"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("chat_sessions", "ix_chat_sessions_tenant_id", ["tenant_id"])
    _ensure_index("chat_sessions", "ix_chat_sessions_job_id", ["job_id"])
    inspector = sa.inspect(op.get_bind())
    if "chat_messages" not in inspector.get_table_names():
        op.create_table(
            "chat_messages",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("role", sa.String(20), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("citations", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("chat_messages", "ix_chat_messages_session_id", ["session_id"])


def downgrade() -> None:
    op.drop_table("chat_messages")
    op.drop_table("chat_sessions")
    op.drop_index("ix_document_chunks_tenant_id", table_name="document_chunks")
    with op.batch_alter_table("document_chunks") as batch:
        batch.drop_column("tenant_id")
    op.drop_index("ix_translation_jobs_tenant_id", table_name="translation_jobs")
    op.drop_index("uq_translation_jobs_tenant_idempotency", table_name="translation_jobs")
    op.create_index(
        "ux_translation_jobs_idempotency_key", "translation_jobs", ["idempotency_key"], unique=True
    )
    with op.batch_alter_table("translation_jobs") as batch:
        for column in reversed(JOB_COLUMNS):
            batch.drop_column(column.name)

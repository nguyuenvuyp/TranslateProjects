"""Add idempotency, progress, worker leases, and embedding provenance."""

from alembic import op
import sqlalchemy as sa


revision = "0002_job_leases_and_embedding_metadata"
down_revision = "0001_platform_baseline"
branch_labels = None
depends_on = None


JOB_COLUMNS = [
    sa.Column("idempotency_key", sa.String(200), nullable=True),
    sa.Column("request_fingerprint", sa.String(64), nullable=True),
    sa.Column("progress_stage", sa.String(80), nullable=False, server_default="queued"),
    sa.Column("progress_current", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("progress_total", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("worker_id", sa.String(160), nullable=True),
    sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("rag_status", sa.String(32), nullable=False, server_default="pending"),
    sa.Column("rag_error", sa.Text(), nullable=True),
]

CHUNK_COLUMNS = [
    sa.Column("embedding_provider", sa.String(80), nullable=False, server_default="local"),
    sa.Column("embedding_model", sa.String(160), nullable=False, server_default="feature-hash-v1"),
    sa.Column("embedding_version", sa.String(80), nullable=False, server_default="1"),
]


def _add_missing_columns(table: str, columns: list[sa.Column]) -> None:
    existing = {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


def upgrade() -> None:
    _add_missing_columns("translation_jobs", JOB_COLUMNS)
    inspector = sa.inspect(op.get_bind())
    indexes = {item["name"] for item in inspector.get_indexes("translation_jobs")}
    if "ux_translation_jobs_idempotency_key" not in indexes:
        op.create_index(
            "ux_translation_jobs_idempotency_key", "translation_jobs",
            ["idempotency_key"], unique=True,
        )
    inspector = sa.inspect(op.get_bind())
    indexes = {item["name"] for item in inspector.get_indexes("translation_jobs")}
    if "ix_translation_jobs_lease_expires_at" not in indexes:
        op.create_index(
            "ix_translation_jobs_lease_expires_at", "translation_jobs", ["lease_expires_at"]
        )
    _add_missing_columns("document_chunks", CHUNK_COLUMNS)


def downgrade() -> None:
    op.drop_index("ix_translation_jobs_lease_expires_at", table_name="translation_jobs")
    op.drop_index("ux_translation_jobs_idempotency_key", table_name="translation_jobs")
    with op.batch_alter_table("document_chunks") as batch:
        for column in reversed(CHUNK_COLUMNS):
            batch.drop_column(column.name)
    with op.batch_alter_table("translation_jobs") as batch:
        for column in reversed(JOB_COLUMNS):
            batch.drop_column(column.name)

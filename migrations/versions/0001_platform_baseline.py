"""Create the durable platform baseline while adopting pre-Alembic databases."""

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector


revision = "0001_platform_baseline"
down_revision = None
branch_labels = None
depends_on = None


def _vector_type(bind):
    return Vector(256) if bind.dialect.name == "postgresql" else sa.JSON()


def _ensure_index(inspector, table: str, name: str, columns: list[str], *, unique: bool = False) -> None:
    existing = {item["name"] for item in inspector.get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Alembic creates this table before calling the first revision. Its default
        # VARCHAR(32) is too short for our descriptive revision identifiers.
        op.execute(
            "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)"
        )
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "translation_jobs" not in tables:
        op.create_table(
            "translation_jobs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("original_name", sa.String(255), nullable=False),
            sa.Column("source_path", sa.Text(), nullable=False),
            sa.Column("source_sha256", sa.String(64), nullable=False),
            sa.Column("target_language", sa.String(80), nullable=False, server_default="Vietnamese"),
            sa.Column("max_pages", sa.Integer(), nullable=True),
            sa.Column("selected_pages", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(32), nullable=False, server_default="queued"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_type", sa.String(120), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("output_pdf", sa.Text(), nullable=True),
            sa.Column("output_markdown", sa.Text(), nullable=True),
            sa.Column("release_report", sa.Text(), nullable=True),
            sa.Column("final_ready", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "translation_jobs", "ix_translation_jobs_source_sha256", ["source_sha256"])
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "translation_jobs", "ix_translation_jobs_status", ["status"])

    inspector = sa.inspect(bind)
    if "job_events" not in set(inspector.get_table_names()):
        op.create_table(
            "job_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("job_id", sa.String(36), sa.ForeignKey("translation_jobs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event", sa.String(80), nullable=False),
            sa.Column("details", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "job_events", "ix_job_events_job_id", ["job_id"])

    inspector = sa.inspect(bind)
    if "document_chunks" not in set(inspector.get_table_names()):
        op.create_table(
            "document_chunks",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("job_id", sa.String(36), sa.ForeignKey("translation_jobs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("page_number", sa.Integer(), nullable=False),
            sa.Column("segment_id", sa.String(120), nullable=False),
            sa.Column("source_text", sa.Text(), nullable=False),
            sa.Column("translated_text", sa.Text(), nullable=False),
            sa.Column("embedding", _vector_type(bind), nullable=False),
        )
    for name, columns in [
        ("ix_document_chunks_job_id", ["job_id"]),
        ("ix_document_chunks_page_number", ["page_number"]),
        ("ix_document_chunks_segment_id", ["segment_id"]),
    ]:
        inspector = sa.inspect(bind)
        _ensure_index(inspector, "document_chunks", name, columns)


def downgrade() -> None:
    op.drop_table("document_chunks")
    op.drop_table("job_events")
    op.drop_table("translation_jobs")

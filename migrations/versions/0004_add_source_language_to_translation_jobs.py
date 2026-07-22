"""Add source_language column to translation_jobs."""

from alembic import op
import sqlalchemy as sa


revision = "0004_add_source_language_to_translation_jobs"
down_revision = "0003_tenant_storage_and_chat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = {item["name"] for item in sa.inspect(op.get_bind()).get_columns("translation_jobs")}
    if "source_language" not in existing:
        op.add_column(
            "translation_jobs",
            sa.Column("source_language", sa.String(80), nullable=False, server_default="Auto"),
        )


def downgrade() -> None:
    with op.batch_alter_table("translation_jobs") as batch:
        batch.drop_column("source_language")

"""who spoke when during a recording, and hand corrections to its transcript

Revision ID: 0008
Revises: 0007
"""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # [{"name": ..., "start": seconds, "end": seconds}] from the recording browser's active-speaker
    # events; used to put a name in front of each transcript line. No new table, so no RLS change.
    op.add_column("recordings", sa.Column("speaker_timeline", sa.JSON(), nullable=True))
    op.add_column("recordings", sa.Column("transcript_edited_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("recordings", sa.Column("transcript_edited_by", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("recordings", "transcript_edited_by")
    op.drop_column("recordings", "transcript_edited_at")
    op.drop_column("recordings", "speaker_timeline")

"""per-part transcript text and a transcript error reason

Revision ID: 0004
Revises: 0003
"""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Each finished part's text is kept, so a transcript interrupted by a restart resumes
    # from the first unfinished part instead of starting over.
    op.add_column("recording_parts", sa.Column("transcript_text", sa.Text(), nullable=True))
    op.add_column("recordings", sa.Column("transcript_error", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("recordings", "transcript_error")
    op.drop_column("recording_parts", "transcript_text")

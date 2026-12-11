"""Retain the five most recent saved timetable versions.

Revision ID: 007
Revises: 006
"""
from alembic import op
from sqlalchemy.orm import Session

from app.services.schedule_versions import prune_schedule_versions

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as db:
        prune_schedule_versions(db)
        db.commit()


def downgrade() -> None:
    # Pruned history cannot be reconstructed.
    pass

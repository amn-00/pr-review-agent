"""repo private flag

Revision ID: 0103196884dd
Revises: 575c3b47e83b
Create Date: 2026-12-12 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0103196884dd"
down_revision: str | Sequence[str] | None = "575c3b47e83b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Repos saved before this column count as private until their next webhook or reconciler
    # pass records the real value: the public /runs page then hides them rather than leak them.
    op.add_column(
        "repos", sa.Column("private", sa.Boolean(), server_default="true", nullable=False)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("repos", "private")

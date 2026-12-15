"""add geoapify place id and gf flag

Revision ID: a1b2c3d4e5f6
Revises: 3be48352d77e
Create Date: 2026-12-15 01:40:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "3be48352d77e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "restaurants",
        sa.Column("geoapify_place_id", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "restaurants",
        sa.Column(
            "geoapify_gluten_free",
            sa.Boolean(),
            server_default="false",
            nullable=False,
        ),
    )
    op.create_unique_constraint(
        "uq_restaurants_geoapify_place_id", "restaurants", ["geoapify_place_id"]
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_restaurants_geoapify_place_id", "restaurants", type_="unique"
    )
    op.drop_column("restaurants", "geoapify_gluten_free")
    op.drop_column("restaurants", "geoapify_place_id")

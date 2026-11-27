"""Generic direct sources: source identity and downloader linkage.

A direct sidecar is a downloader whose transfer dewarr only observes. Its
source row makes the sidecar searchable and stamps a generation, but it never
duplicates the downloader's settings. No provider data is copied into dewarr.
"""

import sqlalchemy as sa
from alembic import op

revision = "0081_generic_direct_sources"
down_revision = "0080_member_setup"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "source_connections",
        sa.Column("name", sa.String(120), nullable=False, server_default=""),
    )
    op.add_column(
        "source_connections",
        sa.Column("source_type", sa.String(40), nullable=False, server_default="native"),
    )
    op.add_column("source_connections", sa.Column("integration_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "source_connections_integration_id_fkey",
        "source_connections",
        "integrations",
        ["integration_id"],
        ["id"],
    )
    op.create_index(
        "ix_source_connections_integration_id",
        "source_connections",
        ["integration_id"],
    )

    # Built-in sources get a stable display name; direct sources use the
    # administrator-chosen downloader name.
    op.execute(
        """
        UPDATE source_connections
        SET name = CASE key
            WHEN 'mam' THEN 'MAM account'
            WHEN 'prowlarr' THEN 'Prowlarr'
            WHEN 'audiobookbay' THEN 'AudiobookBay'
            WHEN 'slskd' THEN 'Soulseek'
            ELSE name
        END
        """
    )


def downgrade():
    op.drop_index("ix_source_connections_integration_id", table_name="source_connections")
    op.drop_constraint(
        "source_connections_integration_id_fkey",
        "source_connections",
        type_="foreignkey",
    )
    op.drop_column("source_connections", "integration_id")
    op.drop_column("source_connections", "source_type")
    op.drop_column("source_connections", "name")

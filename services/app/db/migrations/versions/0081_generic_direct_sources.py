"""Generic direct sources: named source rows and legacy chomikuj conversion.

Provider-specific code moved out of dewarr core. Existing chomikujd data is
converted to the generic ``direct`` downloader kind and ``direct-file-list``
descriptor parser once; new direct integrations receive their own source row.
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

    # The legacy sidecar was configured as a downloader kind. Convert it to the
    # generic kind and keep its stable source key, so old results and artifacts
    # still point at a valid source row.
    op.execute("UPDATE integrations SET kind = 'direct' WHERE kind = 'chomikuj'")
    op.execute(
        """
        UPDATE source_connections
        SET source_type = 'direct',
            name = COALESCE(NULLIF(name, ''), 'Direct source')
        WHERE key = 'chomikuj'
        """
    )
    op.execute(
        """
        UPDATE source_connections AS source
        SET integration_id = downloader.id,
            name = downloader.name
        FROM integrations AS downloader
        WHERE source.key = 'chomikuj'
          AND downloader.kind = 'direct'
          AND downloader.deleted_at IS NULL
          AND downloader.base_url = source.base_url
        """
    )

    # Freeze the generic parser name in stored artifacts and selections. The
    # legacy reader still accepts the old value, but new comparisons use one
    # identity.
    op.execute(
        """
        UPDATE source_artifacts
        SET descriptor = jsonb_set(descriptor, '{parser}', '"direct-file-list"')
        WHERE descriptor->>'parser' = 'chomikuj-file-list'
        """
    )
    op.execute(
        """
        UPDATE acquisition_selections
        SET frozen = jsonb_set(frozen, '{descriptor,parser}', '"direct-file-list"')
        WHERE frozen #>> '{descriptor,parser}' = 'chomikuj-file-list'
        """
    )


def downgrade():
    op.execute(
        """
        UPDATE acquisition_selections
        SET frozen = jsonb_set(frozen, '{descriptor,parser}', '"chomikuj-file-list"')
        WHERE frozen #>> '{descriptor,parser}' = 'direct-file-list'
          AND frozen #>> '{release,source}' = 'chomikuj'
        """
    )
    op.execute(
        """
        UPDATE source_artifacts
        SET descriptor = jsonb_set(descriptor, '{parser}', '"chomikuj-file-list"')
        WHERE descriptor->>'parser' = 'direct-file-list'
          AND release_snapshot->>'source' = 'chomikuj'
        """
    )
    op.execute(
        """
        UPDATE integrations
        SET kind = 'chomikuj'
        WHERE kind = 'direct'
          AND id IN (
              SELECT integration_id FROM source_connections
              WHERE key = 'chomikuj' AND integration_id IS NOT NULL
          )
        """
    )
    op.drop_index("ix_source_connections_integration_id", table_name="source_connections")
    op.drop_constraint(
        "source_connections_integration_id_fkey",
        "source_connections",
        type_="foreignkey",
    )
    op.drop_column("source_connections", "integration_id")
    op.drop_column("source_connections", "source_type")
    op.drop_column("source_connections", "name")

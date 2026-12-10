"""Реестр GBFS и права для экрана администратора."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def create_host_cooldown():
    op.create_table(
        "host_cooldown",
        sa.Column("hostname", sa.Text(), primary_key=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        schema="app",
    )
    op.execute("grant select, insert, update on app.host_cooldown to app_ingest")


def upgrade():
    create_host_cooldown()
    op.create_index(
        "ix_ingest_run_started_brin",
        "ingest_run",
        ["started_at"],
        schema="app",
        postgresql_using="brin",
    )
    for column in ("registry_status", "country_code", "location"):
        op.add_column("system_setting", sa.Column(column, sa.Text()), schema="app")
    op.execute(
        "update app.system_setting set country_code = 'US', location = 'New York' "
        "where system_id = 'lyft_nyc'"
    )
    op.execute("grant select on app.system_setting, app.ingest_run to app_admin")
    op.execute(
        "grant update (enabled, poll_interval_s, updated_at) on app.system_setting to app_admin"
    )
    op.execute(
        "grant insert (system_id, discovery_url, registry_status, country_code, location), "
        "update (discovery_url, registry_status, country_code, location, updated_at) "
        "on app.system_setting to app_admin"
    )


def downgrade():
    op.drop_table("host_cooldown", schema="app")
    op.execute(
        "revoke update (enabled, poll_interval_s, updated_at) on app.system_setting from app_admin"
    )
    op.execute("revoke select on app.system_setting, app.ingest_run from app_admin")
    op.execute(
        "revoke insert (system_id, discovery_url, registry_status, country_code, location), "
        "update (discovery_url, registry_status, country_code, location, updated_at) "
        "on app.system_setting from app_admin"
    )
    op.drop_index("ix_ingest_run_started_brin", table_name="ingest_run", schema="app")
    for column in ("location", "country_code", "registry_status"):
        op.drop_column("system_setting", column, schema="app")

"""Контрольные суммы интервалов для инкрементального чтения отчётов."""

# ruff: noqa: S608 — имена и SQL-выражения заданы константами миграции
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

# R может удалить и записать тот же день заново. Служебные даты записи не
# участвуют в сумме. Результат не зависит от порядка станций и размера пакета.
DIGEST = """
    sum(hash_record_extended(row(
        station_id, bucket_end, observed_seconds, bikes_seconds, ebikes_seconds,
        ebikes_observed_seconds, bikes_with_ebikes_seconds, docks_seconds,
        docks_observed_seconds, empty_seconds, full_seconds, bikes_added, bikes_removed
    ), 0))
"""
KEY = "system_id, resolution, bucket_start, bucket_end"


def upgrade():
    op.create_index(
        "ix_station_rollup_interval",
        "station_rollup",
        ["system_id", "resolution", "bucket_start"],
        schema="mart",
    )
    op.execute(f"""
        create table mart.rollup_version (
            system_id text not null, resolution text not null,
            bucket_start timestamptz not null, bucket_end timestamptz not null,
            samples bigint not null, digest numeric not null,
            primary key ({KEY})
        )
    """)
    op.execute(f"""
        insert into mart.rollup_version
        select {KEY}, count(*), {DIGEST} from mart.station_rollup group by {KEY}
    """)
    op.execute("alter table mart.rollup_version enable row level security")
    op.execute("grant select on mart.rollup_version to app_operator, app_manager, app_admin")
    op.execute("""
        create policy scoped_read on mart.rollup_version for select to app_operator, app_manager
        using (system_id = nullif(current_setting('app.system_id', true), ''))
    """)
    op.execute("""
        create policy admin_read on mart.rollup_version for select to app_admin using (true)
    """)
    # Переходные таблицы содержат весь пакет. На интервал приходится одна запись.
    for event in ("insert", "update", "delete"):
        refs, queries = [], []
        for side, sign in (("old", "-"), ("new", "")):
            if (event, side) in (("insert", "old"), ("delete", "new")):
                continue
            refs.append(f"{side} table as {side}_rows")
            queries.append(
                f"select {KEY}, {sign}count(*) as n, {sign}{DIGEST} as d "
                f"from {side}_rows group by {KEY}"
            )
        op.execute(f"""
            create function mart.rollup_{event}() returns trigger
            language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
            begin
                insert into mart.rollup_version as v
                select {KEY}, sum(n), sum(d) from ({" union all ".join(queries)}) changes
                group by {KEY} order by {KEY}
                on conflict ({KEY}) do update
                set samples = v.samples + excluded.samples, digest = v.digest + excluded.digest;
                return null;
            end $$
        """)
        op.execute(f"revoke all on function mart.rollup_{event}() from public")
        op.execute(f"""
            create trigger rollup_{event} after {event} on mart.station_rollup
            referencing {" ".join(refs)} for each statement execute function mart.rollup_{event}()
        """)

    op.execute("""
        create function mart.rollup_truncated() returns trigger
        language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
        begin
            truncate table mart.rollup_version;
            return null;
        end $$
    """)
    op.execute("revoke all on function mart.rollup_truncated() from public")
    op.execute("""
        create trigger rollup_truncated after truncate on mart.station_rollup
        for each statement execute function mart.rollup_truncated()
    """)


def downgrade():
    for event in ("insert", "update", "delete", "truncated"):
        op.execute(f"drop trigger rollup_{event} on mart.station_rollup")
        op.execute(f"drop function mart.rollup_{event}()")
    op.execute("drop table mart.rollup_version")
    op.drop_index("ix_station_rollup_interval", table_name="station_rollup", schema="mart")

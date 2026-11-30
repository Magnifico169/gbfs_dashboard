"""Настройки систем и журнал запусков приёма."""

import logging
from datetime import UTC, datetime

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.enums import IngestStatus
from app.models import IngestRun, SystemSetting


class IngestRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def enabled_systems(self, shard_count: int = 1, shard_index: int = 0) -> list[SystemSetting]:
        query = select(SystemSetting).where(
            SystemSetting.enabled,
            or_(SystemSetting.registry_status.is_(None), SystemSetting.registry_status == "public"),
        )
        if shard_count > 1:
            query = query.where(
                text("(hashtextextended(system_id, 0) & 9223372036854775807) % :count = :idx")
            ).params(count=shard_count, idx=shard_index)
        return list(self.session.scalars(query))

    def log_run(
        self,
        system_id: str,
        feed: str,
        started_at: datetime,
        status: IngestStatus,
        http_status: int | None = None,
        rows_in: int = 0,
        rows_written: int = 0,
        rows_quarantined: int = 0,
        error: str | None = None,
    ) -> None:
        if error:
            logging.getLogger("gbfs_ingest").error("%s %s: %s", system_id, feed, error)
        self.session.add(
            IngestRun(
                system_id=system_id,
                feed=feed,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                status=status.value,
                http_status=http_status,
                error=error,
                rows_in=rows_in,
                rows_written=rows_written,
                rows_quarantined=rows_quarantined,
            )
        )

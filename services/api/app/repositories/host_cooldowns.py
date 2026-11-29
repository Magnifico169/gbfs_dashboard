"""Общая для всех процессов приёма пауза по имени хоста."""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import Database
from app.models.ingest import HostCooldown


class HostCooldowns:
    def __init__(self, database: Database):
        self.database = database

    def active_until(self, hostname: str) -> datetime | None:
        with self.database.session() as session:
            return session.scalar(
                select(HostCooldown.retry_at).where(
                    HostCooldown.hostname == hostname, HostCooldown.retry_at > func.now()
                )
            )

    def extend(self, hostname: str, retry_at: datetime) -> datetime:
        statement = insert(HostCooldown).values(hostname=hostname, retry_at=retry_at)
        with self.database.transaction() as session:
            return session.scalar(
                statement.on_conflict_do_update(
                    index_elements=[HostCooldown.hostname],
                    set_={
                        "retry_at": func.greatest(
                            HostCooldown.retry_at, statement.excluded.retry_at
                        ),
                        "updated_at": func.now(),
                    },
                ).returning(HostCooldown.retry_at)
            )

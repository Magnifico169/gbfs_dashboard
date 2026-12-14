"""Ролл-апы: единственный писатель — сервис аналитики на R."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Double,
    Index,
    Integer,
    Numeric,
    Table,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

rollup_version = Table(
    "rollup_version",
    Base.metadata,
    Column("system_id", Text, primary_key=True),
    Column("resolution", Text, primary_key=True),
    Column("bucket_start", DateTime(timezone=True), primary_key=True),
    Column("bucket_end", DateTime(timezone=True), primary_key=True),
    Column("samples", BigInteger, nullable=False),
    Column("digest", Numeric, nullable=False),
    schema="mart",
)


class StationRollup(Base):
    __tablename__ = "station_rollup"
    __table_args__ = (
        Index("ix_station_rollup_interval", "system_id", "resolution", "bucket_start"),
        CheckConstraint("resolution in ('10m', 'hour', 'day')", name="rollup_resolution"),
        {"schema": "mart"},
    )

    system_id: Mapped[str] = mapped_column(Text, primary_key=True)
    station_id: Mapped[str] = mapped_column(Text, primary_key=True)
    resolution: Mapped[str] = mapped_column(Text, primary_key=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    bucket_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_seconds: Mapped[float] = mapped_column(Double)
    bikes_seconds: Mapped[float] = mapped_column(Double)
    ebikes_seconds: Mapped[float] = mapped_column(Double, server_default="0")
    ebikes_observed_seconds: Mapped[float] = mapped_column(Double, server_default="0")
    bikes_with_ebikes_seconds: Mapped[float] = mapped_column(Double, server_default="0")
    docks_seconds: Mapped[float] = mapped_column(Double)
    docks_observed_seconds: Mapped[float] = mapped_column(Double)
    empty_seconds: Mapped[float] = mapped_column(Double)
    full_seconds: Mapped[float] = mapped_column(Double)
    bikes_min: Mapped[int | None] = mapped_column(Integer)
    bikes_max: Mapped[int | None] = mapped_column(Integer)
    docks_min: Mapped[int | None] = mapped_column(Integer)
    docks_max: Mapped[int | None] = mapped_column(Integer)
    samples: Mapped[int] = mapped_column(Integer)
    bikes_added: Mapped[int] = mapped_column(Integer)
    bikes_removed: Mapped[int] = mapped_column(Integer)


class RollupCursor(Base):
    __tablename__ = "rollup_cursor"
    __table_args__ = {"schema": "mart"}

    system_id: Mapped[str] = mapped_column(Text, primary_key=True)
    processed_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))

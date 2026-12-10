"""Отчёты читают только mart и справочники, с контекстом RLS вызывающего."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import Float, and_, cast, func, select, true, union_all

from app.core.config.settings import get_settings
from app.models import LoadForecast, RollupCursor, Station, StationInsight, StationRollup, System
from app.repositories.dashboard import serialize
from app.services.reporting import SUM_FIELDS, metrics, resolution_for, segments


def rollup_source(system_id, station_id, start, end, resolution, timezone):
    r = StationRollup
    pieces = []
    for level, left, right in segments(
        start=start, end=end, resolution=resolution, timezone=timezone
    ):
        lower, upper = func.greatest(r.bucket_start, left), func.least(r.bucket_end, right)
        duration = func.extract("epoch", upper - lower)
        fraction = cast(duration, Float) / func.extract("epoch", r.bucket_end - r.bucket_start)
        query = select(
            r.station_id,
            lower.label("bucket_start"),
            upper.label("bucket_end"),
            (fraction < 1).label("estimated"),
            *[(getattr(r, field) * fraction).label(field) for field in SUM_FIELDS],
        ).where(
            r.system_id == system_id,
            r.resolution == level,
            r.bucket_end > left,
            r.bucket_start < right,
        )
        if station_id:
            query = query.where(r.station_id == station_id)
        pieces.append(query)
    return union_all(*pieces).subquery()


class ReportRepository:
    def __init__(self, session):
        self.session = session

    def report(self, system_id, start, end, station_id=None):
        system = self.session.get(System, system_id)
        if system is None:
            raise LookupError("system_not_found")
        station = None
        if station_id:
            station = self.session.scalar(
                select(Station).where(
                    Station.system_id == system_id,
                    Station.station_id == station_id,
                    Station.valid_to.is_(None),
                )
            )
            if station is None:
                raise LookupError("station_not_found")
        resolution = resolution_for(start, end)
        params = {
            "system_id": system_id,
            "station_id": station_id,
            "start": start,
            "end": end,
            "timezone": system.timezone,
        }
        source = rollup_source(**params, resolution=resolution)
        sums = [func.sum(source.c[f]).label(f) for f in SUM_FIELDS]
        series = [
            metrics(dict(row))
            for row in self.session.execute(
                select(
                    source.c.bucket_start,
                    source.c.bucket_end,
                    func.bool_or(source.c.estimated).label("estimated"),
                    *sums,
                )
                .group_by(source.c.bucket_start, source.c.bucket_end)
                .order_by(source.c.bucket_start)
            ).mappings()
        ]
        ranking = [
            metrics(dict(row))
            for row in self.session.execute(
                select(
                    source.c.station_id, Station.name, Station.capacity, Station.region_id, *sums
                )
                .join(
                    Station,
                    and_(
                        Station.system_id == system_id,
                        Station.station_id == source.c.station_id,
                        Station.valid_to.is_(None),
                    ),
                )
                .group_by(source.c.station_id, Station.name, Station.capacity, Station.region_id)
            ).mappings()
        ]
        for row in ranking:
            row["per_dock"] = (
                (row["bikes_added"] + row["bikes_removed"]) / row["capacity"]
                if row["capacity"]
                else None
            )
        ranking.sort(
            key=lambda row: (row["per_dock"] is not None, row["per_dock"] or 0), reverse=True
        )
        total = metrics({f: sum(row[f] or 0 for row in series) for f in SUM_FIELDS})
        cursor = self.session.get(RollupCursor, system_id)
        insights = self.session.scalars(
            select(StationInsight).where(StationInsight.system_id == system_id)
        )
        insight_rows = [serialize(row) for row in insights]
        for row in insight_rows:
            row.pop("profile", None)
        hourly = rollup_source(**params, resolution="hour") if resolution == "day" else source
        profile_rows, departures = self.hourly_charts(
            system_id=system_id, source=hourly, timezone=system.timezone
        )
        now = datetime.now(UTC)
        for row in insight_rows:
            age = row.get("age_seconds")
            if age is not None:
                row["age_seconds"] = age + max(
                    0, (now - datetime.fromisoformat(row["as_of"])).total_seconds()
                )
                if row["quality"] == "fresh" and row["age_seconds"] > get_settings().stale_after_s:
                    row["quality"] = "stale"
                    row.pop("occupancy", None)
                    row.pop("electric_share", None)
        forecast = None
        if station_id:
            forecast = self.session.scalar(
                select(LoadForecast)
                .where(
                    LoadForecast.system_id == system_id,
                    LoadForecast.station_id == station_id,
                    LoadForecast.anchor <= end,
                    LoadForecast.anchor >= end - timedelta(hours=1),
                )
                .order_by(LoadForecast.anchor.desc())
                .limit(1)
            )
        return {
            "system": serialize(system),
            "station": serialize(station) if station else None,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "resolution": resolution,
            "series": [
                {
                    **row,
                    "bucket_start": row["bucket_start"].isoformat(),
                    "bucket_end": row["bucket_end"].isoformat(),
                }
                for row in series
            ],
            "ranking": ranking,
            "total": total,
            "insights": insight_rows,
            "profile": profile_rows,
            "departures": departures,
            "forecast": serialize(forecast) if forecast else None,
            "processed_until": cursor.processed_until.isoformat() if cursor else None,
            "estimated": any(row["estimated"] for row in series),
            "movement_estimate": "lower_bound",
            "bounds": "clipped_10m_edges",
        }

    def station_buckets(self, system_id, start, end, resolution, timezone):
        source = rollup_source(
            system_id=system_id,
            station_id=None,
            start=start,
            end=end,
            resolution=resolution,
            timezone=timezone,
        )
        rows = self.session.execute(
            select(
                source.c.station_id,
                source.c.bucket_start,
                source.c.bikes_seconds,
                source.c.observed_seconds,
                source.c.docks_seconds,
                source.c.docks_observed_seconds,
            )
            .join(
                Station,
                and_(
                    Station.system_id == system_id,
                    Station.station_id == source.c.station_id,
                    Station.valid_to.is_(None),
                ),
            )
            .order_by(source.c.station_id, source.c.bucket_start)
        )
        stations = {}
        for station, stamp, bikes, observed, docks, docks_observed in rows:
            stations.setdefault(station, []).append(
                (stamp.timestamp(), bikes, observed, docks, docks_observed)
            )
        return stations

    def station_insights(self, system_id, station_ids):
        query = (
            select(
                Station.station_id,
                Station.name,
                Station.capacity,
                StationInsight.occupancy,
                StationInsight.quality,
            )
            .outerjoin(
                StationInsight,
                and_(
                    StationInsight.system_id == system_id,
                    StationInsight.station_id == Station.station_id,
                ),
            )
            .where(
                Station.system_id == system_id,
                Station.valid_to.is_(None),
                Station.station_id.in_(station_ids),
            )
        )
        return [dict(row) for row in self.session.execute(query).mappings()]

    def last_load(self, system_id, station_id):
        # A manager can read these aggregates even when the latest insight is stale or absent.
        r = StationRollup
        latest = (
            select(
                r.bucket_end,
                r.bikes_seconds,
                r.observed_seconds,
                r.docks_seconds,
                r.docks_observed_seconds,
            )
            .where(
                r.system_id == system_id, r.station_id == Station.station_id, r.observed_seconds > 0
            )
            .order_by(r.bucket_end.desc(), r.bucket_start.desc())
            .limit(1)
            .lateral()
        )
        query = (
            select(Station.capacity, latest)
            .select_from(Station)
            .join(latest, true())
            .where(Station.system_id == system_id, Station.valid_to.is_(None))
        )
        if station_id:
            query = query.where(Station.station_id == station_id)
        result = []
        for row in self.session.execute(query):
            bikes = row.bikes_seconds / row.observed_seconds
            places = row.capacity
            if places is None and row.docks_observed_seconds == row.observed_seconds:
                places = bikes + row.docks_seconds / row.docks_observed_seconds
            result.append({"bikes": bikes, "places": places, "end": row.bucket_end.isoformat()})
        return result

    def hourly_charts(self, system_id, source, timezone):
        local = func.timezone(timezone, source.c.bucket_start)
        weekday = func.extract("isodow", local)
        hour = func.extract("hour", local)
        query = (
            select(
                weekday.label("weekday"),
                hour.label("hour"),
                func.sum(source.c.bikes_removed).label("removed"),
                func.sum(source.c.observed_seconds).filter(Station.capacity > 0).label("weight"),
                func.sum(source.c.bikes_seconds / func.nullif(Station.capacity, 0))
                .filter(Station.capacity > 0)
                .label("weighted"),
            )
            .outerjoin(
                Station,
                and_(
                    Station.system_id == system_id,
                    Station.station_id == source.c.station_id,
                    Station.valid_to.is_(None),
                ),
            )
            .where(source.c.observed_seconds > 0)
            .group_by(weekday, hour)
            .order_by(weekday, hour)
        )
        profile = []
        departures = [None] * 24
        for row in self.session.execute(query):
            index = int(row.hour)
            departures[index] = (departures[index] or 0) + float(row.removed or 0)
            if row.weight:
                profile.append(
                    {
                        "weekday": int(row.weekday),
                        "hour": index,
                        "observed_seconds": float(row.weight),
                        "weighted": float(row.weighted),
                        "occupancy": float(row.weighted / row.weight),
                    }
                )
        return profile, departures

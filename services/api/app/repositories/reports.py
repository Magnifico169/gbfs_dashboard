"""Отчёты читают только mart и справочники, с контекстом RLS вызывающего."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, select, true

from app.core.config.settings import get_settings
from app.models import LoadForecast, RollupCursor, Station, StationInsight, StationRollup, System
from app.repositories.dashboard import serialize
from app.repositories.intervals import IntervalCache, ReportIntervals
from app.services.reporting import SUM_FIELDS, metrics, resolution_for


class ReportRepository:
    def __init__(self, session, cache=None, access=None):
        self.session = session
        self.cache = cache or IntervalCache()
        self.access = access

    def _intervals(self, system_id, station_id, timezone):
        return ReportIntervals(
            session=self.session,
            cache=self.cache,
            access=self.access,
            system_id=system_id,
            station_id=station_id,
            timezone=timezone,
        )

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
        intervals = self._intervals(
            system_id=system_id, station_id=station_id, timezone=system.timezone
        )
        series, ranking, profile_rows, departures = intervals.aggregate(
            start=start, end=end, resolution=resolution
        )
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
        intervals = self._intervals(system_id=system_id, station_id=None, timezone=timezone)
        stations = {}
        for stamp, _, ratio, rows in intervals.read(start=start, end=end, resolution=resolution):
            for row in rows:
                if row[0] in intervals.catalog:
                    values = dict(zip(SUM_FIELDS, row[1:], strict=True))
                    stations.setdefault(row[0], []).append(
                        (
                            stamp.timestamp(),
                            values["bikes_seconds"] * ratio,
                            values["observed_seconds"] * ratio,
                            values["docks_seconds"] * ratio,
                            values["docks_observed_seconds"] * ratio,
                        )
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

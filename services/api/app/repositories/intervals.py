"""Повторно используемые интервалы отчётов. Версии проверяются при каждом промахе TTL."""

from collections import OrderedDict, defaultdict
from datetime import UTC
from hashlib import sha256
from operator import add
from struct import Struct
from threading import Lock
from zlib import compress, decompress
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, tuple_

from app.models import Station, StationRollup
from app.models.analytics import rollup_version
from app.services.reporting import SUM_FIELDS, metrics, segments

OBSERVED = SUM_FIELDS.index("observed_seconds")
BIKES = SUM_FIELDS.index("bikes_seconds")
REMOVED = SUM_FIELDS.index("bikes_removed")


# Строка хранит индекс станции в отсортированном справочнике и исходные
# показатели. Сжатие по интервалам ограничивает память длинных отчётов.
SAMPLE = Struct("=i" + "d" * len(SUM_FIELDS))
MAX_BYTES = 64 * 1024 * 1024


class IntervalCache:
    """Общий на процесс LRU. Ограничены объём данных и число ключей."""

    def __init__(self):
        self.items = OrderedDict()
        self.weight = 0
        self.lock = Lock()

    def get(self, key):
        with self.lock:
            if key not in self.items:
                return None
            self.items.move_to_end(key)
            return self.items[key]

    def put(self, key, block):
        with self.lock:
            self.weight -= len(self.items.pop(key, b""))
            self.items[key] = block
            self.weight += len(block)
            while self.weight > MAX_BYTES or len(self.items) > 16_384:
                self.weight -= len(self.items.popitem(last=False)[1])


class ReportIntervals:
    def __init__(self, session, cache, access, system_id, station_id, timezone):
        self.session = session
        self.cache = cache
        self.system_id = system_id
        self.station_id = station_id
        self.timezone = timezone
        # Смена зоны или состава справочника меняет доступность исторических строк RLS.
        query = select(Station.station_id, Station.name, Station.capacity, Station.region_id).where(
            Station.system_id == system_id, Station.valid_to.is_(None)
        )
        if station_id:
            query = query.where(Station.station_id == station_id)
        self.catalog = {r.station_id: dict(r) for r in session.execute(query).mappings()}
        self.ids = sorted(self.catalog)
        self.index = {station: i for i, station in enumerate(self.ids)}
        self.scope = (
            access,
            system_id,
            station_id,
            sha256(repr(self.ids).encode()).digest(),
        )

    def _fetch(self, missing, profile):
        r = StationRollup
        columns = [r.resolution, r.bucket_start, r.bucket_end]
        if profile:
            # Годовой профиль читает почасовые суммы, без выгрузки всех станций за год.
            query = (
                select(
                    *columns,
                    func.sum(r.bikes_removed),
                    func.sum(r.observed_seconds).filter(Station.capacity > 0),
                    func.sum(r.bikes_seconds / func.nullif(Station.capacity, 0)).filter(
                        Station.capacity > 0
                    ),
                )
                .outerjoin(
                    Station,
                    and_(
                        Station.system_id == r.system_id,
                        Station.station_id == r.station_id,
                        Station.valid_to.is_(None),
                    ),
                )
                .where(r.observed_seconds > 0)
                .group_by(*columns)
            )
        else:
            query = select(*columns, r.station_id, *(getattr(r, f) for f in SUM_FIELDS))
        query = query.where(r.system_id == self.system_id)
        if self.station_id:
            query = query.where(r.station_id == self.station_id)
        for offset in range(0, len(missing), 512):
            batch = missing[offset : offset + 512]
            statement = (
                query.where(tuple_(*columns).in_(batch))
                .order_by(*columns, *([] if profile else [r.station_id]))
                .execution_options(yield_per=2048)
            )
            previous = None
            block = bytearray()
            found = set()
            for row in self.session.execute(statement):
                interval = row[:3]
                found.add(interval)
                if profile:
                    yield interval, row[3:]
                    continue
                if previous is not None and previous != interval:
                    yield previous, compress(block, level=1)
                    block.clear()
                block.extend(SAMPLE.pack(self.index.get(row[3], -1), *row[4:]))
                previous = interval
            if previous is not None:
                yield previous, compress(block, level=1)
            for interval in set(batch) - found:
                yield interval, b""

    def _samples(self, block):
        for row in SAMPLE.iter_unpack(decompress(block)):
            # Администратор видит также историю выбывших станций. Их нет в рейтинге.
            yield (self.ids[row[0]] if row[0] >= 0 else None, *row[1:])

    def read(self, start, end, resolution, profile=False):
        plan = segments(start=start, end=end, resolution=resolution, timezone=self.timezone)
        v = rollup_version.c
        query = (
            select(v.resolution, v.bucket_start, v.bucket_end, v.samples, v.digest)
            .where(
                v.system_id == self.system_id,
                v.samples > 0,
                or_(
                    *(
                        and_(v.resolution == level, v.bucket_end > left, v.bucket_start < right)
                        for level, left, right in plan
                    )
                ),
            )
            .order_by(v.bucket_start)
        )
        scope = self.scope
        if profile:
            scope = (
                *scope,
                sha256(
                    repr(sorted((k, r["capacity"]) for k, r in self.catalog.items())).encode()
                ).digest(),
            )
        intervals, missing, keys = {}, [], {}
        for version in self.session.execute(query):
            interval = version[:3]
            key = (scope, profile, *version)
            keys[interval] = key
            intervals[interval] = self.cache.get(key=key)
            if intervals[interval] is None:
                missing.append(interval)
        for interval, rows in self._fetch(missing=missing, profile=profile):
            intervals[interval] = rows
            self.cache.put(key=keys[interval], block=rows)
        # Точные границы запроса могут сдвинуться внутри того же интервала.
        for level, left, right in plan:
            for (kind, a, b), rows in intervals.items():
                if kind != level or b <= left or a >= right or not rows:
                    continue
                lo, hi = max(a, left), min(b, right)
                values = rows if profile else self._samples(block=rows)
                yield lo.astimezone(UTC), hi.astimezone(UTC), (hi - lo) / (b - a), values

    def aggregate(self, start, end, resolution):
        zone = ZoneInfo(key=self.timezone)
        sums = {}
        series = []
        hourly = defaultdict(lambda: [0.0, 0.0, 0.0])
        for lo, hi, ratio, rows in self.read(start=start, end=end, resolution=resolution):
            bucket = [0.0] * len(SUM_FIELDS)
            local = lo.astimezone(zone)
            slot = local.isoweekday(), local.hour
            for row in rows:
                station = row[0]
                values = row[1:] if ratio == 1 else tuple(x * ratio for x in row[1:])
                bucket = list(map(add, bucket, values))
                if station in self.catalog:
                    sums[station] = (
                        tuple(map(add, sums[station], values)) if station in sums else values
                    )
                if resolution != "day" and values[OBSERVED] > 0:
                    capacity = self.catalog.get(station, {}).get("capacity")
                    hourly[slot][0] += values[REMOVED]
                    if capacity and capacity > 0:
                        hourly[slot][1] += values[OBSERVED]
                        hourly[slot][2] += values[BIKES] / capacity
            series.append(
                {
                    "bucket_start": lo,
                    "bucket_end": hi,
                    "estimated": ratio < 1,
                    **metrics(row=dict(zip(SUM_FIELDS, bucket, strict=True))),
                }
            )
        if resolution == "day":
            for lo, _, ratio, rows in self.read(
                start=start, end=end, resolution="hour", profile=True
            ):
                local = lo.astimezone(zone)
                slot = local.isoweekday(), local.hour
                for i, value in enumerate(rows):
                    hourly[slot][i] += (value or 0) * ratio
        ranking = [
            {**self.catalog[key], **metrics(row=dict(zip(SUM_FIELDS, values, strict=True)))}
            for key, values in sums.items()
        ]
        profile, departures = [], [None] * 24
        for (day, hour), (removed, weight, weighted) in sorted(hourly.items()):
            departures[hour] = (departures[hour] or 0) + removed
            if weight:
                profile.append(
                    {
                        "weekday": day,
                        "hour": hour,
                        "observed_seconds": weight,
                        "weighted": weighted,
                        "occupancy": weighted / weight,
                    }
                )
        return series, ranking, profile, departures

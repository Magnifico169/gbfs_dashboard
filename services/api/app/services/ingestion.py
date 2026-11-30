"""Приём данных: применение фидов к БД (IngestService) и опрос по расписанию (Poller).

IngestService принимает уже разобранный JSON и не ходит в сеть, поэтому проверяется на
сохранённых фикстурах. Журнал запусков пишется отдельной транзакцией, чтобы ошибка записи
данных не теряла запись о запуске.
"""

import logging
from concurrent.futures import Executor, Future
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clients.gbfs import GbfsClient, HostPaused
from app.core.config.settings import Settings
from app.core.database import Database
from app.enums import IngestStatus
from app.repositories.ingest import IngestRepository
from app.repositories.notifications import snapshot_ready
from app.repositories.reference import ReferenceRepository
from app.repositories.station_state import StationStateRepository
from app.schemas.gbfs import VehicleTypeRow
from app.schemas.ingest import FetchResult, ReferenceResult, StatusCounts
from app.schemas.types import to_int
from app.services import normalization
from app.services.models import SystemState
from app.services.validation import validate_station_status

log = logging.getLogger("gbfs_ingest")

REFERENCE_FEEDS = ("system_information", "station_information", "vehicle_types", "system_regions")


class IngestService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.settings = settings
        self.session = session
        self.reference = ReferenceRepository(session)
        self.state = StationStateRepository(session)

    def apply_reference(
        self,
        system_id: str,
        version: str,
        feeds: dict[str, dict[str, Any]],
        now: datetime | None = None,
    ) -> ReferenceResult:
        now = now or datetime.now(UTC)
        self.reference.upsert_system(
            normalization.normalize_system_information(feeds["system_information"], system_id),
            version,
        )
        stations = normalization.normalize_station_information(
            feeds["station_information"], system_id
        )
        self.reference.sync_stations(stations, system_id, now)

        vehicle_types = None
        if "vehicle_types" in feeds:
            vehicle_types = normalization.normalize_vehicle_types(feeds["vehicle_types"], system_id)
            self.reference.upsert_vehicle_types(vehicle_types)
        if "system_regions" in feeds:
            self.reference.upsert_regions(
                normalization.normalize_regions(feeds["system_regions"], system_id)
            )
        snapshot_ready(self.session, system_id)
        return ReferenceResult(stations=len(stations), vehicle_types=vehicle_types)

    def apply_station_status(
        self,
        system_id: str,
        feed: dict[str, Any],
        vehicle_types: list[VehicleTypeRow] | None = None,
        fetched_at: datetime | None = None,
    ) -> StatusCounts:
        fetched_at = fetched_at or datetime.now(UTC)
        status = normalization.normalize_station_status(
            feed, system_id, vehicle_types, self.settings.electric_propulsion_types
        )
        reasons = validate_station_status(
            status,
            self.reference.capacity_by_station(system_id),
            fetched_at,
            self.settings.future_tolerance_s,
        )
        rejected = [(row, reason) for row, reason in zip(status, reasons, strict=True) if reason]
        accepted = [row for row, reason in zip(status, reasons, strict=True) if not reason]
        self.state.quarantine(rejected, fetched_at)
        written = self.state.write_status(
            accepted, system_id, fetched_at, self.settings.stale_after_s
        )
        snapshot_ready(self.session, system_id)
        return StatusCounts(
            rows_in=len(status), rows_written=written, rows_quarantined=len(rejected)
        )


class RecordedFeedError(RuntimeError):
    """Причина уже записана в журнал конкретного фида."""


class MissingStationFeed(RuntimeError):
    """Система публикует фиды без станций."""


class Poller:
    def __init__(self, database: Database, client: GbfsClient, settings: Settings) -> None:
        self.database = database
        self.client = client
        self.settings = settings
        self.states: dict[str, SystemState] = {}
        self.pending: dict[str, Future] = {}
        self._partitions_date: date | None = None

    def _log_run(self, state: SystemState, feed: str, started_at: datetime, **kwargs: Any) -> None:
        with self.database.transaction() as session:
            IngestRepository(session).log_run(state.system_id, feed, started_at, **kwargs)

    def _fetch(self, state: SystemState, feed: str, url: str) -> FetchResult:
        """Забирает фид и пишет запуск в журнал; ошибка возвращается значением."""
        started_at = datetime.now(UTC)
        result = self.client.fetch_json(url, state.etags.get(url))
        if result.error:
            run_status = IngestStatus.ERROR
        elif result.status == status.HTTP_304_NOT_MODIFIED:
            run_status = IngestStatus.NOT_MODIFIED
        else:
            run_status = IngestStatus.OK
        # успешный station_status пишется вместе с данными, с числом строк
        if feed != "station_status" or run_status != IngestStatus.OK:
            self._log_run(
                state,
                feed,
                started_at,
                status=run_status,
                http_status=result.status,
                error=result.error,
            )
        if result.retry_at is not None:
            raise HostPaused(retry_at=result.retry_at)
        return result

    @staticmethod
    def _remember(state: SystemState, url: str, result: FetchResult) -> None:
        if result.status == status.HTTP_304_NOT_MODIFIED:
            return
        if result.etag:
            state.etags[url] = result.etag
        else:
            state.etags.pop(url, None)
        if result.etag and result.body is not None:
            state.bodies[url] = result.body
        else:
            state.bodies.pop(url, None)

    def refresh_reference(self, state: SystemState, now: datetime) -> None:
        pending: dict[str, FetchResult] = {}

        def fetch(feed: str, url: str) -> dict[str, Any]:
            result = self._fetch(state, feed, url)
            if result.error:
                raise RecordedFeedError(f"{feed}: {result.error}")
            body = (
                state.bodies.get(url)
                if result.status == status.HTTP_304_NOT_MODIFIED
                else result.body
            )
            if body is None:
                raise RuntimeError(f"{feed}: пустой ответ без сохранённого фида")
            pending[url] = result
            return body

        parsed = normalization.parse_discovery(fetch("gbfs", state.discovery_url))
        if not {"station_information", "station_status"}.issubset(parsed.feeds):
            raise MissingStationFeed("Система не публикует обязательные станционные фиды")
        feeds = {
            feed: fetch(feed, parsed.feeds[feed])
            for feed in REFERENCE_FEEDS
            if feed in parsed.feeds
        }
        if "system_information" not in feeds or "station_information" not in feeds:
            raise RuntimeError("справочные фиды недоступны")
        with self.database.transaction() as session:
            reference = IngestService(session, self.settings).apply_reference(
                state.system_id, parsed.version or "", feeds, now
            )
        for url, result in pending.items():
            self._remember(state, url, result)
        state.version, state.feed_urls = parsed.version, parsed.feeds
        state.vehicle_types = reference.vehicle_types
        state.reference_at = now
        log.info("%s: справочники обновлены, станций %d", state.system_id, reference.stations)

    def ingest_system(self, state: SystemState, now: datetime) -> None:
        """Один цикл по системе: при необходимости обновляет справочники, затем снимок."""
        refresh = timedelta(seconds=self.settings.reference_refresh_s)
        if now - state.reference_at > refresh or not state.feed_urls:
            self.refresh_reference(state, now)
        url = state.feed_urls.get("station_status")
        if url is None:
            raise RuntimeError("в фиде нет station_status")

        started_at = datetime.now(UTC)
        result = self._fetch(state, "station_status", url)
        if result.error:
            raise RecordedFeedError(f"station_status: {result.error}")
        if result.status == status.HTTP_304_NOT_MODIFIED:
            with self.database.transaction() as session:
                StationStateRepository(session).touch_current(
                    state.system_id, state.status_checked_at, now
                )
            state.status_checked_at = now
            return
        if result.body is None:
            raise RuntimeError("station_status: пустой ответ")
        try:
            with self.database.transaction() as session:
                counts = IngestService(session, self.settings).apply_station_status(
                    state.system_id, result.body, state.vehicle_types, fetched_at=started_at
                )
                IngestRepository(session).log_run(
                    state.system_id,
                    "station_status",
                    started_at,
                    IngestStatus.OK,
                    result.status,
                    counts.rows_in,
                    counts.rows_written,
                    counts.rows_quarantined,
                )
        except Exception as exc:
            self._log_run(
                state,
                "station_status",
                started_at,
                status=IngestStatus.ERROR,
                error=f"запись: {exc}"[:500],
            )
            raise RecordedFeedError(str(exc)) from exc
        # Для station_status ответ 304 только подтверждает свежесть уже записанных данных.
        if result.etag:
            state.etags[url] = result.etag
        else:
            state.etags.pop(url, None)
        state.status_checked_at = started_at
        state.ttl = max(0, min(to_int(result.body.get("ttl")) or 0, 2147483647))
        log.info(
            "%s: принято %d, записано %d, в карантине %d",
            state.system_id,
            counts.rows_in,
            counts.rows_written,
            counts.rows_quarantined,
        )

    def schedule_next(self, state: SystemState, now: datetime, ok: bool) -> None:
        interval = state.poll_interval_s or self.settings.poll_timeout_s
        if ok:
            interval = max(interval, state.ttl)
        state.next_due = now + timedelta(seconds=interval)

    def poll_one(self, state: SystemState, now: datetime) -> None:
        # При смене числа шардов старые и новые поды могут ненадолго пересечься.
        with self.database.transaction() as session:
            locked = session.scalar(
                text("select pg_try_advisory_xact_lock(hashtextextended(:system, 7))"),
                {"system": state.system_id},
            )
            if not locked:
                self.schedule_next(state=state, now=now, ok=False)
                return
            try:
                self.ingest_system(state=state, now=now)
            except HostPaused as exc:
                self.schedule_next(state=state, now=datetime.now(UTC), ok=False)
                state.next_due = max(state.next_due, exc.retry_at)
            except RecordedFeedError:
                self.schedule_next(state=state, now=datetime.now(UTC), ok=False)
            except Exception as exc:
                self._log_run(
                    state=state,
                    feed="discovery" if isinstance(exc, MissingStationFeed) else "poll",
                    started_at=now,
                    status=IngestStatus.ERROR,
                    error=str(exc)[:500],
                )
                self.schedule_next(state=state, now=datetime.now(UTC), ok=False)
                if isinstance(exc, MissingStationFeed):
                    state.next_due = max(
                        state.next_due, now + timedelta(seconds=self.settings.reference_refresh_s)
                    )
            else:
                self.schedule_next(state=state, now=datetime.now(UTC), ok=True)

    def poll_due_systems(
        self, now: datetime | None = None, executor: Executor | None = None
    ) -> None:
        now = now or datetime.now(UTC)
        with self.database.transaction() as session:
            if self._partitions_date != now.date():
                session.execute(text("select pg_advisory_xact_lock(74019036)"))
                StationStateRepository(session).ensure_partitions(
                    self.settings.partitions_days_ahead
                )
            settings = [
                (s.system_id, s.discovery_url, s.poll_interval_s)
                for s in IngestRepository(session).enabled_systems(
                    shard_count=self.settings.shard_count, shard_index=self.settings.shard_index
                )
            ]
        self._partitions_date = now.date()
        for system_id, future in list(self.pending.items()):
            if future.done():
                del self.pending[system_id]
                future.result()
        enabled_ids = {system_id for system_id, _, _ in settings}
        self.states = {key: value for key, value in self.states.items() if key in enabled_ids}
        due = []
        for system_id, discovery_url, poll_interval_s in settings:
            if system_id in self.pending:
                continue
            state = self.states.get(system_id)
            if state is None or state.discovery_url != discovery_url:
                state = SystemState(system_id=system_id, discovery_url=discovery_url)
                self.states[system_id] = state
            state.poll_interval_s = poll_interval_s
            if now >= state.next_due:
                due.append(state)
        due.sort(key=lambda state: state.next_due)
        for state in due:
            if executor is None:
                self.poll_one(state=state, now=now)
            elif len(self.pending) < self.settings.ingest_concurrency:
                self.pending[state.system_id] = executor.submit(self.poll_one, state=state, now=now)
            else:
                break

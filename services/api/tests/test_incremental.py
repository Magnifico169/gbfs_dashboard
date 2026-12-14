import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from test_m3 import SYSTEM
from test_m3 import auth_env as auth_env
from test_m45 import add_station, ui_login

from app.models import StationCurrent, StationRollup
from app.repositories.intervals import ReportIntervals
from app.services.access import Access


def test_board_sends_only_changed_stations(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        add_station(session=session, system_id=SYSTEM, station_id="unchanged", now=now)
    ui_login(client=client, name="admin")
    page = client.get(url="/ui/operator", params={"system_id": SYSTEM})
    version = re.search(r'data-board-version="([0-9a-f]+)"', page.text)[1]

    def refresh(board_version):
        return client.get(
            url="/ui/operator",
            params={"system_id": SYSTEM},
            headers={
                "HX-Request": "true",
                "HX-Target": "operator-board",
                "X-Board-Version": board_version,
            },
        )

    assert refresh(board_version=version).status_code == 204
    with database.transaction() as session:
        current = session.get(StationCurrent, (SYSTEM, "s1"))
        current.bikes_available = 0
    client.app.state.reads.invalidate(system_id=SYSTEM)
    patch = refresh(board_version=version).json()
    assert patch["base"] == version
    assert set(patch["rows"]) == {"s1"}
    assert patch["counts"] == {"s1": "0 шт."}
    assert [row["station_id"] for row in patch["markers"]] == ["s1"]
    assert refresh(board_version=patch["version"]).status_code == 204
    with database.transaction() as session:
        add_station(session=session, system_id=SYSTEM, station_id="added", now=now)
    client.app.state.reads.invalidate(system_id=SYSTEM)
    added = refresh(board_version=patch["version"]).json()
    assert "added" in added["options"]
    assert "added" in added["rows"]
    with database.transaction() as session:
        session.execute(delete(StationCurrent).where(StationCurrent.station_id == "added"))
    client.app.state.reads.invalidate(system_id=SYSTEM)
    removed = refresh(board_version=added["version"]).json()
    assert removed["deleted"] == ["added"]
    assert removed["removed"] == ["added"]
    assert 'id="operator-stations"' in refresh(board_version="lost").text
    ui_login(client=client, name="north")
    scoped = refresh(board_version=patch["version"])
    assert "text/html" in scoped.headers["content-type"]
    assert 'data-station-row="unchanged"' not in scoped.text


def test_only_new_and_corrected_intervals_are_loaded(auth_env, monkeypatch):
    client, database, _, _, now = auth_env
    at = now.replace(hour=11, minute=0, second=0, microsecond=0) - timedelta(days=2)
    first, second = at - timedelta(minutes=20), at - timedelta(minutes=10)
    reads = client.app.state.reads
    loaded = []
    fetch = ReportIntervals._fetch

    def trace(self, missing, profile):
        loaded.extend(stamp for _, stamp, _ in missing)
        yield from fetch(self=self, missing=missing, profile=profile)

    monkeypatch.setattr(target=ReportIntervals, name="_fetch", value=trace)

    def insert_bucket(stamp, level="10m", seconds=600):
        with database.transaction() as session:
            session.add(
                StationRollup(
                    system_id=SYSTEM,
                    station_id="s1",
                    resolution=level,
                    bucket_start=stamp,
                    bucket_end=stamp + timedelta(seconds=seconds),
                    observed_seconds=600,
                    bikes_seconds=1200,
                    docks_seconds=0,
                    docks_observed_seconds=600,
                    empty_seconds=0,
                    full_seconds=0,
                    samples=1,
                    bikes_added=0,
                    bikes_removed=1,
                )
            )

    def report(end, regions=("r1",)):
        loaded.clear()
        reads.invalidate(system_id=SYSTEM)
        access = Access(role="operator", system_id=SYSTEM, regions=regions)
        return reads.query("report", SYSTEM, first, end, None, access=access, report=True)

    insert_bucket(stamp=first)
    assert report(end=second)["total"]["bikes_mean"] == 2
    assert loaded == [first]
    insert_bucket(stamp=second)
    assert report(end=at)["total"]["observed_seconds"] == 1200
    assert loaded == [second]
    assert report(end=at - timedelta(minutes=2))["total"]["observed_seconds"] == 1080
    assert loaded == []
    with database.transaction() as session:
        old = session.scalar(select(StationRollup).where(StationRollup.bucket_start == first))
        old.bikes_seconds = 2400
    assert report(end=at)["total"]["bikes_mean"] == 3
    assert loaded == [first]
    with database.transaction() as session:
        session.execute(delete(StationRollup).where(StationRollup.bucket_start == second))
    assert len(report(end=at)["series"]) == 1
    assert loaded == []
    insert_bucket(stamp=second)
    assert report(end=at)["total"]["bikes_mean"] == 3
    assert loaded == []
    assert not report(end=at, regions=("r2",))["series"]

    # Длинный отчёт использует дневные значения и отдельные почасовые профили.
    day = datetime(year=2025, month=2, day=1, tzinfo=ZoneInfo(key="Europe/Paris"))
    insert_bucket(stamp=day, level="day", seconds=86400)
    insert_bucket(stamp=day, level="hour", seconds=3600)
    access = Access(role="operator", system_id=SYSTEM, regions=("r1",))
    start = day - timedelta(days=365)
    end = day + timedelta(days=1)
    yearly = reads.query("report", SYSTEM, start, end, None, access=access, report=True)
    assert yearly["resolution"] == "day"
    assert yearly["total"]["bikes_mean"] == 2
    assert sum(value or 0 for value in yearly["departures"]) == 1
    loaded.clear()
    points = reads.query(
        "station_buckets",
        SYSTEM,
        start,
        end,
        "day",
        yearly["system"]["timezone"],
        access=access,
        report=True,
    )
    assert points["s1"][0][1] == 1200
    assert loaded == []

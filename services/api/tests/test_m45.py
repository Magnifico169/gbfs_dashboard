import csv
import io
import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError
from test_m3 import PASSWORD, SYSTEM
from test_m3 import auth_env as auth_env

from app.models import (
    LoadForecast,
    RollupCursor,
    Station,
    StationCurrent,
    StationEvent,
    StationInsight,
    StationRollup,
    System,
)
from app.models.auth import UserScope, Zone
from app.repositories.dashboard import DEMO_SYSTEM_ID, DEMO_SYSTEM_MARKER
from app.repositories.reports import ReportRepository
from app.services.access import Access
from app.services.reporting import metrics, parse_calendar_period, parse_period, segments


def ui_login(client, name):
    return client.post("/login", data={"username": name, "password": PASSWORD, "system_id": SYSTEM})


def add_station(session, system_id, station_id, now, lat=48.85, lon=2.35, reported_at=None):
    session.add(
        Station(
            system_id=system_id,
            station_id=station_id,
            name="Central",
            lat=lat,
            lon=lon,
            valid_from=now - timedelta(days=3),
        )
    )
    session.add(
        StationCurrent(
            system_id=system_id,
            station_id=station_id,
            reported_at=reported_at or now,
            checked_at=now,
            fetched_at=now,
            bikes_available=5,
            docks_available=5,
            is_installed=True,
            is_renting=True,
            is_returning=True,
        )
    )


def test_priority_updates_threshold_and_nearest_stations():
    from app.web.routes import priority_stations

    catalog = [
        {"station_id": str(i), "lat": 35.68 + i / 10000, "lon": 139.76}
        for i in reversed(range(1001))
    ]
    assert priority_stations(catalog=catalog[1:], station_id="0", neighbor_count=10) == []
    assert priority_stations(catalog=catalog, station_id="", neighbor_count=15) == []
    for count in (10, 15):
        assert priority_stations(catalog=catalog, station_id="0", neighbor_count=count) == [
            str(i) for i in range(count + 1)
        ]


def test_station_batches_obey_access_and_size(auth_env):
    client, _, _, _, _ = auth_env
    for login, role in (("north", "operator"), ("manager", "manager")):
        ui_login(client, login)
        url = f"/ui/{role}/station-updates"
        params = {"system_id": SYSTEM, "station_id": "s1"}
        response = client.post(url, params=params, json=["s1", "s2"])
        assert response.status_code == 200
        batch = response.json()
        assert [row["id"] for row in batch["stations"]] == ["s1"]
        assert "load" in batch
        assert ("summary" in batch) == (role == "operator")
        assert client.post(url, params=params, json=["s1"] * 101).status_code == 422
        blocked = client.post(url, params={**params, "station_id": "s2"}, json=["s2"])
        assert blocked.json() == {"stations": []}


def test_operator_report_reuses_period_until_expiry_or_notification(auth_env, monkeypatch):
    from unittest.mock import Mock

    from app.services import dashboard

    client, _, _, _, _ = auth_env
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(target=dashboard, name="time", value=clock)
    ui_login(client=client, name="north")

    def chart_end():
        response = client.get(url="/ui/operator", headers={"X-Chart-Kind": "report"})
        assert response.status_code == 200
        return response.json()["report"]["end"]

    initial = chart_end()
    clock.monotonic.return_value = 129
    assert chart_end() == initial
    clock.monotonic.return_value = 130
    refreshed = chart_end()
    assert refreshed != initial
    client.app.state.reads.invalidate(system_id=SYSTEM)
    assert chart_end() != refreshed


def test_operator_pages_zone_and_errors(auth_env):
    client, _, _, _, _ = auth_env
    assert client.get("/").status_code == 200
    assert client.get("/ui/operator").status_code == 401
    response = ui_login(client, "north")
    assert response.status_code == 200, response.text
    before, _, after = response.text.partition('id="operator-attention"')
    alerts, _, rest = after.partition("</section>")
    assert 'data-station="s2"' in alerts
    assert 'data-chart-station="s2"' not in alerts
    assert "s2" not in before + rest
    for setting in ("trend", "ema", "nextDay"):
        assert f'data-chart-setting="{setting}"' not in response.text
    chart = client.get(
        "/ui/operator", params={"next_day": "true"}, headers={"X-Chart-Kind": "report"}
    )
    assert chart.status_code == 200
    assert "reference" not in chart.json()
    wiki = client.get("/wiki").text
    assert "EMA" not in wiki and "Следующий день по прошлой неделе" not in wiki
    assert "Динамика доступности" in response.text
    assert "Транспорт и места" in response.text
    assert "Обратите внимание" in response.text
    assert 'hx-target="#operator-dashboard"' in response.text
    assert '<select name="system_id">' not in response.text
    assert f'name="system_id" value="{SYSTEM}"' in response.text
    assert "HttpOnly" in str(client.cookies) or client.cookies.get("gbfs_access")
    assert client.get("/static/app.js").status_code == 200
    station = client.get("/ui/operator/station", params={"station_id": "s1"})
    assert station.status_code == 200, station.text
    assert station.history[0].status_code == 303
    assert station.url.path == "/ui/operator"
    assert 'id="station-summary"' in station.text
    assert "Ближайшие с транспортом" in station.text
    forbidden = client.get("/ui/operator/station", params={"station_id": "s2"})
    assert forbidden.status_code == 404
    assert forbidden.headers["x-request-id"] in forbidden.text
    assert client.get("/ui/manager").status_code == 403
    partial = client.get("/ui/operator?q=does-not-exist", headers={"HX-Request": "true"})
    assert "По запросу станции не найдены" in partial.text
    assert 'hx-swap-oob="true"' in partial.text
    assert "Динамика доступности" not in partial.text
    assert "<!doctype" not in partial.text
    filtered = client.get(
        "/ui/operator",
        params={"station_id": "s1", "preset": "week"},
        headers={"HX-Request": "true", "HX-Target": "operator-dashboard"},
    )
    assert filtered.status_code == 200
    assert "Динамика доступности" in filtered.text
    assert '<option value="week" selected>' in filtered.text
    assert client.get("/ui/operator", params={"station_id": "s2"}).status_code == 404
    assert client.post("/ui/refresh", headers={"Origin": "https://evil.example"}).status_code == 403
    old = client.cookies.get("gbfs_refresh")
    refreshed = client.post("/ui/refresh")
    assert refreshed.status_code == 204
    assert client.cookies.get("gbfs_refresh") != old
    assert all(
        "HttpOnly" in header and "SameSite=strict" in header
        for header in refreshed.headers.get_list("set-cookie")
    )
    client.post("/ui/logout")
    assert not client.cookies.get("gbfs_access")
    assert client.get("/ui/operator").status_code == 401


def test_operator_load_sums_visible_stations_on_page_and_refresh(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        for key, bikes in (("s1", 15), ("second", 16), ("third", 17)):
            if key != "s1":
                add_station(session=session, system_id=SYSTEM, station_id=key, now=now)
            station = session.scalar(select(Station).where(Station.station_id == key))
            station.region_id = "r1"
            station.capacity = 24
            current = session.get(StationCurrent, (SYSTEM, key))
            current.bikes_available = bikes
            current.docks_available = 24 - bikes
            session.add(
                StationInsight(
                    system_id=SYSTEM,
                    station_id=key,
                    as_of=now,
                    quality="fresh",
                    age_seconds=0,
                    occupancy=bikes / 24,
                    empty_seconds=0,
                    full_seconds=0,
                    profile=[],
                )
            )

    page = ui_login(client=client, name="north")
    assert "<strong>48</strong> / 72" in page.text
    assert "Учтено станций: 3" in page.text
    partial = client.get(url="/ui/operator?q=third", headers={"HX-Request": "true"})
    assert "<strong>48</strong> / 72" in partial.text
    station = client.get(url="/ui/operator", params={"station_id": "third"})
    assert "<strong>17</strong> / 24" in station.text
    manager = ui_login(client=client, name="manager")
    assert "<strong>16</strong> / 24" in manager.text


def test_operator_period_sums_station_means_with_different_coverage():
    from app.web.routes import report_stock

    def sample(key, bikes, duration):
        return {
            "station_id": key,
            "bikes_mean": bikes,
            "docks_mean": 24 - bikes,
            "observed_seconds": duration,
            "docks_observed_seconds": duration,
        }

    first = sample(key="first", bikes=15, duration=600)
    second = sample(key="second", bikes=17, duration=1800)
    report = {"ranking": [first, second, sample(key="other", bikes=10, duration=600)]}
    ids = {"first", "second"}
    stock = report_stock(report=report, station_ids=ids)
    assert (stock["bikes"], stock["places"]) == (32, 48)
    second["docks_observed_seconds"] = 0
    stock = report_stock(report=report, station_ids=ids)
    assert stock["bikes"] == 32 and stock["places"] is None
    assert report_stock(report=report, station_ids=set()) is None


def test_map_attention_filter_uses_only_confirmed_empty_stations(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        for key, bikes, docks, age in (
            ("empty-now", 0, 5, 0),
            ("no-docks", 5, 0, 0),
            ("formerly-empty", 0, 5, 60),
        ):
            add_station(
                session=session,
                system_id=SYSTEM,
                station_id=key,
                now=now,
                reported_at=now - timedelta(minutes=age),
            )
            station = session.scalar(select(Station).where(Station.station_id == key))
            station.region_id = "r1"
            station.capacity = 20 if key == "empty-now" else None
            current = session.get(StationCurrent, (SYSTEM, key))
            current.bikes_available = bikes
            current.docks_available = docks

    ui_login(client, "north")
    page = client.get("/ui/operator", params={"problems": "true"})
    assert page.status_code == 200
    markers = json.loads(page.text.split('id="map-data">', 1)[1].split("</script>", 1)[0])
    assert [row["station_id"] for row in markers] == ["empty-now"]
    table = page.text.split('id="operator-stations"', 1)[1].split("</table>", 1)[0]
    alerts = page.text.split('id="operator-attention"', 1)[1].split("</section>", 1)[0]
    assert "Доступный транспорт / вместимость" in table
    assert "<td>0 / 20" in table
    assert "<td>5 / —" in table
    for key in ("empty-now", "no-docks", "formerly-empty"):
        assert f'data-chart-station="{key}"' in table
        assert f'data-station="{key}"' in alerts


def test_operator_event_list_shows_actions_and_counts(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        for kind, details in (
            ("bikes_added", {"count": 3, "lower_bound": True}),
            ("bikes_removed", {"count": 1}),
            ("empty", None),
        ):
            session.add(
                StationEvent(
                    system_id=SYSTEM,
                    station_id="s1",
                    occurred_at=now,
                    event_type=kind,
                    details=details,
                )
            )
    page = ui_login(client, "north")
    assert page.status_code == 200
    events = page.text.split('class="event-list"', 1)[1].split("</ul>", 1)[0]
    assert "Вернули 3 шт." in events
    assert "Забрали 1 шт." in events
    assert "Транспорт закончился" in events
    assert "bikes_" not in events and "count" not in events


def test_capacity_drop_requires_a_full_previous_measurement(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        for key, previous, current in (
            ("drop", 20, 2),
            ("threshold", 20, 3),
            ("gradual", 5, 2),
        ):
            add_station(session=session, system_id=SYSTEM, station_id=key, now=now)
            station = session.scalar(select(Station).where(Station.station_id == key))
            station.capacity = 20
            station.region_id = "r1"
            state = session.get(StationCurrent, (SYSTEM, key))
            state.bikes_available = current
            session.add(
                StationEvent(
                    system_id=SYSTEM,
                    station_id=key,
                    occurred_at=now,
                    event_type="bikes_removed",
                    details={"count": previous - current},
                )
            )
    ui_login(client, "north")
    alert = "После полной загрузки осталось 2 из 20 (меньше 15%)"
    for key in ("drop", "threshold", "gradual"):
        response = client.get("/ui/operator", params={"station_id": key})
        assert response.status_code == 200
        summary = response.text.split('id="station-summary"', 1)[1].split('class="metrics"', 1)[0]
        assert (alert in summary) == (key == "drop")
        attention = response.text.split('id="operator-attention"', 1)[1].split("</section>", 1)[0]
        assert alert in attention
        assert 'data-severity="critical"' in attention


def test_manager_pages_empty_report_and_role_boundaries(auth_env):
    client, _, _, _, now = auth_env
    response = ui_login(client, "manager")
    assert response.status_code == 200, response.text
    for setting in ("trend", "ema", "nextDay"):
        assert f'data-chart-setting="{setting}"' in response.text
    assert "Недостаточно данных" not in response.text  # сеть предлагает выбор станции
    assert '<select name="system_id">' not in response.text
    assert '<option value="month" selected>' in response.text
    assert client.get("/ui/operator").status_code == 403
    assert client.get("/ui/stream", params={"system_id": SYSTEM}).status_code == 403
    params = {
        "station_id": "s1",
        "start": (now - timedelta(days=1)).isoformat(),
        "end": now.isoformat(),
        "compare": "true",
    }
    result = client.get("/ui/manager", params=params)
    assert result.status_code == 200, result.text
    assert "Недостаточно данных" in result.text
    assert "нижняя оценка" in result.text
    assert client.get("/ui/manager", params={**params, "station_id": "s2"}).status_code == 404
    assert client.get("/ui/manager", params={**params, "start": "not-a-date"}).status_code == 422
    exported = client.get("/ui/report.csv", params=params)
    assert exported.status_code == 200
    assert "attachment" in exported.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
    assert "lower_bound" in rows[1]
    assert "estimated" in rows[2]


def test_manager_system_switch_uses_assigned_zone(auth_env):
    client, database, users, _, now = auth_env
    with database.transaction() as session:
        add_station(session=session, system_id="other", station_id="other-station", now=now)
    assert ui_login(client, "manager").status_code == 200
    params = {"system_id": "other", "preset": "week"}
    assert client.get("/ui/manager", params=params).status_code == 403
    with database.transaction() as session:
        zone = Zone(system_id="other", name="All stations", region_ids=None)
        session.add(zone)
        session.flush()
        session.add(UserScope(user_id=users["manager"], system_id="other", zone_id=zone.id))
    result = client.get("/ui/manager", params=params, headers={"HX-Request": "true"})
    assert result.status_code == 200, result.text
    assert "<!DOCTYPE html>" not in result.text
    assert '<select name="system_id">' in result.text
    assert '<option value="other" selected' in result.text
    assert '<option value="week" selected>' in result.text
    assert 'name="system_id" value="other"' not in result.text
    assert 'value="s1"' not in result.text
    assert "required disabled" in result.text


def test_monitoring_filters_stale_and_incomplete_systems(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        for key in ("fresh", "stale", "partial"):
            session.add(System(id=key, name=key, timezone="UTC", gbfs_version="3.0"))
        session.flush()
        for key in ("fresh", "stale", "partial"):
            add_station(
                session=session,
                system_id=key,
                station_id="mapped",
                now=now,
                reported_at=now - timedelta(hours=25) if key == "stale" else now,
            )
        add_station(
            session=session, system_id="partial", station_id="unmapped", now=now, lat=0, lon=0
        )
        add_station(session=session, system_id="fresh", station_id="same-place", now=now)
        add_station(
            session=session,
            system_id="fresh",
            station_id="old-empty-station",
            now=now,
            reported_at=now - timedelta(hours=25),
        )
    assert ui_login(client, "admin").status_code == 200
    for role in ("operator", "manager"):
        page = client.get(f"/ui/{role}")
        assert page.status_code == 200, page.text
        assert '<option value="fresh"' in page.text
        assert '<option value="stale"' not in page.text
        assert '<option value="partial"' not in page.text
        assert '<option value="other"' not in page.text
    empty = client.get("/ui/operator", params={"system_id": "other"})
    assert empty.status_code == 200
    assert "Нет доступных станций с координатами" in empty.text
    assert "Динамика доступности" not in empty.text
    assert 'class="station-map"' not in empty.text
    assert 'value="other"' not in client.get("/register").text
    report = client.get("/ui/manager", params={"system_id": "stale"})
    assert report.status_code == 200
    assert "Система недоступна для мониторинга" in report.text
    for role in ("operator", "manager"):
        page = client.get(f"/ui/{role}", params={"system_id": "fresh"})
        assert page.status_code == 200
        assert "Central · mapped" in page.text
        assert "Central · same-place" in page.text
        if role == "operator":
            before, _, after = page.text.partition('id="operator-attention"')
            alerts, _, rest = after.partition("</section>")
            assert 'data-station="old-empty-station"' in alerts
            assert "old-empty-station" not in before + rest
    assert (
        client.get(
            "/ui/operator", params={"system_id": "fresh", "station_id": "old-empty-station"}
        ).status_code
        == 404
    )


def test_public_demo_has_no_login_and_is_scoped_to_synthetic_data(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        session.add(
            System(
                id=DEMO_SYSTEM_ID,
                name="Учебная система",
                operator=DEMO_SYSTEM_MARKER,
                timezone="UTC",
                gbfs_version="3.0",
            )
        )
        session.flush()
        add_station(session=session, system_id=DEMO_SYSTEM_ID, station_id="demo-only", now=now)
    assert 'href="/demo"' in client.get("/").text
    page = client.get("/demo", params={"system_id": SYSTEM})
    assert page.status_code == 200
    assert "Учебная система" in page.text
    assert 'name="system_id"' not in page.text
    assert 'hx-get="/demo"' in page.text
    assert 'href="/demo/report.csv?' in page.text
    assert page.text.count("data-report-calendar") == 1
    assert 'id="report-start"' in page.text and 'id="report-end"' in page.text
    assert 'value="demo-only"' in page.text
    assert 'value="s1"' not in page.text
    assert client.get("/demo", params={"station_id": "s1"}).status_code == 404
    assert client.get("/ui/manager").status_code == 401
    assert client.get("/ui/report.csv").status_code == 401
    partial = client.get(
        "/demo", headers={"HX-Request": "true"}, params={"station_id": "demo-only"}
    )
    assert partial.status_code == 200
    assert "<!DOCTYPE html>" not in partial.text
    exported = client.get(
        "/demo/report.csv", params={"system_id": SYSTEM, "station_id": "demo-only"}
    )
    assert exported.status_code == 200
    rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
    assert rows[1][:2] == [DEMO_SYSTEM_ID, "demo-only"]
    selected_day = client.get(
        "/demo",
        headers={"HX-Request": "true"},
        params={"station_id": "demo-only", "days": "2024-10-27/2024-10-27"},
    )
    assert selected_day.status_code == 200
    assert 'data-effective-start="2024-10-27T00:00:00+00:00"' in selected_day.text
    assert 'data-effective-end="2024-10-28T00:00:00+00:00"' in selected_day.text


@pytest.mark.parametrize(("day", "hours"), [("2024-03-31", 23), ("2024-10-27", 25)])
def test_calendar_day_uses_local_midnights(day, hours):
    start, end = parse_calendar_period(days=f"{day}/{day}", timezone="Europe/Berlin")
    assert end - start == timedelta(hours=hours)


def test_public_demo_rejects_an_unmarked_system(auth_env):
    client, database, _, _, _ = auth_env
    with database.transaction() as session:
        session.add(
            System(id=DEMO_SYSTEM_ID, name="Обычный фид", timezone="UTC", gbfs_version="3.0")
        )
    for path in ("/demo", "/demo/report.csv"):
        response = client.get(path)
        assert response.status_code == 404
        assert "Обычный фид" not in response.text


def test_demo_presets_use_last_processed_data_and_keep_custom_dates(auth_env):
    client, database, _, _, now = auth_env
    anchor = now - timedelta(days=14)
    with database.transaction() as session:
        session.add(System(id=DEMO_SYSTEM_ID, name="Демо", timezone="UTC", gbfs_version="3.0"))
        session.add(RollupCursor(system_id=DEMO_SYSTEM_ID, processed_until=now))
        for end, observed in ((anchor, 600), (anchor + timedelta(hours=1), 0)):
            session.add(
                StationRollup(
                    system_id=DEMO_SYSTEM_ID,
                    station_id="demo-station",
                    resolution="10m",
                    bucket_start=end - timedelta(minutes=10),
                    bucket_end=end,
                    observed_seconds=observed,
                    bikes_seconds=5 * observed,
                    docks_observed_seconds=observed,
                    docks_seconds=4 * observed,
                    empty_seconds=0,
                    full_seconds=0,
                    samples=1 if observed else 0,
                    bikes_added=0,
                    bikes_removed=0,
                )
            )
    assert ui_login(client, "admin").status_code == 200
    params = {"system_id": DEMO_SYSTEM_ID, "preset": "week", "compare": "true"}
    result = client.get("/ui/manager", params=params)
    assert result.status_code == 200, result.text
    assert "Москва" in result.text
    assert f'data-effective-end="{anchor.isoformat()}"' in result.text
    assert f'data-effective-start="{(anchor - timedelta(days=7)).isoformat()}"' in result.text
    assert "Период сравнения" in result.text
    result = client.get(
        "/ui/manager",
        params={
            "system_id": DEMO_SYSTEM_ID,
            "start": (anchor - timedelta(days=3)).isoformat(),
            "end": (anchor - timedelta(days=1)).isoformat(),
        },
    )
    assert result.status_code == 200, result.text
    assert '<option value="custom" selected>' in result.text
    assert "required disabled" not in result.text


def test_chart_period_and_next_day_use_the_selected_stations_observations(auth_env):
    client, database, _, _, now = auth_env
    with database.transaction() as session:
        zone = ZoneInfo(session.get(System, SYSTEM).timezone)
        day = (
            (now - timedelta(days=14))
            .astimezone(zone)
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        source = day - timedelta(days=6)
        for key in ("s1", "s2"):
            station = session.scalar(
                select(Station).where(Station.system_id == SYSTEM, Station.station_id == key)
            )
            station.capacity = 20
            for instant, bikes in ((source - timedelta(hours=12), 7), (source, 4), (day, 10)):
                session.add(
                    StationRollup(
                        system_id=SYSTEM,
                        station_id=key,
                        resolution="10m",
                        bucket_start=instant,
                        bucket_end=instant + timedelta(minutes=10),
                        observed_seconds=600,
                        bikes_seconds=(bikes if key == "s1" else 19) * 600,
                        docks_seconds=6000,
                        docks_observed_seconds=600,
                        empty_seconds=0,
                        full_seconds=0,
                        samples=1,
                        bikes_added=0,
                        bikes_removed=bikes,
                    )
                )
    ui_login(client, "manager")
    for instant, bikes in ((source, 4), (day, 10)):
        date = instant.date().isoformat()
        params = {"preset": "custom", "days": f"{date}/{date}"}
        profile = client.get(
            "/ui/manager", params=params, headers={"X-Chart-Kind": "profile"}
        ).json()["report"]["profile"]
        assert len(profile) == 1
        assert profile[0]["occupancy"] == pytest.approx(bikes / 20)
        demand = client.get(
            "/ui/manager", params=params, headers={"X-Chart-Kind": "demand"}
        ).json()["report"]["departures"]
        assert demand == [bikes] + [None] * 23
    reference = client.get(
        "/ui/manager", params={**params, "next_day": "true"}, headers={"X-Chart-Kind": "report"}
    ).json()["reference"]
    target = day + timedelta(days=1)
    assert reference["source_day"] == source.date().isoformat()
    assert reference["target_day"] == target.date().isoformat()
    assert datetime.fromisoformat(reference["start"]) == target
    assert datetime.fromisoformat(reference["end"]) == target + timedelta(days=1)
    assert len(reference["series"]) == 1
    assert reference["series"][0]["bikes_mean"] == 4
    end = day + timedelta(hours=12, minutes=3, seconds=17)
    chart = client.get(
        "/ui/manager",
        params={
            "preset": "custom",
            "start": day.isoformat(),
            "end": end.isoformat(),
            "by_station": "true",
            "next_day": "true",
        },
        headers={"X-Chart-Kind": "report"},
    ).json()
    assert set(chart["report"]["stations"]) == {"s1"}
    assert chart["report"]["stations"]["s1"] == [[day.timestamp(), 6000, 600, 6000, 600]]
    reference = chart["reference"]
    assert datetime.fromisoformat(reference["start"]) == end
    assert datetime.fromisoformat(reference["end"]) == target + timedelta(days=1)
    first, following = reference["series"]
    assert datetime.fromisoformat(first["bucket_start"]) == end
    assert datetime.fromisoformat(first["bucket_end"]) == day + timedelta(hours=12, minutes=10)
    assert first["bikes_mean"] == 7
    assert first["bikes_total"] == 7
    assert first["docks_total"] == 10
    assert datetime.fromisoformat(following["bucket_start"]) == target
    assert following["bikes_mean"] == 4


def test_reports_edges_weighting_rls_and_insights(auth_env):
    client, database, _, _, now = auth_env
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    with database.transaction() as session:
        for station_id in ("s1", "s2"):
            for level, seconds in (("10m", 600), ("hour", 3600), ("day", 86400)):
                for offset in range(0, 86400, seconds):
                    session.add(
                        StationRollup(
                            system_id=SYSTEM,
                            station_id=station_id,
                            resolution=level,
                            bucket_start=start + timedelta(seconds=offset),
                            bucket_end=start + timedelta(seconds=offset + seconds),
                            observed_seconds=seconds,
                            bikes_seconds=5 * seconds,
                            docks_seconds=3 * seconds,
                            docks_observed_seconds=seconds / 2,
                            empty_seconds=seconds / 10,
                            full_seconds=0,
                            samples=1,
                            bikes_added=seconds / 60,
                            bikes_removed=0,
                        )
                    )
            session.add(
                StationInsight(
                    system_id=SYSTEM,
                    station_id=station_id,
                    as_of=now,
                    quality="fresh",
                    occupancy=0.5,
                    empty_seconds=0,
                    full_seconds=0,
                    profile=[],
                )
            )
            session.add(
                LoadForecast(
                    system_id=SYSTEM, station_id=station_id, anchor=now, history_days=0, points=[]
                )
            )
    access = Access("manager", SYSTEM, ("r1",))
    with database.session() as session:
        access.apply(session)
        report = ReportRepository(session).report(
            SYSTEM, start + timedelta(seconds=120), start + timedelta(hours=23, minutes=58)
        )
        assert [row["station_id"] for row in report["ranking"]] == ["s1"]
        assert report["total"]["observed_seconds"] == pytest.approx(86160)
        assert report["total"]["bikes_mean"] == pytest.approx(5)
        assert report["total"]["docks_mean"] == pytest.approx(6)
        assert report["estimated"]
        assert [row["station_id"] for row in report["insights"]] == ["s1"]
        assert len(list(session.scalars(select(LoadForecast)))) == 1
    with database.session() as session:
        access.apply(session)
        with pytest.raises(ProgrammingError):
            session.execute(text("select * from core.station_current"))
    ui_login(client, "manager")
    page = client.get(
        "/ui/manager",
        params={
            "start": start.isoformat(),
            "end": (start + timedelta(days=1)).isoformat(),
            "station_id": "s1",
        },
    )
    assert page.status_code == 200, page.text
    assert "5.0" in page.text


def test_dst_and_nonoverlapping_segments():
    left = datetime(2026, 11, 1, 4, tzinfo=UTC)
    right = datetime(2026, 11, 2, 5, tzinfo=UTC)
    assert segments(left, right, "day", "America/New_York") == [("day", left, right)]
    parts = segments(
        left + timedelta(minutes=3), right - timedelta(minutes=3), "day", "America/New_York"
    )
    assert parts[0][1] == left + timedelta(minutes=3)
    assert parts[-1][2] == right - timedelta(minutes=3)
    assert all(a[2] == b[1] for a, b in pairwise(parts))
    assert sum((end - start).total_seconds() for _, start, end in parts) == 25 * 3600 - 360
    with pytest.raises(ValueError, match="DST"):
        parse_period("2026-11-01T01:30", "2026-11-01T03:00", "America/New_York")
    assert (
        metrics(
            {
                "observed_seconds": 0,
                "docks_observed_seconds": 0,
                "bikes_seconds": 0,
                "docks_seconds": 0,
            }
        )["bikes_mean"]
        is None
    )


def test_expired_browser_token_and_api_stays_bearer_only(auth_env):
    client, _, _, _, now = auth_env
    ui_login(client, "manager")
    response = client.get(
        f"/api/v1/systems/{SYSTEM}/report",
        params={"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat()},
    )
    assert response.status_code == 401
    client.cookies.delete("gbfs_access")
    response = client.get("/ui/manager")
    assert response.status_code == 401
    assert 'data-session-expired="true"' in response.text
    assert client.post("/ui/refresh").status_code == 204
    assert client.get("/ui/manager").status_code == 200


def test_html_failure_keeps_request_id(auth_env):
    client, _, _, _, _ = auth_env
    ui_login(client, "north")
    invalid = client.get("/ui/operator?page=-1")
    assert invalid.status_code == 422
    assert invalid.headers["x-request-id"] in invalid.text
    restored = client.get(
        "/ui/operator", headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
    )
    assert "<!DOCTYPE html>" in restored.text or "<!doctype html>" in restored.text

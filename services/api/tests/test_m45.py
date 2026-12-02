import csv
import io
from datetime import UTC, datetime, timedelta
from itertools import pairwise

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


def test_operator_pages_zone_and_errors(auth_env):
    client, _, _, _, _ = auth_env
    assert client.get("/").status_code == 200
    assert client.get("/ui/operator").status_code == 401
    response = ui_login(client, "north")
    assert response.status_code == 200, response.text
    assert "s2" not in response.text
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


def test_manager_pages_empty_report_and_role_boundaries(auth_env):
    client, _, _, _, now = auth_env
    response = ui_login(client, "manager")
    assert response.status_code == 200, response.text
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
    assert "В зоне нет станций" in empty.text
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
            assert "old-empty-station" not in page.text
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

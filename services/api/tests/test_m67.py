import csv
import io
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from test_m3 import PASSWORD, SYSTEM
from test_m3 import auth_env as auth_env

from app.core.config.settings import get_settings
from app.core.database import Database
from app.enums import IngestStatus
from app.models import IngestRun, SystemSetting
from app.registry import parse_registry, sync_registry
from app.repositories.ingest import IngestRepository


def catalog(rows):
    content = io.StringIO()
    writer = csv.writer(content)
    writer.writerow(["System ID", "Auto-Discovery URL", "Authentication Type"])
    writer.writerows(rows)
    return content.getvalue()


@pytest.fixture
def registry_db(pg_database):
    db = Database(settings=get_settings().model_copy(update={"db_role": "app_admin"}))
    try:
        yield db
    finally:
        db.dispose()


def test_registry_sync_preserves_controls_and_shards(ingest_db, registry_db):
    content = catalog(
        [(f"id{i}", f"https://feeds.example/{i}", "") for i in range(12)]
        + [("private", "https://example.com/feed", "2"), ("invalid", "", "")]
    )
    with pytest.raises(ProgrammingError), ingest_db.transaction() as session:
        sync_registry(session=session, content=content)
    with registry_db.transaction() as session:
        sync_registry(session=session, content=content)
        sync_registry(session=session, content=content)
    with ingest_db.transaction() as session:
        repo = IngestRepository(session=session)
        shards = [
            {s.system_id for s in repo.enabled_systems(shard_count=3, shard_index=i)}
            for i in range(3)
        ]
        assert all(shards)
        assert sum(map(len, shards)) == 13
        assert set.union(*shards) == {"lyft_nyc"} | {f"id{i}" for i in range(12)}
    with registry_db.transaction() as session:
        sync_registry(session=session, content=catalog([("id0", "https://changed.example/", "")]))
        assert session.get(SystemSetting, "id1").registry_status == "removed"
        assert session.get(SystemSetting, "id0").discovery_url == "https://changed.example/"
        assert session.get(SystemSetting, "lyft_nyc").registry_status is None
    with pytest.raises(ValueError), registry_db.transaction() as session:
        sync_registry(session=session, content=catalog([]))


def test_registry_duplicate_ids_and_bom():
    content = catalog([("id", "https://a.example", ""), ("id", "https://b.example", "")])
    feeds = parse_registry(content="\ufeff" + content)
    keys = {row["system_id"]: row["discovery_url"] for row in feeds}
    assert len(keys) == 2
    assert all(row["registry_status"] == "public" for row in feeds)
    remaining = parse_registry(content=catalog([("id", "https://a.example", "")]), known_urls=keys)
    assert keys[remaining[0]["system_id"]] == "https://a.example"


def test_registry_saves_geography_and_retains_it_on_removal(registry_db):
    header = "System ID,Auto-Discovery URL,Authentication Type,Country Code,Location\n"
    with registry_db.transaction() as session:
        sync_registry(session=session, content=header + "a,https://example.com/a,,DE,Berlin\n")
        sync_registry(session=session, content=header + "a,https://example.com/a,,DE,Potsdam\n")
        sync_registry(session=session, content=header + "b,https://example.com/b,,AT,Vienna\n")
        row = session.get(SystemSetting, "a")
        assert (row.country_code, row.location, row.registry_status) == ("DE", "Potsdam", "removed")


def test_admin_pages_and_changes(auth_env):
    client, database, users, _, _ = auth_env
    with database.transaction() as session:
        IngestRepository(session=session).log_run(
            system_id="lyft_nyc",
            feed="gbfs",
            started_at=datetime.now(UTC),
            status=IngestStatus.ERROR,
            error="Ошибка источника",
        )
    assert client.get("/ui/admin").status_code == 401
    result = client.post("/login", data={"username": "admin", "password": PASSWORD})
    assert result.url.path == "/ui/admin" and result.status_code == 200, result.text
    assert "Ошибка источника" in result.text
    for path in ("systems", "quarantine", "users", "audit"):
        page = client.get(f"/ui/admin/{path}")
        assert page.status_code == 200, page.text
    setting = {"system_id": "lyft_nyc", "poll_interval_s": "75"}
    for removed in ("storage", "zones"):
        assert client.get(f"/ui/admin/{removed}").status_code == 404
    assert client.get("/ui/admin/systems/info", params={"system_id": "lyft_nyc"}).status_code == 200
    assert client.post("/ui/admin/systems", data={**setting, "enabled": "true"}).status_code == 200
    assert (
        client.post("/ui/admin/systems", data={**setting, "poll_interval_s": "99"}).status_code
        == 200
    )
    with database.transaction() as session:
        sync_registry(session=session, content=catalog([("lyft_nyc", "https://new.example", "")]))
        row = session.get(SystemSetting, "lyft_nyc")
        assert not row.enabled and row.poll_interval_s == 75
        assert (
            session.scalar(select(IngestRun.error).where(IngestRun.system_id == "lyft_nyc"))
            == "Ошибка источника"
        )
    created = client.post(
        "/ui/admin/users", data={"username": "new", "password": PASSWORD, "role": "operator"}
    )
    assert created.status_code == 200, created.text
    path = created.url.path
    assert client.post(path, data={"active": "true", "role": "manager"}).status_code == 200
    assert (
        client.post(f"/ui/admin/users/{users['admin']}", data={"role": "operator"}).status_code
        == 409
    )
    zone_id = next(
        z["id"]
        for z in client.get(
            "/api/v1/admin/zones",
            params={"system_id": SYSTEM},
            headers=admin_headers(client=client),
        ).json()
        if z["name"] == "north"
    )
    assert (
        client.post(f"{path}/scopes", data={"system_id": SYSTEM, "zone_id": zone_id}).status_code
        == 200
    )
    assert client.post(f"{path}/scopes/remove", data={"system_id": SYSTEM}).status_code == 200
    log = client.get("/ui/admin/audit").text
    assert all(action in log for action in ("scope.put", "user.update", "system.update"))
    assert (
        client.post(
            "/ui/admin/systems", data=setting, headers={"Origin": "https://outside.example"}
        ).status_code
        == 403
    )


def test_admin_journal_page_selection_preserves_filtered_rows(auth_env, monkeypatch):
    client, database, _, _, now = auth_env
    monkeypatch.setattr("app.web.admin.PAGE", 2)
    with database.transaction() as session:
        ingest = IngestRepository(session=session)
        for n in range(5):
            ingest.log_run(
                system_id=SYSTEM, feed=f"run-{n}", status=IngestStatus.ERROR, started_at=now
            )
        ingest.log_run(system_id="other", feed="foreign", status=IngestStatus.ERROR, started_at=now)
        ingest.log_run(system_id=SYSTEM, feed="success", status=IngestStatus.OK, started_at=now)

    client.post("/login", data={"username": "admin", "password": PASSWORD})
    filters = {"system_id": SYSTEM, "errors": "true"}
    first = client.get("/ui/admin", params=filters)
    assert first.context["page_count"] == 3
    assert [row.feed for row in first.context["rows"]] == ["run-4", "run-3"]
    with database.transaction() as session:
        IngestRepository(session=session).log_run(
            system_id=SYSTEM, feed="newer", status=IngestStatus.ERROR, started_at=now
        )
    filters["before"] = first.context["page_before"]
    for number, expected in ((3, ["run-0"]), (2, ["run-2", "run-1"]), (1, ["run-4", "run-3"])):
        response = client.get(
            "/ui/admin",
            params={**filters, "page": number},
            headers={"HX-Request": "true", "HX-Target": "admin-list"},
        )
        assert response.status_code == 200
        assert 'id="admin-list"' in response.text and "<html" not in response.text
        assert "Сводка приёма" not in response.text
        assert response.context["page_number"] == number
        assert [row.feed for row in response.context["rows"]] == expected


def admin_headers(client):
    from test_m3 import headers, login

    return headers(login(client, "admin"))


@pytest.mark.parametrize("username", ["north", "manager"])
def test_admin_role_gate(auth_env, username):
    client, _, _, _, _ = auth_env
    client.post("/login", data={"username": username, "password": PASSWORD, "system_id": SYSTEM})
    assert client.get("/ui/admin").status_code == 403
    assert client.post("/ui/admin/systems", data={"system_id": "lyft_nyc"}).status_code == 403


def test_poller_excludes_other_replica_during_fetch(ingest_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import Mock

    from app.services.ingestion import Poller
    from app.services.models import SystemState

    now = datetime.now(UTC)
    entered, release = Event(), Event()
    settings = get_settings()
    first = Poller(database=ingest_db, settings=settings, client=None)
    second = Poller(database=ingest_db, settings=settings, client=None)
    blocked = Mock()

    def wait_for_release(state, now):
        entered.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(first, "ingest_system", wait_for_release)
    monkeypatch.setattr(second, "ingest_system", blocked)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first.poll_due_systems(now=now, executor=executor)
        try:
            assert entered.wait(timeout=5)
            first.poll_due_systems(now=now, executor=executor)
            assert len(first.pending) == 1
            state = SystemState(system_id="lyft_nyc", discovery_url="https://example.org")
            second.poll_one(state=state, now=now)
            blocked.assert_not_called()
        finally:
            release.set()
    first.poll_due_systems(now=now)
    assert not first.pending


def test_invalidated_read_is_local_to_system():
    import asyncio
    from threading import Event
    from unittest.mock import Mock

    from app.core.config.settings import Settings
    from app.services.dashboard import ReadService

    async def run():
        service = ReadService(database=Mock(), settings=Settings(_env_file=None))
        release = Event()

        def load():
            assert release.wait(timeout=5)
            return 1

        keys = [("a", "snapshot"), ("b", "snapshot"), ("*", "systems")]
        try:
            tasks = [asyncio.create_task(service.read(key=key, loader=load)) for key in keys]
            await asyncio.sleep(0)
            service.invalidate(system_id="a")
            release.set()
            await asyncio.gather(*tasks)
            assert set(service.cache) == {("b", "snapshot")}
        finally:
            release.set()
            await service.close()

    asyncio.run(run())

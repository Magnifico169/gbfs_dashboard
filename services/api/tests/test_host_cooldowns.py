from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select

from app.clients.gbfs import GbfsClient, HostPaused, retry_deadline
from app.core.config.settings import get_settings
from app.models import IngestRun
from app.repositories.host_cooldowns import HostCooldowns
from app.services.ingestion import Poller
from app.services.models import SystemState


@pytest.mark.parametrize("header,seconds", [("120", 120), ("0", 0), ("", 60), ("bad", 60)])
def test_retry_after(header, seconds):
    now = datetime.now(UTC)
    assert retry_deadline(value=header, now=now) == now + timedelta(seconds=seconds)


def test_retry_after_http_date():
    now = datetime.now(UTC).replace(microsecond=0)
    later = now + timedelta(minutes=7)
    assert retry_deadline(value=format_datetime(later, usegmt=True), now=now) == later
    assert retry_deadline(value=format_datetime(now - timedelta(hours=1)), now=now) == now


def test_redirect_and_shared_host_pause(ingest_db):
    first = HostCooldowns(database=ingest_db)
    second = HostCooldowns(database=ingest_db)
    calls = []

    def respond(request):
        calls.append((request.url.host, request.headers.get("ET-Client-Name")))
        if request.url.host == "start.example":
            return httpx.Response(302, headers={"Location": "https://api.entur.io/limited"})
        if request.url.path == "/other":
            return httpx.Response(302, headers={"Location": "https://other.example/ok"})
        if request.url.path == "/limited":
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"data": {}})

    clients = []
    try:
        for storage in (first, second):
            client = GbfsClient(settings=get_settings(), cooldowns=storage)
            hooks = client._client.event_hooks
            client.close()
            client._client = httpx.Client(
                transport=httpx.MockTransport(respond), event_hooks=hooks, follow_redirects=True
            )
            clients.append(client)
        clients[0].fetch_json(url="https://api.entur.io/other")
        result = clients[0].fetch_json(url="https://start.example/redirect")
        assert result.status == 429
        assert result.retry_at >= datetime.now(UTC) + timedelta(seconds=115)
        with pytest.raises(HostPaused):
            clients[1].fetch_json(url="https://API.ENTUR.IO/another-system")
        assert clients[1].fetch_json(url="https://other.example/ok").status == 200
        assert calls == [
            ("api.entur.io", "magnifico169-gbfs-dashboard"),
            ("other.example", None),
            ("start.example", None),
            ("api.entur.io", "magnifico169-gbfs-dashboard"),
            ("other.example", None),
        ]
        assert second.extend(hostname="api.entur.io", retry_at=datetime.now(UTC)) == result.retry_at
        assert first.active_until(hostname="api.entur.io") == result.retry_at
        first.extend(hostname="expired.example", retry_at=datetime.now(UTC) - timedelta(seconds=10))
        assert second.active_until(hostname="expired.example") is None
    finally:
        for client in clients:
            client.close()


def test_poller_defers_without_spurious_errors(ingest_db):
    from app.schemas.ingest import FetchResult

    now = datetime.now(UTC)
    retry_at = now + timedelta(minutes=10)
    client = Mock()
    client.fetch_json.side_effect = [
        FetchResult(status=429, error="HTTP 429", retry_at=retry_at),
        HostPaused(retry_at=retry_at),
    ]
    poller = Poller(database=ingest_db, client=client, settings=get_settings())
    for system_id in ("first", "second"):
        state = SystemState(system_id=system_id, discovery_url="https://api.entur.io/" + system_id)
        poller.poll_one(state=state, now=now)
        assert state.next_due == retry_at
    with ingest_db.session() as session:
        assert session.execute(select(IngestRun.system_id, IngestRun.http_status)).all() == [
            ("first", 429)
        ]

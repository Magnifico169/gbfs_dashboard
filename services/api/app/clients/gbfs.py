"""Клиент фидов GBFS: таймаут, повторы с экспоненциальным backoff, условные запросы по ETag."""

import json
import random
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
from fastapi import status

from app.clients.public_http import PublicFeedTransport
from app.core.config.settings import Settings
from app.enums import TransientHttpStatus
from app.repositories.host_cooldowns import HostCooldowns
from app.schemas.ingest import FetchResult


class HostPaused(Exception):
    def __init__(self, retry_at: datetime):
        super().__init__(retry_at.isoformat())
        self.retry_at = retry_at


def retry_deadline(value: str, now: datetime) -> datetime:
    value = value.strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        if len(digits) > 12:
            return datetime.max.replace(tzinfo=UTC)
        try:
            return now + timedelta(seconds=int(digits))
        except OverflowError:
            return datetime.max.replace(tzinfo=UTC)
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is not None:
            return max(now, deadline)
    except (TypeError, ValueError, OverflowError):
        pass
    return now + timedelta(seconds=60)


class GbfsClient:
    def __init__(self, settings: Settings, cooldowns: HostCooldowns) -> None:
        self._cooldowns = cooldowns
        self._max_tries = settings.http_max_tries
        self._client = httpx.Client(
            timeout=settings.http_timeout_s,
            headers={"User-Agent": settings.http_user_agent},
            event_hooks={"request": [self._prepare_request]},
            follow_redirects=True,
            transport=PublicFeedTransport(concurrency=settings.ingest_concurrency),
            trust_env=False,
        )

    def _prepare_request(self, request: httpx.Request) -> None:
        # HTTPX вызывает hook для каждой попытки и каждого перехода по Location.
        hostname = request.url.host.lower().rstrip(".")
        if hostname == "api.entur.io" and request.url.scheme == "https":
            request.headers["ET-Client-Name"] = "magnifico169-gbfs-dashboard"
        else:
            request.headers.pop("ET-Client-Name", None)
        deadline = self._cooldowns.active_until(hostname=hostname)
        if deadline is not None:
            raise HostPaused(retry_at=deadline)

    def close(self) -> None:
        self._client.close()

    def fetch_json(self, url: str, etag: str | None = None) -> FetchResult:
        headers = {"If-None-Match": etag} if etag else {}
        for attempt in range(1, self._max_tries + 1):
            result = self._fetch_once(url, headers, etag)
            if (
                result.retry_at is not None
                or not result.error
                or (result.status is not None and result.status not in TransientHttpStatus)
            ):
                return result
            if attempt < self._max_tries:
                time.sleep(2**attempt + random.random())  # noqa: S311
        return result

    def _fetch_once(self, url: str, headers: dict[str, str], etag: str | None) -> FetchResult:
        try:
            with self._client.stream(method="GET", url=url, headers=headers) as response:
                result = FetchResult(status=response.status_code)
                if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                    host = response.url.host.lower().rstrip(".")
                    result.retry_at = self._cooldowns.extend(
                        hostname=host,
                        retry_at=retry_deadline(
                            value=response.headers.get("Retry-After", ""), now=datetime.now(UTC)
                        ),
                    )
                    result.error = f"HTTP 429: пауза для {host} до {result.retry_at.isoformat()}"
                elif response.status_code == status.HTTP_304_NOT_MODIFIED:
                    result.etag = etag
                elif response.status_code == status.HTTP_200_OK:
                    payload = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if len(payload) + len(chunk) > 32 * 1024 * 1024:
                            return FetchResult(status=200, error="Фид превышает 32 МиБ")
                        payload.extend(chunk)
                    try:
                        body = json.loads(payload)
                        if not isinstance(body, dict):
                            raise ValueError("ожидается JSON-объект")
                    except (ValueError, RecursionError) as exc:
                        return FetchResult(status=200, error=f"некорректный JSON: {exc}")
                    result.body = body
                    result.etag = response.headers.get("ETag")
                else:
                    result.error = f"HTTP {response.status_code}"
                return result
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return FetchResult(error=f"{type(exc).__name__}: {exc}")

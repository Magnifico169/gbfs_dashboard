"""Синхронизация открытого каталога MobilityData с настройками опроса."""

import csv
import hashlib
import io
import logging
import time
from collections import defaultdict
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config.settings import get_settings
from app.core.database import get_database
from app.models import SystemSetting

REGISTRY_URL = "https://raw.githubusercontent.com/MobilityData/gbfs/master/systems.csv"
log = logging.getLogger("gbfs_registry")


def parse_registry(
    content: str, known_urls: dict[str, str] | None = None
) -> list[dict[str, str | None]]:
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")), strict=True)
    required = {"System ID", "Auto-Discovery URL", "Authentication Type"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError("Отсутствуют обязательные столбцы реестра")
    known_urls = known_urls or {}
    groups = defaultdict(dict)
    for row in reader:
        if any(row[key] is None for key in required) or None in row:
            raise ValueError("Неполная строка реестра")
        system_id = row["System ID"].strip()
        if not system_id:
            raise ValueError("Пустой System ID")
        url = row["Auto-Discovery URL"].strip()
        try:
            parts = urlsplit(url)
            valid = parts.scheme in ("http", "https") and parts.hostname and not parts.username
            _ = parts.port
        except ValueError:
            valid = False
        status = "public"
        if row["Authentication Type"].strip() not in ("", "0"):
            status = "auth_required"
        elif not valid:
            status = "invalid_url"
        country = (row.get("Country Code") or "").strip().upper()
        location = (row.get("Location") or "").strip()
        home = (row.get("URL") or "").strip() or url
        groups[system_id][url] = (status, home, country or None, location or None)
    if not groups:
        raise ValueError("Реестр пуст")
    entries = []
    used = set()
    for system_id, feeds in groups.items():
        homes = [home for _, home, _, _ in feeds.values()]
        for url, (status, home, country, location) in feeds.items():
            identity = home if homes.count(home) == 1 else url
            alias = f"{system_id}~{hashlib.sha256(identity.encode()).hexdigest()[:16]}"
            url_alias = f"{system_id}~{hashlib.sha256(url.encode()).hexdigest()[:16]}"
            if known_urls.get(url_alias) == url:
                alias = url_alias
            # Сохраняем назначенный ключ при исчезновении соседа или изменении порядка CSV.
            duplicate = len(feeds) > 1 and known_urls.get(system_id) != url
            key = alias if duplicate or alias in known_urls else system_id
            if key in used or (key != system_id and key in groups):
                raise ValueError(f"Конфликт ключей реестра: {key}")
            used.add(key)
            entries.append(
                {
                    "system_id": key,
                    "discovery_url": url,
                    "registry_status": status,
                    "country_code": country,
                    "location": location,
                }
            )
    return entries


def sync_registry(session, content: str) -> int:
    session.execute(text("select pg_advisory_xact_lock(74019037)"))
    known = dict(
        session.execute(select(SystemSetting.system_id, SystemSetting.discovery_url)).all()
    )
    entries = parse_registry(content=content, known_urls=known)
    statement = insert(SystemSetting).values(entries)
    new = statement.excluded
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[SystemSetting.system_id],
            set_={
                "discovery_url": new.discovery_url,
                "registry_status": new.registry_status,
                "country_code": new.country_code,
                "location": new.location,
                "updated_at": func.now(),
            },
            where=or_(
                SystemSetting.discovery_url.is_distinct_from(new.discovery_url),
                SystemSetting.registry_status.is_distinct_from(new.registry_status),
                SystemSetting.country_code.is_distinct_from(new.country_code),
                SystemSetting.location.is_distinct_from(new.location),
            ),
        )
    )
    session.execute(
        update(SystemSetting)
        .where(
            SystemSetting.registry_status != "removed",
            SystemSetting.system_id.not_in([entry["system_id"] for entry in entries]),
        )
        .values(registry_status="removed")
    )
    return len(entries)


def main():
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    while True:
        try:
            response = httpx.get(url=REGISTRY_URL, timeout=settings.http_timeout_s)
            response.raise_for_status()
            with get_database().transaction() as session:
                count = sync_registry(session=session, content=response.content.decode("utf-8-sig"))
            log.info("Синхронизировано систем: %d", count)
        except Exception:
            log.exception("Не удалось обновить реестр")
            time.sleep(60)
        else:
            time.sleep(settings.registry_refresh_s)


if __name__ == "__main__":
    main()

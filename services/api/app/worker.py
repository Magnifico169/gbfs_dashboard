"""Воркер периодического приёма фидов GBFS."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.exc import SQLAlchemyError

from app.clients.gbfs import GbfsClient
from app.core.config.settings import get_settings
from app.core.database import Database
from app.repositories.host_cooldowns import HostCooldowns
from app.services.ingestion import Poller


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s")
    database = Database(
        settings=settings, pool_size=2 * settings.ingest_concurrency + 1, max_overflow=0
    )
    client = GbfsClient(settings=settings, cooldowns=HostCooldowns(database=database))
    poller = Poller(database=database, client=client, settings=settings)
    try:
        with ThreadPoolExecutor(max_workers=settings.ingest_concurrency) as executor:
            while True:
                try:
                    poller.poll_due_systems(executor=executor)
                except SQLAlchemyError:
                    logging.exception("База приёма временно недоступна")
                time.sleep(settings.worker_tick_s)
    finally:
        client.close()
        database.dispose()


if __name__ == "__main__":
    main()

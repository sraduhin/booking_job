"""Фоновый процесс: переводит просроченные pending-брони в expired.

Запуск: python -m app.worker
Срок живёт в created_at в PostgreSQL, перезапуск процесс его не сбрасывает.
Если процесс остановлен, API всё равно не даёт подтвердить просроченную бронь,
а её места уже не занимают вместимость.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app import cache, db
from app.config import get_settings
from app.services.expiry import expire_batch

logger = logging.getLogger("app.worker")


@dataclass(frozen=True)
class ExpiryCleanResult:
    updated: int
    event_ids: set[int]


async def expire_once() -> ExpiryCleanResult:
    """Один проход: пачками помечает просроченные брони и сбрасывает кэш availability."""
    settings = get_settings()
    updated = 0
    event_ids: set[int] = set()
    while True:
        async with db.SessionLocal() as session:
            batch = await expire_batch(session, batch_size=settings.expiry_batch_size)
        if batch.updated == 0:
            break
        updated += batch.updated
        event_ids.update(batch.event_ids)
        for event_id in batch.event_ids:
            await cache.invalidate_availability(event_id)
        if batch.updated < settings.expiry_batch_size:
            break
    return ExpiryCleanResult(updated=updated, event_ids=set(event_ids))


async def run() -> None:
    settings = get_settings()
    await cache.init_redis()
    try:
        while True:
            try:
                result = await expire_once()
                if result.updated:
                    logger.info(
                        "marked %s booking(s) expired, events=%s",
                        result.updated,
                        result.event_ids,
                    )
            except Exception:
                logger.exception("expiry clean failed")
            await asyncio.sleep(settings.expiry_interval_seconds)
    finally:
        await cache.close_redis()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    asyncio.run(run())


if __name__ == "__main__":
    main()

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings


@dataclass(frozen=True)
class ExpiryBatch:
    updated: int
    event_ids: set[int]


_EXPIRE_BATCH = text(
    """
    UPDATE bookings
    SET expired = TRUE
    WHERE id IN (
        SELECT id
        FROM bookings
        WHERE cancelled_at IS NULL
          AND confirmed = FALSE
          AND expired = FALSE
          AND created_at <= clock_timestamp() - make_interval(mins => :minutes)
        ORDER BY created_at, id
        LIMIT :batch
        FOR UPDATE SKIP LOCKED  -- строка, которую держит confirm/cancel, пропускается до следующего прохода 
    )
    RETURNING event_id
    """
)


async def expire_batch(session: AsyncSession, *, batch_size: int | None = None) -> ExpiryBatch:
    """Помечает пачку просроченных pending и коммитит."""
    settings = get_settings()
    size = batch_size if batch_size is not None else settings.expiry_batch_size
    result = await session.execute(
        _EXPIRE_BATCH,
        {"minutes": settings.booking_ttl_minutes, "batch": size},
    )
    event_ids = [row[0] for row in result.all()]
    await session.commit()
    return ExpiryBatch(updated=len(event_ids), event_ids=set(event_ids))

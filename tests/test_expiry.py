import asyncio
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.db as db
from app.worker import expire_once
from tests.conftest import auth_headers, create_booking, set_booking_created_at


async def test_soft_expiry_blocks_confirm_and_frees_seats(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=5, idempotency_key=6001
    )
    booking_id = created.json()["id"]

    await set_booking_created_at(
        session,
        booking_id,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=15),
    )

    confirm = await client.post(
        f"/bookings/{booking_id}/confirm", headers=auth_headers(1)
    )
    assert confirm.status_code == 409
    assert "expired" in confirm.json()["detail"].lower()

    got = await client.get(f"/bookings/{booking_id}", headers=auth_headers(1))
    assert got.json()["status"] == "expired"

    avail = await client.get(f"/events/{event_id}/availability")
    assert avail.json()["available"] == 10

    rebook = await create_booking(
        client, user_id=2, event_id=event_id, count=5, idempotency_key=6002
    )
    assert rebook.status_code == 201


async def test_confirm_at_ttl_boundary_uses_db_clock(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=6003
    )
    booking_id = created.json()["id"]

    # Ровно за TTL + 1 секунда - бронь уже просрочена на момент UPDATE.
    await set_booking_created_at(
        session,
        booking_id,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10, seconds=1),
    )

    confirm = await client.post(
        f"/bookings/{booking_id}/confirm", headers=auth_headers(1)
    )
    assert confirm.status_code == 409
    assert "expired" in confirm.json()["detail"].lower()


async def test_cancel_expired_is_conflict(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=6004
    )
    booking_id = created.json()["id"]
    await set_booking_created_at(
        session,
        booking_id,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=15),
    )

    cancel = await client.post(
        f"/bookings/{booking_id}/cancel", headers=auth_headers(1)
    )
    assert cancel.status_code == 409
    assert "expired" in cancel.json()["detail"].lower()


def _past() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=15)


async def _expired(session: AsyncSession, booking_id: int) -> bool:
    return bool(
        await session.scalar(
            text("SELECT expired FROM bookings WHERE id = :id"),
            {"id": booking_id},
        )
    )


async def test_clean_marks_only_overdue_pending(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    overdue = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=6101
    )
    fresh = await create_booking(
        client, user_id=2, event_id=event_id, count=1, idempotency_key=6102
    )
    confirmed = await create_booking(
        client, user_id=3, event_id=event_id, count=1, idempotency_key=6103
    )
    cancelled = await create_booking(
        client, user_id=4, event_id=event_id, count=1, idempotency_key=6104
    )
    overdue_id = overdue.json()["id"]
    fresh_id = fresh.json()["id"]
    confirmed_id = confirmed.json()["id"]
    cancelled_id = cancelled.json()["id"]

    assert (
        await client.post(
            f"/bookings/{confirmed_id}/confirm", headers=auth_headers(3)
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/bookings/{cancelled_id}/cancel", headers=auth_headers(4)
        )
    ).status_code == 200

    past = _past()
    await set_booking_created_at(session, overdue_id, past)
    await set_booking_created_at(session, confirmed_id, past)
    await set_booking_created_at(session, cancelled_id, past)

    first = await expire_once()
    assert first.updated == 1
    assert first.event_ids == {event_id}

    assert await _expired(session, overdue_id) is True
    assert await _expired(session, fresh_id) is False
    assert await _expired(session, confirmed_id) is False
    assert await _expired(session, cancelled_id) is False

    got = await client.get(f"/bookings/{overdue_id}", headers=auth_headers(1))
    assert got.json()["status"] == "expired"

    second = await expire_once()
    assert second.updated == 0
    assert await _expired(session, overdue_id) is True


async def test_clean_invalidates_availability_cache(
    client: AsyncClient, event_id: int, session: AsyncSession, redis_client: Redis
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=4, idempotency_key=6105
    )
    booking_id = created.json()["id"]
    warm = await client.get(f"/events/{event_id}/availability")
    assert warm.json()["available"] == 6
    key = f"event:{event_id}:availability"
    assert await redis_client.get(key) is not None

    await set_booking_created_at(session, booking_id, _past())
    # Кэш ещё старый, пока clean не закоммитил метку.
    assert await redis_client.get(key) is not None

    result = await expire_once()
    assert result.updated == 1
    assert await redis_client.get(key) is None

    after = await client.get(f"/events/{event_id}/availability")
    assert after.json()["available"] == 10


async def test_expired_flag_blocks_confirm_and_frees_seats_inside_ttl(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=5, idempotency_key=6106
    )
    booking_id = created.json()["id"]
    await session.execute(
        text("UPDATE bookings SET expired = true WHERE id = :id"),
        {"id": booking_id},
    )
    await session.commit()

    confirm = await client.post(
        f"/bookings/{booking_id}/confirm", headers=auth_headers(1)
    )
    assert confirm.status_code == 409
    assert "expired" in confirm.json()["detail"].lower()

    got = await client.get(f"/bookings/{booking_id}", headers=auth_headers(1))
    assert got.json()["status"] == "expired"

    avail = await client.get(f"/events/{event_id}/availability")
    assert avail.json()["available"] == 10

    rebook = await create_booking(
        client, user_id=2, event_id=event_id, count=5, idempotency_key=6107
    )
    assert rebook.status_code == 201


async def test_clean_skips_row_locked_by_another_transaction(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=6108
    )
    booking_id = created.json()["id"]
    await set_booking_created_at(session, booking_id, _past())

    async with db.engine.connect() as conn:
        transaction = await conn.begin()
        await conn.execute(
            text("SELECT id FROM bookings WHERE id = :id FOR UPDATE"),
            {"id": booking_id},
        )
        skipped = await asyncio.wait_for(expire_once(), timeout=3)
        assert skipped.updated == 0
        await transaction.rollback()

    assert await _expired(session, booking_id) is False

    marked = await expire_once()
    assert marked.updated == 1
    assert await _expired(session, booking_id) is True

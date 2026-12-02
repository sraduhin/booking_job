from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import auth_headers, create_booking, set_booking_created_at


async def test_idempotency_replay_returns_same_booking(
    client: AsyncClient, event_id: int
) -> None:
    first = await create_booking(
        client, user_id=1, event_id=event_id, count=2, idempotency_key=5001
    )
    second = await create_booking(
        client, user_id=1, event_id=event_id, count=2, idempotency_key=5001
    )
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["status"] == "pending"


async def test_idempotency_conflict_on_different_payload(
    client: AsyncClient, event_id: int
) -> None:
    first = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=5002
    )
    assert first.status_code == 201

    conflict_count = await create_booking(
        client, user_id=1, event_id=event_id, count=2, idempotency_key=5002
    )
    assert conflict_count.status_code == 409


async def test_idempotency_after_cancel_does_not_recreate(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=5003
    )
    booking_id = created.json()["id"]
    cancelled = await client.post(
        f"/bookings/{booking_id}/cancel", headers=auth_headers(1)
    )
    assert cancelled.status_code == 200

    replay = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=5003
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == booking_id
    assert replay.json()["status"] == "cancelled"

    count = await session.scalar(
        text(
            "SELECT COUNT(*) FROM bookings WHERE user_id = 1 AND idempotency_key = 5003"
        )
    )
    assert count == 1


async def test_idempotency_after_expire_does_not_recreate(
    client: AsyncClient, event_id: int, session: AsyncSession
) -> None:
    created = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=5004
    )
    booking_id = created.json()["id"]
    await set_booking_created_at(
        session,
        booking_id,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=15),
    )

    got = await client.get(f"/bookings/{booking_id}", headers=auth_headers(1))
    assert got.json()["status"] == "expired"

    replay = await create_booking(
        client, user_id=1, event_id=event_id, count=1, idempotency_key=5004
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == booking_id
    assert replay.json()["status"] == "expired"

    count = await session.scalar(
        text(
            "SELECT COUNT(*) FROM bookings WHERE user_id = 1 AND idempotency_key = 5004"
        )
    )
    assert count == 1

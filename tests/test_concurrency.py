import asyncio

from sqlalchemy import text

from tests.conftest import DualApi, auth_headers, create_booking


async def test_hundred_parallel_bookings_fill_exactly_capacity(
    dual_api: DualApi, event_id: int
) -> None:
    """Два независимых процесса API, общая PostgreSQL: ровно capacity броней."""

    async def book(user_id: int):
        http = dual_api.a if user_id % 2 else dual_api.b
        return await create_booking(
            http,
            user_id=user_id,
            event_id=event_id,
            count=1,
            idempotency_key=10_000 + user_id,
        )

    responses = await asyncio.gather(*(book(user_id) for user_id in range(1, 101)))

    created = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 409]
    assert len(created) == 10
    assert len(rejected) == 90
    assert all("Not enough seats" in r.json()["detail"] for r in rejected)

    ids = {r.json()["id"] for r in created}
    assert len(ids) == 10

    async with dual_api.session_maker() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT COUNT(*), COALESCE(SUM(count), 0)
                    FROM bookings
                    WHERE event_id = :event_id
                    """
                ),
                {"event_id": event_id},
            )
        ).one()
    assert int(row[0]) == 10
    assert int(row[1]) == 10

    avail = await dual_api.a.get(f"/events/{event_id}/availability")
    assert avail.json()["available"] == 0


async def test_parallel_same_idempotency_key_returns_same_booking(
    dual_api: DualApi, event_id: int
) -> None:
    async def book(i: int):
        http = dual_api.a if i % 2 else dual_api.b
        return await create_booking(
            http, user_id=1, event_id=event_id, count=1, idempotency_key=777
        )

    responses = await asyncio.gather(*(book(i) for i in range(20)))
    assert all(r.status_code == 201 for r in responses)
    ids = {r.json()["id"] for r in responses}
    assert len(ids) == 1
    assert all(r.json()["status"] == "pending" for r in responses)

    async with dual_api.session_maker() as session:
        count = await session.scalar(
            text(
                """
                SELECT COUNT(*)
                FROM bookings
                WHERE user_id = 1 AND idempotency_key = 777
                """
            )
        )
    assert count == 1


async def test_confirm_vs_cancel_race(dual_api: DualApi, event_id: int) -> None:
    created = await create_booking(
        dual_api.a, user_id=1, event_id=event_id, count=1, idempotency_key=888
    )
    booking_id = created.json()["id"]

    confirm_resp, cancel_resp = await asyncio.gather(
        dual_api.a.post(
            f"/bookings/{booking_id}/confirm", headers=auth_headers(1)
        ),
        dual_api.b.post(
            f"/bookings/{booking_id}/cancel", headers=auth_headers(1)
        ),
    )

    statuses = {confirm_resp.status_code, cancel_resp.status_code}
    assert 200 in statuses
    assert 409 in statuses

    async with dual_api.session_maker() as session:
        row = (
            await session.execute(
                text(
                    "SELECT confirmed, cancelled_at IS NOT NULL FROM bookings WHERE id = :id"
                ),
                {"id": booking_id},
            )
        ).one()
    confirmed, cancelled = bool(row[0]), bool(row[1])
    assert confirmed != cancelled

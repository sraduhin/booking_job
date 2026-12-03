-- Получить количество свободных мест по event_id.
SELECT e.capacity - COALESCE((
    SELECT SUM(b.count)
    FROM bookings b
    WHERE b.event_id = e.id
      AND b.cancelled_at IS NULL
      AND (
          b.confirmed = true
          OR (b.expired = false AND b.created_at > clock_timestamp() - INTERVAL '10 minutes')
      )
), 0)
FROM events e
WHERE e.id = $event_id;

-- Забронировать нужно количество мест.
BEGIN;
    SELECT capacity FROM events WHERE id = $event_id FOR UPDATE;

    INSERT INTO bookings (event_id, user_id, idempotency_key, count)
    SELECT $event_id, $user_id, $idempotency_key, $count
    WHERE (
        SELECT COALESCE(SUM(count), 0)
        FROM bookings
        WHERE event_id = $event_id
          AND cancelled_at IS NULL
          AND (
              confirmed = true
              OR (expired = false AND created_at > clock_timestamp() - INTERVAL '10 minutes')
          )
    ) + $count <= (SELECT capacity FROM events WHERE id = $event_id);
COMMIT;

-- Подтвердить бронь.
BEGIN;
    SELECT 1 FROM events
    WHERE id = (SELECT event_id FROM bookings WHERE id = $booking_id)
    FOR UPDATE;

    SELECT created_at, cancelled_at, confirmed
    FROM bookings
    WHERE id = $booking_id
    FOR UPDATE;

    UPDATE bookings SET confirmed = true
    WHERE id = $booking_id
      AND user_id = $user_id
      AND cancelled_at IS NULL
      AND expired = false
      AND confirmed = false
      AND created_at > clock_timestamp() - INTERVAL '10 minutes';
COMMIT;

-- Снять бронь по booking_id.
BEGIN;
    SELECT 1 FROM events
    WHERE id = (SELECT event_id FROM bookings WHERE id = $booking_id)
    FOR UPDATE;

    SELECT created_at, cancelled_at, confirmed
    FROM bookings
    WHERE id = $booking_id
    FOR UPDATE;

    UPDATE bookings SET cancelled_at = clock_timestamp()
    WHERE id = $booking_id
      AND user_id = $user_id
      AND cancelled_at IS NULL
      AND expired = false
      AND confirmed = false
      AND created_at > clock_timestamp() - INTERVAL '10 minutes';
COMMIT;

-- Пометить просроченные pending как expired. Пачками, не трогая строки под чужим локом.
UPDATE bookings
SET expired = true
WHERE id IN (
    SELECT id
    FROM bookings
    WHERE cancelled_at IS NULL
      AND confirmed = FALSE
      AND expired = FALSE
      AND created_at <= clock_timestamp() - INTERVAL '10 minutes'
    ORDER BY created_at, id
    LIMIT 200
    FOR UPDATE SKIP LOCKED
)
RETURNING event_id;

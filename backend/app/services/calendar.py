from datetime import datetime, timedelta

from app.core.exceptions import AppError
from app.db.connection import execute, fetch, fetchrow
from app.services.notify import create_notification


async def _trainer_name(trainer_id: int) -> str:
    row = await fetchrow("SELECT first_name, last_name FROM users WHERE id = $1", trainer_id)
    if not row:
        return "Тренер"
    return f"{row['first_name']} {row['last_name']}".strip() or "Тренер"


async def list_events(
    trainer_id: int,
    date_from: datetime | None,
    date_to: datetime | None,
    *,
    week: datetime | None = None,
) -> list[dict]:
    args: list = [trainer_id]
    where = ["e.trainer_id = $1"]
    if week:
        start = week.replace(hour=0, minute=0, second=0, microsecond=0)
        start = start - timedelta(days=start.weekday())
        date_from = start
        date_to = start + timedelta(days=7)
    if date_from:
        args.append(date_from)
        where.append(f"e.starts_at >= ${len(args)}")
    if date_to:
        args.append(date_to)
        where.append(f"e.starts_at < ${len(args)}")
    rows = await fetch(
        f"""
        SELECT
            e.id, e.client_id, e.starts_at, e.ends_at, e.duration_min, e.format,
            e.kinds, e.focus_muscles, e.status, e.note, e.reminder, e.repeat_weekly, e.session_id,
            u.first_name, u.last_name, u.phone, u.avatar_url,
            tc.created_at AS client_since
        FROM calendar_events e
        LEFT JOIN users u ON u.id = e.client_id
        LEFT JOIN trainer_clients tc ON tc.trainer_id = e.trainer_id AND tc.client_id = e.client_id
            AND tc.archived_at IS NULL
        WHERE {" AND ".join(where)}
        ORDER BY e.starts_at ASC
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def list_client_events(
    client_id: int,
    date_from: datetime | None,
    date_to: datetime | None,
) -> list[dict]:
    args: list = [client_id]
    where = ["e.client_id = $1", "e.status <> 'cancelled'"]
    if date_from:
        args.append(date_from)
        where.append(f"e.starts_at >= ${len(args)}")
    if date_to:
        args.append(date_to)
        where.append(f"e.starts_at < ${len(args)}")
    rows = await fetch(
        f"""
        SELECT
            e.id, e.client_id, e.trainer_id, e.starts_at, e.ends_at, e.duration_min, e.format,
            e.kinds, e.focus_muscles, e.status, e.note, e.reminder, e.repeat_weekly, e.session_id,
            t.first_name, t.last_name, t.phone, t.avatar_url
        FROM calendar_events e
        LEFT JOIN users t ON t.id = e.trainer_id
        WHERE {" AND ".join(where)}
        ORDER BY e.starts_at ASC
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def get_client_event(client_id: int, event_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT
            e.*, t.first_name, t.last_name, t.phone, t.avatar_url
        FROM calendar_events e
        LEFT JOIN users t ON t.id = e.trainer_id
        WHERE e.id = $1 AND e.client_id = $2
        """,
        event_id,
        client_id,
    )
    if row is None:
        raise AppError("EVENT_NOT_FOUND", "Событие календаря не найдено", http_status=404)
    return dict(row)


async def create_client_event(client_id: int, payload) -> dict:
    """Self-scheduled solo workout (no trainer). trainer_id stays NULL."""
    if payload.reminder not in {"none", "1h", "3h", "15m", "1d"}:
        raise AppError("VALIDATION_ERROR", "Некорректное напоминание", http_status=422)
    if payload.ends_at <= payload.starts_at:
        raise AppError("VALIDATION_ERROR", "Окончание должно быть позже начала", http_status=422)
    duration = int((payload.ends_at - payload.starts_at).total_seconds() // 60)
    kinds = list(payload.kinds or []) or ["strength"]
    mode = getattr(payload, "session_mode", None)
    if mode in {"ordinary", "trial"} and mode not in kinds:
        kinds = [mode, *kinds]
    row = await fetchrow(
        """
        INSERT INTO calendar_events (
            trainer_id, client_id, starts_at, ends_at, duration_min, format,
            kinds, focus_muscles, status, note, reminder, repeat_weekly
        ) VALUES (NULL,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
        RETURNING id
        """,
        client_id,
        payload.starts_at,
        payload.ends_at,
        duration,
        payload.format or "gym",
        kinds,
        payload.focus_muscles or [],
        payload.status or "scheduled",
        payload.note,
        payload.reminder,
        bool(payload.repeat_weekly),
    )
    return await get_client_event(client_id, row["id"])


async def cancel_client_event(client_id: int, event_id: int) -> dict:
    event = await get_client_event(client_id, event_id)
    if event.get("trainer_id") is not None:
        raise AppError("FORBIDDEN", "Отменить может только тренер, который назначил занятие", http_status=403)
    await execute(
        "UPDATE calendar_events SET status = 'cancelled' WHERE id = $1 AND client_id = $2 AND trainer_id IS NULL",
        event_id,
        client_id,
    )
    return await get_client_event(client_id, event_id)


async def create_event(trainer_id: int, payload) -> dict:
    # Figma reminders: none / 15m / 1h / 1d; legacy 3h still accepted
    if payload.reminder not in {"none", "1h", "3h", "15m", "1d"}:
        raise AppError("VALIDATION_ERROR", "Некорректное напоминание", http_status=422)
    duration = int((payload.ends_at - payload.starts_at).total_seconds() // 60)
    kinds = list(payload.kinds or [])
    mode = getattr(payload, "session_mode", None)
    if mode in {"ordinary", "trial"} and mode not in kinds:
        kinds = [mode, *kinds]
    row = await fetchrow(
        """
        INSERT INTO calendar_events (
            trainer_id, client_id, starts_at, ends_at, duration_min, format,
            kinds, focus_muscles, status, note, reminder, repeat_weekly
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
        RETURNING id
        """,
        trainer_id,
        payload.client_id,
        payload.starts_at,
        payload.ends_at,
        duration,
        payload.format,
        kinds,
        payload.focus_muscles,
        payload.status,
        payload.note,
        payload.reminder,
        payload.repeat_weekly,
    )
    if payload.repeat_weekly:
        for week in range(1, 12):
            await execute(
                """
                INSERT INTO calendar_events (
                    trainer_id, client_id, starts_at, ends_at, duration_min, format,
                    kinds, focus_muscles, status, note, reminder, repeat_weekly
                )
                SELECT trainer_id, client_id, starts_at + ($2 * INTERVAL '7 days'),
                       ends_at + ($2 * INTERVAL '7 days'), duration_min, format,
                       kinds, focus_muscles, status, note, reminder, FALSE
                FROM calendar_events WHERE id = $1
                """,
                row["id"],
                week,
            )
    event = await get_event(trainer_id, row["id"])
    if event.get("client_id"):
        when = payload.starts_at.strftime("%d.%m %H:%M")
        await create_notification(
            event["client_id"],
            ntype="workout",
            title="Тренировка назначена",
            body=f"{await _trainer_name(trainer_id)}: {when}",
            payload={"event_id": event["id"], "starts_at": str(event["starts_at"])},
        )
    return event


async def get_event(trainer_id: int, event_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT e.*, u.first_name, u.last_name, u.phone, u.whatsapp, u.telegram, u.avatar_url,
               tc.created_at AS client_since
        FROM calendar_events e
        LEFT JOIN users u ON u.id = e.client_id
        LEFT JOIN trainer_clients tc ON tc.trainer_id = e.trainer_id AND tc.client_id = e.client_id
            AND tc.archived_at IS NULL
        WHERE e.id = $1 AND e.trainer_id = $2
        """,
        event_id,
        trainer_id,
    )
    if row is None:
        raise AppError("EVENT_NOT_FOUND", "Событие календаря не найдено", http_status=404)
    return dict(row)


async def update_event(trainer_id: int, event_id: int, payload) -> dict:
    await get_event(trainer_id, event_id)
    duration = int((payload.ends_at - payload.starts_at).total_seconds() // 60)
    await execute(
        """
        UPDATE calendar_events
        SET client_id = $3, starts_at = $4, ends_at = $5, duration_min = $6,
            format = $7, kinds = $8, focus_muscles = $9, note = $10,
            reminder = $11, status = $12
        WHERE id = $1 AND trainer_id = $2
        """,
        event_id,
        trainer_id,
        payload.client_id,
        payload.starts_at,
        payload.ends_at,
        duration,
        payload.format,
        payload.kinds,
        payload.focus_muscles,
        payload.note,
        payload.reminder,
        payload.status,
    )
    return await get_event(trainer_id, event_id)


async def cancel_event(trainer_id: int, event_id: int) -> dict:
    event = await get_event(trainer_id, event_id)
    await execute(
        "UPDATE calendar_events SET status = 'cancelled' WHERE id = $1 AND trainer_id = $2",
        event_id,
        trainer_id,
    )
    if event.get("client_id"):
        await execute(
            """
            INSERT INTO attention_items (trainer_id, client_id, reason)
            VALUES ($1, $2, 'cancelled_session')
            """,
            trainer_id,
            event["client_id"],
        )
        await create_notification(
            event["client_id"],
            ntype="workout_cancelled",
            title="Тренировка отменена",
            body=f"{await _trainer_name(trainer_id)} отменил(а) занятие",
            payload={"event_id": event_id},
        )
    return await get_event(trainer_id, event_id)


async def delete_event(trainer_id: int, event_id: int) -> None:
    await get_event(trainer_id, event_id)
    await execute("DELETE FROM calendar_events WHERE id = $1 AND trainer_id = $2", event_id, trainer_id)


async def mark_no_show(trainer_id: int, event_id: int) -> dict:
    event = await get_event(trainer_id, event_id)
    await execute(
        "UPDATE calendar_events SET status = 'no_show' WHERE id = $1 AND trainer_id = $2",
        event_id,
        trainer_id,
    )
    if event.get("client_id"):
        await execute(
            """
            INSERT INTO attention_items (trainer_id, client_id, reason)
            VALUES ($1, $2, 'no_show')
            """,
            trainer_id,
            event["client_id"],
        )
    return await get_event(trainer_id, event_id)

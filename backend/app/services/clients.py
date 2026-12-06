from datetime import date

import asyncpg

from app.core.constants import (
    ALLOWED_GENDERS,
    CLIENT_SORT,
    CLIENT_STATUSES,
    FREE_CLIENT_LIMIT,
    MEASUREMENT_METRICS,
    REQUEST_STATUSES,
)
from app.core.exceptions import AppError
from app.core.security import hash_password
from app.db.connection import execute, fetch, fetchrow
from app.db.sql_loader import sql
from app.db.transactions import transaction
from app.schemas.stage import ClientManualIn, MeasurementIn
from app.services.notify import create_notification
from app.services.sessions import strength_progress


def _blank(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


async def _has_trainer_pro(user_id: int) -> bool:
    row = await fetchrow(
        """
        SELECT id FROM subscriptions
        WHERE user_id = $1 AND audience = 'pro_trainer' AND status = 'active'
          AND ends_at > NOW()
        LIMIT 1
        """,
        user_id,
    )
    return row is not None


async def _assert_client_limit(trainer_id: int) -> None:
    if await _has_trainer_pro(trainer_id):
        return
    row = await fetchrow(
        "SELECT COUNT(*) AS total FROM trainer_clients WHERE trainer_id = $1 AND archived_at IS NULL",
        trainer_id,
    )
    if int(row["total"]) >= FREE_CLIENT_LIMIT:
        raise AppError("TRAINER_PRO_REQUIRED", "Достигнут лимит клиентов. Нужна подписка PRO", http_status=403)


async def list_clients(
    trainer_id: int,
    *,
    q: str | None,
    gender: str | None,
    format_: str | None,
    status: str | None,
    sort: str,
    page: int,
    page_size: int,
    offset: int,
) -> tuple[list[dict], int]:
    order = CLIENT_SORT.get(sort, CLIENT_SORT["newest"])
    args: list = [trainer_id]
    where = ["tc.trainer_id = $1", "tc.archived_at IS NULL"]
    if q:
        args.append(f"%{q.strip()}%")
        where.append(
            f"(u.first_name ILIKE ${len(args)} OR u.last_name ILIKE ${len(args)} OR u.phone ILIKE ${len(args)} OR u.public_id ILIKE ${len(args)})"
        )
    if gender:
        args.append(gender)
        where.append(f"u.gender = ${len(args)}")
    if format_:
        args.append(format_)
        where.append(f"tc.training_format = ${len(args)}")
    if status:
        args.append(status)
        where.append(f"tc.status = ${len(args)}")
    where_sql = " AND ".join(where)
    total = await fetchrow(
        f"""
        SELECT COUNT(*) AS total
        FROM trainer_clients tc
        JOIN users u ON u.id = tc.client_id
        WHERE {where_sql}
        """,
        *args,
    )
    args.extend([page_size, offset])
    rows = await fetch(
        f"""
        SELECT
            tc.id, tc.client_id, tc.status, tc.training_format, tc.created_at,
            COALESCE(cardinality(tc.goals), 0) AS goals_count,
            u.public_id, u.first_name, u.last_name, u.avatar_url, u.gender
        FROM trainer_clients tc
        JOIN users u ON u.id = tc.client_id
        WHERE {where_sql}
        ORDER BY {order}
        LIMIT ${len(args) - 1} OFFSET ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows], int(total["total"])


async def search_users(trainer_id: int, query: str) -> list[dict]:
    q = query.strip()
    if len(q) < 3:
        raise AppError("VALIDATION_ERROR", "Запрос должен содержать минимум 3 символа", http_status=422)
    like = f"%{q}%"
    rows = await fetch(
        """
        SELECT
            u.id, u.public_id, u.first_name, u.last_name, u.email, u.phone, u.avatar_url,
            EXISTS(
                SELECT 1 FROM trainer_clients tc
                WHERE tc.trainer_id = $2 AND tc.client_id = u.id AND tc.archived_at IS NULL
            ) AS already_added
        FROM users u
        WHERE u.is_shadow = FALSE
          AND (
            lower(u.email) = lower($1)
            OR u.phone = $1
            OR u.public_id = $1
            OR u.phone LIKE '%' || $1
            OR u.first_name ILIKE $3
            OR u.last_name ILIKE $3
            OR (u.first_name || ' ' || u.last_name) ILIKE $3
          )
        LIMIT 20
        """,
        q,
        trainer_id,
        like,
    )
    return [dict(r) for r in rows]


async def add_existing(trainer_id: int, user_id: int) -> dict:
    target = await fetchrow("SELECT id, is_shadow FROM users WHERE id = $1", user_id)
    if target is None:
        raise AppError("USER_NOT_FOUND", "Пользователь не найден", http_status=404)
    existing = await fetchrow(
        "SELECT id, archived_at FROM trainer_clients WHERE trainer_id = $1 AND client_id = $2",
        trainer_id,
        user_id,
    )
    if existing and existing["archived_at"] is None:
        raise AppError("ALREADY_ADDED", "Клиент уже добавлен", http_status=409)
    await _assert_client_limit(trainer_id)
    if existing:
        await execute(
            """
            UPDATE trainer_clients
            SET archived_at = NULL, status = 'new', invited_via = 'search'
            WHERE id = $1
            """,
            existing["id"],
        )
        return await get_client(trainer_id, existing["id"])
    row = await fetchrow(
        """
        INSERT INTO trainer_clients (trainer_id, client_id, invited_via)
        VALUES ($1, $2, 'search')
        RETURNING id
        """,
        trainer_id,
        user_id,
    )
    return await get_client(trainer_id, row["id"])


async def add_manual(trainer_id: int, payload: ClientManualIn) -> dict:
    email = _blank(payload.email)
    phone = _blank(payload.phone)
    if not email and not phone:
        raise AppError("VALIDATION_ERROR", "Укажите email или телефон", http_status=422)
    gender = payload.gender if payload.gender in ALLOWED_GENDERS else None
    await _assert_client_limit(trainer_id)

    by_email = None
    by_phone = None
    if email:
        by_email = await fetchrow("SELECT id FROM users WHERE lower(email) = lower($1)", email)
    if phone:
        by_phone = await fetchrow("SELECT id FROM users WHERE phone = $1", phone)
    if by_email and by_phone and by_email["id"] != by_phone["id"]:
        raise AppError(
            "VALIDATION_ERROR",
            "Email и телефон принадлежат разным пользователям",
            http_status=422,
        )
    existing_id = int((by_email or by_phone)["id"]) if (by_email or by_phone) else None
    if existing_id == trainer_id:
        raise AppError("VALIDATION_ERROR", "Нельзя добавить себя в список клиентов", http_status=422)

    notes = [item.strip() for item in payload.notes if item and item.strip()]
    limits = [item.strip() for item in payload.contraindications if item and item.strip()]

    try:
        async with transaction() as conn:
            if existing_id:
                user_id = existing_id
                await conn.execute(sql("auth/insert_role.sql"), user_id, "client")
                # Manual add: fill gender for shadow / empty profiles so list filters work.
                if gender:
                    await conn.execute(
                        """
                        UPDATE users
                        SET gender = $2
                        WHERE id = $1 AND (gender IS NULL OR is_shadow = TRUE)
                        """,
                        user_id,
                        gender,
                    )
            else:
                user = await conn.fetchrow(
                    sql("auth/insert_user.sql"),
                    email,
                    phone,
                    hash_password("ShadowUser12"),
                    payload.first_name.strip(),
                    payload.last_name.strip(),
                    gender,
                    payload.birth_date,
                )
                await conn.execute("UPDATE users SET is_shadow = TRUE WHERE id = $1", user["id"])
                await conn.execute(sql("auth/insert_role.sql"), user["id"], "client")
                user_id = user["id"]

            link = await conn.fetchrow(
                """
                SELECT id, archived_at FROM trainer_clients
                WHERE trainer_id = $1 AND client_id = $2
                """,
                trainer_id,
                user_id,
            )
            if link and link["archived_at"] is None:
                raise AppError("ALREADY_ADDED", "Клиент уже добавлен", http_status=409)
            if link:
                await conn.execute(
                    """
                    UPDATE trainer_clients
                    SET archived_at = NULL, status = 'new', training_format = $2, goals = $3, invited_via = 'manual'
                    WHERE id = $1
                    """,
                    link["id"],
                    payload.training_format,
                    payload.goals,
                )
                link_id = link["id"]
            else:
                created = await conn.fetchrow(
                    """
                    INSERT INTO trainer_clients (trainer_id, client_id, status, training_format, goals, invited_via)
                    VALUES ($1, $2, 'new', $3, $4, 'manual')
                    RETURNING id
                    """,
                    trainer_id,
                    user_id,
                    payload.training_format,
                    payload.goals,
                )
                link_id = created["id"]
            if payload.measurements:
                await _insert_measurement(conn, user_id, trainer_id, payload.measurements)
            for note in notes:
                await conn.execute(
                    """
                    INSERT INTO trainer_notes (trainer_client_id, text, created_by)
                    VALUES ($1, $2, $3)
                    """,
                    link_id,
                    note,
                    trainer_id,
                )
            for item in limits:
                await conn.execute(
                    "INSERT INTO contraindications (trainer_client_id, text) VALUES ($1, $2)",
                    link_id,
                    item,
                )
    except AppError:
        raise
    except asyncpg.UniqueViolationError:
        raise AppError(
            "USER_EXISTS",
            "Пользователь с таким email или телефоном уже есть. Найдите его через поиск.",
            http_status=409,
        ) from None
    return await get_client(trainer_id, link_id)


def _avg_side(left, right):
    if left is not None and right is not None:
        return round((float(left) + float(right)) / 2, 1)
    return left if left is not None else right


async def _insert_measurement(conn, client_id: int, recorded_by: int, m: MeasurementIn) -> None:
    thigh = m.thigh_cm or _avg_side(m.thigh_left_cm, m.thigh_right_cm)
    calf = m.calf_cm or _avg_side(m.calf_left_cm, m.calf_right_cm)
    forearm = m.forearm_cm or _avg_side(m.forearm_left_cm, m.forearm_right_cm)
    await conn.execute(
        """
        INSERT INTO body_measurements (
            client_id, recorded_by, weight_kg, body_fat_pct, muscle_mass_kg, water_pct,
            chest_cm, back_cm, waist_cm, hips_cm, thigh_cm, calf_cm, neck_cm, shoulders_cm,
            arm_cm, arm_left_cm, arm_right_cm, forearm_cm,
            forearm_left_cm, forearm_right_cm, thigh_left_cm, thigh_right_cm,
            calf_left_cm, calf_right_cm
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24)
        """,
        client_id,
        recorded_by,
        m.weight_kg,
        m.body_fat_pct,
        m.muscle_mass_kg,
        m.water_pct,
        m.chest_cm,
        m.back_cm,
        m.waist_cm,
        m.hips_cm,
        thigh,
        calf,
        m.neck_cm,
        m.shoulders_cm,
        m.arm_cm,
        m.arm_left_cm,
        m.arm_right_cm,
        forearm,
        m.forearm_left_cm,
        m.forearm_right_cm,
        m.thigh_left_cm,
        m.thigh_right_cm,
        m.calf_left_cm,
        m.calf_right_cm,
    )


async def get_client(trainer_id: int, link_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT
            tc.id, tc.client_id, tc.status, tc.training_format, tc.goals, tc.target_weight_kg, tc.created_at,
            u.public_id, u.first_name, u.last_name, u.email, u.phone, u.whatsapp, u.telegram, u.avatar_url,
            u.gender, u.birth_date, u.height_cm, u.is_shadow, u.weight_goal_kg
        FROM trainer_clients tc
        JOIN users u ON u.id = tc.client_id
        WHERE tc.id = $1 AND tc.trainer_id = $2
        """,
        link_id,
        trainer_id,
    )
    if row is None:
        raise AppError("CLIENT_NOT_FOUND", "Клиент не найден", http_status=404)
    notes = await fetch(
        """
        SELECT id, text, created_at FROM trainer_notes
        WHERE trainer_client_id = $1 AND deleted_at IS NULL
        ORDER BY created_at DESC
        """,
        link_id,
    )
    limits = await fetch(
        "SELECT id, text, created_at FROM contraindications WHERE trainer_client_id = $1 ORDER BY id",
        link_id,
    )
    last_m = await fetchrow(
        """
        SELECT * FROM body_measurements
        WHERE client_id = $1
        ORDER BY recorded_at DESC
        LIMIT 1
        """,
        row["client_id"],
    )
    # Sparse rows (one field per POST) — take latest non-null weight, not only last row.
    weight_row = await fetchrow(
        """
        SELECT weight_kg FROM body_measurements
        WHERE client_id = $1 AND weight_kg IS NOT NULL
        ORDER BY recorded_at DESC, id DESC
        LIMIT 1
        """,
        row["client_id"],
    )
    sub = await fetchrow(
        """
        SELECT s.ends_at, s.status, p.code
        FROM subscriptions s
        JOIN subscription_plans p ON p.id = s.plan_id
        WHERE s.user_id = $1 AND s.audience = 'pro_client'
        ORDER BY s.created_at DESC LIMIT 1
        """,
        row["client_id"],
    )
    from app.services.cabinet import client_attendance_30d

    attendance = await client_attendance_30d(row["client_id"], trainer_id=trainer_id)
    data = dict(row)
    data["user_id"] = row["client_id"]
    data["subscription_ends_at"] = sub["ends_at"] if sub else None
    data["subscription_status"] = sub["status"] if sub else None
    data["notes"] = [dict(n) for n in notes]
    data["contraindications"] = [dict(x) for x in limits]
    data["last_measurement"] = dict(last_m) if last_m else None
    data["attendance_30d"] = attendance
    if weight_row and weight_row.get("weight_kg") is not None:
        data["weight_kg"] = weight_row["weight_kg"]
    elif last_m and last_m.get("weight_kg") is not None:
        data["weight_kg"] = last_m["weight_kg"]
    return data


async def patch_client(
    trainer_id: int, link_id: int, status: str | None, goals, format_, target_weight_kg=None
) -> dict:
    await get_client(trainer_id, link_id)
    if status and status not in CLIENT_STATUSES:
        raise AppError("VALIDATION_ERROR", "Некорректный статус", http_status=422)
    await execute(
        """
        UPDATE trainer_clients
        SET status = COALESCE($3, status),
            goals = COALESCE($4, goals),
            training_format = COALESCE($5, training_format),
            target_weight_kg = COALESCE($6, target_weight_kg)
        WHERE id = $1 AND trainer_id = $2
        """,
        link_id,
        trainer_id,
        status,
        goals,
        format_,
        target_weight_kg,
    )
    return await get_client(trainer_id, link_id)


async def archive_client(trainer_id: int, link_id: int) -> None:
    await get_client(trainer_id, link_id)
    await execute(
        "UPDATE trainer_clients SET archived_at = NOW(), status = 'archived' WHERE id = $1 AND trainer_id = $2",
        link_id,
        trainer_id,
    )


async def add_measurement(trainer_id: int, link_id: int, payload: MeasurementIn) -> dict:
    card = await get_client(trainer_id, link_id)
    thigh = payload.thigh_cm or _avg_side(payload.thigh_left_cm, payload.thigh_right_cm)
    calf = payload.calf_cm or _avg_side(payload.calf_left_cm, payload.calf_right_cm)
    forearm = payload.forearm_cm or _avg_side(payload.forearm_left_cm, payload.forearm_right_cm)
    await execute(
        """
        INSERT INTO body_measurements (
            client_id, recorded_by, weight_kg, body_fat_pct, muscle_mass_kg, water_pct,
            chest_cm, back_cm, waist_cm, hips_cm, thigh_cm, calf_cm, neck_cm, shoulders_cm,
            arm_cm, arm_left_cm, arm_right_cm, forearm_cm,
            forearm_left_cm, forearm_right_cm, thigh_left_cm, thigh_right_cm,
            calf_left_cm, calf_right_cm
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24)
        """,
        card["client_id"],
        trainer_id,
        payload.weight_kg,
        payload.body_fat_pct,
        payload.muscle_mass_kg,
        payload.water_pct,
        payload.chest_cm,
        payload.back_cm,
        payload.waist_cm,
        payload.hips_cm,
        thigh,
        calf,
        payload.neck_cm,
        payload.shoulders_cm,
        payload.arm_cm,
        payload.arm_left_cm,
        payload.arm_right_cm,
        forearm,
        payload.forearm_left_cm,
        payload.forearm_right_cm,
        payload.thigh_left_cm,
        payload.thigh_right_cm,
        payload.calf_left_cm,
        payload.calf_right_cm,
    )
    return await get_client(trainer_id, link_id)


async def add_note(trainer_id: int, link_id: int, text: str) -> dict:
    await get_client(trainer_id, link_id)
    row = await fetchrow(
        """
        INSERT INTO trainer_notes (trainer_client_id, text, created_by)
        VALUES ($1, $2, $3)
        RETURNING id, text, created_at
        """,
        link_id,
        text,
        trainer_id,
    )
    return dict(row)


async def delete_note(trainer_id: int, link_id: int, note_id: int) -> None:
    await get_client(trainer_id, link_id)
    await execute(
        "UPDATE trainer_notes SET deleted_at = NOW() WHERE id = $1 AND trainer_client_id = $2",
        note_id,
        link_id,
    )


async def _require_link(trainer_id: int, link_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT id, client_id, status, training_format, goals, created_at
        FROM trainer_clients
        WHERE id = $1 AND trainer_id = $2
        """,
        link_id,
        trainer_id,
    )
    if row is None:
        raise AppError("CLIENT_NOT_FOUND", "Клиент не найден", http_status=404)
    return dict(row)


async def list_measurements(trainer_id: int, link_id: int) -> list[dict]:
    card = await _require_link(trainer_id, link_id)
    rows = await fetch(
        "SELECT * FROM body_measurements WHERE client_id = $1 ORDER BY recorded_at DESC",
        card["client_id"],
    )
    return [dict(r) for r in rows]


async def list_notes(trainer_id: int, link_id: int) -> list[dict]:
    await _require_link(trainer_id, link_id)
    rows = await fetch(
        """
        SELECT id, text, created_at, created_by
        FROM trainer_notes
        WHERE trainer_client_id = $1 AND deleted_at IS NULL
        ORDER BY created_at DESC
        """,
        link_id,
    )
    return [dict(r) for r in rows]


async def measurements_chart(
    trainer_id: int,
    link_id: int,
    metric: str,
    date_from: date | None,
    date_to: date | None,
) -> dict:
    if metric not in MEASUREMENT_METRICS:
        raise AppError("VALIDATION_ERROR", "Некорректная метрика замера", http_status=422)
    if date_from and date_to and date_from > date_to:
        raise AppError("VALIDATION_ERROR", "Дата начала не может быть позже даты окончания", http_status=422)
    card = await _require_link(trainer_id, link_id)
    args: list = [card["client_id"]]
    where = [f"{metric} IS NOT NULL"]
    if date_from:
        args.append(date_from)
        where.append(f"recorded_at::date >= ${len(args)}")
    if date_to:
        args.append(date_to)
        where.append(f"recorded_at::date <= ${len(args)}")
    where_sql = " AND ".join(where)
    rows = await fetch(
        f"""
        SELECT recorded_at, {metric} AS value
        FROM body_measurements
        WHERE client_id = $1 AND {where_sql}
        ORDER BY recorded_at ASC
        """,
        *args,
    )
    return {
        "metric": metric,
        "from": date_from,
        "to": date_to,
        "points": [{"recorded_at": r["recorded_at"], "value": r["value"]} for r in rows],
    }


async def client_stats(trainer_id: int, link_id: int) -> dict:
    card = await _require_link(trainer_id, link_id)
    client_id = card["client_id"]
    sessions = await fetchrow(
        """
        SELECT
            COUNT(*) AS sessions_total,
            COUNT(*) FILTER (WHERE s.status = 'completed') AS sessions_completed,
            COALESCE(SUM(s.duration_sec) FILTER (WHERE s.status = 'completed'), 0) AS duration_sec_total,
            COALESCE(SUM(s.calories) FILTER (WHERE s.status = 'completed'), 0) AS calories_total,
            MAX(s.finished_at) FILTER (WHERE s.status = 'completed') AS last_session_at
        FROM workout_sessions s
        WHERE s.lead_client_id = $1
           OR EXISTS (
               SELECT 1 FROM workout_session_clients c
               WHERE c.session_id = s.id AND c.client_id = $1
           )
        """,
        client_id,
    )
    calendar = await fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE status IN ('scheduled', 'in_progress', 'completed')) AS planned,
            COUNT(*) FILTER (WHERE status = 'completed') AS completed,
            COUNT(*) FILTER (WHERE status = 'cancelled') AS cancelled
        FROM calendar_events
        WHERE trainer_id = $1 AND client_id = $2
        """,
        trainer_id,
        client_id,
    )
    last_m = await fetchrow(
        """
        SELECT
            (SELECT recorded_at FROM body_measurements
             WHERE client_id = $1 ORDER BY recorded_at DESC, id DESC LIMIT 1) AS recorded_at,
            (SELECT weight_kg FROM body_measurements
             WHERE client_id = $1 AND weight_kg IS NOT NULL
             ORDER BY recorded_at DESC, id DESC LIMIT 1) AS weight_kg,
            (SELECT body_fat_pct FROM body_measurements
             WHERE client_id = $1 AND body_fat_pct IS NOT NULL
             ORDER BY recorded_at DESC, id DESC LIMIT 1) AS body_fat_pct,
            (SELECT muscle_mass_kg FROM body_measurements
             WHERE client_id = $1 AND muscle_mass_kg IS NOT NULL
             ORDER BY recorded_at DESC, id DESC LIMIT 1) AS muscle_mass_kg
        """,
        client_id,
    )
    m_count = await fetchrow(
        "SELECT COUNT(*) AS total FROM body_measurements WHERE client_id = $1",
        client_id,
    )
    notes_count = await fetchrow(
        "SELECT COUNT(*) AS total FROM trainer_notes WHERE trainer_client_id = $1 AND deleted_at IS NULL",
        link_id,
    )
    days_together = max(0, (date.today() - card["created_at"].date()).days)
    return {
        "status": card["status"],
        "days_together": days_together,
        "sessions_total": int(sessions["sessions_total"]),
        "sessions_completed": int(sessions["sessions_completed"]),
        "duration_sec_total": int(sessions["duration_sec_total"] or 0),
        "calories_total": int(sessions["calories_total"] or 0),
        "last_session_at": sessions["last_session_at"],
        "calendar_planned": int(calendar["planned"]),
        "calendar_completed": int(calendar["completed"]),
        "calendar_cancelled": int(calendar["cancelled"]),
        "measurements_count": int(m_count["total"]),
        "notes_count": int(notes_count["total"]),
        "last_measurement": dict(last_m) if last_m else None,
        "strength_progress": await strength_progress(client_id),
    }


async def client_sessions(
    trainer_id: int,
    link_id: int,
    *,
    kind: str | None,
    page_size: int,
    offset: int,
) -> tuple[list[dict], int]:
    card = await _require_link(trainer_id, link_id)
    args: list = [card["client_id"]]
    where = [
        "(s.lead_client_id = $1 OR EXISTS (SELECT 1 FROM workout_session_clients c WHERE c.session_id = s.id AND c.client_id = $1))"
    ]
    if kind:
        args.append(kind)
        where.append(f"${len(args)} = ANY(s.kinds)")
    where_sql = " AND ".join(where)
    total = await fetchrow(
        f"SELECT COUNT(*) AS total FROM workout_sessions s WHERE {where_sql}",
        *args,
    )
    args.extend([page_size, offset])
    rows = await fetch(
        f"""
        SELECT s.id, s.source, s.kinds, s.status, s.started_at, s.finished_at, s.duration_sec, s.calories, s.trainer_id
        FROM workout_sessions s
        WHERE {where_sql}
        ORDER BY COALESCE(s.finished_at, s.started_at, s.created_at) DESC
        LIMIT ${len(args) - 1} OFFSET ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows], int(total["total"])


async def list_requests(trainer_id: int, status: str | None, page_size: int, offset: int) -> tuple[list[dict], int]:
    if status in (None, "", "all"):
        status = None
    elif status not in REQUEST_STATUSES:
        raise AppError("VALIDATION_ERROR", "Некорректный статус заявки", http_status=422)
    args: list = [trainer_id]
    where = ["cr.trainer_id = $1"]
    if status:
        args.append(status)
        where.append(f"cr.status = ${len(args)}")
    where_sql = " AND ".join(where)
    total = await fetchrow(
        f"SELECT COUNT(*) AS total FROM client_requests cr WHERE {where_sql}",
        *args,
    )
    args.extend([page_size, offset])
    rows = await fetch(
        f"""
        SELECT
            cr.id, cr.status, cr.created_at,
            u.id AS client_id, u.public_id, u.first_name, u.last_name,
            u.avatar_url, u.gender, u.phone, u.email
        FROM client_requests cr
        JOIN users u ON u.id = cr.client_id
        WHERE {where_sql}
        ORDER BY cr.created_at DESC
        LIMIT ${len(args) - 1} OFFSET ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows], int(total["total"])


async def _get_request(trainer_id: int, request_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT
            cr.id, cr.trainer_id, cr.client_id, cr.status, cr.created_at,
            u.public_id, u.first_name, u.last_name, u.avatar_url, u.gender, u.phone, u.email
        FROM client_requests cr
        JOIN users u ON u.id = cr.client_id
        WHERE cr.id = $1 AND cr.trainer_id = $2
        """,
        request_id,
        trainer_id,
    )
    if row is None:
        raise AppError("REQUEST_NOT_FOUND", "Заявка не найдена", http_status=404)
    return dict(row)


async def _link_client_from_request(trainer_id: int, client_id: int) -> int:
    existing = await fetchrow(
        "SELECT id, archived_at FROM trainer_clients WHERE trainer_id = $1 AND client_id = $2",
        trainer_id,
        client_id,
    )
    if existing and existing["archived_at"] is None:
        return int(existing["id"])
    await _assert_client_limit(trainer_id)
    if existing:
        await execute(
            """
            UPDATE trainer_clients
            SET archived_at = NULL, status = 'new', invited_via = 'request'
            WHERE id = $1
            """,
            existing["id"],
        )
        return int(existing["id"])
    row = await fetchrow(
        """
        INSERT INTO trainer_clients (trainer_id, client_id, invited_via)
        VALUES ($1, $2, 'request')
        RETURNING id
        """,
        trainer_id,
        client_id,
    )
    return int(row["id"])


async def accept_request(trainer_id: int, request_id: int) -> dict:
    req = await _get_request(trainer_id, request_id)
    if req["status"] != "pending":
        raise AppError("REQUEST_ALREADY_PROCESSED", "Заявка уже обработана", http_status=409)
    link_id = await _link_client_from_request(trainer_id, req["client_id"])
    await execute(
        "UPDATE client_requests SET status = 'accepted' WHERE id = $1",
        request_id,
    )
    data = await _get_request(trainer_id, request_id)
    data["trainer_client_id"] = link_id
    data["client"] = await get_client(trainer_id, link_id)
    trainer = await fetchrow("SELECT first_name, last_name FROM users WHERE id = $1", trainer_id)
    trainer_name = f"{trainer['first_name']} {trainer['last_name']}".strip() if trainer else "Тренер"
    await create_notification(
        req["client_id"],
        ntype="request_accepted",
        title="Заявка принята",
        body=f"{trainer_name} принял(а) вашу заявку",
        payload={"request_id": request_id, "trainer_id": trainer_id},
    )
    return data


async def reject_request(trainer_id: int, request_id: int) -> dict:
    req = await _get_request(trainer_id, request_id)
    if req["status"] != "pending":
        raise AppError("REQUEST_ALREADY_PROCESSED", "Заявка уже обработана", http_status=409)
    await execute(
        "UPDATE client_requests SET status = 'rejected' WHERE id = $1",
        request_id,
    )
    trainer = await fetchrow("SELECT first_name, last_name FROM users WHERE id = $1", trainer_id)
    trainer_name = f"{trainer['first_name']} {trainer['last_name']}".strip() if trainer else "Тренер"
    await create_notification(
        req["client_id"],
        ntype="request_rejected",
        title="Заявка отклонена",
        body=f"{trainer_name} отклонил(а) вашу заявку",
        payload={"request_id": request_id, "trainer_id": trainer_id},
    )
    return await _get_request(trainer_id, request_id)


async def create_request(client_id: int, trainer_id: int) -> dict:
    if client_id == trainer_id:
        raise AppError("VALIDATION_ERROR", "Нельзя отправить заявку самому себе", http_status=422)
    from app.services.users import require_phone

    await require_phone(client_id)
    trainer = await fetchrow(
        """
        SELECT u.id FROM users u
        JOIN user_roles ur ON ur.user_id = u.id AND ur.role = 'trainer'
        WHERE u.id = $1 AND u.is_blocked = FALSE AND u.is_active = TRUE
        """,
        trainer_id,
    )
    if trainer is None:
        raise AppError("TRAINER_NOT_FOUND", "Тренер не найден", http_status=404)
    linked = await fetchrow(
        """
        SELECT id FROM trainer_clients
        WHERE trainer_id = $1 AND client_id = $2 AND archived_at IS NULL
        """,
        trainer_id,
        client_id,
    )
    if linked:
        raise AppError("ALREADY_ADDED", "Вы уже являетесь клиентом этого тренера", http_status=409)
    pending = await fetchrow(
        """
        SELECT id FROM client_requests
        WHERE trainer_id = $1 AND client_id = $2 AND status = 'pending'
        """,
        trainer_id,
        client_id,
    )
    if pending:
        raise AppError("ALREADY_REQUESTED", "Заявка уже отправлена", http_status=409)
    try:
        row = await fetchrow(
            """
            INSERT INTO client_requests (trainer_id, client_id)
            VALUES ($1, $2)
            RETURNING id, trainer_id, client_id, status, created_at
            """,
            trainer_id,
            client_id,
        )
    except asyncpg.UniqueViolationError:
        raise AppError("ALREADY_REQUESTED", "Заявка уже отправлена", http_status=409) from None
    await _notify_new_request(trainer_id, client_id, row["id"])
    return dict(row)


async def list_my_requests(client_id: int, status: str | None = None) -> list[dict]:
    args: list = [client_id]
    where = ["cr.client_id = $1"]
    if status:
        args.append(status)
        where.append(f"cr.status = ${len(args)}")
    where_sql = " AND ".join(where)
    rows = await fetch(
        f"""
        SELECT
            cr.id, cr.status, cr.created_at, cr.trainer_id,
            u.first_name AS trainer_first_name,
            u.last_name AS trainer_last_name,
            u.avatar_url AS trainer_avatar_url,
            tp.specializations
        FROM client_requests cr
        JOIN users u ON u.id = cr.trainer_id
        LEFT JOIN trainer_profiles tp ON tp.user_id = u.id
        WHERE {where_sql}
        ORDER BY cr.created_at DESC
        LIMIT 50
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def _notify_new_request(trainer_id: int, client_id: int, request_id: int) -> None:
    client = await fetchrow(
        "SELECT first_name, last_name FROM users WHERE id = $1",
        client_id,
    )
    trainer = await fetchrow(
        "SELECT first_name, last_name FROM users WHERE id = $1",
        trainer_id,
    )
    name = f"{client['first_name']} {client['last_name']}".strip() if client else "Клиент"
    trainer_name = (
        f"{trainer['first_name']} {trainer['last_name']}".strip() if trainer else "Тренер"
    )
    await create_notification(
        trainer_id,
        ntype="new_client_request",
        title="Новая заявка клиента",
        body=f"{name} отправил(а) заявку",
        payload={"request_id": request_id, "client_id": client_id},
    )
    await create_notification(
        client_id,
        ntype="request_sent",
        title="Заявка отправлена",
        body=f"Ожидайте ответа от {trainer_name}",
        payload={"request_id": request_id, "trainer_id": trainer_id},
    )


async def admin_list(q: str | None, page_size: int, offset: int) -> tuple[list[dict], int]:
    args: list = []
    where = ["tc.archived_at IS NULL"]
    if q:
        args.append(f"%{q}%")
        where.append(f"(c.first_name ILIKE ${len(args)} OR t.first_name ILIKE ${len(args)})")
    where_sql = " AND ".join(where)
    total = await fetchrow(
        f"""
        SELECT COUNT(*) AS total
        FROM trainer_clients tc
        JOIN users c ON c.id = tc.client_id
        JOIN users t ON t.id = tc.trainer_id
        WHERE {where_sql}
        """,
        *args,
    )
    args.extend([page_size, offset])
    rows = await fetch(
        f"""
        SELECT tc.id, tc.status, tc.created_at,
               c.id AS client_id, c.first_name AS client_first, c.last_name AS client_last,
               t.id AS trainer_id, t.first_name AS trainer_first, t.last_name AS trainer_last
        FROM trainer_clients tc
        JOIN users c ON c.id = tc.client_id
        JOIN users t ON t.id = tc.trainer_id
        WHERE {where_sql}
        ORDER BY tc.created_at DESC
        LIMIT ${len(args) - 1} OFFSET ${len(args)}
        """,
        *args,
    )
    return [dict(r) for r in rows], int(total["total"])


async def admin_get(link_id: int) -> dict:
    row = await fetchrow(
        """
        SELECT
            tc.id, tc.status, tc.training_format, tc.goals, tc.invited_via, tc.created_at, tc.archived_at,
            c.id AS client_id, c.public_id, c.first_name AS client_first, c.last_name AS client_last,
            c.email AS client_email, c.phone AS client_phone, c.gender, c.birth_date, c.height_cm, c.is_shadow,
            t.id AS trainer_id, t.first_name AS trainer_first, t.last_name AS trainer_last, t.email AS trainer_email
        FROM trainer_clients tc
        JOIN users c ON c.id = tc.client_id
        JOIN users t ON t.id = tc.trainer_id
        WHERE tc.id = $1
        """,
        link_id,
    )
    if row is None:
        raise AppError("CLIENT_NOT_FOUND", "Клиент не найден", http_status=404)
    notes = await fetch(
        """
        SELECT id, text, created_at FROM trainer_notes
        WHERE trainer_client_id = $1 AND deleted_at IS NULL
        ORDER BY created_at DESC
        """,
        link_id,
    )
    limits = await fetch(
        "SELECT id, text, created_at FROM contraindications WHERE trainer_client_id = $1 ORDER BY id",
        link_id,
    )
    last_m = await fetchrow(
        """
        SELECT * FROM body_measurements
        WHERE client_id = $1
        ORDER BY recorded_at DESC
        LIMIT 1
        """,
        row["client_id"],
    )
    data = dict(row)
    data["notes"] = [dict(n) for n in notes]
    data["contraindications"] = [dict(x) for x in limits]
    data["last_measurement"] = dict(last_m) if last_m else None
    return data

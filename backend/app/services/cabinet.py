from datetime import date, datetime, timedelta, timezone

from app.core.exceptions import AppError
from app.db.connection import execute, fetch, fetchrow
from app.db.transactions import transaction
from app.schemas.stage import MeasurementIn, NoteIn, NotificationPrefsIn
from app.services.sessions import strength_progress
from app.services.storage import IMAGE_EXTENSIONS, save_bytes

_ATTENDANCE_PRIORITY = {
    "completed": 4,
    "present": 4,
    "attended": 4,
    "rest": 3,
    "no_show": 2,
    "missed": 2,
    "cancelled": 2,
    "absent": 2,
    "skipped": 2,
    "scheduled": 1,
    "in_progress": 1,
}


async def client_attendance_30d(client_id: int, trainer_id: int | None = None) -> list[dict]:
    """Calendar visits + completed workout sessions (solo/calendar) for the last 30 days."""
    if trainer_id is None:
        events = await fetch(
            """
            SELECT starts_at::date AS date, status
            FROM calendar_events
            WHERE client_id = $1 AND starts_at >= (CURRENT_DATE - INTERVAL '30 days')
            ORDER BY starts_at
            """,
            client_id,
        )
    else:
        events = await fetch(
            """
            SELECT starts_at::date AS date, status
            FROM calendar_events
            WHERE trainer_id = $1 AND client_id = $2
              AND starts_at >= (CURRENT_DATE - INTERVAL '30 days')
            ORDER BY starts_at
            """,
            trainer_id,
            client_id,
        )
    sessions = await fetch(
        """
        SELECT COALESCE(finished_at, started_at, created_at)::date AS date,
               'completed'::text AS status
        FROM workout_sessions
        WHERE status = 'completed'
          AND COALESCE(finished_at, started_at, created_at) >= (CURRENT_DATE - INTERVAL '30 days')
          AND (
            lead_client_id = $1
            OR EXISTS (
              SELECT 1 FROM workout_session_clients c
              WHERE c.session_id = workout_sessions.id AND c.client_id = $1
            )
          )
        ORDER BY date
        """,
        client_id,
    )
    by_day: dict[date, str] = {}
    for row in list(events) + list(sessions):
        day = row["date"]
        status = (row["status"] or "").strip()
        if day is None or not status:
            continue
        prev = by_day.get(day)
        if prev is None or _ATTENDANCE_PRIORITY.get(status, 0) >= _ATTENDANCE_PRIORITY.get(prev, 0):
            by_day[day] = status
    return [{"date": day.isoformat(), "status": status} for day, status in sorted(by_day.items())]


async def home(user_id: int) -> dict:
    profile = await fetchrow(
        "SELECT created_at, weight_goal_kg, height_cm FROM users WHERE id = $1",
        user_id,
    )
    # Sparse rows (one field per POST) — latest non-null per metric, not only last row.
    last_m = await fetchrow(
        """
        SELECT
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
        user_id,
    )
    first_m = await fetchrow(
        """
        SELECT weight_kg FROM body_measurements
        WHERE client_id = $1 AND weight_kg IS NOT NULL
        ORDER BY recorded_at ASC, id ASC LIMIT 1
        """,
        user_id,
    )
    chart = await fetch(
        """
        SELECT recorded_at::date AS date, weight_kg
        FROM body_measurements
        WHERE client_id = $1 AND weight_kg IS NOT NULL
        ORDER BY recorded_at DESC, id DESC LIMIT 90
        """,
        user_id,
    )
    # Trainer-set target overrides the user's personal goal when linked.
    link_goal = await fetchrow(
        """
        SELECT target_weight_kg FROM trainer_clients
        WHERE client_id = $1 AND archived_at IS NULL AND target_weight_kg IS NOT NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        user_id,
    )
    last_s = await fetchrow(
        """
        SELECT s.id, s.duration_sec, s.calories, s.finished_at, s.kinds,
               t.first_name AS trainer_first, t.last_name AS trainer_last,
               (
                   SELECT COUNT(*) FROM session_exercises se
                   WHERE se.session_id = s.id AND (se.client_id IS NULL OR se.client_id = $1)
               ) AS exercises_count,
               (
                   SELECT COUNT(*) FROM session_sets ss
                   JOIN session_exercises se ON se.id = ss.session_exercise_id
                   WHERE se.session_id = s.id AND (se.client_id IS NULL OR se.client_id = $1)
               ) AS sets_count
        FROM workout_sessions s
        LEFT JOIN users t ON t.id = s.trainer_id
        WHERE s.status = 'completed' AND (s.lead_client_id = $1 OR EXISTS (
            SELECT 1 FROM workout_session_clients c WHERE c.session_id = s.id AND c.client_id = $1
        ))
        ORDER BY s.finished_at DESC NULLS LAST LIMIT 1
        """,
        user_id,
    )
    top_sets = []
    if last_s:
        top_sets = [
            dict(r)
            for r in await fetch(
                """
                SELECT e.name, MAX(ss.weight_kg) AS weight_kg, MAX(ss.reps) AS reps
                FROM session_exercises se
                JOIN exercises e ON e.id = se.exercise_id
                JOIN session_sets ss ON ss.session_exercise_id = se.id
                WHERE se.session_id = $1 AND ss.weight_kg IS NOT NULL
                  AND (se.client_id IS NULL OR se.client_id = $2)
                GROUP BY e.name
                ORDER BY MAX(ss.weight_kg) DESC
                LIMIT 3
                """,
                last_s["id"],
                user_id,
            )
        ]
    attendance = await client_attendance_30d(user_id)
    streak_rows = await fetch(
        """
        SELECT DISTINCT COALESCE(finished_at, created_at)::date AS day
        FROM workout_sessions
        WHERE status = 'completed'
          AND (lead_client_id = $1 OR EXISTS (
              SELECT 1 FROM workout_session_clients c
              WHERE c.session_id = workout_sessions.id AND c.client_id = $1
          ))
        ORDER BY day DESC
        LIMIT 60
        """,
        user_id,
    )
    days_done = {r["day"] for r in streak_rows}
    streak = 0
    cursor = date.today()
    if cursor not in days_done:
        cursor = date.fromordinal(cursor.toordinal() - 1)
    while cursor in days_done:
        streak += 1
        cursor = date.fromordinal(cursor.toordinal() - 1)

    days = 0
    if profile:
        days = max(0, (date.today() - profile["created_at"].date()).days)
    user_goal = profile["weight_goal_kg"] if profile else None
    goal = (link_goal["target_weight_kg"] if link_goal else None) or user_goal
    current_w = last_m["weight_kg"] if last_m else None
    start_w = first_m["weight_kg"] if first_m else None
    progress_pct = None
    weight_delta_30d = None
    if current_w is not None and goal is not None and start_w is not None and goal != start_w:
        progress_pct = float((current_w - start_w) / (goal - start_w) * 100)
        progress_pct = max(0, min(100, round(progress_pct, 1)))
    # Delta over actual last 30 days of weight points (not "last N rows").
    if chart:
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        recent = []
        for r in reversed(chart):
            d = r["date"]
            if hasattr(d, "year"):
                at = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
            else:
                continue
            if at >= cutoff:
                recent.append(r["weight_kg"])
        if len(recent) >= 2 and recent[0] is not None and recent[-1] is not None:
            weight_delta_30d = recent[-1] - recent[0]
        elif len(recent) == 1:
            weight_delta_30d = 0.0
    # Keep chart payload to last 30 points for the overview widget.
    chart = chart[:30]
    unread = await fetchrow(
        "SELECT COUNT(*) AS total FROM notifications WHERE user_id = $1 AND is_read = FALSE",
        user_id,
    )
    notes = await list_trainer_notes(user_id)
    last_session = dict(last_s) if last_s else None
    if last_session:
        last_session["top_sets"] = top_sets
        last_session["trainer_name"] = " ".join(
            part for part in [last_session.pop("trainer_first", None), last_session.pop("trainer_last", None)] if part
        ) or None
    linked = await fetchrow(
        """
        SELECT 1 FROM trainer_clients
        WHERE client_id = $1 AND archived_at IS NULL
        LIMIT 1
        """,
        user_id,
    )
    strength = await strength_progress(user_id)
    return {
        "weight_kg": current_w,
        "body_fat_pct": last_m["body_fat_pct"] if last_m else None,
        "muscle_mass_kg": last_m["muscle_mass_kg"] if last_m else None,
        "height_cm": profile["height_cm"] if profile else None,
        "weight_goal_kg": goal,
        "progress_pct": progress_pct,
        "weight_delta_30d": weight_delta_30d,
        "streak": streak,
        "unread_count": int(unread["total"]) if unread else 0,
        "days_in_program": days,
        "weight_chart": [dict(r) for r in reversed(chart)],
        "attendance_30d": attendance,
        "last_session": last_session,
        "trainer_notes": notes[:5],
        "has_trainer": linked is not None,
        "can_train_solo": True,
        "strength_progress": strength[:8],
    }


async def measurements(user_id: int) -> list[dict]:
    rows = await fetch(
        "SELECT * FROM body_measurements WHERE client_id = $1 ORDER BY recorded_at DESC",
        user_id,
    )
    return [dict(r) for r in rows]


def _avg_side(left, right):
    if left is not None and right is not None:
        return round((float(left) + float(right)) / 2, 1)
    return left if left is not None else right


async def add_own_measurement(user_id: int, payload: MeasurementIn) -> dict:
    thigh = payload.thigh_cm or _avg_side(payload.thigh_left_cm, payload.thigh_right_cm)
    calf = payload.calf_cm or _avg_side(payload.calf_left_cm, payload.calf_right_cm)
    forearm = payload.forearm_cm or _avg_side(payload.forearm_left_cm, payload.forearm_right_cm)
    row = await fetchrow(
        """
        INSERT INTO body_measurements (
            client_id, recorded_by, weight_kg, body_fat_pct, muscle_mass_kg, water_pct,
            chest_cm, back_cm, waist_cm, hips_cm, thigh_cm, calf_cm, neck_cm, shoulders_cm,
            arm_cm, arm_left_cm, arm_right_cm, forearm_cm,
            forearm_left_cm, forearm_right_cm, thigh_left_cm, thigh_right_cm,
            calf_left_cm, calf_right_cm
        ) VALUES ($1,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23)
        RETURNING id
        """,
        user_id,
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
    return {"id": row["id"]}


async def patch_measurement(user_id: int, measurement_id: int, payload: MeasurementIn) -> dict:
    data = payload.model_dump(exclude_unset=True)
    if not data:
        raise AppError("VALIDATION_ERROR", "Нет полей для обновления", http_status=422)
    row = await fetchrow(
        "SELECT id FROM body_measurements WHERE id = $1 AND client_id = $2",
        measurement_id,
        user_id,
    )
    if row is None:
        raise AppError("MEASUREMENT_NOT_FOUND", "Замер не найден", http_status=404)
    sets = []
    args: list = [measurement_id, user_id]
    for key, value in data.items():
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
    await execute(
        f"UPDATE body_measurements SET {', '.join(sets)} WHERE id = $1 AND client_id = $2",
        *args,
    )
    updated = await fetchrow("SELECT * FROM body_measurements WHERE id = $1", measurement_id)
    return dict(updated)


async def measurements_chart(user_id: int, metric: str) -> dict:
    from app.core.constants import MEASUREMENT_METRICS

    if metric not in MEASUREMENT_METRICS:
        raise AppError("VALIDATION_ERROR", "Некорректная метрика", http_status=422)
    rows = await fetch(
        f"""
        SELECT recorded_at::date AS date, {metric} AS value
        FROM body_measurements
        WHERE client_id = $1 AND {metric} IS NOT NULL
        ORDER BY recorded_at ASC
        """,
        user_id,
    )
    return {"metric": metric, "points": [dict(r) for r in rows]}


async def list_trainer_notes(user_id: int) -> list[dict]:
    rows = await fetch(
        """
        SELECT tn.id, tn.text, tn.created_at, tc.trainer_id,
               u.first_name AS trainer_first, u.last_name AS trainer_last
        FROM trainer_notes tn
        JOIN trainer_clients tc ON tc.id = tn.trainer_client_id
        JOIN users u ON u.id = tc.trainer_id
        WHERE tc.client_id = $1 AND tn.deleted_at IS NULL
        ORDER BY tn.created_at DESC
        LIMIT 50
        """,
        user_id,
    )
    items = []
    for row in rows:
        item = dict(row)
        item["trainer_name"] = " ".join(
            part for part in [item.pop("trainer_first", None), item.pop("trainer_last", None)] if part
        )
        items.append(item)
    return items


async def unread_count(user_id: int) -> dict:
    row = await fetchrow(
        "SELECT COUNT(*) AS total FROM notifications WHERE user_id = $1 AND is_read = FALSE",
        user_id,
    )
    return {"unread_count": int(row["total"]) if row else 0}


_PROGRESS_KEYS = (
    "weight_kg",
    "body_fat_pct",
    "muscle_mass_kg",
    "water_pct",
    "chest_cm",
    "back_cm",
    "waist_cm",
    "hips_cm",
    "thigh_cm",
    "calf_cm",
    "neck_cm",
    "shoulders_cm",
    "arm_cm",
    "arm_left_cm",
    "arm_right_cm",
    "forearm_cm",
)


def _merge_measurement_snapshot(rows: list) -> tuple[dict | None, dict | None]:
    """Build current + previous from sparse single-field posts (latest / prior non-null per key)."""
    if not rows:
        return None, None
    current: dict = {"recorded_at": rows[0].get("recorded_at")}
    previous: dict = {}
    for row in rows:
        for key in _PROGRESS_KEYS:
            value = row.get(key)
            if value is None:
                continue
            if key not in current:
                current[key] = value
            elif key not in previous and value != current.get(key):
                previous[key] = value
    return current, (previous or None)


async def progress(user_id: int) -> dict:
    rows = await fetch(
        """
        SELECT * FROM body_measurements
        WHERE client_id = $1
        ORDER BY recorded_at DESC
        LIMIT 60
        """,
        user_id,
    )
    current, prev = _merge_measurement_snapshot([dict(r) for r in rows])
    photos = await fetch(
        """
        SELECT s.id, s.taken_on,
               (SELECT COUNT(*) FROM photo_progress_images i WHERE i.set_id = s.id) AS images_count
        FROM photo_progress_sets s
        WHERE s.user_id = $1
        ORDER BY s.taken_on DESC
        LIMIT 12
        """,
        user_id,
    )
    return {
        "current": current,
        "previous": prev,
        "photo_sets": [dict(p) for p in photos],
    }


async def list_notes(user_id: int, q: str | None) -> list[dict]:
    if q:
        rows = await fetch(
            """
            SELECT id, title, body, created_at, updated_at
            FROM personal_notes
            WHERE user_id = $1 AND deleted_at IS NULL
              AND (title ILIKE $2 OR body ILIKE $2)
            ORDER BY created_at DESC
            """,
            user_id,
            f"%{q}%",
        )
    else:
        rows = await fetch(
            """
            SELECT id, title, body, created_at, updated_at
            FROM personal_notes
            WHERE user_id = $1 AND deleted_at IS NULL
            ORDER BY created_at DESC
            """,
            user_id,
        )
    return [dict(r) for r in rows]


async def create_note(user_id: int, payload: NoteIn) -> dict:
    row = await fetchrow(
        """
        INSERT INTO personal_notes (user_id, title, body)
        VALUES ($1,$2,$3)
        RETURNING id, title, body, created_at, updated_at
        """,
        user_id,
        payload.title,
        payload.body,
    )
    return dict(row)


async def update_note(user_id: int, note_id: int, payload: NoteIn) -> dict:
    row = await fetchrow(
        """
        UPDATE personal_notes
        SET title = $3, body = $4, updated_at = NOW()
        WHERE id = $1 AND user_id = $2 AND deleted_at IS NULL
        RETURNING id, title, body, created_at, updated_at
        """,
        note_id,
        user_id,
        payload.title,
        payload.body,
    )
    if row is None:
        raise AppError("NOTE_NOT_FOUND", "Заметка не найдена", http_status=404)
    return dict(row)


async def delete_note(user_id: int, note_id: int) -> None:
    await execute(
        "UPDATE personal_notes SET deleted_at = NOW() WHERE id = $1 AND user_id = $2",
        note_id,
        user_id,
    )


async def notifications(user_id: int, tab: str) -> list[dict]:
    if tab == "later":
        rows = await fetch(
            """
            SELECT id, type, title, body, is_read, scheduled_at, created_at
            FROM notifications
            WHERE user_id = $1 AND scheduled_at IS NOT NULL AND scheduled_at > NOW()
            ORDER BY scheduled_at
            """,
            user_id,
        )
    else:
        rows = await fetch(
            """
            SELECT id, type, title, body, is_read, scheduled_at, created_at
            FROM notifications
            WHERE user_id = $1 AND (scheduled_at IS NULL OR scheduled_at <= NOW())
            ORDER BY created_at DESC
            """,
            user_id,
        )
    return [dict(r) for r in rows]


async def read_notification(user_id: int, note_id: int) -> None:
    await execute(
        "UPDATE notifications SET is_read = TRUE WHERE id = $1 AND user_id = $2",
        note_id,
        user_id,
    )


async def read_all(user_id: int) -> None:
    await execute("UPDATE notifications SET is_read = TRUE WHERE user_id = $1", user_id)


async def get_prefs(user_id: int) -> dict:
    await execute(
        "INSERT INTO notification_preferences (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
        user_id,
    )
    row = await fetchrow("SELECT * FROM notification_preferences WHERE user_id = $1", user_id)
    return dict(row)


async def update_prefs(user_id: int, payload: NotificationPrefsIn) -> dict:
    await get_prefs(user_id)
    await execute(
        """
        UPDATE notification_preferences
        SET push_enabled = COALESCE($2, push_enabled),
            email_enabled = COALESCE($3, email_enabled),
            workout_reminder = COALESCE($4, workout_reminder),
            new_client_request = COALESCE($5, new_client_request),
            client_report = COALESCE($6, client_report)
        WHERE user_id = $1
        """,
        user_id,
        payload.push_enabled,
        payload.email_enabled,
        payload.workout_reminder,
        payload.new_client_request,
        payload.client_report,
    )
    return await get_prefs(user_id)


async def add_photo_set(user_id: int, taken_on: date, files: list[tuple[str, bytes, str]]) -> dict:
    async with transaction() as conn:
        aset = await conn.fetchrow(
            "INSERT INTO photo_progress_sets (user_id, taken_on) VALUES ($1,$2) RETURNING id, taken_on",
            user_id,
            taken_on,
        )
        images = []
        for index, (angle, data, filename) in enumerate(files):
            url = await save_bytes(
                data,
                folder=f"progress/{user_id}",
                filename=filename,
                allowed=IMAGE_EXTENSIONS,
            )
            img = await conn.fetchrow(
                """
                INSERT INTO photo_progress_images (set_id, angle, image_url, sort_order)
                VALUES ($1,$2,$3,$4) RETURNING id, angle, image_url
                """,
                aset["id"],
                angle,
                url,
                index,
            )
            images.append(dict(img))
    return {"id": aset["id"], "taken_on": aset["taken_on"], "images": images}


async def list_photo_sets(user_id: int) -> list[dict]:
    sets = await fetch(
        "SELECT id, taken_on, created_at FROM photo_progress_sets WHERE user_id = $1 ORDER BY taken_on DESC",
        user_id,
    )
    result = []
    for s in sets:
        images = await fetch(
            "SELECT id, angle, image_url, sort_order FROM photo_progress_images WHERE set_id = $1 ORDER BY sort_order",
            s["id"],
        )
        item = dict(s)
        item["images"] = [dict(i) for i in images]
        result.append(item)
    return result

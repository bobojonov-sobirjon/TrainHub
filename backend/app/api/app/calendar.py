from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends

from app.deps.roles import require_client, require_trainer
from app.schemas.common import SuccessResponse, UserPublic
from app.schemas.stage import CalendarIn, SessionCreateIn
from app.services import calendar as cal
from app.services import sessions as sess

router = APIRouter(prefix="/trainer/calendar")
client_router = APIRouter(prefix="/client/calendar")


@client_router.get("", tags=["Client"], summary="Календарь клиента")
async def client_list_events(
    user: Annotated[UserPublic, Depends(require_client)],
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> SuccessResponse[list]:
    return SuccessResponse(data=await cal.list_client_events(user.id, date_from, date_to))


@client_router.post(
    "",
    tags=["Client"],
    summary="Назначить себе тренировку",
    description="Соло-событие без тренера (trainer_id = null). Для клиентов без коуча.",
)
async def client_create_event(
    payload: CalendarIn, user: Annotated[UserPublic, Depends(require_client)]
) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.create_client_event(user.id, payload))


@client_router.post(
    "/{event_id}/cancel",
    tags=["Client"],
    summary="Отменить свою соло-тренировку",
)
async def client_cancel_event(
    event_id: int, user: Annotated[UserPublic, Depends(require_client)]
) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.cancel_client_event(user.id, event_id))


@client_router.get("/{event_id}", tags=["Client"], summary="Карточка события клиента")
async def client_event_detail(
    event_id: int, user: Annotated[UserPublic, Depends(require_client)]
) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.get_client_event(user.id, event_id))


@router.get("", tags=["Coach - Calendar"], summary="События календаря")
async def list_events(
    user: Annotated[UserPublic, Depends(require_trainer)],
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    week: datetime | None = None,
) -> SuccessResponse[list]:
    return SuccessResponse(data=await cal.list_events(user.id, date_from, date_to, week=week))


@router.post(
    "",
    tags=["Coach - Calendar"],
    summary="Назначить тренировку",
    description="Создаёт событие. `client_id` можно не указывать — тогда это личная тренировка тренера.",
)
async def create(payload: CalendarIn, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.create_event(user.id, payload))


@router.get("/{event_id}", tags=["Coach - Calendar"], summary="Карточка события")
async def detail(event_id: int, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.get_event(user.id, event_id))


@router.patch(
    "/{event_id}",
    tags=["Coach - Calendar"],
    summary="Изменить событие",
    description="Полная модель события: даты, формат, типы, мышцы, напоминание.",
)
async def update(
    event_id: int, payload: CalendarIn, user: Annotated[UserPublic, Depends(require_trainer)]
) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.update_event(user.id, event_id, payload))


@router.post(
    "/{event_id}/cancel",
    tags=["Coach - Calendar"],
    summary="Отменить событие",
    description="Тело запроса не требуется. Статус события — cancelled.",
)
async def cancel(event_id: int, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.cancel_event(user.id, event_id))


@router.post(
    "/{event_id}/no-show",
    tags=["Coach - Calendar"],
    summary="Отметить неявку",
    description="Тело запроса не требуется. Статус события — no_show.",
)
async def no_show(event_id: int, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    return SuccessResponse(data=await cal.mark_no_show(user.id, event_id))


@router.delete(
    "/{event_id}",
    tags=["Coach - Calendar"],
    summary="Удалить событие",
    description="Тело запроса не требуется.",
)
async def delete(event_id: int, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    await cal.delete_event(user.id, event_id)
    return SuccessResponse(data={"ok": True})


@router.post(
    "/{event_id}/start-session",
    tags=["Coach - Calendar"],
    summary="Начать живую сессию",
    description="Тело запроса не требуется. Создаёт сессию из события календаря.",
)
async def start(event_id: int, user: Annotated[UserPublic, Depends(require_trainer)]) -> SuccessResponse[dict]:
    event = await cal.get_event(user.id, event_id)
    payload = SessionCreateIn(
        source="planned",
        client_ids=[event["client_id"]] if event.get("client_id") else [],
        kinds=list(event.get("kinds") or []),
        calendar_event_id=event_id,
    )
    return SuccessResponse(data=await sess.create_session(user.id, True, payload))

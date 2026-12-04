"""«Забираешь мячи?» — подтверждение обязанностей после тренировки.

Бот назначил мячи/манишки → спрашивает у игрока «Забираешь?». «✅ Да» — ок. «🙅 Не могу» или нет ответа за
config.after_confirm_minutes — обязанность сразу уходит следующему из тех, кто был на игре (и его тоже спросят).
Админам — одна строка на каждую передачу. Отказ считается как «отдал обязанность» (1-й раз за 30 дней — без минуса).
"""

from datetime import timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot import keyboards, notifier, texts
from bot.config import config
from bot.models import Assignment, AssignmentStatus, DutyPhase, Game, GameStatus
from bot.services import games as svc


def markup(a: Assignment) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, забираю", callback_data=f"ac:{a.id}:y"),
        InlineKeyboardButton(text="🙅 Не могу", callback_data=f"ac:{a.id}:n"),
    ]])


async def ask(bot: Bot, session: AsyncSession, game: Game, a: Assignment, note: str = "") -> None:
    """Спросить «Забираешь?». Не дошло (нет Telegram / заблокировал бота) — не ждём ответа."""
    minutes = int(config.after_confirm_minutes)
    text = (f"🏁 <b>После тренировки ({texts.game_header(game)}) — на тебе:</b>\n{note}"
            f"{a.duty.emoji} {texts.h(a.duty.action)}\n\n"
            f"<b>Забираешь?</b> Ответь до {(config.now() + timedelta(minutes=minutes)):%H:%M} — "
            f"иначе бот передаст следующему.")
    if a.user.is_manual:
        return
    if await notifier.send_dm(bot, a.user, text, keyboards.with_app_button(markup(a), game.id)):
        a.confirm_asked_at = config.now()
        await session.flush()


async def _new_assignment(session: AsyncSession, game: Game, duty_id: int) -> Assignment | None:
    return await session.scalar(select(Assignment).where(
        Assignment.game_id == game.id, Assignment.duty_id == duty_id, Assignment.status == AssignmentStatus.ACTIVE))


async def _declined_ids(session: AsyncSession, game: Game, duty_id: int) -> set[int]:
    """Кто уже отказался от этой обязанности на этой игре — второй раз его не назначаем."""
    return set((await session.scalars(select(Assignment.user_id).where(
        Assignment.game_id == game.id, Assignment.duty_id == duty_id, Assignment.status == AssignmentStatus.REPLACED,
        Assignment.confirm_asked_at.is_not(None)))).all())


async def confirm(session: AsyncSession, a: Assignment) -> None:
    a.confirmed = True
    await session.flush()


async def decline(bot: Bot, session: AsyncSession, a: Assignment, timeout: bool = False) -> str:
    """Отказался или молчит — передать следующему. Возвращает текст для отказавшегося."""
    from bot import discipline  # noqa: PLC0415

    game = await session.get(Game, a.game_id)
    old, duty = a.user, a.duty
    exclude = await _declined_ids(session, game, duty.id)
    r = await svc.reassign(session, game, a, exclude_user_ids=exclude)
    note = await discipline.record_transfer(bot, session, game, old, duty, r.new_user, "dropped")
    why = "не ответил за {} мин".format(int(config.after_confirm_minutes)) if timeout else "не может"
    if r.new_user is not None:
        new = await _new_assignment(session, game, duty.id)
        await ask(bot, session, game, new, note=f"{texts.h(old.name)} {why} — передаю тебе.\n")
        await notifier.notify_admins(bot, f"🔁 {duty.emoji} {duty.name}: {texts.h(old.name)} {why} → {texts.h(r.new_user.name)}")
    else:
        await notifier.notify_admins(bot, f"⚠️ {duty.emoji} {duty.name}: {texts.h(old.name)} {why}, а передать некому — "
                                          f"решите сами ({texts.game_header(game)})")
    await notifier.refresh_game(bot, session, game)
    head = (f"⏰ Ты не ответил за {int(config.after_confirm_minutes)} мин" if timeout else "Ок") + \
           f" — {duty.emoji} {duty.name.lower()} " + (f"забирает {r.new_user.name}." if r.new_user else "передать некому, админы в курсе.")
    return head + (f"\n{note}" if note else "")


async def expire(bot: Bot, session: AsyncSession, game: Game, now) -> None:
    """Кто не ответил за отведённое время — передать следующему."""
    if game.status != GameStatus.DISTRIBUTED:
        return
    limit = now - timedelta(minutes=config.after_confirm_minutes)
    rows = (await session.scalars(select(Assignment).where(
        Assignment.game_id == game.id, Assignment.status == AssignmentStatus.ACTIVE,
        Assignment.confirmed.is_(None), Assignment.confirm_asked_at.is_not(None),
        Assignment.confirm_asked_at <= limit))).unique().all()
    for a in rows:
        if a.duty.phase != DutyPhase.AFTER:
            continue
        user = a.user
        text = await decline(bot, session, a, timeout=True)
        await notifier.send_dm(bot, user, text)

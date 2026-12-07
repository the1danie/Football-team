"""«Забираешь мячи?» — подтверждение обязанностей после тренировки.

Бот назначил мячи/манишки → спрашивает у игрока «Забираешь?». «✅ Да» — ок.
«🙅 Не могу» — обязанность снимается с него, а админам приходит ОДНО сообщение с кнопками «кому отдать»
(или «🎲 Пусть бот выберет»). Бот сам по цепочке никого не гоняет.
Молчит config.after_confirm_minutes — админам одно напоминание с теми же кнопками (и «Оставить ему»), без минуса.
«Не могу» считается как «отдал обязанность» (1-й раз за 30 дней — без минуса).
"""

from datetime import timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot import keyboards, notifier, texts
from bot.config import config
from bot.models import Assignment, AssignmentStatus, Duty, DutyPhase, DutyTransfer, Game, GameStatus, User
from bot.services import games as svc
from bot.services.distribution import pick

KEEP = -1  # «Оставить ему»
AUTO = 0  # «Пусть бот выберет»


def markup(a: Assignment) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, забираю", callback_data=f"ac:{a.id}:y"),
        InlineKeyboardButton(text="🙅 Не могу", callback_data=f"ac:{a.id}:n"),
    ]])


async def ask(bot: Bot, session: AsyncSession, game: Game, a: Assignment, note: str = "") -> None:
    """Спросить «Забираешь?». Не дошло (нет Telegram / заблокировал бота) — не ждём ответа."""
    text = (f"🏁 <b>После тренировки ({texts.game_header(game)}) — на тебе:</b>\n{note}"
            f"{a.duty.emoji} {texts.h(a.duty.action)}\n\n"
            "<b>Забираешь?</b> Не можешь — нажми «Не могу», админ выберет другого.")
    if a.user.is_manual:
        return
    if await notifier.send_dm(bot, a.user, text, keyboards.with_app_button(markup(a), game.id)):
        a.confirm_asked_at = config.now()
        await session.flush()


async def _refused_ids(session: AsyncSession, game: Game) -> set[int]:
    """Кто на этой игре уже отказался от обязанности «после» — ему больше ничего не предлагаем."""
    return set((await session.scalars(select(DutyTransfer.user_id).where(
        DutyTransfer.game_id == game.id, DutyTransfer.kind == "dropped"))).all())


async def candidates(session: AsyncSession, game: Game, duty: Duty) -> list[User]:
    """Кому можно отдать: был на игре, не отказывался, ещё без обязанности «после», для мячей — с машиной."""
    exclude = await _refused_ids(session, game)
    exclude |= {a.user_id for a in await svc.active_assignments(session, game.id) if a.duty.phase == DutyPhase.AFTER}
    out = []
    for c in await svc.build_candidates(session, game, exclude_user_ids=exclude):
        if duty.requires_car and not c.has_car:
            continue
        u = await session.get(User, c.user_id)
        if not u.is_staff:
            out.append(u)
    return sorted(out, key=lambda u: u.name.lower())


async def picker(session: AsyncSession, game: Game, duty: Duty, keep: bool = False) -> InlineKeyboardMarkup:
    rows, row = [], []
    for u in await candidates(session, game, duty):
        row.append(InlineKeyboardButton(text=u.name, callback_data=f"ap:{game.id}:{duty.id}:{u.id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🎲 Пусть бот выберет", callback_data=f"ap:{game.id}:{duty.id}:{AUTO}")])
    if keep:
        rows.append([InlineKeyboardButton(text="👌 Оставить ему", callback_data=f"ap:{game.id}:{duty.id}:{KEEP}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def confirm(session: AsyncSession, a: Assignment) -> None:
    a.confirmed = True
    await session.flush()


async def decline(bot: Bot, session: AsyncSession, a: Assignment) -> str:
    """«Не могу»: снять с него и спросить админов, кому отдать. Возвращает текст для отказавшегося."""
    from bot import discipline  # noqa: PLC0415

    game = await session.get(Game, a.game_id)
    old, duty = a.user, a.duty
    await svc.set_assignment(session, game, duty, None)
    note = await discipline.record_transfer(bot, session, game, old, duty, None, "dropped")
    await notifier.notify_admins(
        bot, f"🙅 {duty.emoji} <b>{duty.name}</b>: {texts.h(old.name)} не может забрать ({texts.game_header(game)}).\n"
             "Кому отдать?", await picker(session, game, duty))
    await notifier.refresh_game(bot, session, game)
    return f"Ок, {duty.emoji} {duty.name.lower()} снял с тебя — админ выберет, кто заберёт." + (f"\n{note}" if note else "")


async def assign(bot: Bot, session: AsyncSession, game: Game, duty: Duty, choice: int) -> str:
    """Админ нажал кнопку под «Кому отдать?». Возвращает текст для его сообщения."""
    current = next((a for a in await svc.active_assignments(session, game.id) if a.duty_id == duty.id), None)
    if choice == KEEP:
        if current is not None:
            current.confirmed, current.confirm_asked_at = None, None  # больше не напоминаем (и не «✅» — он не подтвердил)
            await session.flush()
        return f"👌 {duty.emoji} {duty.name} — оставили {texts.h(current.user.name) if current else 'как есть'}."
    if choice == AUTO:
        ok = {u.id for u in await candidates(session, game, duty)}
        pool = [c for c in await svc.build_candidates(session, game) if c.user_id in ok]
        chosen = pick(svc._spec(duty), pool, await svc._current_load(session, game.id))
        if chosen is None:
            return f"⚠️ {duty.emoji} {duty.name}: отдать некому — назначь в приложении или напиши в чат."
        user = await session.get(User, chosen.user_id)
    else:
        user = await session.get(User, choice)
        if user is None:
            return "Игрок не найден."
    if current is not None and current.user_id == user.id:
        return f"{duty.emoji} {duty.name} и так у {texts.h(user.name)}."
    if current is not None and current.confirmed is not False:  # его уже назначил другой админ
        return f"{duty.emoji} {duty.name} уже у {texts.h(current.user.name)}."
    prev = current.user if current else None
    _, new = await svc.set_assignment(session, game, duty, user)
    await session.refresh(new, ["user", "duty"])
    why = f"{texts.h(prev.name)} не ответил" if prev else "предыдущий не может"
    await ask(bot, session, game, new, note=f"Админ передал тебе ({why}).\n")
    if prev is not None and not prev.is_manual:
        await notifier.send_dm(bot, prev, f"{duty.emoji} {duty.name}: ты не ответил — админ отдал {texts.h(user.name)}.")
    await notifier.refresh_game(bot, session, game)
    return f"✅ {duty.emoji} {duty.name} → {texts.h(user.name)} (ему пришло «Забираешь?»)."


async def expire(bot: Bot, session: AsyncSession, game: Game, now) -> None:
    """Молчит дольше config.after_confirm_minutes — одно напоминание админам с кнопками. Сам бот никого не меняет."""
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
        a.confirmed = False  # «не ответил» — напомнили админам один раз
        await session.flush()
        await notifier.notify_admins(
            bot, f"⏳ {a.duty.emoji} <b>{a.duty.name}</b>: {texts.h(a.user.name)} не ответил «Забираешь?» "
                 f"({texts.game_header(game)}). Оставить ему или отдать другому?",
            await picker(session, game, a.duty, keep=True))

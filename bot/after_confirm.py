"""«Забираешь мячи?» — подтверждение обязанностей после тренировки.

Бот назначил мячи/манишки → спрашивает у игрока «Забираешь?». «✅ Да» — ок.
«🙅 Не могу» — обязанность снимается с него, а админам приходит ОДНО сообщение с кнопками «кому отдать»
(или «🎲 Пусть бот выберет»). Бот сам по цепочке никого не гоняет и по таймеру ничего не меняет:
пока игрок не нажал «Не могу», обязанность на нём (в приложении ⏳).
«Не могу» считается как «отдал обязанность» (1-й раз за 30 дней — без минуса).
«🚗 Сегодня без машины» (только для мячей) — админ подтверждает: да → мячи снимаются без минуса и админ выбирает,
кому отдать (а этому игроку на эту игру машинные обязанности больше не назначаются); нет → мячи остаются на нём.
"""

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot import keyboards, notifier, texts
from bot.config import config
from bot.models import Assignment, Duty, DutyPhase, DutyTransfer, Game, GameParticipant, Rsvp, User
from bot.services import games as svc
from bot.services.distribution import pick

AUTO = 0  # «Пусть бот выберет»


def markup(a: Assignment, car_button: bool = True) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(text="✅ Да, забираю", callback_data=f"ac:{a.id}:y"),
        InlineKeyboardButton(text="🙅 Не могу", callback_data=f"ac:{a.id}:n"),
    ]]
    if car_button and a.duty.requires_car:
        rows.append([InlineKeyboardButton(text="🚗 Сегодня без машины", callback_data=f"ac:{a.id}:c")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def ask(bot: Bot, session: AsyncSession, game: Game, a: Assignment, note: str = "",
              car_button: bool = True) -> None:
    """Спросить «Забираешь?». Не дошло (нет Telegram / заблокировал бота) — не ждём ответа."""
    text = (f"🏁 <b>После тренировки ({texts.game_header(game)}) — на тебе:</b>\n{note}"
            f"{a.duty.emoji} {texts.h(a.duty.action)}\n\n"
            "<b>Забираешь?</b> Не можешь — нажми «Не могу», админ выберет другого.")
    if a.user.is_manual:
        return
    if await notifier.send_dm(bot, a.user, text, keyboards.with_app_button(markup(a, car_button), game.id)):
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


async def picker(session: AsyncSession, game: Game, duty: Duty) -> InlineKeyboardMarkup:
    rows, row = [], []
    for u in await candidates(session, game, duty):
        row.append(InlineKeyboardButton(text=u.name, callback_data=f"ap:{game.id}:{duty.id}:{u.id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🎲 Пусть бот выберет", callback_data=f"ap:{game.id}:{duty.id}:{AUTO}")])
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
    if current is not None:  # уже назначил другой админ
        return f"{duty.emoji} {duty.name} уже у {texts.h(current.user.name)}."
    _, new = await svc.set_assignment(session, game, duty, user)
    await session.refresh(new, ["user", "duty"])
    await ask(bot, session, game, new, note="Админ передал тебе (предыдущий не может забрать).\n")
    await notifier.refresh_game(bot, session, game)
    return f"✅ {duty.emoji} {duty.name} → {texts.h(user.name)} (ему пришло «Забираешь?»)."



async def _participant(session: AsyncSession, a: Assignment):
    p = await session.get(GameParticipant, (a.game_id, a.user_id))
    if p is None:
        p = GameParticipant(game_id=a.game_id, user_id=a.user_id, status=Rsvp.YES)
        session.add(p)
    return p


async def no_car_request(bot: Bot, session: AsyncSession, a: Assignment) -> str:
    """Игрок: «🚗 Сегодня без машины» — админам на подтверждение. Пока не подтвердили, мячи на нём."""
    game, duty = await session.get(Game, a.game_id), a.duty
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, без машины", callback_data=f"anc:{a.id}:y"),
        InlineKeyboardButton(text="❌ Машина есть", callback_data=f"anc:{a.id}:n"),
    ]])
    await notifier.notify_admins(
        bot, f"🚗 {texts.h(a.user.name)} говорит, что сегодня без машины — {duty.emoji} {duty.name.lower()} "
             f"не довезёт ({texts.game_header(game)}). Подтверждаешь?", kb)
    return (f"🚗 Отправил админам. Подтвердят — {duty.emoji} {duty.name.lower()} отдадут другому, без минуса. "
            "Пока не подтвердили, они на тебе.")


async def no_car_resolve(bot: Bot, session: AsyncSession, a: Assignment, yes: bool) -> tuple[str, InlineKeyboardMarkup | None]:
    """Админ ответил на «без машины». Возвращает текст и кнопки для его сообщения."""
    game, duty, user = await session.get(Game, a.game_id), a.duty, a.user
    if yes:
        (await _participant(session, a)).no_car = True
        await svc.set_assignment(session, game, duty, None)  # без минуса — это не отказ
        await notifier.send_dm(bot, user, f"✅ Админ подтвердил: сегодня без машины — {duty.emoji} {duty.name.lower()} "
                                          "отдадут другому, без минуса.")
        await notifier.refresh_game(bot, session, game)
        return (f"🚗 {texts.h(user.name)} сегодня без машины — {duty.emoji} {duty.name.lower()} сняты без минуса.\n"
                "Кому отдать?"), await picker(session, game, duty)
    await ask(bot, session, game, a, note="❌ Админ говорит, что машина у тебя есть.\n", car_button=False)
    return f"❌ {texts.h(user.name)}: машина есть — {duty.emoji} {duty.name.lower()} остаются на нём.", None

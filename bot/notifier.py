"""Отправка и обновление сообщений в Telegram."""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession, async_object_session

from bot import keyboards, texts
from bot.config import config
from bot.models import Game, GameStatus, Rsvp, User
from bot.services import games as svc

log = logging.getLogger(__name__)

GROUP_CHAT_KEY = "group_chat_id"


async def group_chat_id(session: AsyncSession) -> int | None:
    value = await svc.get_setting(session, GROUP_CHAT_KEY)
    if value:
        return int(value)
    return config.group_chat_id


async def send_dm(bot: Bot, user: User, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> bool:
    """Личное сообщение в Telegram и уведомление на сайт (если человек включил их в браузере).

    False — не дошло никуда: не писал боту / заблокировал, и уведомления на сайте не включены.
    """
    delivered = False
    session = async_object_session(user)
    ids = [user.telegram_id] if user.telegram_id > 0 else []  # < 0 — добавлен вручную, Telegram ещё не привязан
    if session is not None:  # второй Telegram игрока — тоже получает
        from bot.services import games as svc  # noqa: PLC0415

        ids = await svc.telegram_ids(session, user)
    for chat_id in ids:
        try:
            await bot.send_message(chat_id, text, reply_markup=reply_markup)
            delivered = True
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            log.info("DM to %s failed: %s", chat_id, e)
    if session is not None:
        from bot import webpush  # noqa: PLC0415

        try:
            delivered = await webpush.send_to_user(session, user, text) or delivered
        except Exception:  # noqa: BLE001 — уведомление на сайт не должно ломать основное действие
            log.exception("web push failed")
    return delivered


async def send_raw(bot: Bot, chat_id: int, text: str, reply_markup=None) -> bool:
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
        return True
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        log.info("Send to %s failed: %s", chat_id, e)
        return False


async def notify_admins(bot: Bot, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    for admin_id in config.all_admin_ids:
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup)
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            log.info("Admin DM to %s failed: %s", admin_id, e)


async def _edit(bot: Bot, chat_id: int, message_id: int, text: str, markup) -> None:
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            log.warning("Edit %s/%s failed: %s", chat_id, message_id, e)


async def publish_game(bot: Bot, session: AsyncSession, game: Game, chat_id: int) -> None:
    by_status = await svc.participants_by_status(session, game.id)
    msg = await bot.send_message(chat_id, texts.announce_text(game, by_status), reply_markup=keyboards.rsvp(game))
    game.chat_id = chat_id
    game.announce_message_id = msg.message_id
    await session.flush()


async def refresh_game(bot: Bot, session: AsyncSession, game: Game) -> None:
    """Обновить сообщение со сбором участников и сообщение с обязанностями."""
    if game.chat_id is None:
        return
    by_status = await svc.participants_by_status(session, game.id)
    if game.announce_message_id:
        await _edit(
            bot, game.chat_id, game.announce_message_id,
            texts.announce_text(game, by_status), keyboards.rsvp(game),
        )

    if game.status == GameStatus.OPEN:
        return
    if game.status == GameStatus.CANCELLED:
        assignments, unassigned = [], []
    else:
        assignments = await svc.active_assignments(session, game.id)
        unassigned = await svc.unassigned_duties(session, game)
    from datetime import timedelta

    pending = await svc.pending_after_duties(session, game)
    text = texts.summary_text(
        game, len(by_status[Rsvp.YES]), assignments, unassigned,
        pending, game.starts_at + timedelta(minutes=config.after_duties_minutes),
    )
    me = await bot.me()
    markup = keyboards.swap_link(game, me.username)
    if game.summary_message_id:
        await _edit(bot, game.chat_id, game.summary_message_id, text, markup)
    elif game.status == GameStatus.DISTRIBUTED:
        msg = await bot.send_message(game.chat_id, text, reply_markup=markup)
        game.summary_message_id = msg.message_id
        await session.flush()


async def announce_reassignments(bot: Bot, game: Game, reassigned: list[svc.Reassignment]) -> None:
    for r in reassigned:
        await send_dm(
            bot, r.old_user,
            f"🔁 {r.duty.emoji} {texts.h(r.duty.name)} ({texts.game_header(game)}) с тебя снята — "
            + (f"теперь отвечает {texts.h(r.new_user.name)}." if r.new_user else "передадим другому игроку."),
        )
        if r.new_user is not None:
            await send_dm(
                bot, r.new_user,
                f"{r.old_user.name} не сможет прийти, поэтому тебе назначена обязанность:\n"
                f"{r.duty.emoji} {texts.h(r.duty.action)}\n\n{texts.game_header(game)}",
            )
        else:
            await notify_admins(
                bot,
                f"⚠️ {texts.game_header(game)}\n{texts.h(r.old_user.name)} отказался, "
                f"а замену для «{r.duty.title}» найти не удалось. Назначьте вручную.",
            )
    session = async_object_session(game)
    if session is not None and reassigned:
        await duties_changed(bot, session, game, [(r.duty, r.old_user, r.new_user) for r in reassigned])


async def duties_changed(bot: Bot, session: AsyncSession, game: Game, changes, draft_to_admins: bool = True) -> str | None:
    """Обязанность перешла к другому: обновить группу и подготовить текст замены для WhatsApp.

    changes — [(duty, прежний, новый)]. Возвращает текст для WhatsApp (если команда в WhatsApp).
    draft_to_admins — прислать этот текст админам в бот (когда меняли не они сами в приложении).
    """
    changes = [(d, o, n) for d, o, n in changes if (o.id if o else None) != (n.id if n else None)]
    if not changes or game.status not in (GameStatus.DISTRIBUTED,):
        return None
    assignments = await svc.active_assignments(session, game.id)
    unassigned = await svc.unassigned_duties(session, game)
    if game.chat_id:
        lines = [f"🔁 <b>Замена в обязанностях</b> — {texts.game_header(game)}"]
        lines += [f"{d.emoji} {texts.h(d.name)}: теперь {texts.mention(n) if n else 'не назначено'}"
                  + (f" (вместо {texts.h(o.name)})" if o else "") for d, o, n in changes]
        await send_raw(bot, game.chat_id, "\n".join(lines))
        return None
    from bot import whatsapp  # noqa: PLC0415

    text = whatsapp.duty_change(game, changes, assignments, unassigned)
    if draft_to_admins:
        await whatsapp.send_draft(bot, text)
    return text


async def announce_new_assignments(bot: Bot, game: Game, assignments) -> None:
    for a in assignments:
        await send_dm(
            bot, a.user,
            f"Тебе назначена обязанность на {texts.game_header(game)}:\n{a.duty.emoji} {texts.h(a.duty.action)}",
        )

"""Кнопки «✅ Да, забираю» / «🙅 Не могу» под обязанностью после тренировки и «Кому отдать?» у админов."""

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from bot import after_confirm, texts
from bot.config import config
from bot.models import Assignment, AssignmentStatus, Duty, Game
from bot.services import games as svc

router = Router()


@router.callback_query(F.data.regexp(r"^ac:\d+:[ync]$"))
async def on_confirm(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    _, aid, answer = cb.data.split(":")
    a = await session.get(Assignment, int(aid))
    me = await svc.get_user_by_tg(session, cb.from_user.id)
    if a is None or me is None or a.user_id != me.id:
        await cb.answer("Это не твоя обязанность.", show_alert=True)
        return
    if a.status != AssignmentStatus.ACTIVE:
        await cb.answer()
        await cb.message.edit_text("Эта обязанность уже у другого игрока.")
        return
    if answer == "y":
        await after_confirm.confirm(session, a)
        await cb.answer("Спасибо!")
        await cb.message.edit_text(f"✅ {a.duty.emoji} {texts.h(a.duty.name)} — забираешь. Спасибо! Не забудь привезти на следующую 🙏")
        return
    if answer == "c":
        await cb.answer()
        await cb.message.edit_text(await after_confirm.no_car_request(bot, session, a))
        return
    text = await after_confirm.decline(bot, session, a)
    await cb.answer()
    await cb.message.edit_text(text)


@router.callback_query(F.data.regexp(r"^anc:\d+:[yn]$"))
async def on_no_car(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    if not config.is_admin(cb.from_user.id):
        await cb.answer("Только для админов.", show_alert=True)
        return
    _, aid, answer = cb.data.split(":")
    a = await session.get(Assignment, int(aid))
    if a is None or a.status != AssignmentStatus.ACTIVE:
        await cb.answer()
        await cb.message.edit_text("Уже решено — эта обязанность теперь у другого.")
        return
    if a.user.telegram_id == cb.from_user.id and not config.is_owner(cb.from_user.id):
        await cb.answer("Про себя подтвердить не можешь — пусть подтвердит другой админ.", show_alert=True)
        return
    text, kb = await after_confirm.no_car_resolve(bot, session, a, answer == "y")
    await cb.answer()
    await cb.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^ap:\d+:\d+:-?\d+$"))
async def on_pick(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    if not config.is_admin(cb.from_user.id):
        await cb.answer("Только для админов.", show_alert=True)
        return
    _, gid, did, uid = cb.data.split(":")
    game, duty = await session.get(Game, int(gid)), await session.get(Duty, int(did))
    if game is None or duty is None:
        await cb.answer("Игра не найдена.", show_alert=True)
        return
    text = await after_confirm.assign(bot, session, game, duty, int(uid))
    await cb.answer()
    await cb.message.edit_text(text)

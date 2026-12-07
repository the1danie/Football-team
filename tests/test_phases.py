"""Обязанности «до» (вода) и «после» тренировки (мячи, манишки — с ними и стирка)."""

from datetime import timedelta

import pytest
from sqlalchemy import select, text

from bot import webhook
from bot.config import config
from bot.db import init_db, make_engine, make_sessionmaker
from bot.models import Duty, DutyPhase, Game, GameStatus, Rsvp
from bot.scheduler import tick
from bot.services import games as svc
from tests.conftest import db_url, make_user
from tests.test_miniapp import ADMIN, api, team  # noqa: F401
from tests.test_webhook import fake  # noqa: F401

pytestmark = pytest.mark.real_phases


async def test_default_phases(session):
    duties = {d.code: d for d in await svc.active_duties(session)}
    assert duties["water"].phase == "before"
    assert {duties[c].phase for c in ("balls", "bibs")} == {"after"}
    assert "на следующую" in duties["balls"].action
    assert "постирать" in duties["bibs"].action
    assert "laundry" not in duties  # стирка — часть «Манишек», отдельно выключена


async def test_before_then_after(session, rng):
    driver = await make_user(session, "Водитель", has_car=True)
    others = [await make_user(session, n) for n in ("А", "Б", "В")]
    absent = await make_user(session, "Не пришёл", has_car=True)
    game = await make_game_now(session)
    for u in [driver, *others]:
        await svc.set_rsvp(session, game, u, "yes")
    await svc.set_rsvp(session, game, absent, "no")

    before = await svc.distribute_game(session, game, rng)
    assert [a.duty.code for a in before.assignments] == ["water"]
    assert game.status == GameStatus.DISTRIBUTED and not game.after_duties_done
    assert await svc.unassigned_duties(session, game) == []  # «после» ещё не наступило
    assert {d.code for d in await svc.pending_after_duties(session, game)} == {"balls", "bibs"}
    water_holder = before.assignments[0].user_id

    after = await svc.distribute_game(session, game, rng, phase="after")
    codes = {a.duty.code: a.user_id for a in after.assignments}
    assert set(codes) == {"balls", "bibs"} and game.after_duties_done
    assert codes["balls"] == driver.id  # мячи — на машине
    assert absent.id not in codes.values()  # только среди тех, кто был
    assert water_holder not in codes.values()  # у кого вода — тому не надо (людей хватает)
    assert len(await svc.active_assignments(session, game.id)) == 3  # «до» не сбросилось
    assert await svc.pending_after_duties(session, game) == []


async def make_game_now(session):
    return await svc.create_game(session, "training", config.now() + timedelta(hours=1), None, None)


async def test_scheduler_after_training(fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "admin_ids", [1])
    sm, _ = await webhook._ensure_ready()
    async with sm() as s:
        users = [await make_user(s, n, has_car=(n == "Даниял")) for n in ("Даниял", "Арман", "Тимур", "Руслан")]
        game = await svc.create_game(s, "training", config.now() + timedelta(days=1), "Жас Оркен", None)
        for u in users:
            await svc.set_rsvp(s, game, u, "yes")
        game.created_at -= timedelta(days=2)
        game.starts_at = config.now() + timedelta(hours=4)  # сбор закрыт
        await s.commit()
        gid = game.id

    fake.reset()
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
        assert {a.duty.code for a in await svc.active_assignments(s, gid)} == {"water"}
    draft = next(m.text for m in fake.sent(1) if m.parse_mode is None and "*Обязанности*" in m.text)
    assert "Вода —" in draft and "После тренировки (около" in draft and "Мячи" in draft

    # тренировка началась 1,5 часа назад
    async with sm() as s:
        (await s.get(Game, gid)).starts_at = config.now() - timedelta(minutes=61)  # прошёл час
        await s.commit()
    fake.reset()
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
        codes = {a.duty.code for a in await svc.active_assignments(s, gid)}
        assert codes == {"water", "balls", "bibs"}
    assert any("После тренировки" in m.text and "на тебе" in m.text for m in fake.sent())
    assert any("*После тренировки" in m.text and m.parse_mode is None for m in fake.sent(1))

    fake.reset()
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
    assert not any("После тренировки" in m.text for m in fake.sent())  # не повторяем


async def test_existing_db_gets_phases_once(tmp_path):
    url = await db_url(tmp_path, "phases.db")
    engine = make_engine(url)
    await init_db(engine)
    async with engine.begin() as conn:  # «старая» база: всё «до», старые формулировки, нет флага
        await conn.execute(text("UPDATE duties SET phase = 'before', action = 'привезти мячи' WHERE code = 'balls'"))
        await conn.execute(text("DELETE FROM settings WHERE key = 'duty_phases_v1'"))
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        balls = await s.scalar(select(Duty).where(Duty.code == "balls"))
        assert balls.phase == "after" and "на следующую" in balls.action
        balls.phase = "before"  # админ решил по-своему
        await s.commit()
    await init_db(engine)  # повторный старт не перезатирает
    async with sm() as s:
        assert (await s.scalar(select(Duty).where(Duty.code == "balls"))).phase == "before"
    await engine.dispose()


async def test_miniapp_duty_settings(team):  # noqa: F811
    _, res = await api(ADMIN, "duties")
    water = next(d for d in res["duties"] if d["name"] == "Вода")
    assert water["phase"] == "before"
    _, res = await api(ADMIN, "duty_update", id=water["id"], phase="after", requires_car=True)
    water = next(d for d in res["duties"] if d["name"] == "Вода")
    assert water["phase"] == "after" and water["requires_car"] is True
    _, st = await api(ADMIN, "state")
    assert st["state"]["after_minutes"] == 60
    status, _ = await api({"id": 55, "first_name": "Игрок"}, "duties")
    assert status == 403


def test_gather_time(monkeypatch):
    from datetime import datetime

    from bot import texts, whatsapp

    game = Game(kind="training", starts_at=datetime(2026, 10, 5, 23, 0), location="Жас Оркен", status="open")
    now = datetime(2026, 10, 5, 12, 0)
    assert texts.gather_time(game) == "22:30"
    assert "23:00 (сбор в 22:30)" in "\n".join(texts.game_lines(game))  # опрос и напоминания в личку
    assert "Сегодня тренировка в 23:00, сбор в 22:30." in texts.personal_reminder(game, now, [])
    assert "Сбор в 22:30" in whatsapp.clean(whatsapp.announce(game, now, now, "https://t.me/x"))
    assert "*Сегодня тренировка в 23:00, сбор в 22:30*" in whatsapp.clean(whatsapp.reminder(game, now, []))
    monkeypatch.setattr(config, "gather_minutes", 0)
    assert texts.gather_time(game) is None and "сбор" not in texts.personal_reminder(game, now, [])


async def test_gather_time_in_app(team):  # noqa: F811
    tomorrow = config.now() + timedelta(days=1)
    _, res = await api(ADMIN, "create_game", date=tomorrow.date().isoformat(), minutes=23 * 60, kind="training")
    assert res["state"]["games"][0]["gather_time"] == "22:30"


async def test_laundry_merged_into_bibs_on_existing_db(tmp_path, monkeypatch):
    from bot import db
    from bot.models import Assignment, AssignmentStatus

    url = await db_url(tmp_path, "merge.db")
    engine = make_engine(url)
    # «старая» база: стирка — отдельная активная обязанность, без флага объединения
    monkeypatch.setattr(db, "MERGE_LAUNDRY_INTO_BIBS", False)
    monkeypatch.setattr(db, "DEFAULT_DUTIES", [d[:7] + (True,) for d in db.DEFAULT_DUTIES])
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        users = [await make_user(s, n) for n in ("А", "Б", "В")]
        duties = {d.code: d for d in await svc.active_duties(s)}
        old = await svc.create_game(s, "training", config.now() - timedelta(days=7), None, None)
        old.status = "finished"
        s.add(Assignment(game_id=old.id, user=users[0], duty=duties["laundry"]))
        s.add(Assignment(game_id=old.id, user=users[1], duty=duties["bibs"]))
        cur = await svc.create_game(s, "training", config.now() + timedelta(days=1), None, None)
        cur.status = "distributed"
        s.add(Assignment(game_id=cur.id, user=users[2], duty=duties["laundry"]))
        await s.execute(text("DELETE FROM settings WHERE key = 'merge_laundry_v1'"))
        await s.commit()
        old_id, cur_id = old.id, cur.id

    monkeypatch.setattr(db, "MERGE_LAUNDRY_INTO_BIBS", True)
    await init_db(engine)
    async with sm() as s:
        laundry = await s.scalar(select(Duty).where(Duty.code == "laundry"))
        bibs = await s.scalar(select(Duty).where(Duty.code == "bibs"))
        assert laundry.is_active is False and "постирать" in bibs.action
        old_codes = sorted(a.duty.code for a in await svc.active_assignments(s, old_id))
        assert old_codes == ["bibs", "bibs"]  # история: стирал — значит, «Манишки»
        cur_rows = (await s.scalars(select(Assignment).where(Assignment.game_id == cur_id))).all()
        assert [a.status for a in cur_rows] == [AssignmentStatus.CANCELLED]  # на текущей — без двоих на манишки
        stats = dict((d.code, n) for d, n in await svc.player_stats(s, users[0].id))
        assert stats.get("bibs") == 1 and "laundry" not in stats
        laundry.is_active = True  # админ включил обратно
        await s.commit()
    await init_db(engine)  # повторно не трогаем
    async with sm() as s:
        assert (await s.scalar(select(Duty).where(Duty.code == "laundry"))).is_active is True
    await engine.dispose()


def test_whatsapp_texts_have_no_emoji():
    """WhatsApp по ссылке показывает эмодзи как «�» — в текстах для него только слова."""
    from datetime import datetime
    from urllib.parse import unquote

    from bot import whatsapp
    from bot.models import Assignment, User

    game = Game(kind="training", starts_at=datetime(2026, 10, 5, 23, 0), location="Жас Оркен", status="open",
                min_players=5)
    now = datetime(2026, 10, 5, 12, 0)
    u = User(name="Даниял Абуов", telegram_id=1)
    duty = Duty(emoji="🧴", name="Аптечка", action="принести аптечку", phase="before", requires_car=False)
    texts_ = [
        whatsapp.announce(game, now, now, "https://t.me/x?start=game_1"),
        whatsapp.status(game, {"yes": [u], "maybe": [], "no": []}, "https://t.me/x"),
        whatsapp.nudge(game, [u], now, now, "https://t.me/x", 2),
        whatsapp.duties(game, 3, [Assignment(user=u, duty=duty)], [duty], "https://t.me/x"),
        whatsapp.reminder(game, now, [Assignment(user=u, duty=duty)]),
        whatsapp.after_duties(game, [Assignment(user=u, duty=duty)], []),
        "⚽ ✅ 🤔 ❌ 📍 🕢 ⏰ 🙈 🏁 ⚠️ ✏️ 🔄 👕",
    ]
    for t in texts_:
        cleaned = whatsapp.clean(t)
        assert not whatsapp._EMOJI.search(cleaned), cleaned
        assert not whatsapp._EMOJI.search(unquote(whatsapp.share_url(t).split("text=")[1]))
    assert whatsapp.clean(texts_[0]).startswith("*Тренировка — 5 октября (пн), 23:00*\nСбор в 22:30\nМесто: Жас Оркен")
    assert "Буду (1): Даниял Абуов" in whatsapp.clean(texts_[1])
    assert "Аптечка — Даниял Абуов" in whatsapp.clean(texts_[3])


@pytest.mark.real_phases
async def test_recalculate_reshuffles_all_phases(session):
    """«Пересчитать»: заново и вода, и мячи с манишками — каждому по возможности другая обязанность."""
    import random

    users = []
    for i in range(6):
        u = await svc.get_or_create_user(session, 100 + i, f"P{i}", None)
        u.profile_completed, u.status, u.has_car = True, "approved", True
        users.append(u)
    game = await svc.create_game(session, "training", config.now() + timedelta(hours=1), None, None)
    for u in users:
        await svc.set_rsvp(session, game, u, Rsvp.YES)
    rng = random.Random(1)
    await svc.distribute_game(session, game, rng)
    await svc.distribute_game(session, game, rng, phase=DutyPhase.AFTER)
    before = {a.duty_id: a.user_id for a in await svc.active_assignments(session, game.id)}
    assert len(before) >= 3

    for phase in (DutyPhase.BEFORE, DutyPhase.AFTER):
        await svc.distribute_game(session, game, rng, phase=phase, reshuffle=True)
    after = {a.duty_id: a.user_id for a in await svc.active_assignments(session, game.id)}
    assert after.keys() == before.keys()
    assert all(after[d] != before[d] for d in before), (before, after)


def test_recalc_keeps_minus_holder_first():
    """«Пересчитать»: у кого минус — тот и остаётся с обязанностью (отрабатывает минус)."""
    import random

    from bot.services.distribution import Candidate, DutySpec, distribute

    balls = DutySpec(id=1, requires_car=True)
    nurik = Candidate(user_id=1, has_car=True, penalty_bonus=10)
    rus = Candidate(user_id=2, has_car=True)
    mapping, _ = distribute([balls], [nurik, rus], random.Random(1), avoid={1: 1})
    assert mapping == {1: 1}
    mapping, _ = distribute([balls], [Candidate(user_id=1, has_car=True), rus], random.Random(1), avoid={1: 1})
    assert mapping == {1: 2}  # без минусов — пересчёт отдаёт другому


async def test_recalc_goes_down_the_list_not_back(session):  # noqa: F811
    """🔁 одной обязанности и «Пересчитать»: не возвращать к тому, у кого уже была, пока есть кому ещё."""
    import random as _r

    from bot.models import Duty
    from tests.conftest import make_user

    users = [await make_user(session, n, has_car=True) for n in ("А", "Б", "В", "Г")]
    game = await svc.create_game(session, "training", config.now() + timedelta(days=1), None, None)
    for u in users:
        await svc.set_rsvp(session, game, u, "yes")
    await svc.distribute_game(session, game, rng=_r.Random(1))
    water = (await session.scalars(select(Duty).where(Duty.code == "water"))).one()

    def holder():
        return next(a.user_id for a in assignments if a.duty_id == water.id)

    assignments = await svc.active_assignments(session, game.id)
    seen = [holder()]
    for i in range(3):  # 🔁 вода три раза — каждый раз новый человек
        _, new = await svc.redo_duty(session, game, water, rng=_r.Random(i))
        seen.append(new.id)
    assert len(set(seen)) == 4, seen
    _, new = await svc.redo_duty(session, game, water, rng=_r.Random(9))  # все были — по кругу, но не тот же
    assert new.id != seen[-1]

    # «Пересчитать» всё: вода уходит тому, у кого её ещё не было (если есть кому)
    game2 = await svc.create_game(session, "training", config.now() + timedelta(days=2), None, None)
    for u in users:
        await svc.set_rsvp(session, game2, u, "yes")
    await svc.distribute_game(session, game2, rng=_r.Random(2))
    got = []
    for i in range(2):
        assignments = await svc.active_assignments(session, game2.id)
        got.append(holder())
        await svc.distribute_game(session, game2, rng=_r.Random(10 + i), reshuffle=True)
    assignments = await svc.active_assignments(session, game2.id)
    got.append(holder())
    assert len(set(got)) == 3, got  # А → Б → В, а не А → Б → А


async def _after_game(sm, names=("Даниял", "Арман", "Тимур", "Руслан")):
    """Тренировка прошла час назад, обязанности «после» распределятся следующим тиком. Машины у всех (мячи — на машине)."""
    async with sm() as s:
        users = [await make_user(s, n, has_car=True) for n in names]
        game = await svc.create_game(s, "training", config.now() + timedelta(days=1), "Жас Оркен", None)
        for u in users:
            await svc.set_rsvp(s, game, u, "yes")
        game.created_at -= timedelta(days=2)
        game.starts_at = config.now() + timedelta(hours=4)  # сбор закрыт — вода распределится
        await s.commit()
        gid, tg = game.id, {u.id: u.telegram_id for u in users}
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        (await s.get(Game, gid)).starts_at = config.now() - timedelta(minutes=61)
        await s.commit()
    return gid, tg


async def _balls(s, gid):
    from bot.models import Assignment, AssignmentStatus

    return await s.scalar(select(Assignment).join(Duty).where(
        Assignment.game_id == gid, Duty.code == "balls", Assignment.status == AssignmentStatus.ACTIVE))


async def test_after_duty_confirm_decline_and_timeout(fake, monkeypatch):  # noqa: F811
    from bot import after_confirm

    monkeypatch.setattr(config, "admin_ids", [1])
    sm, _ = await webhook._ensure_ready()
    gid, tg = await _after_game(sm)
    fake.reset()
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
        a = await _balls(s, gid)
        first, first_tg = a.user_id, tg[a.user_id]
        assert a.confirm_asked_at is not None and a.confirmed is None
    ask = [m for m in fake.sent(first_tg) if "Забираешь?" in (m.text or "")]
    assert ask and f"ac:{a.id}:y" in [b.callback_data for row in ask[0].reply_markup.inline_keyboard for b in row]

    def buttons(m):
        return [b.callback_data for row in m.reply_markup.inline_keyboard for b in row]

    # «Не могу» → снимается, бот сам НЕ передаёт; админам одно сообщение «Кому отдать?» с кнопками
    fake.reset()
    async with sm() as s:
        text = await after_confirm.decline(webhook.make_bot(), s, await _balls(s, gid))
        await s.commit()
        assert await _balls(s, gid) is None
    assert "админ выберет" in text
    msg = [m for m in fake.sent(1) if "Кому отдать?" in (m.text or "")]
    assert len(msg) == 1
    picks = [c for c in buttons(msg[0]) if c.startswith("ap:")]
    assert all(not c.endswith(f":{first}") for c in picks)  # отказавшегося в списке нет
    pid = int(next(c for c in picks if not c.endswith(":0")).split(":")[-1])

    # админ выбрал → тому «Забираешь?»
    fake.reset()
    async with sm() as s:
        game = await s.get(Game, gid)
        b = await _balls(s, gid) or None
        duty = (await s.scalars(select(Duty).where(Duty.code == "balls"))).one()
        res = await after_confirm.assign(webhook.make_bot(), s, game, duty, pid)
        await s.commit()
        b = await _balls(s, gid)
        assert b.user_id == pid and b.confirm_asked_at is not None
    assert "✅" in res
    assert any("Забираешь?" in (m.text or "") and "Админ передал" in m.text for m in fake.sent(tg[pid]))

    # молчит сколько угодно — бот ничего не меняет и не пишет админам (только «Не могу»)
    async with sm() as s:
        (await _balls(s, gid)).confirm_asked_at = config.now() - timedelta(hours=5)
        await s.commit()
    fake.reset()
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
        assert (await _balls(s, gid)).user_id == pid
    assert not [m for m in fake.sent(1) if "Забираешь" in (m.text or "") or "Кому отдать" in (m.text or "")]

    # админ сам меняет в приложении → новому тоже «Забираешь?»
    from bot import operations
    async with sm() as s:
        game = await s.get(Game, gid)
        duty = (await s.scalars(select(Duty).where(Duty.code == "balls"))).one()
        await operations.assign_duty(webhook.make_bot(), s, game, duty, await s.get(svc.User, first))
        await s.commit()
    assert any("Забираешь?" in (m.text or "") for m in fake.sent(first_tg))
    async with sm() as s:
        game = await s.get(Game, gid)
        await svc.set_assignment(s, game, (await s.scalars(select(Duty).where(Duty.code == "balls"))).one(), None)
        await s.commit()

    # «Пусть бот выберет»
    async with sm() as s:
        game = await s.get(Game, gid)
        duty = (await s.scalars(select(Duty).where(Duty.code == "balls"))).one()
        await after_confirm.assign(webhook.make_bot(), s, game, duty, after_confirm.AUTO)
        await s.commit()
        assert (await _balls(s, gid)).user_id != first  # отказавшемуся — нет


async def test_after_duty_nobody_left(fake, monkeypatch):  # noqa: F811
    from bot import after_confirm

    monkeypatch.setattr(config, "admin_ids", [1])
    sm, _ = await webhook._ensure_ready()
    gid, _ = await _after_game(sm, names=("Даниял", "Арман"))
    async with sm() as s:
        await tick(webhook.make_bot(), s)
        await s.commit()
    text = ""
    for _ in range(3):  # отказываются все по очереди (кому достанется — случайно)
        async with sm() as s:
            await after_confirm.decline(webhook.make_bot(), s, await _balls(s, gid))
            await s.commit()
        async with sm() as s:
            game = await s.get(Game, gid)
            duty = (await s.scalars(select(Duty).where(Duty.code == "balls"))).one()
            text = await after_confirm.assign(webhook.make_bot(), s, game, duty, after_confirm.AUTO)
            await s.commit()
        if "некому" in text:
            break
    assert "некому" in text

from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class GameStatus:
    OPEN = "open"  # идёт сбор участников
    DISTRIBUTED = "distributed"  # обязанности распределены
    FINISHED = "finished"
    CANCELLED = "cancelled"
    DELETED = "deleted"  # удалена админом из архива (тестовая): нигде не показывается и не считается
    PLANNED = "planned"  # создана заранее, опрос ещё не ушёл (выложится в publish_at) — игроки не видят

    ACTIVE = (OPEN, DISTRIBUTED)
    NOT_PLAYED = (CANCELLED, DELETED)


class Rsvp:
    YES = "yes"
    NO = "no"
    MAYBE = "maybe"

    ALL = (YES, NO, MAYBE)


class AssignmentStatus:
    ACTIVE = "active"
    REPLACED = "replaced"  # обязанность передана другому (игрок отказался / админ поменял)
    CANCELLED = "cancelled"  # распределение пересчитано или игра отменена
    FAILED = "failed"  # не выполнил (отметил админ): не засчитывается, минус


class DutyPhase:
    BEFORE = "before"  # распределяется при закрытии сбора (вода)
    AFTER = "after"  # после тренировки, среди тех, кто был (мячи, манишки)


class SwapStatus:
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"


class UserStatus:
    PENDING = "pending"  # ждёт подтверждения админом
    APPROVED = "approved"  # в команде
    BLOCKED = "blocked"  # отклонён / удалён админом


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(64))
    has_car: Mapped[bool] = mapped_column(Boolean, default=False)
    profile_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    # В составе команды: получает опросы, за молчание получает минусы.
    # Админ может временно исключить (травма, уехал).
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # Новые игроки ждут подтверждения админом. server_default — для тех, кто был в базе
    # до появления подтверждений: они остаются в команде.
    status: Mapped[str] = mapped_column(
        String(16), default=UserStatus.PENDING, server_default=UserStatus.APPROVED, index=True
    )
    # Машину выставил админ — игрок сам изменить не может.
    car_locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Права админа, выданные главным админом в боте (главные — в ADMIN_IDS).
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Штаб команды (тренер, директор…): не играет — не отмечается, без опросов, минусов и обязанностей,
    # но видит, кто идёт. None — обычный игрок.
    staff_title: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Версия личных веб-ссылок: увеличение делает все выданные ссылки недействительными.
    web_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Вход на сайт по имени и PIN (выдаёт админ): хэш PIN, неудачные попытки, блокировка.
    pin_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pin_fails: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pin_locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Аватар: версия фото (0 — нет фото; растёт при замене — для ссылки и кэша) и номер на футболке.
    photo_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    jersey_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Внешний вид футболиста: JSON {"build", "skin", "boots", "celebration"} (см. bot/photos.py STYLE_OPTIONS).
    avatar_style: Mapped[str | None] = mapped_column(String(255), nullable=True)

    @property
    def is_approved(self) -> bool:
        return self.status == UserStatus.APPROVED

    @property
    def is_staff(self) -> bool:
        return bool(self.staff_title)

    @property
    def is_manual(self) -> bool:
        """Добавлен админом вручную, ещё не зашёл в бота (telegram_id < 0 — заглушка)."""
        return self.telegram_id < 0


class Game(Base):
    __tablename__ = "games"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="game")  # game / training
    # Своё время сбора (минут до начала; 0 — не показывать). None — по умолчанию: игра за час, тренировка за 30 мин.
    gather_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Своё время закрытия опроса (местное). None — как обычно (в момент автораспределения).
    rsvp_deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Отложенная публикация: когда бот разошлёт опрос (игра до этого в статусе PLANNED).
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Счёт после игры (вносит админ): наши голы : голы соперника. None — ещё не внесли.
    score_us: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_them: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_asked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Против кого игра (только для «Игры»; у тренировки — нет).
    opponent: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # Локальное время команды (см. config.timezone).
    starts_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Ссылка на место в 2ГИС (или другой карте); нет — строится поиск по названию.
    location_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=GameStatus.OPEN, index=True)

    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    announce_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    summary_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    personal_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    group_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Напоминание тем, кто не отметился, и начисление минусов.
    rsvp_nudge_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 🎒 В день игры утром — «не забудь мячи/манишки» тому, у кого они.
    gear_reminded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    gear_eve_reminded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # 🎒 вечером накануне
    penalties_applied: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Сбор закрыт: «Не знаю» и молчащие переведены в «Не буду».
    auto_declined: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Обязанности «после тренировки» уже распределены.
    after_duties_done: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Админам отправлен список «кто пришёл».
    attendance_asked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Повторяющаяся тренировка: из какого расписания создана.
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Для какого слота расписания создана (не меняется при переносе — чтобы не создать дубль).
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Минимум «Буду» к закрытию сбора, иначе игра отменяется (None/0 — без минимума).
    min_players: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Минимум не набран к закрытию сбора: None — не спрашивали, "asked" — ждём решения админа,
    # "keep" — админ решил проводить. min_recheck_at — когда спросить снова («Подождать»).
    min_decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    min_recheck_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


WEEKDAYS_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
EVERY_WEEKDAY = [
    "каждый понедельник", "каждый вторник", "каждую среду", "каждый четверг",
    "каждую пятницу", "каждую субботу", "каждое воскресенье",
]


class Schedule(Base):
    """Повторяющаяся игра/тренировка: каждую неделю в этот день и время."""

    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="training")
    weekday: Mapped[int] = mapped_column(Integer)  # 0 — понедельник
    minutes: Mapped[int] = mapped_column(Integer)  # время начала в минутах от полуночи (до 1440)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    location_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    min_players: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # За сколько дней до начала создать игру и разослать опрос.
    open_days_before: Mapped[int] = mapped_column(Integer, default=2)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def time_label(self) -> str:
        return f"{self.minutes // 60:02d}:{self.minutes % 60:02d}"


class GameParticipant(Base):
    __tablename__ = "game_participants"

    game_id: Mapped[int] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(8))
    # Отметка админа после начала: True — пришёл, False — не пришёл, None — не отмечали.
    attended: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Поставлено ботом при закрытии сбора: "silent" — молчал, "maybe" — был «Не знаю». Сам ответил — None.
    auto_from: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Отвечал «Не буду» / «Не знаю», а админ отметил «пришёл»: первым получает обязанность «после»,
    # со 2-го раза за 30 дней — минус (как с передачей обязанности).
    came_unannounced: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Опоздание (отмечает админ): на сколько минут от начала; форс-мажор — без минуса.
    late_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    late_excused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Игрок заранее нажал «Опаздываю»: примерно на сколько минут и почему (видят админы).
    late_notice_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    late_notice_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # Обычно с машиной, но на эту игру приехал без неё (подтвердил админ) — мячи ему не назначаются.
    no_car: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(lazy="joined")


class Duty(Base):
    __tablename__ = "duties"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    emoji: Mapped[str] = mapped_column(String(16), default="📌")
    name: Mapped[str] = mapped_column(String(64))
    # Формулировка для напоминания: «привезти мячи».
    action: Mapped[str] = mapped_column(String(128))
    requires_car: Mapped[bool] = mapped_column(Boolean, default=False)
    phase: Mapped[str] = mapped_column(String(8), default=DutyPhase.BEFORE, server_default=DutyPhase.BEFORE)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=100)

    @property
    def title(self) -> str:
        return f"{self.emoji} {self.name}"


class Assignment(Base):
    __tablename__ = "assignments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    duty_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default=AssignmentStatus.ACTIVE)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # «После тренировки»: бот спросил «Забираешь?» (местное время) и ответ (True — забрал, None — ждём).
    confirm_asked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    user: Mapped[User] = relationship(lazy="joined")
    duty: Mapped[Duty] = relationship(lazy="joined")


class SwapRequest(Base):
    __tablename__ = "swap_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"))
    from_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    to_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    from_assignment_id: Mapped[int] = mapped_column(ForeignKey("assignments.id", ondelete="CASCADE"))
    # None — у получателя нет обязанности, это просьба забрать обязанность себе.
    to_assignment_id: Mapped[int | None] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default=SwapStatus.PENDING)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PenaltyReason:
    NO_RESPONSE = "no_response"  # не ответил на опрос
    NO_SHOW = "no_show"  # сказал «Буду», но не пришёл
    NOT_DONE = "not_done"  # не выполнил обязанность
    GAVE_AWAY = "gave_away"  # слишком часто отдаёт обязанность другим
    CAME_UNANNOUNCED = "came_unannounced"  # нажал «Не буду», а сам пришёл (не первый раз)
    LATE = "late"  # опоздал на 10+ минут от начала: −1

    LABELS = {
        NO_RESPONSE: "не ответил на опрос", NO_SHOW: "сказал «Буду», но не пришёл",
        NOT_DONE: "не выполнил обязанность", GAVE_AWAY: "отдал обязанность другому",
        CAME_UNANNOUNCED: "нажал «Не буду», а сам пришёл", LATE: "опоздал",
    }


class PenaltyStatus:
    OPEN = "open"  # действует
    REDEEMED = "redeemed"  # отработан обязанностью
    CANCELLED = "cancelled"  # снят администратором
    BURPEES = "burpees"  # закрыт бёрпи — не считается нигде, даже в рейтинге


class Penalty(Base):
    """Минус за то, что игрок не ответил на опрос до закрытия сбора."""

    __tablename__ = "penalties"
    __table_args__ = (UniqueConstraint("user_id", "game_id", "reason"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    game_id: Mapped[int | None] = mapped_column(ForeignKey("games.id", ondelete="SET NULL"), nullable=True)
    points: Mapped[int] = mapped_column(Integer, default=1)
    reason: Mapped[str] = mapped_column(String(32), default="no_response")
    status: Mapped[str] = mapped_column(String(16), default=PenaltyStatus.OPEN, index=True)
    # Игра, на которой минус отработан обязанностью.
    redeemed_game_id: Mapped[int | None] = mapped_column(
        ForeignKey("games.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Когда закрыт бёрпи (одна отметка «сделал бёрпи» — одно время у всех её минусов).
    burpees_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    game: Mapped["Game | None"] = relationship(foreign_keys=[game_id], lazy="joined")


class UserPhoto(Base):
    """Фото игрока для аватара (квадрат 400×400, JPEG). Отдаётся по подписанной ссылке."""

    __tablename__ = "user_photos"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255))


class FsmRecord(Base):
    """Состояние пошаговых диалогов (создание игры, ввод имени) — переживает перезапуски."""

    __tablename__ = "fsm_states"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class AuditLog(Base):
    """Журнал действий админов: кто, когда, что сделал (видит главный админ)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_name: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(String(500))
    game_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PushSubscription(Base):
    """Подписка браузера на уведомления (Web Push) — для тех, кто пользуется сайтом без Telegram."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(String(1000), unique=True)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DutyTransfer(Base):
    """Игрок отдал свою обязанность другому (обмен в одну сторону или «Не буду» после распределения)."""

    __tablename__ = "duty_transfers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    game_id: Mapped[int | None] = mapped_column(ForeignKey("games.id", ondelete="SET NULL"), nullable=True)
    duty_id: Mapped[int | None] = mapped_column(ForeignKey("duties.id", ondelete="SET NULL"), nullable=True)
    to_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="swap")  # swap | dropped
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class GameStat(Base):
    """Голы и голевые пасы игрока в игре (отмечает сам или админ)."""

    __tablename__ = "game_stats"
    __table_args__ = (UniqueConstraint("game_id", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    goals: Mapped[int] = mapped_column(Integer, default=0)
    assists: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserTelegram(Base):
    """Дополнительный Telegram игрока (второй телефон, новый аккаунт после потери старого).

    Основной — User.telegram_id; бот узнаёт игрока с любого привязанного и пишет на все.
    """

    __tablename__ = "user_telegrams"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GearHandover(Base):
    """Мячи/манишки с прошлой игры: держатель не придёт — передал другому (to_user_id) или договорится сам (None)."""

    __tablename__ = "gear_handovers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.id", ondelete="CASCADE"), index=True)
    duty_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"))
    from_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    to_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

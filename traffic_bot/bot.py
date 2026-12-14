"""Telegram handlers for private administrator and recipient chats."""

import asyncio
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from functools import partial

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, MessageHandler, TypeHandler, filters

from experiments.traffic_canvas.coverage import Bounds
from traffic_parser.city import CITY_CENTER, CITY_NAME, CITY_SLUG
from traffic_parser.city_boundary import CityBoundary

from .delivery import Delivery, engineering_replay_available, run_engineering_replay, send_notification
from .map_pause import incident_id, pause_notice, recovery_prompt
from .map_recovery import auto_recovery_at
from .panel import (
    RECIPIENT_GROUPS, SYSTEM_VIEWS, add_recipient_view, confirm_add_view, history_view, recipient_view,
    recipients_view, source_can_read, source_is_ready, system_view,
)
from .storage import TelegramStore
from .ui import back, keyboard, recipient_view as subscription_view, short_text


LOG = logging.getLogger(__name__)
DENIED = "Доступ только для администратора."
LEGACY_DIAGNOSTIC_ACTIONS = {"tools", "demo", "demo_confirm", "test", "replay"}
TEST_NOTIFICATION = {
    "origin": "delivery_test",
    "location": {"address": f"Контрольная точка · {CITY_NAME}",
                 "coordinates": {"latitude": CITY_CENTER[0], "longitude": CITY_CENTER[1]}},
}
STALE = "Эта кнопка устарела. Откройте актуальную карточку подписчика."
PROTECTED = "Владелец управляет ботом. Его нельзя удалить или отключить."


@dataclass(frozen=True)
class PendingAction:
    """Only one short-lived prompt in the owner's private chat can be confirmed."""
    action: str
    chat_id: int | None = None
    revision: str | None = None
    origin: tuple[str, int] | None = None
    token: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    expires: float = field(default_factory=lambda: time.monotonic() + 300)


def telegram_id(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 16:
        raise ValueError("Ожидается положительный Telegram ID.")
    identifier = int(value)
    if not 0 < identifier < 2**52:
        raise ValueError("Ожидается положительный Telegram ID.")
    return identifier


def private_user_id(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == ChatType.PRIVATE and chat.id == user.id:
        return user.id
    return None


async def show_id(update, context):
    if (user_id := private_user_id(update)) is not None:
        await context.bot.send_message(user_id, f"Ваш Telegram ID · {user_id}")


async def show(bot, chat_id, text, markup=None, *, query=None, message_id=None):
    options = {"chat_id": chat_id, "text": text, "reply_markup": markup, "parse_mode": ParseMode.HTML,
               "link_preview_options": LinkPreviewOptions(is_disabled=True)}
    if query is not None and query.message is not None:
        message_id = query.message.message_id
    if message_id is not None:
        try:
            await bot.edit_message_text(message_id=message_id, **options)
            return message_id
        except BadRequest as error:
            reason = str(error).casefold()
            if "message is not modified" in reason:
                return message_id
            if not any(value in reason for value in ("message to edit not found", "message can't be edited",
                                                     "there is no text in the message to edit")):
                raise
    message = await bot.send_message(**options)
    return message.message_id


def page_args(args, groups, default):
    if not args:
        return default, 0
    if (len(args) == 2 and args[0] in groups and len(args[1]) <= 7
            and args[1].isascii() and args[1].isdecimal()):
        return args[0], int(args[1])
    raise ValueError("Неверная страница.")


class TelegramHandlers:
    def __init__(self, admin_id: int, store: TelegramStore, live_bounds: Bounds | None = None, *,
                 live_enabled=True, owner_only=False, publications_enabled=False, attach_map_preview=False,
                 require_complete_live_alerts=False, live_boundary: CityBoundary | None = None):
        self.admin_id = admin_id
        self.store = store
        self.owner_only = owner_only
        self.pending_action: PendingAction | None = None
        self.delivery = Delivery(store, live_bounds, live_enabled=live_enabled,
                                 recipient_id=admin_id if owner_only else None, publications_enabled=publications_enabled,
                                 attach_map_preview=attach_map_preview,
                                 require_complete_live_alerts=require_complete_live_alerts, live_boundary=live_boundary)
        self.live_configured = live_enabled and live_bounds is not None
        self.monitor_phase = "off"
        self.request_map_resume = None
        self.retry_owner_menu = None
        self.latest_cycle = {}

    @property
    def mode(self):
        if self.live_configured and self.monitor_phase in ("starting", "running"):
            return "LIVE"
        return "OFFLINE"

    def subscription_screen(self, status):
        phase, cycle = self.monitor_phase, self.latest_cycle
        degraded = (phase == "running" and cycle.get("status") == "degraded"
                    and cycle.get("frame_available") is True and cycle.get("application_ready") is True)
        available = self.live_configured and (source_can_read(phase, cycle) or degraded)
        starting = self.live_configured and phase == "starting"
        empty = available and cycle.get("status") == "empty" and source_is_ready(phase, cycle)
        return subscription_view(status, available, self.store.sending_enabled(), monitor_starting=starting,
                                 no_active_marks=empty)

    async def show_subscription(self, bot, chat_id, status, *, new_message=False, legacy_message_id=None):
        current = self.store.subscription_message_id(chat_id)
        target = None if new_message else current or legacy_message_id
        message_id = await show(bot, chat_id, *self.subscription_screen(status),
                                message_id=target)
        if message_id != current:
            self.store.set_subscription_message_id(chat_id, message_id)
        return message_id

    def set_monitor_status(self, phase, cycle=None):
        self.monitor_phase = phase
        if phase == "starting":
            self.latest_cycle = {}
        elif cycle is not None:
            last_full = self.latest_cycle.get("city_last_full_at")
            if cycle.get("full_overview") and cycle.get("data_freshness") == "confirmed":
                last_full = cycle.get("observed_at")
            self.latest_cycle = dict(cycle, city_last_full_at=last_full)

    def register(self, application):
        if self.owner_only:
            application.add_handler(TypeHandler(Update, self.require_owner), group=-1)
        application.add_handler(CommandHandler("start", self.start, filters=filters.UpdateType.MESSAGE))
        application.add_handler(CommandHandler("id", show_id, filters=filters.UpdateType.MESSAGE))
        for action in ("admin", "status", "add", "disable", "remove", "demo", "replay", "test", "retry", "pause", "resume"):
            handler = partial(self.command, action)
            application.add_handler(CommandHandler(action, handler, filters=filters.UpdateType.MESSAGE))
        application.add_handler(CallbackQueryHandler(self.callback, pattern=r"\A(?:admin|user):"))
        application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE
                                               & filters.User(self.admin_id) & filters.TEXT & ~filters.COMMAND,
                                               self.recipient_input))

    async def require_owner(self, update, _context):
        if private_user_id(update) != self.admin_id:
            raise ApplicationHandlerStop

    async def recover_pending(self, application):
        sent, failed = await self.delivery.send(application.bot)
        LOG.info("telegram_queue_recovered sent=%s failed=%s", sent, failed)

    async def start(self, update, context):
        user_id = private_user_id(update)
        if user_id is None:
            return
        bot = context.bot
        if user_id == self.admin_id:
            self.pending_action = None
            await show(bot, user_id, *self.view("home"))
            if self.live_configured and CITY_SLUG == "novorossiysk":
                async with self.delivery.lock:
                    queued = self.store.requeue_owner_chat(user_id)
                if queued and self.delivery.wake_retry_queue is not None:
                    self.delivery.wake_retry_queue()
                    LOG.info("telegram_owner_chat_ready queued=%d", queued)
            if self.retry_owner_menu is not None:
                await self.retry_owner_menu(context.application)
            return
        name = short_text(" ".join(update.effective_user.full_name.split()), 100) or None
        record = self.store.register_start(user_id, name)
        if record.status == "pending" and not record.request_notified_at:
            try:
                request_id = await show(bot, self.admin_id, *recipient_view(record, request=True))
            except TelegramError as error:
                LOG.warning("subscription_request_notice_failed error=%s", type(error).__name__)
            else:
                self.store.mark_request_notified(user_id)
                LOG.info("telegram_subscription_request_sent message_id=%d", request_id)
        message_id = await self.show_subscription(bot, user_id, record.status, new_message=True)
        LOG.info("telegram_subscription_start_answered status=%s message_id=%d", record.status, message_id)

    async def command(self, action, update, context):
        user_id = private_user_id(update)
        if user_id != self.admin_id:
            if user_id is not None:
                await context.bot.send_message(user_id, DENIED)
            return
        if action == "disable":
            action = "remove"
        respond = partial(show, context.bot, self.admin_id)
        await self.admin_action("home" if action == "admin" else action, context.bot, context.args, respond,
                                command=True)

    async def callback(self, update, context):
        query = update.callback_query
        user_id = private_user_id(update)
        section, _, payload = query.data.partition(":")
        if user_id is None or (section == "admin" and user_id != self.admin_id):
            await query.answer(DENIED, show_alert=True)
            return
        await query.answer()
        respond = partial(show, context.bot, user_id, query=query)
        if section == "admin":
            action, *args = payload.split(":")
            if action not in ("map_help", "map_confirm") and query.message is not None:
                # The owner may turn a pause message into an interactive
                # panel. Don't overwrite a menu they are now using.
                active_notice = self.store.monitor_notice(user_id)
                if active_notice and active_notice[0] == query.message.message_id:
                    self.store.clear_monitor_notice(user_id, active_notice[0])
            await self.admin_action(action, context.bot, args, respond)
        elif payload in ("home", "status", "about"):
            record = self.store.recipient(user_id)
            if record is None:
                return
            message = query.message
            markup = getattr(message, "reply_markup", None)
            sender = getattr(message, "from_user", None)
            if (markup is not None and sender is not None and sender.id == context.bot.id
                    and any(button.callback_data == query.data
                            for row in markup.inline_keyboard for button in row)):
                await self.show_subscription(context.bot, user_id, record.status,
                                             legacy_message_id=message.message_id)

    def view(self, name, *, note=None):
        return system_view(name, self.store, self.mode, self.monitor_phase, self.latest_cycle, note=note,
                           owner_id=self.admin_id, owner_only=self.owner_only,
                           can_resume_map=self.request_map_resume is not None, delivery=self.delivery)

    def recipients_screen(self, group, page, *, note=None):
        return recipients_view(self.store, group, page, owner_id=self.admin_id, owner_only=self.owner_only, note=note)

    async def admin_action(self, action, bot, args, respond, *, command=False):
        pending, self.pending_action = self.pending_action, None
        if action in LEGACY_DIAGNOSTIC_ACTIONS:
            action = "diagnostics"
        if action in SYSTEM_VIEWS and not args:
            screen = await asyncio.to_thread(self.view, action) if action == "diagnostics" else self.view(action)
            await respond(*screen)
        elif action in ("map_help", "map_confirm") and not command:
            record = self.store.live_restriction()
            if record and auto_recovery_at(record) is not None:
                # Buttons sent by earlier versions cannot start a second scan.
                await respond(*pause_notice(record))
                return
            if record and self.request_map_resume and self.monitor_phase == "failed":
                revision = incident_id(record)
                if action == "map_help" and args == [revision]:
                    prompt = PendingAction("map", revision=revision)
                    if record.get("retry_not_before", 0) <= time.time():
                        self.pending_action = prompt
                    await respond(*recovery_prompt(record, prompt.token))
                    return
                if (action == "map_confirm" and pending and pending.action == "map"
                        and args == [pending.token] and time.monotonic() < pending.expires
                        and pending.revision == revision and self.request_map_resume(record)):
                    await respond(*self.view("status", note="Подтверждение принято. Проверяю карту."))
                    return
            await respond(*self.view("home", note="Кнопка устарела или запуск уже выполняется."))
        elif action in ("recipients", "history"):
            try:
                if action == "recipients":
                    group, page = page_args(args, RECIPIENT_GROUPS, "active")
                    screen = self.recipients_screen(group, page)
                else:
                    period, page = page_args(args, ("recent", "today"), "recent")
                    cycle = self.latest_cycle
                    fresh_cycle = (cycle.get("observed_at") if self.monitor_phase == "running"
                                   and cycle.get("status") in ("empty", "events")
                                   and cycle.get("data_freshness") == "confirmed" else None)
                    screen = history_view(self.store, period, page, fresh_cycle)
            except ValueError:
                await respond("Не удалось открыть эту страницу.", keyboard([back()]))
                return
            await respond(*screen)
        elif action in ("add_confirm", "disable_confirm", "delete_confirm"):
            await self.confirm_recipient(action, bot, args, respond, pending)
        elif action in ("add", "remove", "recipient", "approve", "decline", "enable", "disable", "delete"):
            await self.recipient_action(action, bot, args, respond, command=command)
        elif args:
            await respond("Действие недоступно.", keyboard([back()]))
        elif action == "pause":
            self.store.set_sending(False)
            await respond(*self.view("home", note="Рассылка приостановлена. Очередь сохранена."))
        elif action == "diagnostic_replay":
            await self.replay_report(respond)
        elif action == "diagnostic_test":
            await self.test_notification(bot, respond)
        elif action in ("retry", "resume"):
            await self.delivery_action(action, bot, respond)
        else:
            await respond("Действие недоступно.", keyboard([back()]))

    async def subscription_notice(self, bot, record, status, note):
        if record is None or record.chat_id == self.admin_id or not (record.requested_at or record.display_name):
            return note
        try:
            await self.show_subscription(bot, record.chat_id, status)
        except TelegramError as error:
            LOG.warning("subscription_notice_failed status=%s error=%s", status, type(error).__name__)
            return f"{note} Telegram не подтвердил доставку сообщения получателю."
        return note

    async def recipient_input(self, update, context):
        pending = self.pending_action
        if (self.owner_only or private_user_id(update) != self.admin_id
                or not pending or pending.action != "input"):
            return
        respond = partial(show, context.bot, self.admin_id)
        if time.monotonic() >= pending.expires:
            self.pending_action = None
            await respond(*self.view("home", note="Время ввода истекло. Нажмите «Добавить по ID» ещё раз."))
            return
        try:
            chat_id = telegram_id(update.message.text.strip())
        except ValueError:
            await respond(*add_recipient_view("Нужны только цифры. Попробуйте ещё раз."))
            return
        if chat_id == self.admin_id:
            await respond(*add_recipient_view(PROTECTED))
            return
        self.pending_action = None
        if record := self.store.recipient(chat_id):
            await respond(*recipient_view(record, note="Запись уже существует. Выберите действие."))
        else:
            self.pending_action = PendingAction("add", chat_id)
            await respond(*confirm_add_view(chat_id, self.pending_action.token))

    async def confirm_recipient(self, action, bot, args, respond, pending):
        if (self.owner_only or not pending or pending.action + "_confirm" != action
                or args != [pending.token] or time.monotonic() >= pending.expires
                or not pending.chat_id or pending.chat_id == self.admin_id):
            await respond(*self.view("home", note=STALE))
            return
        chat_id = pending.chat_id
        note = STALE
        if action == "add_confirm":
            if self.store.add(chat_id, only_new=True):
                note = "Подписчик добавлен. Убедитесь, что он уже написал боту."
        elif action == "delete_confirm":
            if self.store.delete_recipient(chat_id, owner_id=self.admin_id, revision=pending.revision):
                note = f"Запись {chat_id} удалена. Новую заявку можно подать через /start."
            await respond(*self.recipients_screen(*pending.origin, note=note))
            return
        else:
            record = self.store.recipient(chat_id)
            if self.store.disable(chat_id, revision=pending.revision):
                note = await self.subscription_notice(bot, record, "disabled", "Получатель отключён.")
        await respond(*recipient_view(self.store.recipient(chat_id), origin=pending.origin, note=note))

    async def recipient_action(self, action, bot, args, respond, *, command):
        if self.owner_only and action != "recipient":
            await respond("Пилот доступен только владельцу.", keyboard([back("recipients")]))
            return
        if action == "add" and not args:
            self.pending_action = PendingAction("input")
            await respond(*add_recipient_view())
            return
        try:
            if not args or (action in ("add", "remove") and (not command or len(args) != 1)):
                raise ValueError
            chat_id = telegram_id(args[0])
            if action == "recipient":
                origin = page_args(args[1:], RECIPIENT_GROUPS, "active") if len(args) > 1 else None
            else:
                origin = page_args(args[2:], RECIPIENT_GROUPS, "active") if len(args) > 2 else None
        except ValueError:
            text = f"Формат команды · /{action} ID" if command else STALE
            await respond(text, keyboard([back("recipients")]))
            return
        if chat_id == self.admin_id:
            await respond(PROTECTED, keyboard([back("recipients")]))
            return

        record = self.store.recipient(chat_id)
        if action == "recipient" or (not record and action != "add"):
            await respond(*recipient_view(record, origin=origin, owner_only=self.owner_only))
            return
        note = STALE
        if action == "add":
            self.store.add(chat_id)
            note = "Получатель подключён."
            if record and record.status != "active":
                note = await self.subscription_notice(bot, record, "active", note)
        elif action != "remove" and (len(args) != 4 or args[1] != record.revision):
            await respond(*recipient_view(record, origin=origin, note=STALE))
            return
        elif action == "delete" or (action in ("disable", "remove") and record.status == "active"):
            kind = "delete" if action == "delete" else "disable"
            self.pending_action = PendingAction(kind, chat_id, record.revision, origin or (record.status, 0))
            await respond(*recipient_view(record, origin=origin, confirm=(kind, self.pending_action.token)))
            return
        elif action in ("approve", "decline"):
            if not self.store.decide_request(chat_id, approve=action == "approve", revision=record.revision):
                note = "Запрос уже обработан."
            elif action == "approve":
                LOG.info("telegram_subscription_approved status_message_id=%s", self.store.subscription_message_id(chat_id))
                note = await self.subscription_notice(bot, record, "active", "Получатель подключён.")
            else:
                note = await self.subscription_notice(bot, record, "declined", "Запрос отклонён.")
        elif action == "enable" and self.store.enable(chat_id, revision=record.revision):
            note = await self.subscription_notice(bot, record, "active", "Подписка включена.")
        await respond(*recipient_view(self.store.recipient(chat_id), origin=origin, note=note))

    async def replay_report(self, respond):
        if not engineering_replay_available():
            await respond(*self.view("diagnostics", note="Инженерный Replay недоступен. Архив записи отсутствует."))
            return
        try:
            replay = await asyncio.to_thread(run_engineering_replay, self.store)
        except (OSError, ValueError, sqlite3.Error) as error:
            LOG.error("replay_failed error=%s", type(error).__name__)
            await respond("<b>Инженерный Replay</b>\n\nНе удалось выполнить проверку. Подробности в журнале.",
                          keyboard([back("diagnostics")]))
            return
        lines = [
            "<b>Инженерный Replay</b>", "", f"Обработано кадров {replay['cycles']}",
            f"Новых записей · {replay['new']} · повторов {replay['duplicates']}",
            f"Недоступных кадров · {replay['unavailable']} · ошибок карточек {replay['read_errors']}",
            "Рассылка получателям · 0",
        ]
        if replay["stop_reason"]:
            lines.append("Проверка остановлена после ошибок. Подробности в журнале.")
        await respond("\n".join(lines), keyboard([back("diagnostics")]))

    async def test_notification(self, bot, respond):
        try:
            await send_notification(bot, self.admin_id, TEST_NOTIFICATION)
        except TelegramError as error:
            LOG.warning("telegram_test_failed error=%s", type(error).__name__)
            note = "Telegram не принял тестовое уведомление. Подробности в журнале."
        else:
            note = "Проверка доставки прошла. Сообщение отправлено в ваш чат."
        await respond(*self.view("diagnostics", note=note))

    async def delivery_action(self, action, bot, respond):
        heading = ""
        if action == "resume":
            self.store.set_sending(True)
            heading = "Рассылка включена.\n"
        if not self.store.sending_enabled():
            result = f"Рассылка приостановлена. В очереди · {self.store.counts().get('pending', 0)}"
        elif self.live_configured and self.store.live_restriction() is not None:
            result = "Получение данных с карты на паузе. Очередь сохранена."
        elif self.live_configured:
            sent, failed = await self.delivery.send(bot, include_failed=action == "retry")
            result = f"Доставлено · {sent}\nОшибок · {failed}"
        else:
            result = "Мониторинг сейчас отключён. Очередь сохранена."
        page = "home" if action == "resume" else "diagnostics"
        await respond(*self.view(page, note=heading + result))


async def log_update_error(update, context, *, recipient_id=None):
    LOG.error("telegram_update_failed error=%s", type(context.error).__name__)
    if isinstance(update, Update) and (chat_id := private_user_id(update)) is not None:
        if recipient_id is not None and chat_id != recipient_id:
            return
        try:
            await context.bot.send_message(chat_id, "Не удалось выполнить действие. Попробуйте ещё раз.")
        except TelegramError as error:
            LOG.warning("update_error_notice_failed error=%s", type(error).__name__)

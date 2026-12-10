"""Telegram handlers for private administrator and recipient chats."""

import asyncio
import logging
import sqlite3
from functools import partial

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, TypeHandler, filters

from experiments.traffic_canvas.coverage import Bounds
from traffic_parser.city_boundary import CityBoundary

from .delivery import Delivery, engineering_replay_available, run_engineering_replay, send_notification
from .panel import (
    RECIPIENT_GROUPS, SYSTEM_VIEWS, history_view, recipient_view, recipients_view, source_can_read, source_is_ready,
    system_view,
)
from .storage import TelegramStore
from .ui import back, keyboard, recipient_view as subscription_view, short_text


LOG = logging.getLogger(__name__)
DENIED = "Доступ только для администратора."
LEGACY_DIAGNOSTIC_ACTIONS = {"tools", "demo", "demo_confirm", "test", "replay"}
TEST_NOTIFICATION = {
    "origin": "delivery_test",
    "location": {"address": "Контрольная точка в Краснодаре",
                 "coordinates": {"latitude": 45.03547, "longitude": 38.975313}},
}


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
        self.delivery = Delivery(store, live_bounds, live_enabled=live_enabled,
                                 recipient_id=admin_id if owner_only else None, publications_enabled=publications_enabled,
                                 attach_map_preview=attach_map_preview,
                                 require_complete_live_alerts=require_complete_live_alerts, live_boundary=live_boundary)
        self.live_configured = live_enabled and live_bounds is not None
        self.monitor_phase = "off"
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
            self.latest_cycle = cycle

    def register(self, application):
        if self.owner_only:
            application.add_handler(TypeHandler(Update, self.require_owner), group=-1)
        application.add_handler(CommandHandler("start", self.start, filters=filters.UpdateType.MESSAGE))
        for action in ("admin", "status", "add", "disable", "remove", "demo", "replay", "test", "retry", "pause", "resume"):
            handler = partial(self.command, action)
            application.add_handler(CommandHandler(action, handler, filters=filters.UpdateType.MESSAGE))
        application.add_handler(CallbackQueryHandler(self.callback, pattern=r"\A(?:admin|user):"))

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
            await show(bot, user_id, *self.view("home"))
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
        await self.admin_action("home" if action == "admin" else action, context.bot, context.args, respond)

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
        return system_view(name, self.store, self.mode, self.monitor_phase, self.latest_cycle, note=note)

    async def admin_action(self, action, bot, args, respond):
        if action in LEGACY_DIAGNOSTIC_ACTIONS:
            action = "diagnostics"
        if action in SYSTEM_VIEWS and not args:
            await respond(*self.view(action))
        elif action in ("recipients", "history"):
            try:
                if action == "recipients":
                    group, page = page_args(args, RECIPIENT_GROUPS, "active")
                    screen = recipients_view(self.store, group, page)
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
        elif action in ("add", "remove", "recipient", "approve", "decline", "enable", "disable", "disable_confirm"):
            await self.recipient_action(action, bot, args, respond)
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

    async def recipient_action(self, action, bot, args, respond):
        try:
            if len(args) != 1:
                raise ValueError
            chat_id = telegram_id(args[0])
        except ValueError:
            text = f"Формат команды · /{action} ID" if action in ("add", "remove") else "Не удалось найти получателя."
            await respond(text, keyboard([back("recipients")]))
            return
        if self.owner_only and chat_id != self.admin_id:
            await respond("Пилот доступен только владельцу.", keyboard([back("recipients")]))
            return

        record = self.store.recipient(chat_id)
        note = None
        if action == "add":
            self.store.add(chat_id)
            note = "Получатель подключён."
            if record and record.status != "active":
                note = await self.subscription_notice(bot, record, "active", note)
        elif action in ("approve", "decline"):
            if not self.store.decide_request(chat_id, approve=action == "approve"):
                note = "Запрос уже обработан."
            elif action == "approve":
                LOG.info("telegram_subscription_approved status_message_id=%s", self.store.subscription_message_id(chat_id))
                note = await self.subscription_notice(bot, record, "active", "Получатель подключён.")
            else:
                note = await self.subscription_notice(bot, record, "declined", "Запрос отклонён.")
        elif action == "enable":
            if self.store.enable(chat_id):
                note = await self.subscription_notice(bot, record, "active", "Подписка включена.")
            else:
                note = "Состояние подписки уже изменилось."
        elif action == "disable_confirm":
            if self.store.disable(chat_id):
                note = await self.subscription_notice(bot, record, "disabled", "Получатель отключён.")
            else:
                note = "Получатель уже отключён."
        if action in ("recipient", "disable", "remove"):
            await respond(*recipient_view(record, confirm=action != "recipient"))
        else:
            await respond(*recipient_view(self.store.recipient(chat_id), note=note))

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

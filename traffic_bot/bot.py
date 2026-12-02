"""Telegram handlers for private administrator and recipient chats."""

import asyncio
import logging
import sqlite3
from functools import partial
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.ext import CallbackQueryHandler, CommandHandler, filters

from experiments.traffic_canvas.coverage import Bounds

from .delivery import Delivery, enqueue_client_demo, run_engineering_replay
from .storage import TelegramStore


LOG = logging.getLogger(__name__)
MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("Состояние", callback_data="admin:status")],
    [InlineKeyboardButton("Клиентское демо", callback_data="admin:demo")],
    [InlineKeyboardButton("Инженерный Replay", callback_data="admin:replay")],
    [InlineKeyboardButton("Тестовое уведомление", callback_data="admin:test")],
    [InlineKeyboardButton("Повторить доставку", callback_data="admin:retry")],
    [InlineKeyboardButton("Пауза", callback_data="admin:pause"),
     InlineKeyboardButton("Возобновить", callback_data="admin:resume")],
])
MANAGEMENT = "Получатели · /add ID и /remove ID"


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


class TelegramHandlers:
    def __init__(self, admin_id: int, store: TelegramStore, live_bounds: Bounds | None = None, *, live_enabled=True):
        self.admin_id = admin_id
        self.store = store
        self.delivery = Delivery(store, live_bounds, live_enabled=live_enabled)
        self.live_mode = live_enabled and live_bounds is not None

    def register(self, application):
        application.add_handler(CommandHandler("start", self.start, filters=filters.UpdateType.MESSAGE))
        for action in ("admin", "status", "add", "disable", "remove", "demo", "replay", "test", "retry", "pause", "resume"):
            handler = partial(self.command, action)
            application.add_handler(CommandHandler(action, handler, filters=filters.UpdateType.MESSAGE))
        application.add_handler(CallbackQueryHandler(self.callback, pattern=r"\Aadmin:"))

    async def recover_pending(self, application):
        sent, failed = await self.delivery.send(application.bot)
        LOG.info("telegram_queue_recovered sent=%s failed=%s", sent, failed)

    async def start(self, update, context):
        user_id = private_user_id(update)
        if user_id is None:
            return
        if user_id == self.admin_id:
            await self.menu(context.bot)
        else:
            state = ("Рассылка активна для вашего чата." if self.store.is_active(user_id)
                     else "Передайте ваш ID администратору для подключения уведомлений.")
            mode = "ДТП в Краснодаре" if self.live_mode else "демонстрационный режим"
            await context.bot.send_message(user_id, f"ROADSignal · {mode}\n{state}\nВаш Telegram ID · {user_id}")

    async def menu(self, bot):
        await bot.send_message(self.admin_id, f"Меню администратора\n{MANAGEMENT}", reply_markup=MENU)

    async def command(self, action, update, context):
        user_id = private_user_id(update)
        if user_id != self.admin_id:
            if user_id is not None:
                await context.bot.send_message(user_id, "Доступ только для администратора.")
            return
        await self.admin_action(action, context.bot, context.args)

    async def callback(self, update, context):
        query = update.callback_query
        if private_user_id(update) != self.admin_id:
            await query.answer("Доступ только для администратора.", show_alert=True)
            return
        await query.answer()
        action = query.data.removeprefix("admin:")
        if action in ("status", "demo", "replay", "test", "retry", "pause", "resume"):
            await self.admin_action(action, context.bot, ())

    async def admin_action(self, action, bot, args):
        if action == "admin":
            await self.menu(bot)
        elif action == "status":
            counts = self.store.counts()
            sending = "включена" if self.store.sending_enabled() else "приостановлена"
            lines = [
                "Режим · LIVE Яндекс Карт" if self.live_mode else "Режим · клиентское демо",
                f"Рассылка · {sending}",
                f"Активных получателей · {self.store.active_count()}",
                f"Доставлено · {counts.get('sent', 0)}",
                f"В очереди · {counts.get('pending', 0)}",
                f"Ошибок доставки · {counts.get('failed', 0)}",
                f"Отменено · {counts.get('cancelled', 0)}",
            ]
            if replay := self.store.last_replay():
                lines.extend((
                    f"Последний Replay · кадров {replay['cycles']}, недоступно {replay['unavailable']}",
                    f"Ошибок карточек · {replay['read_errors']}",
                ))
                if replay["stop_reason"]:
                    lines.append(f"Причина остановки · {replay['stop_reason']}")
            await bot.send_message(self.admin_id, "\n".join(lines))
        elif action in ("add", "disable", "remove"):
            try:
                if len(args) != 1:
                    raise ValueError
                chat_id = telegram_id(args[0])
            except ValueError:
                await bot.send_message(self.admin_id, f"Формат команды · /{action} ID")
                return
            if action == "add":
                self.store.add(chat_id)
                text = f"Получатель {chat_id} активен."
            else:
                disabled = self.store.disable(chat_id)
                text = f"Получатель {chat_id} отключён." if disabled else "Получатель уже неактивен или не найден."
            await bot.send_message(self.admin_id, text)
        elif action == "pause":
            self.store.set_sending(False)
            await bot.send_message(self.admin_id, "Рассылка приостановлена. Очередь сохранена.")
        elif action == "replay":
            await self.replay_report(bot)
        else:
            if action == "resume":
                self.store.set_sending(True)
            await self.run_delivery(action, bot)

    async def replay_report(self, bot):
        try:
            replay = await asyncio.to_thread(run_engineering_replay, self.store)
        except (OSError, ValueError, sqlite3.Error) as error:
            LOG.error("replay_failed error=%s", type(error).__name__)
            await bot.send_message(self.admin_id, f"Replay прерван · {type(error).__name__}")
            return
        lines = [
            f"Инженерный Replay · кадров {replay['cycles']}",
            f"Новых записей · {replay['new']} · повторов {replay['duplicates']}",
            f"Недоступных кадров · {replay['unavailable']} · ошибок карточек {replay['read_errors']}",
            "Рассылка получателям · 0",
        ]
        if replay["stop_reason"]:
            lines.append(f"Причина остановки · {replay['stop_reason']}")
        await bot.send_message(self.admin_id, "\n".join(lines))

    async def run_delivery(self, action, bot):
        if action in ("test", "demo") and not self.store.active_count():
            await bot.send_message(self.admin_id, "Сначала добавьте тестового получателя через /add ID.")
            return
        summary = ""
        if action == "demo":
            queued = enqueue_client_demo(self.store)
            summary = f"Клиентское демо · новых примеров {queued}\n"
        elif action == "test":
            self.store.enqueue(f"test:{uuid4().hex}", {
                "origin": "delivery_test",
                "location": {"address": "Краснодар, демонстрационная точка",
                             "coordinates": {"latitude": 45.03547, "longitude": 38.975313}},
            })
        elif action == "resume":
            summary = "Рассылка возобновлена.\n"
        if not self.store.sending_enabled():
            await bot.send_message(self.admin_id, f"{summary}Рассылка приостановлена. В очереди · "
                                                  f"{self.store.counts().get('pending', 0)}")
            return
        sent, failed = await self.delivery.send(bot, include_failed=action == "retry")
        await bot.send_message(self.admin_id, f"{summary}Доставлено · {sent}\nОшибок · {failed}")


async def log_update_error(_, context):
    LOG.error("telegram_update_failed error=%s", type(context.error).__name__)

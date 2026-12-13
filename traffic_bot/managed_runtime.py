"""Keep managed map collection independent of Telegram transport startup."""

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta

from telegram.error import Conflict, InvalidToken, RetryAfter, TelegramError

from .live import ManagedLiveExit

LOG = logging.getLogger(__name__)


async def connect_telegram(app, monitor, updates):
    """Only reconnect the failing stage. Never create a second bot or scanner."""
    def polling_error(error):
        LOG.warning("telegram_poll_error error=%s", type(error).__name__)
        if isinstance(error, (Conflict, InvalidToken)):
            monitor.managed_exit = ManagedLiveExit.IN_USE if isinstance(error, Conflict) else 2
            monitor.stop_event.set()

    delay = 1
    while not monitor.stop_event.is_set():
        try:
            if not app.running:
                await app.initialize()
                await app.start()
                # Outbound alerts can work even while getUpdates is unavailable.
                monitor.telegram_connected(app.bot)
            await app.updater.start_polling(allowed_updates=updates, bootstrap_retries=0, error_callback=polling_error)
        except (InvalidToken, Conflict):
            raise
        except (TelegramError, OSError) as exc:
            wait = delay
            if isinstance(exc, RetryAfter):
                wait = exc.retry_after
                if isinstance(wait, timedelta):
                    wait = wait.total_seconds()
                wait = max(1, wait)
            LOG.warning("telegram_connect_retry stage=%s error=%s wait_s=%s",
                        "polling" if app.running else "initialization", type(exc).__name__, wait)
            await asyncio.sleep(wait)
            delay = min(60, 2 * delay)
            continue
        LOG.info("telegram_polling_ready managed=True")
        await monitor.configure_owner_menu(app)
        return


async def run_managed(app, monitor, stop_file, updates):
    """The monitor owns the stop file and watchdog during Telegram outages."""
    monitor.independent_telegram = True
    monitor.telegram_ready = False
    connection = None
    try:
        await monitor.start_managed(app, stop_file)
        if monitor.stop_event.is_set():
            return
        connection = asyncio.create_task(connect_telegram(app, monitor, updates))
        done, _ = await asyncio.wait((connection, monitor.stop_watcher), return_when=asyncio.FIRST_COMPLETED)
        if connection in done:
            await connection
        await monitor.stop_watcher
    finally:
        monitor.stop_event.set()
        if connection is not None and not connection.done():
            connection.cancel()
            with suppress(asyncio.CancelledError):
                await connection
        try:
            if app.updater.running:
                try:
                    async with asyncio.timeout(10):
                        await app.updater.stop()
                except TimeoutError:
                    LOG.warning("telegram_polling_shutdown_timeout")
        finally:
            try:
                await monitor.stop(app)
            finally:
                try:
                    if app.running:
                        await app.stop()
                finally:
                    await app.shutdown()
                    # PTB skips Application.shutdown when getMe failed during initialization.
                    if not monitor.telegram_ready:
                        await app.bot.shutdown()

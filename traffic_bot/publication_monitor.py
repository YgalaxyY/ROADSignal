"""Additional publication sources using the existing owner-only Telegram queue."""

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256

from .publications import FeedError, Publication, classify, read_feed


LOG = logging.getLogger(__name__)


class PublicationMonitor:
    def __init__(self, feeds, channels, handlers):
        self.feeds = feeds
        self.channels = {channel.chat_id: channel for channel in channels}
        self.handlers = handlers
        self.stop_event = asyncio.Event()
        self.task = None
        self.halted_feeds = set()

    def record(self, source, publication, kind):
        place = classify(publication, datetime.now(timezone.utc))
        if place is None:
            return False
        identifier = sha256(f"{kind}\n{source.id}\n{publication.identifier}".encode()).hexdigest()
        key = f"publication:{identifier}"
        return self.handlers.store.enqueue(key, {
            "publication_key": key, "event_url": publication.url, "published_at": publication.published_at.isoformat(),
            "source_name": source.name, "source": kind, "origin": "supplemental", "reported_city": "Краснодар",
            "first_seen_at": datetime.now(timezone.utc).isoformat(),
            "card": {"type": "ДТП", "address": place},
        }, recipient_id=self.handlers.admin_id)

    async def channel_post(self, update, context):
        message = update.channel_post
        source = self.channels.get(message.chat_id) if message else None
        if source is None or message.has_protected_content:
            return
        username = message.chat.username or ""
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", username):
            return
        publication = Publication(f"{message.chat_id}:{message.message_id}",
                                  f"https://t.me/{username}/{message.message_id}", message.date,
                                  message.text or message.caption or "")
        if self.record(source, publication, "telegram_channel"):
            sent, failed = await self.handlers.delivery.send(context.bot)
            LOG.info("channel source=%s new=1 sent=%d failed=%d", source.id, sent, failed)

    async def scan(self, feed):
        try:
            entries = await asyncio.to_thread(read_feed, feed)
        except FeedError as error:
            if error.halt:
                self.halted_feeds.add(feed.id)
            LOG.warning("feed source=%s status=%s stopped=%s", feed.id, error, error.halt)
            return False, 0
        count = sum(self.record(feed, item, "regional_news") for item in reversed(entries))
        LOG.info("feed source=%s publications=%d new=%d", feed.id, len(entries), count)
        return True, count

    async def run_once(self, deliver):
        results = [await self.scan(feed) for feed in self.feeds]
        sent, failed = await deliver()
        LOG.info("publication_cycle feeds_ok=%d new=%d sent=%d failed=%d",
                 sum(ok for ok, _ in results), sum(count for _, count in results), sent, failed)
        return int(bool(failed) or not any(ok for ok, _ in results))

    async def loop(self, deliver):
        next_due = {feed: 0.0 for feed in self.feeds}
        while next_due and not self.stop_event.is_set():
            feed = min(next_due, key=next_due.get)
            delay = next_due[feed] - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                    break
                except TimeoutError:
                    pass
            await self.scan(feed)
            sent, failed = await deliver()
            if sent or failed:
                LOG.info("publication_delivery sent=%d failed=%d", sent, failed)
            if feed.id in self.halted_feeds:
                del next_due[feed]
            else:
                next_due[feed] = time.monotonic() + feed.interval_seconds

    async def start(self, application):
        await self.handlers.recover_pending(application)
        self.task = asyncio.create_task(self.loop(partial(self.handlers.delivery.send, application.bot)))

    async def stop(self, _application):
        self.stop_event.set()
        if self.task is not None:
            await self.task

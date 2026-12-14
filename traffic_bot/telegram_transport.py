"""Telegram-only connection settings for the supervised Windows collector."""

import logging
import os
from pathlib import Path

import httpx
from telegram.request import HTTPXRequest


LOG = logging.getLogger(__name__)


def direct_enabled():
    # A host-local opt-in. The encrypted project transfer must not carry it to another PC.
    base = os.environ.get("LOCALAPPDATA")
    return bool(base and Path(base).is_absolute()
                and (Path(base) / "ROADSignal" / "telegram-direct.enabled").is_file())


def configure_telegram(builder):
    direct = direct_enabled()

    def request(size):
        return HTTPXRequest(
            connection_pool_size=size, connect_timeout=3,
            httpx_kwargs={
                "trust_env": not direct,
                "limits": httpx.Limits(max_connections=size, max_keepalive_connections=min(size, 16),
                                       keepalive_expiry=45),
            },
        )

    # Polling cannot reserve a connection needed by alerts or photo edits.
    builder.request(request(32))
    builder.get_updates_request(request(1))
    LOG.info("telegram_transport route=%s keepalive_s=45", "direct" if direct else "system")

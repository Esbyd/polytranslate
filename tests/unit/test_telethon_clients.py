"""Guard the thin Telethon adapters against calling methods Telethon does not have.

The worker and auth tests use hand-written fakes of *our* protocols, so a typo in a Telethon
method name (``is_authorized`` instead of ``is_user_authorized``) passed every unit test and
only failed against real Telegram. These tests check the adapters against Telethon itself.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from telethon import TelegramClient
from telethon.client.telegrambaseclient import TelegramBaseClient

from polytranslate.listener import telethon_listener
from polytranslate.listener.events import ListenerEvent
from polytranslate.telegram import telethon_client
from polytranslate.telegram.auth import SessionInvalidError

_CLIENT_ATTR = re.compile(r"self\._client\.([A-Za-z_]\w*)")


@pytest.mark.parametrize("module", [telethon_listener, telethon_client], ids=lambda m: m.__name__)
def test_adapter_only_uses_real_telegram_client_attributes(module: Any) -> None:
    source = Path(module.__file__).read_text(encoding="utf-8")
    used = set(_CLIENT_ATTR.findall(source))
    assert used, "expected the adapter to call its Telethon client"
    # Instance attributes (e.g. ``session``) are set in __init__, not on the class.
    init_source = inspect.getsource(TelegramBaseClient.__init__)
    missing = sorted(
        name
        for name in used
        if not hasattr(TelegramClient, name) and f"self.{name} =" not in init_source
    )
    assert not missing, f"TelegramClient has no attribute(s): {missing}"


def _listener_with(monkeypatch: pytest.MonkeyPatch, *, authorized: bool) -> tuple[Any, Any]:
    fake = create_autospec(TelegramClient, instance=True)
    fake.is_user_authorized.return_value = authorized
    monkeypatch.setattr(telethon_listener, "TelegramClient", lambda *_a, **_k: fake)
    client = telethon_listener.TelethonListenerClient(1, "hash", "")
    return client, fake


async def _ignore(_event: ListenerEvent) -> None:
    return None


async def test_listener_start_checks_authorisation_and_registers_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = _listener_with(monkeypatch, authorized=True)

    await client.start(_ignore)

    fake.connect.assert_awaited_once()
    fake.is_user_authorized.assert_awaited_once()
    assert fake.add_event_handler.call_count == 3  # new, edited, deleted


async def test_listener_start_rejects_unauthorised_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = _listener_with(monkeypatch, authorized=False)

    with pytest.raises(SessionInvalidError):
        await client.start(_ignore)
    fake.add_event_handler.assert_not_called()


async def test_listener_stop_disconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    client, fake = _listener_with(monkeypatch, authorized=True)

    await client.stop()

    fake.disconnect.assert_called_once()

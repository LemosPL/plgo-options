"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _no_okx_shadow(monkeypatch):
    """The bot reads OKX's books for every Deribit order (bot.OKX_SHADOW): off here, so a test that gives no
    OKX books does not reach OKX. A test that passes okx_books_fn still gets the shadow price."""
    from plgo_options.execution import bot
    monkeypatch.setattr(bot, "OKX_SHADOW", False)

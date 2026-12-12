"""Fake live-data fetchers shared by the brain/core tests. Installed per test by conftest.py
(except in test_live.py, which needs the real fetchers), so they can't leak between modules."""

from agent import live

LIVE_CALLS: list[tuple] = []


async def _weather(city, day=0):
    LIVE_CALLS.append(("weather", city, day))
    return f"{city}|{day}: 24°C"


async def _news(topic="", limit=5):
    LIVE_CALLS.append(("news", topic))
    return ["Headline one (Src)", "Headline two (Src)"]


async def _fx(amount, src, dst):
    LIVE_CALLS.append(("fx", amount, src, dst))
    return f"{amount} {src} = 83 {dst}"


async def _crypto(coin):
    LIVE_CALLS.append(("crypto", coin))
    return f"{coin}: $1"


async def _wiki(query):
    LIVE_CALLS.append(("wiki", query))
    return (query.title(), f"{query.title()} is a thing. It is well known. It has a third sentence.")


_NAMES = {"weather": _weather, "news": _news, "convert_currency": _fx, "crypto_price": _crypto, "wiki": _wiki}


def install() -> dict:
    saved = {name: getattr(live, name) for name in _NAMES}
    for name, fake in _NAMES.items():
        setattr(live, name, fake)
    LIVE_CALLS.clear()
    return saved


def restore(saved: dict) -> None:
    for name, original in saved.items():
        setattr(live, name, original)
# Parsing tests for agent/live.py.

# Each fetcher swallows every error and returns None (so a bad response can never crash EDITH),
# which also means a parsing bug would be completely silent. These tests feed every fetcher a
# response shaped like the service's documented format and check the exact output.

# They prove the parsing code is right for those shapes. They do NOT prove the services still
# answer in that shape today - for that, run the five-line smoke test in CHANGES.md on your machine.

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import live  # noqa: E402


def _serve(monkey, routes):
    """Replaces live._get with a fake that answers by URL substring."""

    async def fake_get(url, params=None):
        for needle, payload in routes.items():
            if needle in url:
                req = httpx.Request("GET", url)
                if isinstance(payload, str):
                    return httpx.Response(200, text=payload, request=req)
                return httpx.Response(200, json=payload, request=req)
        raise AssertionError(f"unexpected URL {url}")

    monkey["orig"] = live._get
    live._get = fake_get


def _restore(monkey):
    live._get = monkey["orig"]


def run(coro):
    return asyncio.run(coro)


WEATHER = {
    "geocoding-api.open-meteo.com": {"results": [{"id": 1, "name": "Kanpur", "latitude": 26.46, "longitude": 80.35, "country": "India"}]},
    "api.open-meteo.com/v1/forecast": {
        "current": {"time": "2026-11-25T08:00", "interval": 900, "temperature_2m": 24.3, "apparent_temperature": 25.1,
                    "relative_humidity_2m": 41, "weather_code": 0},
        "daily": {"time": ["2026-11-25", "2026-11-26"], "temperature_2m_max": [30.2, 31.0], "temperature_2m_min": [18.1, 19.0],
                  "precipitation_probability_max": [0, 10], "weather_code": [0, 1]},
    },
}


def test_weather_now_and_tomorrow():
    m = {}
    _serve(m, WEATHER)
    try:
        assert run(live.weather("kanpur")) == "Kanpur: 24°C (feels 25°C), clear sky, humidity 41%. Today 18–30°C, 0% chance of rain."
        assert run(live.weather("kanpur", 1)) == "Tomorrow in Kanpur: mostly clear, 19–31°C, 10% chance of rain."
    finally:
        _restore(m)


def test_weather_unknown_city_is_none():
    m = {}
    _serve(m, {"geocoding-api.open-meteo.com": {"generationtime_ms": 0.4}})   # no "results" key at all
    try:
        assert run(live.weather("zzzzzz")) is None
    finally:
        _restore(m)


RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Google News</title>
<item><title>India win the series - The Hindu</title><link>http://x</link><source url="https://thehindu.com">The Hindu</source></item>
<item><title>Markets rally - Mint</title><source url="https://livemint.com">Mint</source></item>
<item><title>No source here</title></item>
</channel></rss>"""


def test_news_parses_rss():
    m = {}
    _serve(m, {"news.google.com/rss": RSS})
    try:
        assert run(live.news("cricket", 3)) == ["India win the series (The Hindu)", "Markets rally (Mint)", "No source here"]
        assert run(live.news("", 1)) == ["India win the series (The Hindu)"]
    finally:
        _restore(m)


def test_wiki_summary_and_disambiguation():
    m = {}
    _serve(m, {
        "w/api.php": ["virat kohli", ["Virat Kohli"], ["desc"], ["https://en.wikipedia.org/wiki/Virat_Kohli"]],
        "page/summary/Virat_Kohli": {"type": "standard", "title": "Virat Kohli", "extract": "Virat Kohli is an Indian cricketer."},
    })
    try:
        assert run(live.wiki("virat kohli")) == ("Virat Kohli", "Virat Kohli is an Indian cricketer.")
    finally:
        _restore(m)
    _serve(m, {
        "w/api.php": ["python", ["Python"], [""], [""]],
        "page/summary/Python": {"type": "disambiguation", "extract": "Python may refer to:"},
    })
    try:
        assert run(live.wiki("python")) is None
    finally:
        _restore(m)
    _serve(m, {"w/api.php": ["asdfgh", [], [], []]})
    try:
        assert run(live.wiki("asdfgh")) is None
    finally:
        _restore(m)


def test_currency():
    m = {}
    _serve(m, {"open.er-api.com/v6/latest/USD": {"result": "success", "base_code": "USD", "rates": {"USD": 1, "INR": 83.25}}})
    try:
        assert run(live.convert_currency(100, "USD", "INR")) == "100 USD = 8,325.00 INR  (1 USD = 83.2500 INR)"
        assert run(live.convert_currency(1, "USD", "XXX")) is None
    finally:
        _restore(m)
    _serve(m, {"open.er-api.com": {"result": "error", "error-type": "unsupported-code"}})
    try:
        assert run(live.convert_currency(1, "ZZZ", "INR")) is None
    finally:
        _restore(m)


def test_crypto():
    m = {}
    _serve(m, {"coingecko.com/api/v3/simple/price": {"bitcoin": {"inr": 8000000, "inr_24h_change": -1.0, "usd": 95000, "usd_24h_change": -1.234}}})
    try:
        assert run(live.crypto_price("bitcoin")) == "Bitcoin: $95,000 (₹8,000,000), -1.2% in 24h."
        assert run(live.crypto_price("dogecoin")) is None      # coin missing from the response
    finally:
        _restore(m)


def test_network_errors_return_none():
    async def boom(url, params=None):
        raise httpx.ConnectError("offline")

    orig = live._get
    live._get = boom
    try:
        assert run(live.weather("kanpur")) is None
        assert run(live.news("x")) is None
        assert run(live.wiki("x")) is None
        assert run(live.convert_currency(1, "USD", "INR")) is None
        assert run(live.crypto_price("bitcoin")) is None
    finally:
        live._get = orig


def test_world_time():
    assert live.world_time("tokyo").startswith("It's ") and "Tokyo" in live.world_time("tokyo")
    assert live.world_time("narnia") is None
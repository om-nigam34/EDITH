# Live-data fetchers for EDITH's brain.

# Every function here is keyless (no extra API account needed) and fails soft:
# on any network/parse error it returns None, and the brain then falls back to
# the LLM instead of crashing or inventing an answer.

# Sources:
#   - weather   : Open-Meteo (geocoding + forecast)
#   - news      : Google News RSS
#   - wiki      : Wikipedia (opensearch + REST summary)
#   - currency  : open.er-api.com
#   - crypto    : CoinGecko simple price
#   - world time: local, via zoneinfo (no network)

from __future__ import annotations

import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

import httpx

_HEADERS = {"User-Agent": "EDITH/1.0 (personal assistant; local)"}
_TIMEOUT = 8.0


async def _get(url: str, params: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=True) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        return response


# ---------------------------------------------------------------- weather

_WMO = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "foggy", 48: "foggy", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "freezing drizzle", 57: "freezing drizzle", 61: "light rain", 63: "rain",
    65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow",
    73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers",
    81: "showers", 82: "violent showers", 85: "snow showers", 86: "snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail",
}


async def weather(city: str, day: int = 0) -> Optional[str]:
    """day=0 -> right now (+ today's range); day=1 -> tomorrow's forecast."""
    try:
        geo = (await _get(
            "https://geocoding-api.open-meteo.com/v1/search", {"name": city, "count": 1}
        )).json()
        place = (geo.get("results") or [None])[0]
        if not place:
            return None
        fc = (await _get(
            "https://api.open-meteo.com/v1/forecast",
            {
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                "timezone": "auto",
                "forecast_days": 2,
            },
        )).json()
        name = place.get("name", city)
        daily = fc["daily"]
        hi = round(daily["temperature_2m_max"][day])
        lo = round(daily["temperature_2m_min"][day])
        rain = daily["precipitation_probability_max"][day]
        desc = _WMO.get(daily["weather_code"][day], "mixed conditions")
        if day == 1:
            return f"Tomorrow in {name}: {desc}, {lo}–{hi}°C, {rain}% chance of rain."
        cur = fc["current"]
        now_desc = _WMO.get(cur["weather_code"], "mixed conditions")
        return (
            f"{name}: {round(cur['temperature_2m'])}°C (feels {round(cur['apparent_temperature'])}°C), "
            f"{now_desc}, humidity {cur['relative_humidity_2m']}%. "
            f"Today {lo}–{hi}°C, {rain}% chance of rain."
        )
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------- news

async def news(topic: str = "", limit: int = 5) -> Optional[list[str]]:
    """Returns up to `limit` headline strings ('Title (Source)'), or None."""
    try:
        base = "https://news.google.com/rss"
        tail = "hl=en-IN&gl=IN&ceid=IN:en"
        url = (
            f"{base}/search?q={urllib.parse.quote(topic)}&{tail}" if topic else f"{base}?{tail}"
        )
        root = ET.fromstring((await _get(url)).text)
        out: list[str] = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            source = (item.findtext("source") or "").strip()
            if source and title.endswith(f" - {source}"):
                title = title[: -len(source) - 3]
            if title:
                out.append(f"{title} ({source})" if source else title)
            if len(out) >= limit:
                break
        return out or None
    except Exception:  # noqa: BLE001
        return None


# -------------------------------------------------------------- wikipedia

async def wiki(query: str) -> Optional[tuple[str, str]]:
    """Returns (title, short extract) for the best Wikipedia match, or None."""
    try:
        found = (await _get(
            "https://en.wikipedia.org/w/api.php",
            {"action": "opensearch", "search": query, "limit": 1, "format": "json", "redirects": "resolve"},
        )).json()
        titles = found[1]
        if not titles:
            return None
        title = titles[0]
        summary = (await _get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
        )).json()
        extract = (summary.get("extract") or "").strip()
        if not extract or summary.get("type") == "disambiguation":
            return None
        return title, extract
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------- currency

CURRENCY_ALIASES = {
    "usd": "USD", "dollar": "USD", "dollars": "USD", "$": "USD", "buck": "USD", "bucks": "USD",
    "inr": "INR", "rupee": "INR", "rupees": "INR", "rs": "INR", "₹": "INR",
    "eur": "EUR", "euro": "EUR", "euros": "EUR", "€": "EUR",
    "gbp": "GBP", "pound": "GBP", "pounds": "GBP", "£": "GBP",
    "jpy": "JPY", "yen": "JPY",
    "aud": "AUD", "cad": "CAD", "chf": "CHF", "cny": "CNY", "yuan": "CNY",
    "aed": "AED", "dirham": "AED", "dirhams": "AED", "sgd": "SGD", "krw": "KRW",
    "sar": "SAR", "riyal": "SAR", "nzd": "NZD", "zar": "ZAR", "brl": "BRL",
}


async def convert_currency(amount: float, src: str, dst: str) -> Optional[str]:
    try:
        data = (await _get(f"https://open.er-api.com/v6/latest/{src}")).json()
        if data.get("result") != "success":
            return None
        rate = data["rates"].get(dst)
        if rate is None:
            return None
        value = amount * rate
        shown = f"{value:,.2f}" if value < 1_000_000 else f"{value:,.0f}"
        amt = f"{amount:,.2f}".rstrip("0").rstrip(".")
        return f"{amt} {src} = {shown} {dst}  (1 {src} = {rate:,.4f} {dst})"
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------- crypto

CRYPTO_IDS = {
    "bitcoin": "bitcoin", "btc": "bitcoin",
    "ethereum": "ethereum", "eth": "ethereum", "ether": "ethereum",
    "dogecoin": "dogecoin", "doge": "dogecoin",
    "solana": "solana", "sol": "solana",
    "xrp": "ripple", "ripple": "ripple",
    "cardano": "cardano", "ada": "cardano",
    "litecoin": "litecoin", "ltc": "litecoin",
}


async def crypto_price(coin_id: str) -> Optional[str]:
    try:
        data = (await _get(
            "https://api.coingecko.com/api/v3/simple/price",
            {"ids": coin_id, "vs_currencies": "inr,usd", "include_24hr_change": "true"},
        )).json()
        row = data[coin_id]
        change = row.get("usd_24h_change")
        change_txt = f", {change:+.1f}% in 24h" if change is not None else ""
        return f"{coin_id.title()}: ${row['usd']:,.0f} (₹{row['inr']:,.0f}){change_txt}."
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------- world time

TIMEZONES = {
    "london": "Europe/London", "uk": "Europe/London", "paris": "Europe/Paris",
    "berlin": "Europe/Berlin", "germany": "Europe/Berlin", "moscow": "Europe/Moscow",
    "dubai": "Asia/Dubai", "uae": "Asia/Dubai", "india": "Asia/Kolkata",
    "delhi": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "kanpur": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata", "bengaluru": "Asia/Kolkata", "kolkata": "Asia/Kolkata",
    "singapore": "Asia/Singapore", "tokyo": "Asia/Tokyo", "japan": "Asia/Tokyo",
    "seoul": "Asia/Seoul", "beijing": "Asia/Shanghai", "china": "Asia/Shanghai",
    "sydney": "Australia/Sydney", "australia": "Australia/Sydney",
    "new york": "America/New_York", "nyc": "America/New_York", "usa": "America/New_York",
    "chicago": "America/Chicago", "los angeles": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles", "california": "America/Los_Angeles",
    "toronto": "America/Toronto", "canada": "America/Toronto",
}


def world_time(city: str) -> Optional[str]:
    zone = TIMEZONES.get(city.strip().lower())
    if not zone:
        return None
    try:
        from zoneinfo import ZoneInfo

        now = datetime.now(ZoneInfo(zone))
    except Exception:  # noqa: BLE001  (zoneinfo data missing on Windows -> pip install tzdata)
        return None
    return f"It's {now.strftime('%I:%M %p').lstrip('0')} in {city.strip().title()} ({now.strftime('%A, %d %B')})."
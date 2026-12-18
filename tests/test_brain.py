# Router tests for EDITH's brain - no network, no real tools.
# Every live-data fetcher is replaced with a fake that records the call, so these tests also
# prove that "defer to the LLM" cases never trigger a fetch.

# Run from the project root:   python -m pytest tests -q
# or without pytest:           python tests/test_brain.py

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import live  # noqa: E402
from agent.brain import Brain  # noqa: E402

APPS = {"notepad": "notepad.exe", "calculator": "calc.exe", "chrome": "chrome", "spotify": "spotify:", "vs code": "code"}
SITES = {"youtube": "https://www.youtube.com", "google": "https://www.google.com", "github": "https://www.github.com"}

from tests import fakes  # noqa: E402
from tests.fakes import LIVE_CALLS  # noqa: E402


def make_brain():
    LIVE_CALLS.clear()
    calls = []
    state = {"volume": 40}

    async def fake_tool(name, args):
        calls.append((name, args))
        if name == "get_volume":
            return f"Current volume is {state['volume']}%."
        if name == "set_volume":
            state["volume"] = args["level"]
            return f"Volume set to {args['level']}%."
        if name == "get_system_status":
            return "CPU 12%, RAM 55%, Disk 60% used, Battery 80% (on battery)."
        if name == "read_notes":
            return "[2026-11-24 10:00] buy milk\n[2026-11-24 11:00] call mom"
        return f"ok:{name}"

    return Brain(run_tool=fake_tool, known_apps=APPS, known_sites=SITES, default_city="Kanpur"), calls


def run(brain, text):
    return asyncio.run(brain.handle(text))


# (utterance, expected tool calls (names only), expected route)
TASK_CASES = [
    ("open notepad", ["open_application"], "task"),
    ("Hey EDITH, could you please open Chrome", ["open_application"], "task"),
    ("notepad kholo", ["open_application"], "task"),
    ("नोटपैड खोलो", ["open_application"], "task"),
    ("open github.com", ["open_website"], "task"),
    ("open youtube and search for lo-fi beats", ["open_website", "web_search"], "task"),
    ("close notepad", ["close_application"], "task"),
    ("set volume to 70", ["set_volume"], "task"),
    ("volume 30 karo", ["set_volume"], "task"),
    ("turn it up", ["get_volume", "set_volume"], "task"),
    ("mute", ["mute_volume"], "task"),
    ("unmute", ["mute_volume"], "task"),
    ("brightness 50", ["set_brightness"], "task"),
    ("take a screenshot", ["take_screenshot"], "task"),
    ("lock", ["lock_pc"], "task"),
    ("play despacito", ["play_on_youtube"], "task"),
    ("play spotify", ["open_application"], "task"),
    ("search for python tutorials", ["web_search"], "task"),
    ("search for cats and dogs", ["web_search"], "task"),
    ("remember that my locker code is on the fridge", ["save_note"], "task"),
    ("what are my notes", ["read_notes"], "task"),
    ("battery", ["get_system_status"], "task"),
    ("what is my cpu usage", ["get_system_status"], "task"),
    ("what time is it", [], "task"),
    ("what's the date today", [], "task"),
    ("25 * 4", [], "task"),
    ("what is 15% of 200", [], "task"),
    ("10 km to miles", [], "task"),
    ("100 f to c", [], "task"),
    ("10 pounds to kg", [], "task"),
    ("set a timer for 5 minutes", [], "task"),
    ("remind me to call mom in 10 minutes", [], "task"),
    ("hello", [], "smalltalk"),
    ("thanks", [], "smalltalk"),
    ("who are you", [], "smalltalk"),
]

# Must NOT be handled locally and must NOT trigger any live fetch - questions for the LLM.
DEFER_CASES = [
    "what is RAM",
    "what is the time complexity of quicksort",
    "explain how a cpu works",
    "open something weird and unknown",
    "open notepad and write hello",
    "write me a poem about the sea",
    "how do i take a screenshot on a mac",
    "what is a battery",
    "who is the best programmer",
    "what is news",
    "can you help me understand recursion",
    "how is weather formed",
    "what is a weather balloon",
    "tell me about yourself",
    "tell me about quantum computing and machine learning",
    "how much is a bitcoin miner worth",
    "explain what a prime minister does",
]


def test_task_routing():
    for text, expected_calls, route in TASK_CASES:
        brain, calls = make_brain()
        result = run(brain, text)
        assert result.handled, f"{text!r} should be handled locally"
        assert result.route == route, f"{text!r} routed {result.route}, wanted {route}"
        assert [c[0] for c in calls] == expected_calls, f"{text!r} called {[c[0] for c in calls]}"
        assert not LIVE_CALLS, f"{text!r} wrongly hit the network: {LIVE_CALLS}"


def test_defers_to_llm():
    for text in DEFER_CASES:
        brain, calls = make_brain()
        result = run(brain, text)
        assert not result.handled, f"{text!r} wrongly handled locally: {result.reply!r}"
        assert not calls, f"{text!r} wrongly ran tools: {calls}"
        assert not LIVE_CALLS, f"{text!r} wrongly hit the network: {LIVE_CALLS}"


def test_values():
    brain, _ = make_brain()
    assert run(brain, "25 * 4").reply == "25 * 4 = 100"
    assert run(brain, "what is 15% of 200").reply.endswith("= 30")
    assert "6.2137" in run(brain, "10 km to miles").reply
    assert "37.7778" in run(brain, "100 f to c").reply
    assert run(brain, "battery").reply == "Battery 80% (on battery)."
    brain, calls = make_brain()
    run(brain, "turn it up")
    assert calls[-1] == ("set_volume", {"level": 50})


def test_power_needs_confirmation():
    brain, calls = make_brain()
    r = run(brain, "shutdown")
    assert r.handled and not calls and "yes" in r.reply.lower()
    asyncio.run(brain.handle("yes"))
    assert calls == [("power_action", {"action": "shutdown", "confirmed": True})]
    # decline
    brain, calls = make_brain()
    run(brain, "restart the pc")
    r = run(brain, "no")
    assert not calls and r.reply == "Cancelled."
    # unrelated follow-up clears the pending action
    brain, calls = make_brain()
    run(brain, "shutdown")
    run(brain, "what time is it")
    run(brain, "yes")
    assert not calls
    # a bare "yes" with nothing pending never powers anything off
    brain, calls = make_brain()
    r = run(brain, "yes")
    assert not r.handled and not calls
    # compound commands never include power actions
    brain, calls = make_brain()
    run(brain, "open notepad and shutdown")
    assert not any(c[0] == "power_action" for c in calls)


def test_hindi_replies():
    brain, _ = make_brain()
    assert "खोल दिया" in run(brain, "नोटपैड खोलो").reply
    assert "kar diya" in run(brain, "volume 30 karo").reply


def test_close_it_uses_last_app():
    brain, calls = make_brain()
    run(brain, "open notepad")
    run(brain, "close it")
    assert calls[-1][0] == "close_application" and calls[-1][1]["app_name"] == "notepad"


def test_stats_count_saved_calls():
    brain, _ = make_brain()
    run(brain, "open notepad")
    run(brain, "hello")
    r = run(brain, "explain recursion")
    assert not r.handled
    brain.note_ai()  # what core.py does when the request really goes to the LLM
    s = brain.stats()
    assert s["saved"] == 2 and s["local"] == 2 and s["ai"] == 1 and s["pct"] == 67


def test_timer_fires_notifier():
    async def scenario():
        brain, _ = make_brain()
        got = []

        async def notify(msg):
            got.append(msg)

        brain.notifiers.add(notify)
        brain._schedule(0.05, "Time's up.")
        await asyncio.sleep(0.15)
        return got

    assert asyncio.run(scenario()) == ["Time's up."]


def test_live_routes():
    brain, _ = make_brain()
    r = run(brain, "what's the weather")
    assert r.handled and r.route == "live" and r.reply == "Kanpur|0: 24°C"
    assert run(brain, "weather in London").reply.lower() == "london|0: 24°c"
    assert run(brain, "kanpur ka mausam").reply.lower() == "kanpur|0: 24°c"
    assert run(brain, "weather forecast for tomorrow in new delhi").reply.lower() == "new delhi|1: 24°c"
    assert run(brain, "weather for tomorrow").reply == "Kanpur|1: 24°C"          # no city -> default
    assert run(brain, "will it rain tomorrow").reply == "Kanpur|1: 24°C"
    assert "Headline one" in run(brain, "what's the news").reply
    assert "Headline one" in run(brain, "latest news").reply
    assert run(brain, "news about ai").reply.startswith("Latest on ai")
    assert run(brain, "usd to inr").reply.startswith("1.0 USD")
    assert run(brain, "100 euros to rupees").reply.startswith("100.0 EUR")
    assert run(brain, "bitcoin price").reply == "bitcoin: $1"
    assert run(brain, "who is virat kohli").reply.startswith("Virat Kohli: Virat Kohli is a thing.")
    assert "third sentence" not in run(brain, "who is virat kohli").reply   # two sentences max
    assert run(brain, "time in london").handled


def test_live_rag_passes_context_to_llm():
    brain, _ = make_brain()
    for q in ("who won the match last night", "who is the current prime minister of india", "who is the pm"):
        r = run(brain, q)
        assert not r.handled and "Headline one" in r.context, q


def test_live_failure_falls_back_to_llm_with_a_note():
    async def dead(*a, **k):
        return None

    saved = live.weather
    live.weather = dead
    try:
        brain, _ = make_brain()
        r = run(brain, "what's the weather")
        assert not r.handled and "failed" in r.context
    finally:
        live.weather = saved


def test_wants_tools():
    brain, _ = make_brain()
    assert brain.wants_tools("yes")                                   # short follow-up keeps tools
    assert brain.wants_tools("the second one")
    assert brain.wants_tools("write a script and open it in vs code")
    assert brain.wants_tools("go to the login page and fill the form")
    assert brain.wants_tools("kuch music bajao yaar")
    assert not brain.wants_tools("explain how transformers work in simple terms")
    assert not brain.wants_tools("what is the difference between a list and a tuple")


def test_polish():
    brain, calls = make_brain()
    assert run(brain, "thanks edith").route == "smalltalk"
    assert run(brain, "sleep").reply == "Put the PC to sleep? Say yes to confirm."
    assert run(brain, "yaad rakho ki kal exam hai").handled and calls[-1] == ("save_note", {"text": "kal exam hai"})
    run(brain, "go to github")
    assert calls[-1][0] == "open_website"
    brain, calls = make_brain()
    run(brain, "open chrome and go to github")
    assert [c[0] for c in calls] == ["open_application", "open_website"]
    assert run(brain, "square root of 144").reply == "square root of 144 = 12"
    assert run(brain, "cancel my timers").reply == "No active timers."
    assert "AM" not in run(brain, "kitne baje hain").reply


if __name__ == "__main__":
    fakes.install()
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok ", name)
"""
Integration tests: the core's routing between brain and LLM, history trimming, local-only
mode, and the real main.py WebSocket protocol (via FastAPI's TestClient).

No network, no real tools, no audio, no API keys, and nothing is written to your real
data/ folder - storage is redirected to a temp directory before anything imports it.

Run from the project root:   python -m pytest tests -q
"""

import asyncio
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---- redirect storage BEFORE anything creates a MemoryStore -------------------------------
from config import Config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="edith_test_"))
Config.DATA_DIR = _TMP
Config.MEMORY_FILE = _TMP / "memory.json"
Config.NOTES_FILE = _TMP / "notes.txt"
Config.SCREENSHOT_DIR = _TMP / "screenshots"
Config.LOG_FILE = _TMP / "logs" / "edith.log"

from agent.core import EdithAgent  # noqa: E402
from memory.store import MemoryStore, has_tool_traces, trim_history  # noqa: E402
from tests.test_brain import make_brain  # noqa: E402


class FakeProvider:
    name = "fake"

    def __init__(self):
        self.calls = []

    async def run_turn(self, history, user_text, system_prompt, on_tool_call, on_state, use_tools=True):
        self.calls.append({"user_text": user_text, "system_prompt": system_prompt, "use_tools": use_tools, "history": list(history)})
        on_state("thinking", "")
        return "AI answer", list(history) + [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": "AI answer"},
        ]


def make_agent(provider="default", brain="default"):
    prov = FakeProvider() if provider == "default" else provider
    brn = make_brain()[0] if brain == "default" else brain
    return EdithAgent(provider=prov, brain=brn, memory=MemoryStore()), prov


def respond(agent, text):
    return asyncio.run(agent.respond(text))


# ---------------------------------------------------------------------------------------------
# core routing
# ---------------------------------------------------------------------------------------------

def test_local_requests_never_reach_the_llm():
    agent, prov = make_agent()
    for text, route in [("open notepad", "task"), ("hello", "smalltalk"), ("what's the weather", "live"), ("25 * 4", "task")]:
        turn = respond(agent, text)
        assert turn.route == route and turn.text, text
    assert prov.calls == []
    assert agent.brain.stats()["ai"] == 0 and agent.brain.stats()["pct"] == 100


def test_questions_reach_the_llm_without_tool_schemas():
    agent, prov = make_agent()
    turn = respond(agent, "explain how transformers work in simple terms")
    assert turn.route == "ai" and turn.text == "AI answer"
    assert len(prov.calls) == 1 and prov.calls[0]["use_tools"] is False
    assert agent.brain.stats()["ai"] == 1


def test_action_like_requests_keep_tools():
    agent, prov = make_agent()
    respond(agent, "write a script and open it in vs code")
    assert prov.calls[-1]["use_tools"] is True
    respond(agent, "yes")                                  # short follow-ups keep tools too
    assert prov.calls[-1]["use_tools"] is True


def test_slim_calls_can_be_switched_off():
    from config import config

    agent, prov = make_agent()
    config.BRAIN_SLIM_CALLS = False
    try:
        respond(agent, "explain how transformers work in simple terms")
    finally:
        config.BRAIN_SLIM_CALLS = True
    assert prov.calls[-1]["use_tools"] is True


def test_tools_stay_on_while_history_has_tool_calls():
    agent, prov = make_agent()
    agent.memory.set_history([
        {"role": "user", "content": "do a thing"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "x", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]},
        {"role": "assistant", "content": "done"},
    ])
    respond(agent, "explain how transformers work in simple terms")
    assert prov.calls[-1]["use_tools"] is True


def test_live_context_and_local_history_reach_the_llm():
    agent, prov = make_agent()
    respond(agent, "open notepad")
    respond(agent, "who won the match last night")
    prompt = prov.calls[-1]["system_prompt"]
    assert "Headline one" in prompt                      # live headlines for this request
    assert "open notepad" in prompt                      # the LLM is told what was already done locally


def test_local_turns_are_logged_for_continuity():
    agent, _ = make_agent()
    respond(agent, "what is 7 times 6")
    assert "7 times 6 = 42" in agent.memory.recent_summary()


def test_local_only_mode_without_a_provider():
    agent, _ = make_agent(provider=None)
    assert respond(agent, "hello").route == "smalltalk"
    assert respond(agent, "open notepad").route == "task"
    turn = respond(agent, "explain recursion in a few sentences")
    assert turn.route == "error" and "local commands" in turn.text


def test_brain_can_be_disabled():
    agent, prov = make_agent(brain=None)
    turn = respond(agent, "open notepad")
    assert turn.route == "ai" and len(prov.calls) == 1 and prov.calls[0]["use_tools"] is True


# ---------------------------------------------------------------------------------------------
# history trimming
# ---------------------------------------------------------------------------------------------

def _anthropic_history(turns):
    h = []
    for i in range(turns):
        h += [
            {"role": "user", "content": f"q{i}"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "n", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "r"}]},
            {"role": "assistant", "content": [{"type": "text", "text": f"a{i}"}]},
        ]
    return h


def test_trim_cuts_only_at_turn_boundaries():
    h = _anthropic_history(5)
    t = trim_history(h, 2)
    assert t[0] == {"role": "user", "content": "q3"} and len(t) == 8
    assert trim_history(h, 10) is h and trim_history(h, 0) is h and trim_history([], 3) == []


def test_trim_keeps_groq_system_message():
    h = [{"role": "system", "content": "sys"}] + _anthropic_history(4)
    t = trim_history(h, 1)
    assert t[0]["role"] == "system" and t[1] == {"role": "user", "content": "q3"}


def test_trim_handles_gemini_objects():
    def text_turn(role, s):
        return SimpleNamespace(role=role, parts=[SimpleNamespace(text=s, function_call=None, function_response=None)])

    def call(role, kind):
        return SimpleNamespace(role=role, parts=[SimpleNamespace(
            text=None,
            function_call=SimpleNamespace(name="x") if kind == "call" else None,
            function_response=SimpleNamespace(name="x") if kind == "resp" else None,
        )])

    h = []
    for i in range(3):
        h += [text_turn("user", f"q{i}"), call("model", "call"), call("user", "resp"), text_turn("model", f"a{i}")]
    t = trim_history(h, 1)
    assert len(t) == 4 and t[0].parts[0].text == "q2"


def test_trim_handles_openai_responses_items():
    h = []
    for i in range(3):
        h += [
            {"role": "user", "content": f"q{i}"},
            SimpleNamespace(type="function_call", name="x"),           # SDK output objects
            {"type": "function_call_output", "call_id": "c", "output": "ok"},
            SimpleNamespace(type="message", role="assistant"),
        ]
    t = trim_history(h, 2)
    assert t[0] == {"role": "user", "content": "q1"} and len(t) == 8


def test_has_tool_traces_in_every_shape():
    assert has_tool_traces(_anthropic_history(1))
    assert has_tool_traces([{"role": "tool", "content": "x"}])
    assert has_tool_traces([{"role": "assistant", "tool_calls": [{}]}])
    assert has_tool_traces([{"type": "function_call_output", "output": "x"}])
    assert has_tool_traces([SimpleNamespace(type="function_call")])
    assert has_tool_traces([SimpleNamespace(role="model", parts=[SimpleNamespace(function_call=object(), function_response=None)])])
    assert not has_tool_traces([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
    assert not has_tool_traces([])


# ---------------------------------------------------------------------------------------------
# main.py WebSocket protocol
# ---------------------------------------------------------------------------------------------

def _load_main():
    """Imports main.py with the voice modules stubbed (no mic, no audio, no TTS network) and
    an agent that has no LLM, so only local routes can run."""
    stt = types.ModuleType("voice.stt")
    tts = types.ModuleType("voice.tts")

    async def listen_once():
        return "what's 6 times 7"

    async def synthesize(text):
        return b""

    stt.listen_once, tts.synthesize = listen_once, synthesize
    pkg = types.ModuleType("voice")
    pkg.stt, pkg.tts = stt, tts
    sys.modules.update({"voice": pkg, "voice.stt": stt, "voice.tts": tts})

    import main

    main.EdithAgent = lambda: EdithAgent(provider=None, brain=make_brain()[0], memory=MemoryStore())
    return main


def _collect_until(ws, stop, limit=12):
    seen = []
    for _ in range(limit):
        msg = ws.receive_json()
        seen.append(msg)
        if stop(msg, seen):
            return seen
    raise AssertionError(f"never saw the expected message; got {[m['type'] for m in seen]}")


def test_websocket_protocol():
    from starlette.testclient import TestClient

    main = _load_main()
    with TestClient(main.app) as client:
        with client.websocket_connect("/ws") as hud:
            hud.send_json({"type": "hud_ready"})
            seen = _collect_until(hud, lambda m, s: {"stats", "weather", "vitals"} <= {x["type"] for x in s})
            stats = next(m for m in seen if m["type"] == "stats")
            assert stats["enabled"] is True and stats["total"] == 0
            assert next(m for m in seen if m["type"] == "weather")["text"].startswith("Kanpur")
            assert "cpu" in next(m for m in seen if m["type"] == "vitals")

            # typed command -> local task, with route + updated stats
            hud.send_json({"type": "text", "text": "what's 12 times 12"})
            seen = _collect_until(hud, lambda m, s: m == {"type": "state", "state": "idle", "detail": ""})
            reply = next(m for m in seen if m["type"] == "response")
            assert reply == {"type": "response", "text": "12 times 12 = 144", "route": "task"}
            assert next(m for m in seen if m["type"] == "stats")["local"] >= 1

            # ordering: the final "idle" must be the LAST state update of a turn. A late "speaking"
            # arriving after it would leave the HUD stuck on "Speaking" when there is no audio.
            hud.send_json({"type": "get_stats"})
            late = _collect_until(hud, lambda m, s: m["type"] == "stats")
            assert not any(m.get("type") == "state" for m in late), late

            # voice path goes through the same brain
            hud.send_json({"type": "listen"})
            seen = _collect_until(hud, lambda m, s: m == {"type": "state", "state": "idle", "detail": ""})
            assert next(m for m in seen if m["type"] == "heard")["text"] == "what's 6 times 7"
            assert next(m for m in seen if m["type"] == "response")["text"] == "6 times 7 = 42"

            # no LLM configured -> clear message, route "error", connection survives
            hud.send_json({"type": "text", "text": "explain recursion in a few sentences"})
            seen = _collect_until(hud, lambda m, s: m == {"type": "state", "state": "idle", "detail": ""})
            reply = next(m for m in seen if m["type"] == "response")
            assert reply["route"] == "error" and "local commands" in reply["text"]

            # timers fire as notices on the HUD
            hud.send_json({"type": "text", "text": "set a timer for 1 second"})
            seen = _collect_until(hud, lambda m, s: m["type"] == "notice", limit=20)
            assert seen[-1]["text"] == "Time's up."

            # the pinch-volume gesture still bypasses everything
            hud.send_json({"type": "set_volume", "level": 30})
            seen = _collect_until(hud, lambda m, s: m["type"] == "volume_ack")
            assert seen[-1]["level"] == 30

        # a plain client (like voice/wake_word.py) never gets vitals, weather or notices
        with client.websocket_connect("/ws") as plain:
            plain.send_json({"type": "text", "text": "hello"})
            seen = _collect_until(plain, lambda m, s: m == {"type": "state", "state": "idle", "detail": ""})
            assert {m["type"] for m in seen} <= {"state", "response", "stats"}


def test_final_idle_is_the_last_state_over_a_real_socket():
    """Regression: state updates used to be fire-and-forget tasks. Over uvicorn's real socket
    (whose sends often don't yield) a late "speaking" could land AFTER the final "idle", leaving
    the HUD stuck on "Speaking" whenever there was no audio to play. TestClient can't show this
    because its in-memory transport yields on every send, so this uses a real server."""
    import json
    import socket
    import threading
    import time

    import pytest

    pytest.importorskip("websockets")
    import uvicorn
    from websockets.sync.client import connect

    main = _load_main()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        with connect(f"ws://127.0.0.1:{port}/ws") as ws:
            for text in ("what's 2 plus 2", "hello", "what's the weather", "open notepad and play lo-fi"):
                ws.send(json.dumps({"type": "text", "text": text}))
                while json.loads(ws.recv(timeout=5)) != {"type": "state", "state": "idle", "detail": ""}:
                    pass
                ws.send(json.dumps({"type": "get_stats"}))
                tail = []
                while True:
                    msg = json.loads(ws.recv(timeout=5))
                    if msg["type"] == "stats":
                        break
                    tail.append(msg)
                assert not [m for m in tail if m["type"] == "state"], (text, tail)
    finally:
        server.should_exit = True
        thread.join(5)


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
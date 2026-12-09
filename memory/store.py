# Two layers of memory, kept deliberately separate:

# 1. Live session history — the exact list of API message blocks (including
#    tool_use/tool_result) needed for the current conversation's tool loop.
#    Lives in memory only; resets when EDITH restarts, same as a fresh
#    conversation with any assistant. Raw tool-call blocks aren't JSON-clean,
#    so this layer is intentionally not persisted.

# 2. Persistent text log — a plain-text record of what was actually said (no
#    tool internals), written to disk so EDITH can recall the gist of past
#    sessions on startup. This is the seed of the "memory and personality"
#    phase on the roadmap — a fuller long-term memory (facts, preferences,
#    embeddings/search) can be layered on top of this log later without
#    changing the interface other callers use.

import json
from datetime import datetime
from typing import Any

from config import config

MAX_TEXT_LOG_ENTRIES = 500


def _is_turn_start(item: Any) -> bool:
    """True for a real user message (plain text) - not a tool_result / function output.
    Works on all four providers' history shapes: dicts (Anthropic, OpenAI, Groq) and
    Gemini Content objects."""
    if isinstance(item, dict):
        return item.get("role") == "user" and isinstance(item.get("content"), str)
    if getattr(item, "role", None) != "user":
        return False
    parts = getattr(item, "parts", None) or []
    return (
        bool(parts)
        and any(getattr(p, "text", None) for p in parts)
        and not any(getattr(p, "function_response", None) for p in parts)
    )


def has_tool_traces(history: list[Any]) -> bool:
    """True if any tool call/result is in the history (every provider's format)."""
    for item in history:
        if isinstance(item, dict):
            if item.get("role") == "tool" or item.get("tool_calls") or item.get("type") in ("function_call", "function_call_output"):
                return True
            content = item.get("content")
            if isinstance(content, list):
                for block in content:
                    kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                    if kind in ("tool_use", "tool_result"):
                        return True
        else:
            if getattr(item, "type", None) == "function_call":
                return True
            for part in getattr(item, "parts", None) or []:
                if getattr(part, "function_call", None) or getattr(part, "function_response", None):
                    return True
            content = getattr(item, "content", None)
            if isinstance(content, list) and any(getattr(b, "type", None) == "tool_use" for b in content):
                return True
    return False


def trim_history(history: list[Any], max_turns: int) -> list[Any]:
    """Keeps the last `max_turns` user turns, cutting only at a turn boundary so a
    tool_use is never separated from its tool_result. Without this the whole history
    is re-sent (and re-billed) on every call, forever."""
    if max_turns <= 0 or not history:
        return history
    starts = [i for i, item in enumerate(history) if _is_turn_start(item)]
    if len(starts) <= max_turns:
        return history
    cut = starts[-max_turns]
    first = history[0]
    keep_system = cut > 0 and isinstance(first, dict) and first.get("role") == "system"
    return ([first] if keep_system else []) + history[cut:]


class MemoryStore:
    def __init__(self):
        self._live_history: list[dict[str, Any]] = []
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not config.MEMORY_FILE.exists():
            config.MEMORY_FILE.write_text("[]", encoding="utf-8")

    # live, in-process history (used directly in the API loop)

    def get_history(self) -> list[dict[str, Any]]:
        return self._live_history

    def set_history(self, history: list[dict[str, Any]]) -> None:
        self._live_history = history

    # durable plain-text log (used for continuity across restarts)

    def log_turn(self, role: str, text: str) -> None:
        if not text:
            return
        entries = self._read_log()
        entries.append(
            {"role": role, "text": text, "ts": datetime.now().isoformat(timespec="seconds")}
        )
        entries = entries[-MAX_TEXT_LOG_ENTRIES:]
        config.MEMORY_FILE.write_text(json.dumps(entries, indent=2), encoding="utf-8")

    def recent_summary(self, n: int = 6) -> str:
        entries = self._read_log()[-n:]
        if not entries:
            return ""
        return "\n".join(f"{e['role']}: {e['text']}" for e in entries)

    def _read_log(self) -> list[dict[str, Any]]:
        try:
            return json.loads(config.MEMORY_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, FileNotFoundError):
            return []
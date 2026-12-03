# The reasoning core.

# Every request goes to the local brain first (agent/brain.py). The brain
# runs tasks, answers live-data questions from free public APIs and handles
# small talk without any LLM call. Only what it can't (or shouldn't) answer
# itself reaches the LLM, through a provider (see agent/providers.py), so the
# provider can still be swapped with one config value. Persona, memory and
# tool dispatch are identical no matter which provider is underneath.

# If no LLM is configured at all, EDITH still starts: the brain keeps handling
# local commands and live data, and open-ended questions get a plain message
# explaining what's missing.


from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from agent import tools
from agent.brain import Brain
from agent.persona import SYSTEM_PROMPT
from agent.providers import build_provider
from config import config
from memory.store import MemoryStore, has_tool_traces, trim_history

StateCallback = Optional[Callable[[str, str], None]]

_AUTO = object()


@dataclass
class Turn:
    text: str    # what the HUD shows
    speech: str  # what gets spoken (can be shorter than the text)
    route: str   # "task" | "live" | "smalltalk" | "ai" | "error"


class EdithAgent:
    def __init__(self, provider: Any = _AUTO, brain: Any = _AUTO, memory: Any = _AUTO):
        self.memory = MemoryStore() if memory is _AUTO else memory
        if brain is _AUTO:
            brain = Brain(default_city=config.DEFAULT_CITY) if config.BRAIN_ENABLED else None
        self.brain: Optional[Brain] = brain

        self.provider = None
        self.provider_error = ""
        if provider is _AUTO:
            try:
                self.provider = build_provider()
            except Exception as exc:  # noqa: BLE001  (missing key, missing SDK, bad provider name)
                self.provider_error = str(exc)
        else:
            self.provider = provider
        self._seeded_recap = False

    def _system_prompt(self, extra: str = "") -> str:
        """Base persona, plus a one-time recap of recent past sessions, plus what
        the brain handled locally (the LLM never saw those turns) and any live
        data it fetched for this request."""
        parts = [SYSTEM_PROMPT]
        if not self._seeded_recap:
            self._seeded_recap = True
            recap = self.memory.recent_summary()
            if recap:
                parts.append(
                    "For continuity, here is a short excerpt of the end of your last "
                    "session with this user. Use it only if relevant — don't bring "
                    f"it up unprompted:\n{recap}"
                )
        if self.brain:
            local = self.brain.recent_context()
            if local:
                parts.append(local)
        if extra:
            parts.append(extra)
        return "\n\n".join(parts)

    async def respond(self, user_text: str, on_state: StateCallback = None) -> Turn:
        def emit(state: str, detail: str = "") -> None:
            if on_state:
                on_state(state, detail)

        emit("thinking", "")

        # 1. The brain decides whether this needs an LLM at all.
        extra_context = ""
        if self.brain:
            result = await self.brain.handle(user_text)
            if result.handled:
                self.memory.log_turn("user", user_text)
                self.memory.log_turn("assistant", result.reply)
                emit("speaking", result.reply)
                return Turn(result.reply, result.speech or result.reply, result.route)
            extra_context = result.context

        # 2. It needs the LLM - but there may not be one.
        if self.provider is None:
            reason = f" ({self.provider_error})" if self.provider_error else ""
            text = (
                "My AI model isn't connected, so I can only run local commands right now"
                f"{reason} Try \"open notepad\", \"what's the weather\" or \"set a timer for 5 minutes\"."
            )
            emit("speaking", text)
            return Turn(text, text, "error")

        # 3. The LLM call. History is trimmed to a bounded window, and plain
        #    conversational questions go out without the tool schemas.
        history = trim_history(self.memory.get_history(), config.MAX_HISTORY_TURNS)
        use_tools = True
        if (
            self.brain
            and config.BRAIN_SLIM_CALLS
            and not has_tool_traces(history)
            and not self.brain.wants_tools(user_text)
        ):
            use_tools = False

        if self.brain:
            self.brain.note_ai()
        final_text, new_history = await self.provider.run_turn(
            history=history,
            user_text=user_text,
            system_prompt=self._system_prompt(extra_context),
            on_tool_call=lambda name, tool_input: tools.run_tool(name, tool_input),
            on_state=emit,
            use_tools=use_tools,
        )

        self.memory.set_history(trim_history(new_history, config.MAX_HISTORY_TURNS))
        self.memory.log_turn("user", user_text)
        self.memory.log_turn("assistant", final_text)
        emit("speaking", final_text)
        text = final_text or "Done."
        return Turn(text, text, "ai")
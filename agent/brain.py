"""
EDITH's brain — a local router that decides, for every request, whether an
LLM call is needed at all.

    user text
       |
       v
  +---------+   yes    +------------------------------------------+
  | pending |--------->| confirmation flow (shutdown/restart/...) |
  | confirm?|          +------------------------------------------+
  +----+----+
       | no
       v
  1. SMALLTALK   greetings, thanks, "who are you"        -> canned reply
  2. TASK        open/close, volume, timers, maths,      -> run the tool directly,
                 units, notes, screenshot, lock, power      reply from a template
                 (compound commands: "open X and play Y")
  3. LIVE        weather, news, currency, crypto,        -> fetch from a keyless API,
                 world time, Wikipedia                      reply from the data
     LIVE-RAG    "latest ...", "who won ..."             -> fetch headlines, then hand
                                                            them to the LLM as context
  4. AI          everything else (reasoning, writing,    -> the one case that costs
                 explanations, anything ambiguous)          an API call

Design rules:
  - A rule only fires when the *whole* sentence matches an unambiguous pattern.
    "what is RAM" is a question for the LLM; "my ram" is a status check.
  - When in doubt the brain defers to the LLM. A wasted API call is cheap; a
    wrong local action (or a confidently wrong canned answer) is not.
  - Local tool failures are reported verbatim (they already say how to fix
    themselves, e.g. "pip install pycaw").
"""

from __future__ import annotations

import ast
import asyncio
import operator
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from agent import live

# ----------------------------------------------------------------------------
# Result type
# ----------------------------------------------------------------------------


@dataclass
class BrainResult:
    handled: bool                 # True -> reply is final, skip the LLM
    reply: str = ""               # text shown in the HUD
    speech: str = ""              # text spoken aloud (defaults to reply)
    route: str = "ai"             # task | live | smalltalk | ai
    context: str = ""             # extra context for the LLM when handled=False


# ----------------------------------------------------------------------------
# Language detection + reply templates (English / Hindi / Hinglish)
# ----------------------------------------------------------------------------

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_HINGLISH = {
    "kholo", "khol", "karo", "batao", "bata", "kya", "hai", "hain", "mujhe", "mera", "meri",
    "kitna", "kitni", "chalao", "bajao", "dikhao", "nahi", "haan", "abhi", "mausam", "bhai",
    "yaar", "kaise", "kaun", "kijiye", "dijiye", "rakho", "lagao", "badhao", "kam", "baad",
    "aur", "phir", "mein", "ka", "ki", "ke",
}
_HINGLISH_STRONG = _HINGLISH - {"aur", "mein", "ka", "ki", "ke", "kam", "baad", "phir"}


def detect_lang(text: str) -> str:
    """'hi' (Devanagari), 'hl' (romanized Hindi-English mix) or 'en'."""
    if _DEVANAGARI.search(text):
        return "hi"
    words = set(re.findall(r"[a-z]+", text.lower()))
    return "hl" if words & _HINGLISH_STRONG else "en"


T: dict[str, dict[str, str]] = {
    "opened": {"en": "Opened {x}.", "hi": "{x} खोल दिया।", "hl": "{x} khol diya."},
    "closed": {"en": "Closed {x}.", "hi": "{x} बंद कर दिया।", "hl": "{x} band kar diya."},
    "searching": {"en": "Searching for {x}.", "hi": "{x} खोज रहा हूँ।", "hl": "{x} search kar raha hoon."},
    "playing": {"en": "Opening {x} on YouTube.", "hi": "YouTube पर {x} खोल रहा हूँ।", "hl": "YouTube par {x} khol raha hoon."},
    "volume_set": {"en": "Volume {x}%.", "hi": "वॉल्यूम {x}% कर दिया।", "hl": "Volume {x}% kar diya."},
    "muted": {"en": "Muted.", "hi": "म्यूट कर दिया।", "hl": "Mute kar diya."},
    "unmuted": {"en": "Unmuted.", "hi": "अनम्यूट कर दिया।", "hl": "Unmute kar diya."},
    "brightness": {"en": "Brightness {x}%.", "hi": "ब्राइटनेस {x}% कर दी।", "hl": "Brightness {x}% kar di."},
    "locked": {"en": "Locked.", "hi": "लॉक कर दिया।", "hl": "Lock kar diya."},
    "confirm": {"en": "{x} Say yes to confirm.", "hi": "{x} पक्का करने के लिए हाँ बोलिए।", "hl": "{x} Confirm karne ke liye haan bolo."},
    "cancelled": {"en": "Cancelled.", "hi": "रद्द कर दिया।", "hl": "Cancel kar diya."},
    "timer_set": {"en": "Timer set for {x}.", "hi": "{x} का टाइमर लगा दिया।", "hl": "{x} ka timer laga diya."},
    "reminder_set": {"en": "I'll remind you in {x}.", "hi": "{x} बाद याद दिला दूँगा।", "hl": "{x} baad yaad dila dunga."},
    "timer_done": {"en": "Time's up.", "hi": "समय पूरा हुआ।", "hl": "Time khatam."},
    "reminder_fire": {"en": "Reminder: {x}.", "hi": "याद दिलाना था: {x}।", "hl": "Yaad dilana tha: {x}."},
    "no_timers": {"en": "No active timers.", "hi": "कोई टाइमर चालू नहीं है।", "hl": "Koi timer chalu nahi hai."},
    "timers_cleared": {"en": "Cleared {x} timer(s).", "hi": "{x} टाइमर हटा दिए।", "hl": "{x} timer hata diye."},
    "noted": {"en": "Noted.", "hi": "नोट कर लिया।", "hl": "Note kar liya."},
    "no_notes": {"en": "No notes saved yet.", "hi": "अभी कोई नोट नहीं है।", "hl": "Abhi koi note nahi hai."},
    "time": {"en": "It's {x}.", "hi": "अभी {x} बजे हैं।", "hl": "Abhi {x} baje hain."},
    "date": {"en": "{x}.", "hi": "आज {x} है।", "hl": "Aaj {x} hai."},
    "empty": {"en": "I'm here.", "hi": "मैं यहाँ हूँ।", "hl": "Main yahin hoon."},
    "stats": {
        "en": "{local} handled locally, {live} from live data, {ai} sent to the AI model. That's {pct}% of requests without an LLM call.",
        "hi": "{local} लोकल, {live} लाइव डेटा से, {ai} AI मॉडल को भेजे। यानी {pct}% रिक्वेस्ट बिना LLM कॉल के।",
        "hl": "{local} local, {live} live data se, {ai} AI model ko gaye. Matlab {pct}% requests bina LLM call ke.",
    },
}

_POWER_Q = {
    "shutdown": {"en": "Shut down the PC?", "hi": "PC बंद करूँ?", "hl": "PC band karoon?"},
    "restart": {"en": "Restart the PC?", "hi": "PC रीस्टार्ट करूँ?", "hl": "PC restart karoon?"},
    "sleep": {"en": "Put the PC to sleep?", "hi": "PC को स्लीप पर डालूँ?", "hl": "PC ko sleep par daaloon?"},
}


def t(key: str, lang: str, **kw: Any) -> str:
    return T[key].get(lang, T[key]["en"]).format(**kw)


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

_FAIL = re.compile(
    r"couldn't|can't|cannot|needs:|isn't installed|not found|failed|only supports|"
    r"unknown|no running process|no element|not executed",
    re.I,
)


def _failed(result: str) -> bool:
    return bool(_FAIL.search(result or ""))


_NUM = (
    r"(?:\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|"
    r"twenty|thirty|forty|fifty|sixty|half an?)"
)
_UNIT = r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|सेकंड|मिनट|घंटे|घंटा|ghante|ghanta)"
_WORD_NUM = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
}


def _to_seconds(n: str, unit: str) -> float:
    n = n.strip().lower()
    value = 0.5 if n.startswith("half") else float(_WORD_NUM.get(n, n))
    u = unit.lower()
    if u.startswith("sec") or u == "सेकंड":
        return value
    if u.startswith("min") or u == "मिनट":
        return value * 60
    return value * 3600


def _human_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds >= 3600 and seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''}"
    if seconds >= 60 and seconds % 60 == 0:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''}"
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    m, s = divmod(seconds, 60)
    return f"{m} min {s} sec"


def _fmt_num(v: float) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return f"{v:.10g}"


# -- safe arithmetic ---------------------------------------------------------

_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv,
    ast.Pow: operator.pow,
}


def _safe_eval(expr: str) -> float:
    def ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = ev(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
                raise ValueError("exponent too large")
            return _BIN_OPS[type(node.op)](left, right)
        raise ValueError("unsupported expression")

    return ev(ast.parse(expr, mode="eval"))


_MATH_PREFIX = re.compile(
    r"^(?:what(?:'s| is)|calculate|calc|compute|solve|evaluate|how much is|how much|tell me|find)\s+"
)


def _test_math(s: str) -> Optional[dict]:
    e = _MATH_PREFIX.sub("", s).replace(",", "")
    num = r"(\d+(?:\.\d+)?)"
    e = re.sub(rf"{num}\s*(?:%|percent)\s*of\s*{num}", r"(\1/100*\2)", e)
    e = re.sub(rf"(?:square root|sqrt)(?: of)?\s*{num}", r"(\1**0.5)", e)
    e = re.sub(rf"{num}\s*squared", r"(\1**2)", e)
    e = re.sub(rf"{num}\s*cubed", r"(\1**3)", e)
    for pattern, sym in (
        (r"\bplus\b", "+"), (r"\bminus\b", "-"),
        (r"\b(?:times|multiplied by|into)\b", "*"), (r"\b(?:divided by|over)\b", "/"),
        (r"\bmod(?:ulo)?\b", "%"), (r"\b(?:to the power of|raised to)\b", "**"),
        (r"\^", "**"), ("×", "*"), ("÷", "/"),
    ):
        e = re.sub(pattern, sym, e)
    e = re.sub(r"(?<=\d)\s*x\s*(?=\d)", "*", e).strip().rstrip("=?").strip()
    if not re.fullmatch(r"[\d\s.+\-*/()%]+", e):
        return None
    if not re.search(r"\d", e) or not re.search(r"[+\-*/%]", e):
        return None
    if re.fullmatch(r"\d{1,4}-\d{1,2}-\d{1,4}", e):  # looks like a date, not a sum
        return None
    try:
        value = _safe_eval(e)
    except Exception:  # noqa: BLE001
        return None
    shown = re.sub(r"\s+", " ", _MATH_PREFIX.sub("", s)).strip().rstrip("=?").strip()
    return {"expr": shown, "value": _fmt_num(value)}


# -- unit conversion ---------------------------------------------------------

_UNIT_TABLE: dict[str, tuple[str, float]] = {}


def _register(dim: str, factor: float, *names: str) -> None:
    for n in names:
        _UNIT_TABLE[n] = (dim, factor)


_register("len", 1, "m", "meter", "meters", "metre", "metres")
_register("len", 1000, "km", "kms", "kilometer", "kilometers", "kilometre", "kilometres")
_register("len", 0.01, "cm", "centimeter", "centimeters", "centimetre", "centimetres")
_register("len", 0.001, "mm", "millimeter", "millimeters")
_register("len", 1609.344, "mi", "mile", "miles")
_register("len", 0.3048, "ft", "foot", "feet")
_register("len", 0.0254, "inch", "inches")
_register("len", 0.9144, "yd", "yard", "yards")
_register("mass", 1, "kg", "kgs", "kilo", "kilos", "kilogram", "kilograms")
_register("mass", 0.001, "g", "gram", "grams")
_register("mass", 0.45359237, "lb", "lbs", "pound", "pounds")
_register("mass", 0.0283495, "oz", "ounce", "ounces")
_register("vol", 1, "l", "liter", "liters", "litre", "litres")
_register("vol", 0.001, "ml", "milliliter", "milliliters")
_register("vol", 3.78541, "gal", "gallon", "gallons")
_TEMP_UNITS = {"c": "c", "celsius": "c", "centigrade": "c", "f": "f", "fahrenheit": "f", "k": "k", "kelvin": "k"}

_UNITS_RX = re.compile(
    r"^(?:(?:what(?:'s| is)|convert|how much is)\s+)?(?P<n>-?\d+(?:\.\d+)?)\s*(?P<a>[a-z]+)\s+(?:to|in|into)\s+(?P<b>[a-z]+)$"
)


def _test_units(s: str) -> Optional[dict]:
    m = _UNITS_RX.match(s.replace("°", ""))
    if not m:
        return None
    n, a, b = float(m["n"]), m["a"], m["b"]
    if a in _TEMP_UNITS and b in _TEMP_UNITS:
        src, dst = _TEMP_UNITS[a], _TEMP_UNITS[b]
        c = {"c": n, "f": (n - 32) * 5 / 9, "k": n - 273.15}[src]
        out = {"c": c, "f": c * 9 / 5 + 32, "k": c + 273.15}[dst]
    elif a in _UNIT_TABLE and b in _UNIT_TABLE and _UNIT_TABLE[a][0] == _UNIT_TABLE[b][0]:
        out = n * _UNIT_TABLE[a][1] / _UNIT_TABLE[b][1]
    else:
        return None
    return {"text": f"{_fmt_num(n)} {a} = {_fmt_num(round(out, 4))} {b}", "value": _fmt_num(round(out, 4)), "unit": b}


# -- targets (apps / sites) --------------------------------------------------

_HI_ALIASES = {
    "नोटपैड": "notepad", "कैलकुलेटर": "calculator", "क्रोम": "chrome", "यूट्यूब": "youtube",
    "गूगल": "google", "सेटिंग्स": "settings", "पेंट": "paint", "वर्ड": "word",
    "एक्सेल": "excel", "स्पॉटिफाई": "spotify", "कैमरा": "camera", "जीमेल": "gmail",
    "गिटहब": "github", "फाइल एक्सप्लोरर": "file explorer", "टास्क मैनेजर": "task manager",
}
EXTRA_SITES = {
    "instagram": "https://www.instagram.com", "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com", "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai", "stackoverflow": "https://stackoverflow.com",
    "stack overflow": "https://stackoverflow.com", "leetcode": "https://leetcode.com",
    "kaggle": "https://www.kaggle.com", "hackerrank": "https://www.hackerrank.com",
    "gemini": "https://gemini.google.com", "huggingface": "https://huggingface.co",
    "hugging face": "https://huggingface.co", "prime video": "https://www.primevideo.com",
    "hotstar": "https://www.hotstar.com", "flipkart": "https://www.flipkart.com",
    "google maps": "https://maps.google.com", "google drive": "https://drive.google.com",
}
_PRONOUNS = {"it", "that", "this", "isko", "ise", "usko", "use", "इसे", "इसको"}
_DOMAIN = re.compile(r"^[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.([a-z]{2,})(?:/\S*)?$")
_FILE_EXT = {"txt", "py", "pdf", "docx", "doc", "xlsx", "csv", "png", "jpg", "jpeg", "exe", "zip", "md", "json", "js", "html", "css", "mp3", "mp4"}

_YES = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|confirm|confirmed|do it|go ahead|proceed|ok|okay|haan|han|ha|haa|हाँ|हां|हा|कर दो|kar do|theek hai|ठीक है)$"
)
_NO = re.compile(
    r"^(?:no|nope|nah|cancel|stop|don'?t|abort|never ?mind|nahi|nahin|नहीं|mat karo|रहने दो|rehne do)$"
)

# ----------------------------------------------------------------------------
# Rule plumbing
# ----------------------------------------------------------------------------

Handler = Callable[[dict, str], Awaitable[Any]]


@dataclass
class Rule:
    name: str
    test: Callable[[str], Optional[dict]]
    handler: Handler
    check: Optional[Callable[[dict], bool]] = None   # extra pure validation before committing
    destructive: bool = False


def _rx(pattern: str) -> Callable[[str], Optional[dict]]:
    compiled = re.compile(pattern)

    def test(s: str) -> Optional[dict]:
        m = compiled.match(s)
        return m.groupdict() if m else None

    return test


_SPLIT = re.compile(r"\s*(?:,|\band then\b|\bthen\b|\band\b|\baur\b|\bphir\b|\bfir\b|\bऔर\b|\bफिर\b)\s*")
_FILLER_PREFIX = re.compile(r"^(?:(?:hey|ok|okay|hi|hello|yo)\s+)?(?:edith|एडिथ)\s*[,:\-]?\s*")
_POLITE_PREFIX = re.compile(
    r"^(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|i\s+(?:want|need)\s+(?:you\s+)?to\s+|"
    r"i\s+would\s+like\s+(?:you\s+)?to\s+|let'?s\s+|just\s+)"
)
_TRAILING_FILLER = re.compile(r"\s+(?:now|right now|quickly|for me|abhi|jaldi)$")

# Words that suggest a request may need EDITH's device/browser tools. Used only to decide
# whether the LLM call needs the (token-heavy) tool schemas attached - never to act on anything.
_TOOL_HINT = re.compile(
    r"\b(?:open|close|launch|start|run|play|search|google|look ?up|set|turn|lock|shut ?down|restart|reboot|sleep|"
    r"mute|unmute|volume|brightness|screenshot|screen|remember|note|notes|remind|reminder|timer|click|type|"
    r"navigate|browse|visit|website|webpage|page|browser|tab|app|application|file|folder|path|download|"
    r"battery|cpu|ram|disk|system|pc|computer|laptop|kholo|khol|karo|chalao|bajao|band|dhundho|sunao|dikhao)\b"
    r"|खोल|बंद|चला|बजा|सर्च|खोज|वॉल्यूम|ब्राइटनेस|स्क्रीनशॉट|नोट|याद|टाइमर|लॉक|फ़ाइल|फोल्डर"
)


# ----------------------------------------------------------------------------
# The brain
# ----------------------------------------------------------------------------


class Brain:
    def __init__(
        self,
        run_tool: Optional[Callable[[str, dict], Awaitable[str]]] = None,
        known_apps: Optional[dict] = None,
        known_sites: Optional[dict] = None,
        default_city: Optional[str] = None,
    ) -> None:
        if run_tool is None or known_apps is None or known_sites is None:
            from agent import tools as _tools  # imported lazily so tests can inject fakes

            run_tool = run_tool or _tools.run_tool
            known_apps = known_apps if known_apps is not None else _tools.APP_MAP
            known_sites = known_sites if known_sites is not None else _tools.SITE_MAP
        self._run = run_tool
        self.apps = dict(known_apps)
        self.sites = dict(known_sites)
        self.default_city = default_city or os.getenv("DEFAULT_CITY", "Kanpur")

        self.notifiers: set[Callable[[str], Awaitable[None]]] = set()
        self.last_app: Optional[str] = None
        self.counts = {"task": 0, "live": 0, "smalltalk": 0, "ai": 0}
        self._pending: Optional[tuple[str, float]] = None
        self._timers: set[asyncio.Task] = set()
        self._recent: deque[tuple[str, str]] = deque(maxlen=6)
        self._rules = self._build_rules()
        self._smalltalk = self._build_smalltalk()
        self._tool_words = {w for k in (*self.apps, *self.sites, *EXTRA_SITES) for w in k.split()}

    # ------------------------------------------------------------------ API

    async def handle(self, text: str) -> BrainResult:
        raw = text.strip()
        lang = detect_lang(raw)
        norm = self._normalize(raw)

        if not norm:
            return self._done("smalltalk", t("empty", lang), raw)

        # 1. A confirmation we asked for last turn (shutdown/restart/sleep).
        if self._pending:
            action, expires = self._pending
            self._pending = None
            if time.time() <= expires:
                if _YES.match(norm):
                    result = await self._tool("power_action", action=action, confirmed=True)
                    return self._done("task", result, raw)
                if _NO.match(norm):
                    return self._done("task", t("cancelled", lang), raw)
            # anything else: drop the pending action and treat this as a new request

        try:
            # 2. Small talk.
            for test, reply_fn in self._smalltalk:
                g = test(norm)
                if g is not None:
                    reply = reply_fn(lang)
                    return self._done("smalltalk", reply, raw)

            # 3. Tasks (single or compound).
            plan = self._plan_tasks(norm)
            if plan:
                texts, speeches = [], []
                for rule, g in plan:
                    out = await rule.handler(g, lang)
                    text_part, speech_part = out if isinstance(out, tuple) else (out, out)
                    texts.append(text_part)
                    speeches.append(speech_part)
                return self._done("task", " ".join(texts), raw, speech=" ".join(speeches))

            # 4. Live data.
            live_result = await self._try_live(norm, raw)
            if live_result is not None:
                return live_result
        except Exception as exc:  # noqa: BLE001
            return BrainResult(
                handled=False, route="ai",
                context=f"A local action just failed with: {exc}. Tell the user plainly if relevant.",
            )

        # 5. Everything else belongs to the LLM.
        return BrainResult(handled=False, route="ai")

    def recent_context(self) -> str:
        """Local actions the LLM never saw — injected into its system prompt."""
        if not self._recent:
            return ""
        lines = "\n".join(f"- user: {u} -> you: {r[:160]}" for u, r in list(self._recent)[-4:])
        return (
            "These recent requests were already handled locally without you "
            f"(they are not in your tool history):\n{lines}"
        )

    def note_ai(self) -> None:
        """Called by the agent each time a request actually goes to the LLM."""
        self.counts["ai"] += 1

    def wants_tools(self, text: str) -> bool:
        """Should this LLM call carry the tool schemas? False only for clearly conversational
        questions: 4+ words, no action/device vocabulary, no known app or site name. Short
        messages ("yes", "the second one") may be answers inside a tool flow, so they keep tools."""
        norm = self._normalize(text)
        if len(norm.split()) < 4 or _TOOL_HINT.search(norm):
            return True
        return bool(set(re.findall(r"[a-z0-9]+", norm)) & self._tool_words)

    def stats(self) -> dict:
        c = self.counts
        local = c["task"] + c["smalltalk"]
        total = local + c["live"] + c["ai"]
        saved = local + c["live"]
        return {
            "local": local, "live": c["live"], "ai": c["ai"], "total": total,
            "saved": saved, "pct": round(100 * saved / total) if total else 0,
        }

    # -------------------------------------------------------------- plumbing

    async def _tool(self, name: str, **kwargs: Any) -> str:
        return await self._run(name, kwargs)

    def _done(self, route: str, reply: str, raw: str, speech: str = "") -> BrainResult:
        self.counts[route] += 1
        self._recent.append((raw, reply))
        return BrainResult(handled=True, reply=reply, speech=speech or reply, route=route)

    def _normalize(self, text: str) -> str:
        s = text.strip().lower().replace("’", "'")
        s = re.sub(r"\bwhats\b", "what's", s)
        s = _FILLER_PREFIX.sub("", s)
        s = re.sub(r"\b(?:please|pls|plz|zara|jara)\b", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        s = _POLITE_PREFIX.sub("", s)
        s = re.sub(r"[?!.,;।]+$", "", s).strip()
        s = re.sub(r"[,\s]+(?:edith|एडिथ)$", "", s).strip()
        s = _TRAILING_FILLER.sub("", s)
        return s

    def _plan_tasks(self, norm: str) -> Optional[list[tuple[Rule, dict]]]:
        parts = [p.strip() for p in _SPLIT.split(norm) if p and p.strip()]
        if len(parts) > 1:
            plan = [self._match_task(p) for p in parts]
            if all(plan) and not any(rule.destructive for rule, _ in plan):  # type: ignore[union-attr]
                return plan  # type: ignore[return-value]
        single = self._match_task(norm)
        return [single] if single else None

    def _match_task(self, s: str) -> Optional[tuple[Rule, dict]]:
        for rule in self._rules:
            g = rule.test(s)
            if g is None:
                continue
            if rule.check and not rule.check(g):
                continue
            return rule, g
        return None

    def _resolve(self, raw_target: str) -> Optional[tuple[str, str, str]]:
        """-> (kind, key, label) where kind is 'app' or 'site', or None if unknown."""
        target = re.sub(r"\b(?:the|app|application|website|site|program|window|my)\b", " ", raw_target)
        target = re.sub(r"\s+", " ", target).strip()
        target = _HI_ALIASES.get(target, target)
        if target in _PRONOUNS and self.last_app:
            target = self.last_app
        if target in self.apps:
            return "app", target, target
        if target in self.sites:
            return "site", target, target
        if target in EXTRA_SITES:
            return "site", EXTRA_SITES[target], target
        m = _DOMAIN.match(target)
        if m and m.group(1) not in _FILE_EXT:
            return "site", target, target
        return None

    def _process_name(self, key: str) -> str:
        value = self.apps.get(key, key)
        if value.endswith(":"):
            return key
        return re.sub(r"\.exe$", "", value)

    # ----------------------------------------------------------- timers

    def _schedule(self, seconds: float, message: str) -> None:
        async def runner() -> None:
            await asyncio.sleep(seconds)
            await self._broadcast(message)

        task = asyncio.get_running_loop().create_task(runner())
        self._timers.add(task)
        task.add_done_callback(self._timers.discard)

    async def _broadcast(self, message: str) -> None:
        if not self.notifiers:
            print(f"[EDITH] (no client connected) {message}")
        for notify in list(self.notifiers):
            try:
                await notify(message)
            except Exception:  # noqa: BLE001
                self.notifiers.discard(notify)

    # ------------------------------------------------------------ smalltalk

    def _build_smalltalk(self) -> list[tuple[Callable[[str], Optional[dict]], Callable[[str], str]]]:
        def greeting(lang: str) -> str:
            h = datetime.now().hour
            part = "morning" if h < 12 else "afternoon" if h < 17 else "evening"
            return {
                "en": f"Good {part}. What do you need?",
                "hi": "नमस्ते। बताइए, क्या करना है?",
                "hl": "Namaste. Batao, kya karna hai?",
            }[lang]

        def pick(en: list[str], hi: list[str], hl: list[str]) -> Callable[[str], str]:
            return lambda lang: random.choice({"en": en, "hi": hi, "hl": hl}[lang])

        def stats_reply(lang: str) -> str:
            s = self.stats()
            return t("stats", lang, local=s["local"], live=s["live"], ai=s["ai"], pct=s["pct"])

        capabilities = (
            "I can open and close apps and sites, play things on YouTube, control volume and brightness, "
            "check your system, take screenshots, set timers and reminders, do maths and unit conversions, "
            "pull live weather, news and currency rates, and hand anything harder to the AI model."
        )
        return [
            (_rx(r"^(?:hi+|hello+|hey+|yo|sup|namaste|namaskar|नमस्ते|नमस्कार|हैलो|हेलो|good (?:morning|afternoon|evening))$"), greeting),
            (_rx(r"^(?:thanks|thank you|thank u|thx|ty|thanks a lot|thank you so much|shukriya|dhanyavad|dhanyawad|धन्यवाद|शुक्रिया)$"),
             pick(["Anytime.", "Of course.", "Happy to."], ["कोई बात नहीं।", "हमेशा।"], ["Koi baat nahi.", "Anytime."])),
            (_rx(r"^(?:how are you|how are you doing|how r u|how's it going|what's up|kaise ho|kaisi ho|kaise hain aap|kya haal hai|kya hal hai|कैसे हो|कैसी हो|क्या हाल है)$"),
             pick(["Fully operational. What do you need?", "Running clean. What's next?"],
                  ["सब ठीक चल रहा है। बताइए?", "बिल्कुल ठीक। क्या करना है?"],
                  ["Sab theek chal raha hai. Batao?", "Bilkul fit. Kya karna hai?"])),
            (_rx(r"^(?:who are you|what are you|what is your name|what's your name|your name|tum kaun ho|aap kaun ho|aap kaun hain|तुम कौन हो|आप कौन हैं|तुम्हारा नाम क्या है)$"),
             pick(["I'm EDITH, a personal assistant running on this machine."],
                  ["मैं EDITH हूँ, इसी मशीन पर चलने वाली आपकी पर्सनल असिस्टेंट।"],
                  ["Main EDITH hoon, isi machine par chalne wali aapki personal assistant."])),
            (_rx(r"^(?:what can you do|what do you do|help|help me|what are your (?:features|capabilities|skills)|your features|tum kya kar sakte ho|tum kya kar sakti ho|aap kya kar sakte ho|तुम क्या कर सकते हो)$"),
             pick([capabilities],
                  ["मैं ऐप और वेबसाइट खोल-बंद कर सकती हूँ, वॉल्यूम और ब्राइटनेस बदल सकती हूँ, सिस्टम चेक, स्क्रीनशॉट, टाइमर, गणित, मौसम, खबरें और करेंसी रेट बता सकती हूँ।"],
                  [capabilities])),
            (_rx(r"^(?:bye|bye bye|goodbye|good bye|good night|see you|see ya|later|alvida|ok bye)$"),
             pick(["Standing by.", "Here when you need me."], ["मैं यहीं हूँ।"], ["Main yahin hoon."])),
            (_rx(r"^(?:(?:brain |api )?(?:stats|statistics|usage)|how many (?:api )?calls(?: did you (?:save|make))?|api calls)$"), stats_reply),
        ]

    # ---------------------------------------------------------------- rules

    def _build_rules(self) -> list[Rule]:
        R = Rule
        rx = _rx
        resolves = lambda g: self._resolve(g["t"]) is not None  # noqa: E731
        resolves_app = lambda g: (r := self._resolve(g["t"])) is not None and r[0] == "app"  # noqa: E731
        machine = r"(?:pc|computer|laptop|system|machine|windows)"
        vol = r"(?:volume|sound|audio|awaaz|awaz|आवाज़|आवाज|वॉल्यूम)"
        yes_do = r"(?:\s+(?:kar do|karo|kar|कर दो|करो))?"
        pct = r"\s*(?:%|percent|प्रतिशत)?"

        return [
            # ---- power (confirmation required) ----
            R("power", rx(
                rf"^(?:(?P<a>shut ?down|power off|restart|reboot|sleep|hibernate)(?:\s+(?:the\s+)?{machine})?"
                rf"|turn off\s+(?:the\s+)?{machine}"
                rf"|(?:pc|computer|laptop)\s+(?:ko\s+)?(?P<b>band|restart|sleep)\s+(?:karo|kar do)"
                rf"|(?:पीसी|कंप्यूटर|लैपटॉप)\s+(?P<c>बंद|रीस्टार्ट)\s+(?:करो|कर दो))$"
            ), self._h_power, destructive=True),
            R("lock", rx(
                rf"^(?:lock(?:\s+(?:the\s+)?{machine}|\s+(?:the\s+)?screen)?|(?:pc|computer|laptop|screen)\s+(?:ko\s+)?lock\s+(?:karo|kar do)|लॉक.*)$"
            ), self._h_lock),
            R("screenshot", rx(
                r"^(?:(?:take|capture|grab|get)\s+(?:a\s+|the\s+)?(?:screenshot|screen shot|screen)(?:\s+of\s+(?:the\s+)?screen)?"
                r"|(?:screenshot|screen shot)(?:\s+(?:le|lo|le lo|karo|kar do|lena))?|स्क्रीनशॉट.*)$"
            ), self._h_screenshot),

            # ---- timers / reminders ----
            R("cancel_timers", rx(r"^(?:cancel|clear|stop|delete)\s+(?:all\s+)?(?:my\s+)?(?:timers?|reminders?|alarms?)$"), self._h_cancel_timers),
            R("timer", rx(
                rf"^(?:(?:set|start)\s+(?:a\s+)?)?(?:(?P<n>{_NUM})[\s-]*(?P<u>{_UNIT})\s+timer|timer\s+(?:for\s+)?(?P<n2>{_NUM})\s*(?P<u2>{_UNIT}))$"
            ), self._h_timer),
            R("timer_hl", rx(
                rf"^(?P<n>{_NUM})\s*(?P<u>{_UNIT})\s+ka\s+timer(?:\s+(?:laga do|laga|lagao|set karo|set kar do))?$"
            ), self._h_timer),
            R("remind_a", rx(rf"^remind me\s+(?:in|after)\s+(?P<n>{_NUM})\s*(?P<u>{_UNIT})\s+(?:to|that)\s+(?P<text>.+)$"), self._h_remind),
            R("remind_b", rx(rf"^remind me\s+to\s+(?P<text>.+?)\s+(?:in|after)\s+(?P<n>{_NUM})\s*(?P<u>{_UNIT})$"), self._h_remind),
            R("remind_hl", rx(
                rf"^(?P<n>{_NUM})\s*(?P<u>{_UNIT})\s+(?:baad|mein|me)\s+(?P<text>.+?)\s+(?:yaad dilana|yaad dila dena|yaad dila do|batana)$"
            ), self._h_remind),

            # ---- notes ----
            R("notes_read", rx(
                r"^(?:what (?:are|were) my notes|show (?:me )?(?:my )?notes|read (?:my )?notes|my notes|"
                r"what did i (?:ask you to remember|note|save|write down)|what do you remember|notes dikhao|मेरे नोट्स.*)$"
            ), self._h_notes_read),
            R("notes_save", rx(
                r"^(?:remember|note|note down|take a note|save a note|write down|make a note)(?:\s+(?:that|this|to))?\s+(?P<text>.+)$"
            ), self._h_notes_save),
            R("notes_save_hl2", rx(r"^(?:yaad rakho|yaad rakhna|याद रखो)\s+(?:ki\s+)?(?P<text>.+)$"), self._h_notes_save),
            R("notes_save_hl", rx(
                r"^(?P<text>.+?)\s+(?:yaad rakho|yaad rakhna|note kar lo|note kar do|नोट कर लो|याद रखो)$"
            ), self._h_notes_save),

            # ---- system status / time ----
            R("status", lambda s, _t=rx(
                r"^(?:(?:what(?:'s| is)\s+)?(?:my|current|the current)\s+(?:battery|cpu|ram|disk)(?:\s+(?:level|usage|status|percentage|left|space))?"
                r"|(?:battery|cpu|ram|disk)(?:\s+(?:level|usage|status|percentage))?"
                r"|(?:system|pc|computer|laptop)\s+(?:status|health|stats|usage)"
                r"|how(?:'s| is)\s+(?:the\s+|my\s+)?(?:pc|system|computer|laptop)(?:\s+doing)?"
                r"|how much (?:battery|ram|disk space|storage)(?:\s+do i have)?(?:\s+(?:is left|is there|left))?"
                r"|(?:battery|cpu|ram)\s+(?:kitni|kitna|kitne)(?:\s+(?:hai|bachi hai|bacha hai|percent))?|बैटरी.*)$"
            ): ({"q": s} if _t(s) is not None else None), self._h_status),
            R("datetime", rx(r"^(?:what(?:'s| is)\s+)?(?:the\s+)?(?:current\s+)?(?:date and time|time and date)$"), self._h_datetime),
            R("time", rx(
                r"^(?:(?:what(?:'s| is)|tell me|show me|give me)\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:is it|now|right now))*"
                r"|what time is it(?:\s+(?:now|right now))?|(?:current\s+)?time(?:\s+now)?"
                r"|(?:abhi\s+)?time kya (?:hua|hai)(?:\s+hai)?|(?:abhi\s+)?kitne baje(?:\s+hain?)?|samay kya (?:hua|hai)"
                r"|टाइम क्या (?:हुआ|है)|क्या टाइम (?:हुआ|हो रहा) है|अभी कितने बजे.*|समय क्या (?:हुआ|है).*)$"
            ), self._h_time),
            R("date", rx(
                r"^(?:(?:what(?:'s| is)|tell me|show me)\s+(?:the\s+)?(?:today'?s\s+)?(?:date|day)(?:\s+(?:is it|today))*"
                r"|what day is it(?:\s+today)?|today'?s date|(?:the\s+)?date(?:\s+today)?"
                r"|aaj (?:ki )?(?:date|tarikh)(?:\s+kya hai)?|aaj kaun sa din hai|aaj kya (?:din|date|tarikh) hai"
                r"|आज की तारीख.*|आज कौन सा दिन.*|आज क्या (?:तारीख|दिन).*)$"
            ), self._h_date),

            # ---- volume / brightness ----
            R("vol_max", rx(rf"^(?:(?:set|put)\s+)?(?:(?:max|maximum|full)\s+{vol}|{vol}\s+(?:to\s+)?(?:max|maximum|full))$"), self._h_vol_max),
            R("vol_set", rx(
                rf"^(?:(?:set|make|turn|put)\s+)?(?:the\s+)?{vol}\s*(?:to|at|=)?\s*(?P<n>\d{{1,3}}){pct}{yes_do}$"
            ), self._h_vol_set),
            R("vol_set2", rx(rf"^(?P<n>\d{{1,3}})\s*(?:%|percent)\s+{vol}$"), self._h_vol_set),
            R("vol_up", rx(
                rf"^(?:(?:turn|pump|crank|raise|increase|bump|make)\s+(?:it\s+|the\s+volume\s+|volume\s+)?(?:up|louder)"
                rf"|(?:increase|raise|boost)\s+(?:the\s+)?(?:volume|sound)|volume\s+up|louder"
                rf"|{vol}\s+(?:badhao|badha do|बढ़ाओ|बढ़ा दो|zyada karo|ज़्यादा करो))(?:\s+by\s+(?P<by>\d{{1,2}}))?$"
            ), lambda g, lang: self._vol_rel(g, lang, +1)),
            R("vol_down", rx(
                rf"^(?:(?:turn|bring|lower|decrease|reduce|bump)\s+(?:it\s+|the\s+volume\s+|volume\s+)?(?:down)"
                rf"|(?:lower|decrease|reduce)\s+(?:the\s+)?(?:volume|sound)|volume\s+down|quieter|softer"
                rf"|{vol}\s+(?:kam karo|kam kar do|घटाओ|घटा दो|कम करो|कम कर दो))(?:\s+by\s+(?P<by>\d{{1,2}}))?$"
            ), lambda g, lang: self._vol_rel(g, lang, -1)),
            R("unmute", rx(rf"^(?:unmute(?:\s+(?:the\s+)?(?:{vol}|{machine}))?|{vol}\s+(?:on|chalu)\s+(?:karo|kar do)|अनम्यूट.*)$"), self._h_unmute),
            R("mute", rx(rf"^(?:(?:mute|silence)(?:\s+(?:the\s+)?(?:{vol}|{machine}))?|{vol}\s+(?:band|mute)\s+(?:karo|kar do)|म्यूट.*)$"), self._h_mute),
            R("vol_get", rx(rf"^(?:what(?:'s| is)\s+)?(?:the\s+)?(?:current\s+)?volume(?:\s+(?:level|now))?(?:\s+(?:is it|kitni hai|kitna hai))?$|^volume kitna(?: hai)?$"), self._h_vol_get),
            R("bright", rx(
                rf"^(?:(?:set|make|put)\s+)?(?:the\s+)?(?:screen\s+)?brightness\s*(?:to|at)?\s*(?P<n>\d{{1,3}}){pct}{yes_do}$"
            ), self._h_brightness),
            R("bright_max", rx(r"^(?:(?:max|maximum|full)\s+brightness|brightness\s+(?:to\s+)?(?:max|maximum|full))$"), lambda g, lang: self._h_brightness({"n": "100"}, lang)),
            R("bright_low", rx(r"^(?:(?:min|minimum|lowest|low|dim)\s+brightness|brightness\s+(?:to\s+)?(?:min|minimum|lowest|low)|dim the screen)$"), lambda g, lang: self._h_brightness({"n": "25"}, lang)),

            # ---- offline maths / units ----
            R("units", _test_units, self._h_units),
            R("math", _test_math, self._h_math),

            # ---- web ----
            R("search", rx(
                r"^(?:search(?:\s+up)?|google|look ?up)\s+(?:for\s+)?(?P<q>.+?)(?:\s+(?:on|in|using)\s+(?:google|the web|web|internet|chrome))?$"
            ), self._h_search),
            R("search_hl", rx(r"^(?P<q>.+?)\s+(?:search karo|search kar|google karo|dhundho|dhoondo|खोजो|सर्च करो|गूगल करो)$"), self._h_search),
            R("play", rx(r"^play\s+(?:some\s+)?(?P<q>.+?)(?:\s+(?:on|in)\s+youtube)?$"), self._h_play),
            R("play_hl", rx(r"^(?P<q>.+?)\s+(?:chalao|chala do|bajao|baja do|चलाओ|बजाओ|चला दो|बजा दो)$"), self._h_play),

            # ---- apps / sites ----
            R("close", rx(r"^(?:close|quit|exit|kill|terminate|shut down)\s+(?:the\s+)?(?P<t>.+)$"), self._h_close, check=resolves_app),
            R("close_hl", rx(r"^(?P<t>.+?)\s+(?:band karo|band kar do|band kar|बंद करो|बंद कर दो|बंद कर)$"), self._h_close, check=resolves_app),
            R("goto", rx(r"^(?:go to|visit|navigate to|take me to|browse to)\s+(?:the\s+)?(?P<t>.+)$"), self._h_open, check=resolves),
            R("open", rx(r"^(?:open|launch|start|run|fire up|bring up)\s+(?:the\s+)?(?P<t>.+)$"), self._h_open, check=resolves),
            R("open_hl", rx(r"^(?P<t>.+?)\s+(?:kholo|khol do|khol de|khol|खोलो|खोल दो|खोल दे|खोलिए|चालू करो|शुरू करो)$"), self._h_open, check=resolves),
        ]

    # -------------------------------------------------------------- handlers

    async def _h_power(self, g: dict, lang: str) -> str:
        word = (g.get("a") or g.get("b") or g.get("c") or "turn off").replace(" ", "")
        if re.search(r"restart|reboot|रीस्टार्ट", word):
            action = "restart"
        elif re.search(r"sleep|hibernate", word):
            action = "sleep"
        else:
            action = "shutdown"
        self._pending = (action, time.time() + 30)
        return t("confirm", lang, x=_POWER_Q[action].get(lang, _POWER_Q[action]["en"]))

    async def _h_lock(self, g: dict, lang: str) -> str:
        result = await self._tool("lock_pc")
        return result if _failed(result) else t("locked", lang)

    async def _h_screenshot(self, g: dict, lang: str):
        result = await self._tool("take_screenshot")
        return (result, "Screenshot saved.") if not _failed(result) else result

    async def _h_cancel_timers(self, g: dict, lang: str) -> str:
        n = len(self._timers)
        if n == 0:
            return t("no_timers", lang)
        for task in list(self._timers):
            task.cancel()
        self._timers.clear()
        return t("timers_cleared", lang, x=n)

    async def _h_timer(self, g: dict, lang: str) -> str:
        n, u = g.get("n") or g.get("n2"), g.get("u") or g.get("u2")
        seconds = min(_to_seconds(n, u), 24 * 3600)
        self._schedule(seconds, t("timer_done", lang))
        return t("timer_set", lang, x=_human_duration(seconds))

    async def _h_remind(self, g: dict, lang: str) -> str:
        seconds = min(_to_seconds(g["n"], g["u"]), 24 * 3600)
        text = g["text"].strip()
        self._schedule(seconds, t("reminder_fire", lang, x=text))
        return t("reminder_set", lang, x=_human_duration(seconds))

    async def _h_notes_save(self, g: dict, lang: str) -> str:
        result = await self._tool("save_note", text=g["text"].strip())
        return result if _failed(result) else t("noted", lang)

    async def _h_notes_read(self, g: dict, lang: str):
        result = await self._tool("read_notes")
        if result.startswith("No notes"):
            return t("no_notes", lang)
        lines = [ln for ln in result.splitlines() if ln.strip()]
        shown = lines[-5:]
        text = f"{len(lines)} note{'s' if len(lines) != 1 else ''}. Latest:\n" + "\n".join(shown)
        last = re.sub(r"^\[[^\]]*\]\s*", "", shown[-1])
        return text, f"You have {len(lines)} note{'s' if len(lines) != 1 else ''}. The latest says: {last}"

    async def _h_status(self, g: dict, lang: str) -> str:
        result = await self._tool("get_system_status")
        if _failed(result):
            return result
        # Trim the status line to the single metric the user asked about, if they named one.
        parts = [p.strip(" .") for p in result.split(", ")]
        asked = [k for k in ("battery", "cpu", "ram", "disk") if k in g["q"] or (k == "battery" and "बैटरी" in g["q"])]
        wanted = [p for k in asked for p in parts if p.lower().startswith(k)]
        return (wanted[0] + ".") if len(asked) == 1 and len(wanted) == 1 else result

    async def _h_datetime(self, g: dict, lang: str) -> str:
        now = datetime.now()
        return f"{now.strftime('%I:%M %p').lstrip('0')}, {now.strftime('%A, %d %B %Y')}."

    async def _h_time(self, g: dict, lang: str) -> str:
        return t("time", lang, x=datetime.now().strftime("%I:%M %p" if lang == "en" else "%I:%M").lstrip("0"))

    async def _h_date(self, g: dict, lang: str) -> str:
        return t("date", lang, x=datetime.now().strftime("%A, %d %B %Y"))

    async def _h_vol_max(self, g: dict, lang: str) -> str:
        return await self._h_vol_set({"n": "100"}, lang)

    async def _h_vol_set(self, g: dict, lang: str) -> str:
        level = max(0, min(100, int(g["n"])))
        result = await self._tool("set_volume", level=level)
        return result if _failed(result) else t("volume_set", lang, x=level)

    async def _vol_rel(self, g: dict, lang: str, sign: int) -> str:
        step = int(g.get("by") or 10)
        current = await self._tool("get_volume")
        m = re.search(r"(\d+)", current)
        if not m or _failed(current):
            return current
        level = max(0, min(100, int(m.group(1)) + sign * step))
        result = await self._tool("set_volume", level=level)
        return result if _failed(result) else t("volume_set", lang, x=level)

    async def _h_mute(self, g: dict, lang: str) -> str:
        result = await self._tool("mute_volume", mute=True)
        return result if _failed(result) else t("muted", lang)

    async def _h_unmute(self, g: dict, lang: str) -> str:
        result = await self._tool("mute_volume", mute=False)
        return result if _failed(result) else t("unmuted", lang)

    async def _h_vol_get(self, g: dict, lang: str) -> str:
        return await self._tool("get_volume")

    async def _h_brightness(self, g: dict, lang: str) -> str:
        level = max(0, min(100, int(g["n"])))
        result = await self._tool("set_brightness", level=level)
        return result if _failed(result) else t("brightness", lang, x=level)

    async def _h_units(self, g: dict, lang: str):
        return g["text"], f"That's {g['value']} {g['unit']}."

    async def _h_math(self, g: dict, lang: str):
        return f"{g['expr']} = {g['value']}", f"That's {g['value']}."

    async def _h_search(self, g: dict, lang: str) -> str:
        q = g["q"].strip()
        result = await self._tool("web_search", query=q)
        return result if _failed(result) else t("searching", lang, x=q)

    async def _h_play(self, g: dict, lang: str) -> str:
        q = g["q"].strip()
        resolved = self._resolve(q)
        if resolved and resolved[0] == "app":  # "play spotify" / "spotify chalao" means open the app
            return await self._h_open({"t": q}, lang)
        result = await self._tool("play_on_youtube", query=q)
        return result if _failed(result) else t("playing", lang, x=q)

    async def _h_close(self, g: dict, lang: str) -> str:
        _, key, label = self._resolve(g["t"])  # type: ignore[misc]
        result = await self._tool("close_application", app_name=self._process_name(key))
        return result if _failed(result) else t("closed", lang, x=label)

    async def _h_open(self, g: dict, lang: str) -> str:
        kind, key, label = self._resolve(g["t"])  # type: ignore[misc]
        if kind == "app":
            result = await self._tool("open_application", app_name=key)
            self.last_app = key
        else:
            result = await self._tool("open_website", site=key)
        return result if _failed(result) else t("opened", lang, x=label)

    # ------------------------------------------------------------------ live

    async def _try_live(self, norm: str, raw: str) -> Optional[BrainResult]:
        words = norm.split()
        if len(words) > 14:  # long, discursive requests are for the LLM
            return None

        miss = BrainResult(
            handled=False, route="ai",
            context=(
                "A live-data lookup for this request just failed (network or service error). "
                "If the answer depends on current information, say so plainly instead of guessing."
            ),
        )

        # --- world time ---
        m = _R_WORLD_TIME.match(norm)
        if m:
            city = next(g for g in m.groups() if g)
            r = live.world_time(city)
            return self._live_done(r, raw) if r else None

        # --- weather ---
        if _is_weather(norm):
            city, day = _weather_args(norm, self.default_city)
            r = await live.weather(city, day)
            return self._live_done(r, raw) if r else miss

        # --- news ---
        topic = _news_topic(norm)
        if topic is not None:
            items = await live.news(topic)
            if not items:
                return miss
            head = f"Latest on {topic}:" if topic else "Top headlines:"
            body = "\n".join(f"{i}. {h}" for i, h in enumerate(items, 1))
            speech = head + " " + " ".join(re.sub(r"\s*\([^)]*\)$", "", h) + "." for h in items[:3])
            return self._live_done(f"{head}\n{body}", raw, speech=speech)

        # --- currency ---
        m = _R_CURRENCY.match(norm)
        if m:
            amount = float(m["n"]) if m["n"] else 1.0
            r = await live.convert_currency(amount, live.CURRENCY_ALIASES[m["a"]], live.CURRENCY_ALIASES[m["b"]])
            return self._live_done(r, raw) if r else miss
        m = _R_DOLLAR_RATE.match(norm)
        if m:
            src = live.CURRENCY_ALIASES[next(g for g in m.groups() if g)]
            r = await live.convert_currency(1.0, src, "INR")
            return self._live_done(r, raw) if r else miss

        # --- crypto ---
        m = _R_CRYPTO.match(norm)
        if m:
            coin = live.CRYPTO_IDS[m["c"] or m["c2"]]
            r = await live.crypto_price(coin)
            return self._live_done(r, raw) if r else miss

        # --- Wikipedia (only for clear "who is / tell me about" lookups) ---
        m = _R_WIKI.match(norm)
        if m:
            q = m["q"].strip()
            q_words = q.split()
            if len(q_words) <= 4 and q_words[0] not in _WIKI_REJECT:
                hit = await live.wiki(q)
                if hit:
                    title, extract = hit
                    overlap = {w for w in re.findall(r"[a-z]{3,}", title.lower())} & {w for w in re.findall(r"[a-z]{3,}", q)}
                    if overlap:
                        sentences = re.split(r"(?<=[.!?])\s+", extract)
                        short = " ".join(sentences[:2])[:360]
                        return self._live_done(f"{title}: {short}", raw)

        # --- freshness-sensitive questions: fetch headlines, let the LLM answer from them ---
        if _R_LIVE_RAG.search(norm):
            items = await live.news(norm, limit=6)
            if not items:
                return miss
            ctx = (
                "Live headlines fetched just now for this request. Use them if relevant, "
                "name the outlet, and say plainly if they don't actually answer the question:\n"
                + "\n".join(f"- {h}" for h in items)
            )
            return BrainResult(handled=False, route="ai", context=ctx)

        return None

    def _live_done(self, reply: str, raw: str, speech: str = "") -> BrainResult:
        return self._done("live", reply, raw, speech=speech)


# ----------------------------------------------------------------------------
# Live-route patterns
# ----------------------------------------------------------------------------

_R_WORLD_TIME = re.compile(
    r"^(?:what(?:'s| is)\s+)?(?:the\s+)?(?:current\s+)?time\s+(?:is it\s+)?(?:in|at)\s+([a-z ]+?)(?:\s+(?:right now|now|currently))?$"
    r"|^what time is it in\s+([a-z ]+)$"
    r"|^([a-z ]+?)\s+(?:mein|me)\s+(?:kitne baje|time kya)(?:\s+hain?|\s+hua)?$"
)

# Anchored on purpose: "how is weather formed" or "what is the temperature of the sun" must reach the LLM.
_WHEN = r"(?:\s+(?:today|tomorrow|tonight|now|right now|currently|this week|this weekend|later))*"
_LOC = r"(?:\s+(?:in|at|for)\s+(?!the\b)[a-z][a-z .\-]*?)?"
_R_WEATHER = re.compile(
    r"^(?:(?:what(?:'s| is| will be)|how(?:'s| is)|tell me|show me|give me|check)\s+(?:the\s+)?)?"
    r"(?:current\s+|today'?s\s+|tomorrow'?s\s+)?(?:weather\s+forecast|weather\s+report|weather|temperature|forecast)"
    r"(?:\s+(?:like|look like|going to be))?" + _WHEN + _LOC + _WHEN + r"$"
)
_R_RAIN = re.compile(
    r"^(?:is it|will it|is it going to)\s+(?:going to\s+)?(?:rain|snow|be\s+(?:hot|cold|sunny|cloudy|humid))"
    + _WHEN + _LOC + _WHEN + r"$"
)
_R_MAUSAM = re.compile(r"(?:mausam|मौसम|barish|बारिश)")
_R_MAUSAM_EXPLAIN = re.compile(r"\b(?:kaise|kyun|kyu|kyon|kaun)\b|क्यों|कैसे बनता|क्या होता")


def _is_weather(norm: str) -> bool:
    if _R_WEATHER.match(norm) or _R_RAIN.match(norm):
        return True
    return bool(_R_MAUSAM.search(norm)) and not _R_MAUSAM_EXPLAIN.search(norm) and len(norm.split()) <= 8


_TIME_WORDS = re.compile(r"\b(?:today'?s?|tomorrow'?s?|tonight|now|right now|currently|this week|this weekend|kal|aaj)\b|कल|आज")


def _weather_args(norm: str, default_city: str) -> tuple[str, int]:
    day = 1 if re.search(r"\btomorrow\b|\bkal\b|कल", norm) else 0
    s = re.sub(r"\s+", " ", _TIME_WORDS.sub(" ", norm)).strip()
    m = (
        re.search(r"^.*\b(?:in|at|for|of)\s+([a-z][a-z .\-]*)$", s)  # greedy prefix -> last preposition wins
        or re.match(r"^([a-z ]+?)\s+(?:ka|ki|ke|mein)\s+(?:mausam|weather)", s)
        or re.match(r"^(\S+)\s+(?:का|की|के)\s+मौसम", s)
    )
    city = m.group(1).strip() if m else default_city
    return (city or default_city), day


_NEWS_WORD = re.compile(r"\b(?:news|headlines|khabar|khabrein|samachar)\b|समाचार|खबर")
_NEWS_PLAIN = re.compile(
    r"^what(?:'s|\s+is|\s+are)\s+(?:the\s+(?:(?:latest|top|today'?s|current|breaking)\s+)?|(?:latest|top|today'?s|current|breaking)\s+)"
    r"(?:news|headlines)(?:\s+(?:today|now|right now))?$"
)
_NEWS_FILLER = re.compile(
    r"\b(?:latest|top|today'?s|current|recent|breaking|news|headlines|tell me|give me|show me|read|the|any|what's|"
    r"is|are|today|now|khabar|khabrein|samachar|batao|sunao|me|mujhe)\b"
)


def _news_topic(norm: str) -> Optional[str]:
    if not _NEWS_WORD.search(norm) or len(norm.split()) > 10:
        return None
    if re.match(r"^(?:how|why|explain|define|write|create|make|what (?:is|are))\b", norm) and not _NEWS_PLAIN.match(norm):
        return None
    m = re.search(r"\b(?:about|on|regarding|for|of)\s+(.+)$", norm)
    if m:
        return m.group(1).strip()
    return re.sub(r"\s+", " ", _NEWS_FILLER.sub(" ", norm)).strip()


_CUR_WORDS = "|".join(sorted((re.escape(k) for k in live.CURRENCY_ALIASES if k.isalpha()), key=len, reverse=True))
_R_CURRENCY = re.compile(
    rf"^(?:(?:convert|what(?:'s| is)|how much is|how much)\s+)?(?P<n>\d+(?:\.\d+)?)?\s*(?P<a>{_CUR_WORDS})\s+(?:to|in|into)\s+(?P<b>{_CUR_WORDS})(?:\s+(?:rate|today|now))?$"
)
_R_DOLLAR_RATE = re.compile(
    r"^(?:what(?:'s| is)\s+)?(?:the\s+)?(?:(usd|dollar|euro|eur|pound|gbp)\s+(?:rate|price|to rupee)|(dollar|euro|pound)\s+ka\s+(?:rate|bhav))(?:\s+(?:today|now|in india))?$"
)
_COINS = "|".join(sorted(map(re.escape, live.CRYPTO_IDS), key=len, reverse=True))
_R_CRYPTO = re.compile(
    rf"^(?:what(?:'s| is)\s+)?(?:the\s+)?(?:current\s+)?(?:(?:price|rate|value) of\s+(?P<c>{_COINS})|(?P<c2>{_COINS})\s+(?:price|rate|value))(?:\s+(?:today|now|right now|in inr|in usd))?$"
)
_R_WIKI = re.compile(r"^(?:who (?:is|was|are|were)|who's|tell me about|wikipedia|wiki)\s+(?P<q>.+)$")
_WIKI_REJECT = {
    "the", "a", "an", "my", "your", "his", "her", "their", "our", "this", "that", "these", "those",
    "you", "me", "i", "he", "she", "they", "we", "it", "there", "best", "most", "first", "last",
    "next", "current", "new", "old", "better", "yourself", "myself", "edith",
}
_R_LIVE_RAG = re.compile(
    r"\b(?:latest|breaking|live score|who won|who is winning|trending|score of|today'?s match|"
    r"(?:current|who (?:is|are) the) (?:current )?(?:president|prime minister|pm|ceo|chief minister|cm|captain|champion|governor))\b"
)
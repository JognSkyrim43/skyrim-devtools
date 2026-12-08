"""What a story that has not started is waiting for (batch 9).

A tester that polls the OStim VN panel while no story is active waits for something that is not coming: the story
starts on entering a place, in an hour window, or at an objective. OStim VN marks those quests in the journal with
a "[VN]" objective ("[VN] Go to the Hall of Attainment for dice before 5 a.m."), so the hint is read from the
journal's active [VN] objectives (text, marker place) plus the game hour, and from the OStim VN log (is the last
story still running, or did it end?). Everything here is best effort and never raises: a missing piece is None.
"""

import re
from contextlib import suppress
from pathlib import Path

from .manager import GameError

VN_TAG = re.compile(r"\[\s*vn\s*\]", re.IGNORECASE)
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "eleven": 11, "twelve": 12, "noon": 12, "midnight": 0, "dawn": 6, "dusk": 18}
HOUR = r"(\d{1,2}(?::\d{2})?|" + "|".join(NUMBER_WORDS) + r")\s*(a\.?m\.?|p\.?m\.?|tonight|in the morning|in the evening)?"
WINDOW = re.compile(r"\b(before|after|until|at|from|by)\s+" + HOUR, re.IGNORECASE)
_NAME = r"[A-Z][\w'’-]*"
# a capitalised name, with lower-case joiners inside it ("Hall of the Elements"); a possessive keeps its noun
# ("Mirabelle's quarters"); the match stops at the first lower-case word that is not a joiner ("to meet", "for dice")
PLACE = re.compile(
    r"(?i:\b(?:go|head|walk|come|return|get|travel|climb|descend)?\s*(?:(?:down|up|back|over|out|inside)\s+)?"
    r"(?:to|into|inside|enter|visit|at|in|near|outside))\s+(?i:the\s+)?"
    r"(" + _NAME + r"['’]s\s+[a-z]+|" + _NAME + r"(?:(?:\s+(?:of|the|and))+\s+" + _NAME + r"|\s+" + _NAME + r")*)")
PERSON_VERBS = ("meet", "ask", "talk", "tell", "see", "find", "speak", "report", "listen", "reply", "say")
LOG_TAIL_BYTES = 200_000


def to_hour(number, suffix):
    """('5', 'a.m.') -> 5.0; ('ten', 'tonight') -> 22.0; ('10', None) -> 10.0. Pure, for tests."""
    raw = str(number).casefold()
    if raw in NUMBER_WORDS:
        value = float(NUMBER_WORDS[raw])
    else:
        hour, _, minute = raw.partition(":")
        value = int(hour) + (int(minute) / 60 if minute else 0)
    suffix = (suffix or "").casefold().replace(".", "")
    if suffix in ("pm", "tonight", "in the evening") and value < 12:
        value += 12
    elif suffix == "am" and value == 12:
        value = 0.0
    return float(value)


def hour_window(text):
    """The hour window an objective text names: {"text", "before", "after"} (24 h clock numbers), or None. Pure."""
    found = {}
    first = None
    for word, number, suffix in WINDOW.findall(text or ""):
        word = word.casefold()
        with suppress(ValueError):
            hour = to_hour(number, suffix)
            first = first or WINDOW.search(text).group(0)
            if word in ("before", "until", "by"):
                found["before"] = hour
            elif word in ("after", "from", "at"):
                found["after"] = hour
    if not found:
        return None
    return {"text": first, **found}


def in_window(window, hour):
    """True/False when the game hour is inside the window, None when unknown (also a deadline with no start hour).
    Handles a window across midnight."""
    if not window or hour is None:
        return None
    after, before = window.get("after"), window.get("before")
    if after is not None and before is not None:
        return after <= hour < before if after <= before else (hour >= after or hour < before)
    if after is not None:
        return hour >= after
    return None   # "before 5 a.m." alone is a deadline, not a window: no start hour to test against


def parse_place(text):
    """The place an objective text names ("Go down to the Midden to meet J'zargo" -> "Midden", "Meet Nirya in the
    Arcanaeum after 8 p.m." -> "Arcanaeum", "Ask Phinis about the recipe in Countenance" -> "Countenance"), or None
    when it names none ("Talk to Colette"). Pure, for tests."""
    clean = VN_TAG.sub("", text or "").strip()
    for found in PLACE.finditer(clean):
        name = found.group(1).strip()
        # a person is not a place: "to J'zargo" / "meet Nirya at" would otherwise match; only keep a name that is
        # reached by a place preposition and is not directly an object of "meet|ask|talk|tell|see"
        before = clean[:found.start(1)].split()
        words = [w.casefold() for w in before[-3:]]
        if words and (words[-1] in PERSON_VERBS or "to" in words[-1:] and any(w in PERSON_VERBS for w in words[:-1])):
            continue
        return name
    return None


def vn_objectives(journal, hour=None):
    """Active [VN] objectives of a Journal.read reply: quest, text, place (the marker's cell/name, else a place the text
    names) and hour window with whether now is inside it. Pure, for tests."""
    out = []
    for quest in (journal or {}).get("quests") or []:
        for objective in quest.get("objectives") or []:
            text = str(objective.get("text") or "")
            if objective.get("state") not in (None, "displayed") or not VN_TAG.search(text):
                continue
            # the text's own place wins: a marker often sits on the NPC (round J: "Hall of the Elements" for a meeting
            # in the Arcanaeum); it is the fallback, and placeSource says which one it was
            place = parse_place(text)
            source = "text" if place else None
            if not place:
                for marker in objective.get("markers") or []:
                    target = (marker or {}).get("map") or (marker or {}).get("compass") or {}
                    place = target.get("cell") or target.get("name")
                    if place:
                        source = "marker"
                        break
            window = hour_window(text)
            out.append({"quest": quest.get("title") or "", "text": text, "place": place, "placeSource": source, "hours": window,
                        "inWindow": in_window(window, hour)})
    return out


def describe(items, hour):
    """One line for a tester: what the story waits for. Pure."""
    if not items:
        return ("no active [VN] objective in the journal: nothing is booked. Take the story's topic with its NPC "
                "(talk_to ... '[VN] ...'); do not wait for a panel")
    parts = []
    for item in items[:3]:
        bits = [item["text"]]
        if item["place"]:
            bits.append(f"place: {item['place']}")
        if item["hours"]:
            now = "now inside it" if item["inWindow"] else "now outside it" if item["inWindow"] is False else ""
            bits.append(f"hours: {item['hours']['text']}" + (f" ({now}, game hour {hour:.1f})" if now and hour is not None else ""))
        parts.append("; ".join(bits))
    return "no story is active; the booked story waits for: " + " | ".join(parts)


def log_state(path):
    """The OStim VN log's last story: {"state": "running"|"ended"|"none", "story", "scene"} read from the log's tail.
    "ended" = the last scene's thread ended or its panel was hidden: a panel wait after that is waiting for nothing."""
    from .ostim import SceneLog  # late: ostim imports this module's callers
    try:
        path = Path(path)
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return {"state": None}
    lines = data.split(b"\n")
    if size > LOG_TAIL_BYTES:
        lines = lines[1:]
    tracker = SceneLog()
    offset = 0
    for raw in lines:
        tracker.feed(raw.decode("utf-8", errors="replace"), offset)
        offset += len(raw) + 1
    last = tracker.scenes[-1] if tracker.scenes else None
    if not last:
        return {"state": "none"}
    ended = bool(last.get("threadEnded") or last.get("overlayHidden") or last.get("superseded"))
    return {"state": "ended" if ended else "running", "story": last.get("story"), "scene": last.get("scene"),
            "version": last.get("version")}


async def story_pending(native, manager=None):
    """{"pending", "gameHour", "objectives", "logState", "summary"}; never raises."""
    hour = None
    with suppress(GameError, TimeoutError, KeyError, TypeError):
        hour = (await native("Game.time")).get("hour")
    journal = None
    with suppress(GameError, TimeoutError):
        journal = await native("Journal.read", retry_on_disconnect=False)
    items = vn_objectives(journal, hour) if journal is not None else []
    log = {"state": None}
    path = getattr(getattr(manager, "host", None), "ostim_log_path", None) or (getattr(manager, "config", None) or {}).get("ostimLog")
    if path:
        log = log_state(path)
    summary = describe(items, hour) if journal is not None else "the journal could not be read: no pending hint"
    if log.get("state") == "ended":
        summary += f" (the last story, {log.get('story')}, has ended: its panel is gone)"
    return {"pending": bool(items), "gameHour": hour, "objectives": items, "logState": log, "summary": summary,
            "hint": "never wait for a panel unless a story start was logged (ostim_wait action=start / osv_story)"}

"""Drive OStim VN beats using the existing page debug acknowledgements."""

import asyncio
import re
import time


STEP = re.compile(r"next|choose [0-9]{1,10}")
DEBUG = re.compile(r"page: debug: (?P<op>next|choose)(?: \d+)?: (?P<message>.*)$")
MOVED = re.compile(r"(?P<story>\S+) '(?P<from>[^']*)' -> '(?P<beat>[^']*)'(?P<rest>.*)$")
ARRIVED = re.compile(r"now at '(?P<beat>[^']*)'")
AT = re.compile(r"at '(?P<beat>[^']*)'")
CHOICES = re.compile(r"(\d+) choices")


def step_parser(op, version):
    moving = None

    def parse(line):
        nonlocal moving
        event = DEBUG.search(line)
        if not event or event["op"] != op:
            return None
        message = event["message"]
        count = CHOICES.search(message)
        choices = int(count[1]) if count else 0
        if moving:
            if (arrived := ARRIVED.match(message)) and arrived["beat"] == moving["beat"]:
                return {**moving, "kind": "moved", "choices": choices}
            if message == "the script stopped":
                return {**moving, "kind": "stopped"}
            if message == "still moving after 20 s":
                return {**moving, "kind": "transition-timeout"}
            return None
        if match := MOVED.fullmatch(message):
            if version and match["story"] != version:
                return {"kind": "different-story", "version": match["story"]}
            fields = {k: match[k] for k in ("from", "beat")}
            if "moving" in match["rest"]:
                moving = fields
                return None
            return {"kind": "moved", "choices": choices, **fields}
        found = AT.search(message)
        beat = found["beat"] if found else None
        if message.startswith("the script ended at "):
            return {"kind": "ended", "beat": beat}
        if message.startswith("ignored, the scene is moving"):
            return {"kind": "busy", "beat": beat}
        if "no script" in message:
            return {"kind": "no-active-story"}
        if message.startswith("ignored"):
            return {"kind": "blocked", "beat": beat, "choices": choices}
        return None

    return parse


async def drive_story(console_result, result, steps, until_beat, max_steps, timeout_s, choices=None):
    routed_choices = choices is not None
    picked = 0
    pending_transition = False
    if routed_choices:
        result["choicesUsed"] = 0
    for iteration in range(len(steps) + (max_steps if until_beat or routed_choices else 0)):
        automatic = iteration >= len(steps)
        if automatic and until_beat and result.get("beat") == until_beat:
            if pending_transition:
                return {**result, "ok": False, "reason": "transition-timeout"}
            break
        op = "next" if automatic else steps[iteration]
        if automatic and routed_choices and result.get("choices"):
            if picked == len(choices):
                return {**result, "ok": False, "reason": "choices-exhausted", "choicesUsed": picked}
            if choices[picked] >= result["choices"]:
                return {**result, "ok": False, "reason": "choice-out-of-range", "choicesUsed": picked,
                        "choice": choices[picked]}
            op = f"choose {choices[picked]}"
        started = time.monotonic()
        while True:
            parse = step_parser(op.split()[0], result.get("version"))
            reply = await console_result(f"OSVCall {op}", op, parse, max(0, started + timeout_s - time.monotonic()))
            kind = reply.get("kind")
            if kind != "busy" or time.monotonic() >= started + timeout_s:
                break
            await asyncio.sleep(0.1)
        result["trail"].append({"op": op, "ms": round((time.monotonic() - started) * 1000), **reply})
        if reply.get("beat") is not None:
            result["beat"] = reply["beat"]
        if "choices" in reply:
            result["choices"] = reply["choices"]
        if automatic and routed_choices and op.startswith("choose ") and kind in {
                "moved", "ended", "transition-timeout"}:
            picked += 1
        if routed_choices:
            result["choicesUsed"] = picked
        if kind == "ended":
            result["ended"] = True
            break
        # Next reports the available choices when starting at a decision, or when the
        # prior beat's scene transition outlasted its log acknowledgement.
        if automatic and routed_choices and op == "next" and kind == "blocked" and reply.get("choices"):
            pending_transition = False
            continue
        if routed_choices and kind == "transition-timeout":
            result.pop("choices", None)
            pending_transition = True
            continue
        if kind != "moved":
            return {**result, "ok": False, "reason": kind or reply.get("reason", "step-failed")}
        pending_transition = False
    if pending_transition:
        return {**result, "ok": False, "reason": "transition-timeout"}
    if until_beat and result.get("beat") != until_beat:
        return {**result, "ok": False, "reason": "beat-not-reached"}
    if routed_choices and not until_beat and not result.get("ended"):
        return {**result, "ok": False, "reason": "step-limit"}
    return result

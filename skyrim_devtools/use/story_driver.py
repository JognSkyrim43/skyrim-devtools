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
BEAT = re.compile(r"ModEvent OSV_Beat \((\S+),\s*0(?:\.0+)?\)")
FIRST_NEXT_GRACE_S = 8


def step_parser(op, version):
    moving = None
    moving_story = None

    def parse(line):
        nonlocal moving, moving_story
        if moving and (beat := BEAT.search(line)) and beat[1] == f"{moving_story}:{moving['beat']}":
            return {**moving, "kind": "moved"}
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
            return None
        if match := MOVED.fullmatch(message):
            if version and match["story"] != version:
                return {"kind": "different-story", "version": match["story"]}
            fields = {k: match[k] for k in ("from", "beat")}
            if "moving" in match["rest"]:
                moving = fields
                moving_story = match["story"]
                parse.transition = fields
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

    parse.transition = None
    return parse


async def drive_story(console_result, result, steps, until_beat, max_steps, timeout_s, choices=None,
                      check_tutorial=None, *, pause_on_fx=False):
    routed_choices = choices is not None
    picked = 0
    first_next = True
    if routed_choices:
        result["choicesUsed"] = 0
    for iteration in range(len(steps) + (max_steps if until_beat or routed_choices or pause_on_fx else 0)):
        automatic = iteration >= len(steps)
        if automatic and until_beat and result.get("beat") == until_beat:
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
        deadline = started + timeout_s
        retry_next = op == "next" and first_next
        if op == "next":
            first_next = False
        waited = set()
        attempts = 0
        while True:
            attempts += 1
            if check_tutorial:
                await check_tutorial()
            parse = step_parser(op.split()[0], result.get("version"))
            reply = await console_result(f"OSVCall {op}", op, parse, max(0, deadline - time.monotonic()),
                                         check_popup=check_tutorial,
                                         retry_grace=min(FIRST_NEXT_GRACE_S, timeout_s / 2) if retry_next else None)
            kind = reply.get("kind")
            if parse.transition:
                waited.add("scene-transition")
            if time.monotonic() >= deadline:
                break
            if kind == "busy" or (op == "next" and kind == "blocked" and not reply.get("choices")):
                waited.add("scene-transition" if kind == "busy" else "director-blocked")
            elif retry_next and (reply.get("reason") == "osv-call-result-timeout" or kind == "no-active-story"):
                waited.add("first-next-retry")
                retry_next = False
            else:
                break
            await asyncio.sleep(min(0.35, max(0, deadline - time.monotonic())))
        result["trail"].append({"op": op, "ms": round((time.monotonic() - started) * 1000),
                                "attempts": attempts, "waitedOn": sorted(waited), **reply})
        if reply.get("beat") is not None:
            result["beat"] = reply["beat"]
        if "choices" in reply:
            result["choices"] = reply["choices"]
        elif kind == "moved":
            result.pop("choices", None)
        if automatic and routed_choices and op.startswith("choose ") and kind in {
                "moved", "ended", "transition-timeout"}:
            picked += 1
        if routed_choices:
            result["choicesUsed"] = picked
        if kind == "ended":
            result["ended"] = True
            break
        if kind == "moved":
            if result.get("beat") == until_beat:
                return {**result, "stoppedAt": "beat"}
            if pause_on_fx and result["beat"].startswith("fx_") and reply.get("from") != result["beat"]:
                return {**result, "stoppedAt": "fx"}
            if automatic and pause_on_fx and not routed_choices and result.get("choices"):
                return {**result, "stoppedAt": "choice"}
        # Next reports the available choices when arriving through a scene transition
        # that only acknowledged the beat, or when resuming at a decision.
        if automatic and routed_choices and op == "next" and kind == "blocked" and reply.get("choices"):
            continue
        if automatic and pause_on_fx and kind == "blocked" and reply.get("choices"):
            return {**result, "stoppedAt": "choice"}
        if kind != "moved":
            return {**result, "ok": False, "reason": kind or reply.get("reason", "step-failed")}
    if until_beat and result.get("beat") != until_beat:
        return {**result, "ok": False, "reason": "beat-not-reached"}
    if (routed_choices or pause_on_fx) and not until_beat and not result.get("ended"):
        return {**result, "ok": False, "reason": "step-limit"}
    return result

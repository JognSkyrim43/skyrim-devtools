"""game_save: save the running game and keep the save across launches.

The host clears the profile's Saves folder on every start and restores only the files in its fixtures
folder, so a plain console `save` is gone after the next game_start. This tool saves and copies the
file into the fixtures folder so a later session can load_save it by name.
"""

import asyncio
import json
import re
import subprocess

from ..smoke import powershell_argv
from .manager import GameError

NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
RESERVED = {"fixture"}


def keep_script(name, remove):
    root = r"Join-Path $env:USERPROFILE '.local\skyrim-devtools'"
    if remove:
        return (rf"$r = {root}; $f = Join-Path $r 'fixtures\{name}.ess'; "
                rf"if (Test-Path -LiteralPath $f) {{ Remove-Item -LiteralPath $f }}; ConvertTo-Json -Compress @{{kept = $false}}")
    return (rf"$r = {root}; $s = Join-Path $r 'profile\Saves\{name}.ess'; "
            rf"if (-not (Test-Path -LiteralPath $s)) {{ throw 'save file not found' }}; "
            rf"New-Item -ItemType Directory -Force (Join-Path $r 'fixtures') | Out-Null; "
            rf"Copy-Item -LiteralPath $s -Destination (Join-Path $r 'fixtures\{name}.ess') -Force; "
            rf"ConvertTo-Json -Compress @{{kept = $true; bytes = (Get-Item -LiteralPath $s).Length}}")


# Menus game_save may close for the caller: a save taken with them open fails or crashes on load.
CLOSABLE_MENUS = {"Dialogue Menu", "Tutorial Menu", "Journal Menu", "TweenMenu", "InventoryMenu", "MagicMenu",
                  "MapMenu", "StatsMenu", "FavoritesMenu", "Console", "ContainerMenu", "BarterMenu", "GiftMenu",
                  "Sleep/Wait Menu", "Book Menu", "Lockpicking Menu", "Training Menu", "Crafting Menu"}


def save_entry(saves, name):
    if not isinstance(saves, list):
        return None
    return next((item for item in saves if isinstance(item, dict) and item.get("name") == name), None)


def rewritten(before, after):
    """Whether the listed file is a new write: a new name, a newer timestamp, or (old plugins) a new size."""
    if after is None:
        return False
    if before is None:
        return True
    if after.get("mtimeMs") is not None and before.get("mtimeMs") is not None:
        return after["mtimeMs"] > before["mtimeMs"]
    return after.get("bytes") != before.get("bytes")


async def open_menus(manager):
    """Open menus that break a save. Other mods' always-open HUD menus are not counted."""
    menus = await manager.call("UI.listMenus")
    return [m["name"] for m in menus if isinstance(m, dict) and m.get("open")
            and (m.get("name") in CLOSABLE_MENUS or m.get("name") == "MessageBoxMenu")]


def is_ostim_scene_menu(name):
    name = name.casefold()
    return ("ostim" in name and "ostimnet" not in name) or "osv" in name


async def running_story(manager):
    """What makes a save unsafe to load again: the OStim VN panel or an OStim / OStim VN menu (a running scene).
    Returns a list of short descriptions, empty when nothing is running."""
    found = []
    if manager.has_method("VN.overlay"):
        try:
            reply = await manager.call("VN.overlay", action="read", timeout=3, retry_on_disconnect=False)
            if isinstance(reply, dict) and reply.get("open"):
                found.append("the OStim VN panel is open")
        except (GameError, TimeoutError):
            pass
    try:
        menus = await manager.call("UI.listMenus", timeout=3)
    except (GameError, TimeoutError):
        menus = []
    names = [m["name"] for m in menus if isinstance(m, dict) and m.get("open")
             and is_ostim_scene_menu(m.get("name") or "")]  # OStimNet keeps a HUD menu open
    if names:
        found.append(f"an OStim scene is running ({', '.join(names)})")
    return found


async def close_for_save(manager, close_menus):
    """Close what would make the save fail; return (closed, still_open)."""
    closed = []
    for _ in range(3):
        blocking = await open_menus(manager)
        if not blocking:
            return closed, []
        if not close_menus:
            return closed, blocking
        for name in blocking:
            if name == "Dialogue Menu" and manager.has_method("Dialogue.close"):
                await manager.call("Dialogue.close")
            elif name == "MessageBoxMenu":
                return closed, blocking  # a question needs an answer; never pick one silently
            else:
                await manager.call("UI.closeMenu", name=name)
            closed.append(name)
        await asyncio.sleep(0.6)
    return closed, await open_menus(manager)


def register(mcp, manager, native):
    @mcp.tool()
    async def game_save(name: str, keep: bool = True, close_menus: bool = True, force: bool = False) -> str:
        """Save the game under `name` (letters, digits, - and _) and, with keep=true, keep the save across
        game_stop / game_start: the host wipes its Saves folder on every launch, so the file is also copied to
        the host's fixtures folder. Load it later with game_start {save: name} or load_save. keep=false removes a
        kept copy again (use it to stop saves piling up for other users of the test PC).
        close_menus=true (default) first closes dialogue, the journal, inventory and similar menus (a save with them
        open fails or crashes on load); a message box is never answered for you: the call refuses and names it.
        Refuses (reason mid-story) while the OStim VN panel is open or an OStim scene is running: a save made
        then often does not load cleanly (stuck scene, void). End the story first (vn_advance until=end,
        ostim_end_thread), or pass force=true to save anyway (the reply then carries `warning`).
        The reply says `rewritten: true` only when the file on disk is new; an old file of that name is an error."""
        if not NAME_RE.fullmatch(name) or name.lower() in RESERVED:
            raise GameError("name is 1-40 letters, digits, - or _, and not the reserved fixture name")
        if not keep:
            return await _run(manager, keep_script(name, True))
        story = [] if force else await running_story(manager)
        if story:
            raise GameError(f"refusing to save: {' and '.join(story)}. A save made mid-story or mid-scene does not "
                            "load cleanly. Finish or end it first (vn_advance until=end, ostim_end_thread), or call "
                            "game_save with force=true to save anyway.")
        closed, blocking = await close_for_save(manager, close_menus)
        if blocking:
            raise GameError(f"cannot save while these menus are open: {', '.join(blocking)}. "
                            + ("Answer the message box (message_box_select) or close the menu (close_menu / "
                               "dialogue_close), then call game_save again." if close_menus else
                               "Call game_save with close_menus=true, or close them first (dialogue_close, close_menu)."))
        before = save_entry(await manager.call("Session.listSaves"), name)
        await manager.call("Console.execute", command=f"save {name}", target="player", timeout=20)
        after = None
        for _ in range(30):
            after = save_entry(await manager.call("Session.listSaves"), name)
            if rewritten(before, after):
                break
            await asyncio.sleep(0.5)
        else:
            menus = await open_menus(manager)
            detail = f"; menus open: {', '.join(menus)}" if menus else ""
            if before is not None:
                raise GameError(f"the game did not rewrite {name}.ess: the file on disk is still the old one "
                                f"(bytes {before.get('bytes')}){detail}. Close every menu and retry, or save under a new name.")
            raise GameError(f"the game did not write the save {name}.ess{detail}. Close every menu and retry.")
        kept = json.loads(await _run(manager, keep_script(name, False)))
        warning = await running_story(manager) if force else []
        return json.dumps({**kept, "name": name, "rewritten": True, "overwrote": before is not None,
                           "bytes": after.get("bytes"), **({"closedMenus": closed} if closed else {}),
                           **({"warning": f"saved with force while {' and '.join(warning)}: this save may not load "
                                          "cleanly"} if warning else {})})


async def _run(manager, script):
    host = manager.host
    process = await asyncio.create_subprocess_exec(
        *host.ssh, "-T", host.destination, *powershell_argv(script),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = await process.communicate()
    if process.returncode:
        raise GameError(f"could not keep the save: {err.decode(errors='replace').strip()[:200]}")
    return json.dumps(json.loads(out))

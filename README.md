# skyrim-devtools

**skyrim-use**: an SKSE plugin, a Python client and an MCP server that let AI agents play, test mods in and
profile Skyrim Special Edition 1.7.104 (1.6.1170 also loads; see [profiling](docs/profiling.md#other-runtimes)). The plugin exposes a JSON-RPC API inside the game; the MCP server turns it
into tools Claude can call, the way browser-use does for a browser.

[![skyrim-use teaser](docs/media/teaser.jpg)](https://www.youtube.com/watch?v=AEZf616ZMGM)

*Teaser (60 s): an agent sets up a character, fights, gets stuck on purpose, explores dialogue and watches the live profiler. Click to watch on YouTube.*

## Features

**Play and navigate**
- Start and stop the game (headless or windowed), load saves, recover from crashes and hung starts.
- Menus, console commands, keys, mouse and controls; dialogue, quest, inventory, UI-tree and message-box tools.
- Walking, turning, camera control; `nav_goto` with a navmesh/AI mode and a precise key-press mode, global
  gate-to-gate routes, blocker reports when a path fails.
- Ranged and melee combat primitives, a bounded `combat_fight` loop, line-of-sight and ballistic aim.
- Perception beyond screenshots: `world_inspect`, `world_models`, zoomed `screen_capture`, `game_setting`.

**Mod testing**
- `dialogue_topics` lists everything an NPC could say and why a line is blocked; `dialogue_explore` walks every branch.
- `coverage_start` / `coverage_report`: quest stages, dialogue infos and events a play session exercised.
- A live-test runner (`skyrim-devtools-livetest`) and a documented pipeline for sharing one test machine.

**Alerts and stuck detection**
- Every tool reply carries active alerts: quest stalled, action loops, combat stalemate, death loop, falling,
  blind camera, menu left open, low fps, crime, unreachable targets, stuck movement.
- Game health (threads, memory, responsiveness) for long sessions; `perf_check`, `perf_hitches` and frame stats.
- A hung game leaves evidence: `game_stop` and `game_hang_dump` press CrashLogger's thread-dump hotkey and copy the SKSE
  logs into the run's evidence folder; `game_focus` raises the window from outside the game ([setup](docs/setup.md#focus-and-hangs)).

**Video composer**
- `capture_start` / `narrate` / `capture_stop` record footage and a timeline; `skyrim-devtools-video` composes
  footage beside an "agent view" panel with idle stretches sped up, chapter cards, insets and alert banners.

## Quickstart

Requirements: a legally owned Skyrim SE 1.7.104 copy (never shipped here), a Windows x64 machine with
[SKSE 2.3.1](https://skse.silverlock.org/) and the
[Address Library](https://www.nexusmods.com/skyrimspecialedition/mods/32444) table `versionlib-1-7-104-0.bin`,
Visual Studio 2022 and CMake to build the plugin, and Python 3.13 on the machine that runs the agent.

1. **Build the plugin** (Windows): see [docs/setup.md](docs/setup.md) for dependencies and the CMake/Ninja commands.
   Put the DLL in `Data/SKSE/Plugins` of an isolated game copy with a disposable save.
2. **Host setup** (Windows): copy `windows/host.ps1`, install its scheduled task, point it at the game copy. Details in
   [docs/setup.md](docs/setup.md#offline-desktop-setup).
3. **Install the client** (the machine running the agent, which can be the same one):

   ~~~sh
   python3.13 -m venv .venv && . .venv/bin/activate
   pip install -e '.[video]'
   skyrim-devtools-smoke --config devtools.json --mode headless   # launch, load, menu round trips, shutdown
   ~~~

   `devtools.json` names an SSH alias for a remote host: `{"sshDestination":"skyrim-pc","localPort":48681}`.
4. **Connect the MCP server to Claude Code**:

   ~~~sh
   claude mcp add skyrim-use -- skyrim-use --config /path/to/devtools.json
   ~~~

## Example session

~~~text
game_start {headless: true}                      {"phase":"running","mode":"headless",...}
load_save {name: "Fixture"}                      {"loadEpoch":1,"success":true}
perf_check {}                                    fps 59.9, p99 16.8 ms, no hitches
quest_targets {quest: "MQ101"}                   objective and target location
nav_goto {goal: {...}, mode: "ai"}               {"id":6,...}
nav_wait {timeout_s: 100}                        {"done":true,"combat":false}
combat_fight {rounds: 80}                        outcome, rounds, damage taken
agent_alerts {}                                  [{"kind":"moveStuck","hint":"try another route, ..."}]
screenshot {}                                    (image)
game_stop {}                                     {"phase":"stopped","cleanExit":true}
~~~

## Playtest fast path

Start once with `game_start {save: "Fixture"}`. Use `load_save` between cases that need a clean fixture and
`game_stop` when the session is done. Run a dialogue-triggered case in four or five calls.

1. `osv_setup {npcs, stages, hour, flags}` prepares quest stages, time and flags, and brings named NPCs
   within verified reach. Add `story` to resolve its cast from OStim VN. Cast holds release when the story
   ends or the next setup starts. Use `actor_release_holds` to release them on demand.
2. `talk_to {npc, topics, close: true}` selects the story trigger by topic text. Save the returned `hudCursor`.
3. `osv_story {start_prompt: "Here", choices: [0, 1]}` selects the location prompt if it appears, waits
   for the story, dismisses tutorials and follows the supplied zero-based choices. Use the choices for
   the case. Skip this call for a refusal case.
4. `quest_check {quest, stage, objectives}` verifies the expected journal state.
5. `hud_text {since: <hudCursor>}` reads captured subtitles and notifications, including post-dialogue
   refusals after the text has faded. Add `timeout_s` when the first line is still pending.

For travel cases, `travel_to_npc {npc}` walks to a named NPC through available load doors (`mode: "teleport", offset`
jumps next to them without starting a greeting), `follow_npc {npc}` follows a leading NPC until they stop, and `talk_to`
can do that as part of opening dialogue. `sleep_in_bed {hours}` tries nearby usable beds. Add `ref` for
a specific bed and `cell` when its unloaded reference needs a destination cell to resolve. Use
`wait_seconds {seconds}` for a delay and `wait_for` for a condition. In a disposable save,
`actor_test_death {npc, test_save: true}` prepares a dead-NPC case.

For direct debugging:

- `osv_call` takes `operation`, `key` and optional `value`. For raw console `OSVCall check/start`, run
  `prid 14` first so OStim VN can discover partners nearby. The tools do this automatically unless you supply `actor`.
- Use `actor_relocate {ref_id}` to move a placed NPC to the player and verify arrival.
- Use `dialogue_start {ref_id: "<NPC ref ID>", sweep_popups: true}` and
  `dialogue_topics {npc: "<NPC ref ID>", topic: "<text>", responses: false}` to check dialogue conditions.
- Use `quick_state {flags: [...]}` to verify the fixture and `wait_game_time {hours: 24}` to advance game time.

See the [tool reference](docs/skyrim-use.md#automatic-playtesting-with-agents) for the recipe and the response fields.

## Documentation

- [docs/skyrim-use.md](docs/skyrim-use.md): tools, alerts, combat, perception, dialogue, performance, showcase video
- [docs/protocol.md](docs/protocol.md): JSON-RPC methods and events, how to add one
- [docs/mod-testing.md](docs/mod-testing.md): dialogue exploration and coverage
- [docs/test-pipeline.md](docs/test-pipeline.md): sharing one test machine between agents
- [docs/setup.md](docs/setup.md): build, host and runner setup, prior art
- [docs/playtests/](docs/playtests/): written playtest reports

## Legal and privacy

No game files, saves, binaries or dumps are in this repository; keep them, dependency builds and run logs
outside Git. The plugin is for offline, single-player testing on a copy you own. Profiles, traces and logs
contain game names (functions, forms, locations): keep them local and do not upload traces.

## License

MIT for the Python client, launcher, transport, scripts and tests; the Windows plugin adapter is GPL-3.0-or-later
through CommonLibSSE-NG; documentation is CC0 1.0. See [LICENSE](LICENSE) and [licenses/](licenses/).
Third-party components and prior art are listed in [docs/setup.md](docs/setup.md).

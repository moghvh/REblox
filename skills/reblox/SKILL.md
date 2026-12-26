---
name: reblox
description: Reverse engineer a Roblox game from the user's own running client, read-only - capture it, read its scripts, rebuild it in the user's own Studio and compare. Use for questions about how a Roblox game works, rebuilding one, or checking a ported rule.
---

# REblox workflow

Commands are `reblox <cmd>` (or `python -m reblox <cmd>`). Add `--json` when parsing and check flags with `<cmd> --help`. With the MCP server the same steps are tools of the same names.

## Start here: one project folder

Every step takes `--project DIR` (over MCP: a folder inside the workspace) and `--place ID` (default: the main place). With several clients open, commands that read one stop and list the process ids: ask the user which one, then give `--pid`.

1. `doctor`. Success: `ready to capture`; otherwise do the fixes it names. With several clients open it is never ready: close all but one, or go on with `capture --pid`. The user starts the client and joins; you never do.
2. `capture --project DIR`, then `status --project DIR` and `evidence --project DIR`. Success: the snapshot and scripts stages are `ok`; `status` names the next command.
3. `properties`, `terrain`, `motion`, each with `--project DIR`. `properties` starts a Studio of its own on an empty place to measure. `motion --ask` finds the animations Roblox refuses to the user's place and recovers those the client had loaded; a clip it never loaded is not in the capture: play the part that uses it and capture again, or report it missing. Clips play locally in Studio; never upload them again to get around the refusal.
4. `rebuild --project DIR`: a Studio project in `DIR/rebuild/<place id>` that runs the recovered client code. Fill its stand-in for the server in `ours/` (never overwritten). What the game had added to the captured character is put on every new one from `ServerStorage.CapturedCharacter`; `report.json` counts what was left out. The lessons below under "What the recording cannot hold" apply.
5. `compare --project DIR`. Report its gaps; do not call the rebuild right where nothing was compared.

Read code with `search --in DIR/places/<place id> --text T` (MCP: `search_scripts`, `read_project_script`). A step's record says what was read, what was checked and what it does not show (`evidence`): pass those limits on. A new capture makes older results `stale`; run them again (search refuses stale scripts). `capture` without `--place` needs the running client. Over MCP a long step answers with a job id: poll `job_status`.

The sections below are the single steps, for what the project workflow does not cover.

## Single steps

Use `--out DIR` for directory outputs (`sample --out` and `fit --out` are file paths).

0. New game: `dump --out DIR` first (no input needed), then `search --in DIR --text T` for the behavior in question and read the rule from code (`DIR/functions.jsonl` indexes functions by name). Over MCP: `dump`, poll `dump_status` until `finished`, then `search` and `read_script`. `DIR/assets.jsonl` maps each asset id to its live table, sheet position and script uses. Success: exit 0 and `report.json` shows few `not_recovered`. A top-level `local X = X` is a captured variable whose value the script does not contain: the comment at the top says what it held when captured, and it must be supplied before the script can run. In a file marked `NOT SHARED`, equal captured names are one variable. Check any rule against live values before calling it verified; use the steps below for live data.
0a. To rebuild the world: `map --out DIR` (MCP: `map`). Part worlds: insert `DIR/map.rbxmx` in Studio. Script-table worlds: place `DIR/objects.jsonl`, and fill `DIR/grids.jsonl` with the drawing rule read from the dumped renderer script (cell size, sheet, index, depth). Success: exit 0 and `no_result` empty; read `limits` and `unknown` in `DIR/map.json` and state them. Check the rebuilt world against a second capture, never against the one it was built from.
0c. Game with a lobby or several places: start `watch OUT` and let the user play from place to place; it captures each place once. Then `dump --source SNAPSHOT --out DIR` per place, `places candidates DIR...` for places not captured yet, `places combine DIR... --out ALL`. Success: every wanted place has a snapshot whose `.world.json` has `complete` true and `mixed` false. Best is to stay in each place until `watch` prints its `loaded` capture. A place that sends the client back after seconds still leaves its last whole copy, with `stage` `early` in `.world.json`: `complete` there means memory was read whole, not that the place had loaded, so compare its scripts with the lobby's before using it. A refused launch (no join in `worlds.jsonl`) leaves no code of the place: enter it by playing the lobby; never try to get around the refusal. A rule read in one place is not shown to hold in another unless `combined.json` has the same function in both.
0d. Place that lasts seconds or less: `places brief --place ID --seconds 3 --out DIR`, wait for `ready: join now` (on stderr with `--json`), then join. Success: `scripts` new since the join is above 0 and most are named. It holds what arrived in that time, not everything the place loads later: say so. A refused join gives nothing. To read every script a running client holds, also those that never ran: `containers --out DIR`.
0e. Lobby made of buttons, only when the user agreed to input: `drive press --out DIR` lists buttons, `drive press PATH --allow-keys MouseLeft --out DIR` clicks one. Prefer a private or friends-only session, and read that setting back before confirming. An error with `not clicked` means no click was sent for that button; `input stopped` can come after the button went down. Either way list the buttons again before a retry.
0b. To check a rule read from the dump: write one spec per function (format: README, "Checking a recovered function"), then `check SPEC... --in DUMP --out DIR` (MCP: `check`, poll `check_status`). The spec must call the recovered function; repeating its formula proves nothing. Prefer values that change without input. Success: changes predicted, controls near zero, altered copies noticed. Exit 0 only means it ran. Report `NOT TESTED` specs, lines not exercised and any `tol` or `scale` as such, and explain misses from the states around them before blaming the recovered code.
1. `probe`. Success: process found and readable. Otherwise stop and report.
2. `scan chunks --out DIR`, `classify --out DIR`, `carve`, `decompile --out DIR` (default auto encoded/raw; `--encoded`/`--raw` to force; `decompile FILE` prints the source of one bytecode file; `--check` compiles the source again with lune and writes the functions that then behave differently to `check.json`: read the bytecode of those yourself before trusting their source). Success: chunks listed, engine vs game separated, per-chunk decompile failures printed. Do not claim source was recovered unless `DIR/src/*.luau` exists. The output is decompiler output (possibly lossy or wrong), not original source. If a game script is missing from the chunks, its loaded functions usually are not: `snapshot --out FILE`, then `functions calibrate`, `functions list --module M`, `functions decompile` with `--source FILE`. Success: calibrate exits 0. Prefer rules read this way over fitted ones.
3. `assets --census --out DIR`, then `--tag`/`--json-key`. Success: nonzero blocks per requested tag.
4. `calibrate --out DIR --truth-from-chunks DIR/chunks.jsonl` (precision) and/or `--truth-file FILE` (recall). Success: exit 0 and `DIR/graph/calibration.json` has `ok: true` AND `truth_checked: true`. On failure stop. Later commands refuse `truth_checked: false` unless `--allow-unchecked` (debug only; never for results). Re-run after every client restart. The client must be inside a game; at the menu calibration fails.
5. `graph strings`, `graph tables --keys ...`, `graph instances --discover --out DIR`, with key names from decompiled source or discovered classes. Success: exit 0 (exit 2 means no passing matching calibration). Never use `--unsafe-default-layout` for results.
6. `sample --out FILE --from-graph DIR --class ID --limit N --fields NAME[=KEY] ...` (or `--table 0xADDR`). Success: samples written, low rejected count, expected stop reason. Addresses are valid only for the current process.
6a. To find live state without choosing fields by hand: after `graph instances --discover --out DIR`, run `discover live --out DIR --duration 30 --per-class 4` (add `--calibration FILE`, `--chunks CHUNKS_DIR` for a game/engine label). Read `DIR/live.json` / the top-20 table: classes with oscillating/irregular/monotonic fields on many instances (and churn) rank first; clock/counter-only classes rank low. Addresses are valid only for the current process.
6b. Short-lived pooled objects: do not use a saved address list. `track --out DIR --duration S --class-keys ... --class-size N --fields elapsed=KEY pos=KEY --static ID_FIELD=KEY ORIGIN_FIELD=KEY DIR_FIELD=KEY --origin-static ORIGIN_FIELD --elapsed-field elapsed` (add `--calibration FILE`; use a new `--out` for every run). It finds the class by key signature, starts a trace when the elapsed field moves, ends it on reset/stall, and writes `DIR/trace.NNNNN.jsonl` that `cases build --traces DIR --pos-field pos --t-field elapsed` consumes. Success: exit 0, `traces_written` in `track_summary.json` large enough for a held-out split (>= 8), few `unreadable` stops. Exit 1 with no lives means nothing moved (e.g. the player was not firing): say so, do not fabricate.
7. `fit --trace FILE` per trace (`--axes --origin --x-field/--y-field/--z-field --freq-range` as needed). Check `warnings` and `outlier_indices`; phi is relative to t0.
8. `cases build --traces DIR --out DIR2` (or `cases import-capture FILE --out DIR` first for a legacy capture). Success: held-out cases written; heed warnings (n_heldout < 3, residual >> noise). If it warns about discrete heading clusters, the objects fly in several directions: re-track with `--static ... DIR_FIELD` and rebuild with `--angle-from FIELD` (heading is then a per-case input read from memory, not fitted; mutation only touches shared params). Do not split cases by hand by held-out positions. `--trim-ends N` / `--regular-tol R` are recorded sample rules (time axis only, same for train and held-out); report that frame-hitch samples are unverified when used.
9a. Automatic traces (optional, own/private server only): `drive schedule --seed N --duration 90 [--mouse] --out S.json`, then `drive record --schedule S.json --table 0xADDR --follow body --clock-field FIELD --out DIR` (`--dry-run` first). Brings the Roblox window to the front itself (background input does not reach Roblox gameplay; tested), then sends W/A/S/D/Space keyboard input to it. Mouse clicks and cursor moves run only if the user passed `--allow-keys MouseLeft` (over MCP: only the user's `REBLOX_ALLOW_KEYS`; you cannot enable it); moves are fractions of the client rect and a click is checked (cursor inside the rect, Roblox window topmost under it) just before each event. Schedules are open loop (fixed before the run, never computed from game state). Aborts on focus loss or F8; console-close handling is best effort and a hard kill cannot release keys, so run `drive release` after one. A `degraded` status means discard the recording. `input.jsonl` and `samples.jsonl` share the perf_counter clock; align them to fit input->response. Same tools via `reblox-mcp` (no process-name or command parameters).
9. Write the port, then `verify --cases DIR2/cases --port-cmd 'CMD' --mutate`. Success: all cases pass, baseline passes, every mutant killed, no mutant in `error`.
10. Report each behavior as `verified (held-out)`, `in-sample`, or `unverified`, with n_heldout and the min detectable perturbation.

## Engine object tree (positions, health, hierarchy)

Luau tables miss most live state. After `scan chunks` (for truth) run `engine calibrate --out DIR --chunks DIR/chunks.jsonl`. Success: exit 0, `DIR/engine/layout.json` has `ok` and `truth_checked` true; read `checks` and `truth` for the numbers. Then `engine tree --out DIR` (Player names are redacted unless `--no-redact`) and `engine sample --out DIR --duration 20` (all classes; `--class NAME` to narrow); rank fields come as `+0xNNN f32|i32|f64` without names (a game clock shows as an `f64` `clock` with slope 1.0), so treat them as hypotheses until a held-out check. For class and property names run `engine reflect --out DIR --chunks DIR/chunks.jsonl`; success is exit 0 and `DIR/engine/reflect.json` with `ok` true (classes, bases, declared properties with value types). It names properties, not their field offsets, so do not label a sampled `+0xNNN` slot with a property name. Re-run calibrate after every client restart. Read-only; never claim an offset that is not in `layout.json`.

## Rebuild a game in Studio

Goal: a private place that runs on rules read from the game, with checks that would fail if a rule were wrong. Two routes, each proven on one game only: port the rules by hand (below, a 2D game drawn by scripts), or run the game's own recovered client whole (next section, a 3D game). Prefer the second when `dump` recovers nearly every function. Keep the place, captures and pictures outside the repo.

### Run the recovered client whole

The game's own code draws its interface, plays its sounds and moves its player; only the server's side is written by you.

1. In the game, with the character in the world: `snapshot --out S`, then from S: `dump`, `engine calibrate`, `engine reflect`.
2. In an empty Studio place of your own: `engine ruler CLASS... --reflect REFLECT --out LAYOUT` measures where each property is stored.
3. `engine export ROOT... --source S --layout LAYOUT --index INDEX --offsets OFFSETS --out DIR` (OFFSETS is `engine/layout.json` from `engine calibrate`) writes screens, sounds, models, map and lighting as Studio files. `--blank` empties chat and player lists.
4. `engine held --source S --dump DUMP --index INDEX --out DIR` writes what every script captured. `engine scaffold --out P`, then `engine rebuild DUMP/scripts/CONTAINER --source S --held ... --index ... --layout ... --ours ours.json --out P/recovered`.
5. Fill the parts marked GAME in the scaffold: how modules are found, which one starts first, what the server answers. The recovered network module names every message and its arguments. Add the exported files to the project file, build with rojo.
6. `engine play open:PLACE start wait:10 log shot`, and `client:` steps that call the `Ask` probes. `engine audit` lists what to look at first. `engine assets FOLDER` tells which pictures, meshes and sounds Roblox serves you.
7. Walk every page, item and mechanic; use a list of what was opened, not memory.

What the recording cannot hold, and what to do:
- Code at the top of a module is missing: connections to engine events and lines that start other modules. Connect the recovered functions again in `Held/Ours`, a module that gets the runtime; compare started modules with `engine audit --cache ... --loaded ...`.
- Running threads are missing: start them again from the game's own loop function.
- Objects that keep an engine connection must be made again with their own `new` (`H.remake`).
- Maps keyed by objects of the recorded session (button registry, players, sounds playing) must start empty: put their address under `empty` in `ours.json`. Check each one first; emptying a constant list once turned off a feature without an error.
- Match state (timers, votes, own player's status) must be reset, or handlers fail half way.
- The recorded player's settings apply too. They had shadows and light effects off, which looked like missing lighting.
- Folders the game makes at run time must exist. Pages that fill from player data start after it arrived.
- An asset id is not an asset you can use. Sounds are often private to the owner: report them as missing, do not work around it.

Unknown numbers: look in the game's own interface code first; a page that prints a field next to a readable label settles it. Whatever stays unknown is `ours`, marked in the code.

Movement: `follow:PART_EXPRESSION`, `keys:[...]`, `take:walk.json` records positions from the engine, independent of the game's code. Compare with the rule through `reblox.check.wrong`: `failing` must be empty for the right numbers and `survivors` must be empty too, or a wrong number would have passed. This compares the rebuild with the recovered rule, not with the live game.

### Port the rules by hand

1. Collect, with the user inside the world: `dump --out DUMP`, `map --out MAP`, `snapshot --out A`. Then a second `snapshot --out B` after the user has moved or rejoined. B is held out: never read a rule or a number from it.
2. List what exists before building: use `search` for movement, collision, camera, drawing, damage, stats, status effects, entities, NPC prompts, HUD and minimap. For each, note the script and function that holds the rule.
3. Sort each item into one of three groups and keep the list current:
   - read: the rule or number is in client code or live memory.
   - observed: fitted to recorded behaviour.
   - ours: the client never receives it (usually enemy decisions, spawn placement and timing, drops, what an NPC screen loads). Invent the least that makes it playable and mark it `ours` in the code.
4. Port rules as plain modules without engine calls, so the same code runs in a command-line Luau runtime and in Studio. Port the whole function, including the steps after the main one: a skipped last correction once let the player slip through thin walls and looked like a game quirk.
5. Export recorded numbers and places to data modules with a script; do not type them by hand. Definitions sent by the server (enemies, shots, items) are often complete in client tables even when their behaviour is not.
6. Pictures: refer to asset ids from `assets.jsonl` with their sheet position. Do not download or upload them without the user's permission.
7. World: follow step 0a. For script-drawn worlds port the renderer's rule for picture choice, offset and depth, then compare every object, tile and depth against B.
8. People: replace other players' names with numbers and leave out their tags and looks.
9. Check in this order, and report exact counts:
   - rules against recorded traces and against B;
   - each check again with the rule broken on purpose; it must fail;
   - the playable room driven by scripted input, including standing still at each arrival place;
   - Studio playtest: start-up checks, pictures loaded, console errors, frame rate, and a screenshot of every feature. Look at each screenshot; passing checks missed hidden arrival spots, cut-off text and a player killed on arrival.
10. Report the three groups from step 3, the part of the world that was not loaded, and anything not compared with the live game. When something kills or blocks the player unexpectedly, look first at the parts marked `ours`.

`engine play` drives Studio through its own MCP server. Use it only on the user's own place. Never look up whether the target game has public source: the rebuild must come from the client alone.

## Hard rules

- No guessed values. Every number comes from live memory, a decompiled chunk, or a fit. Exception: the layout candidate set, bytecode version window and engine/TS marker list are built-in heuristic hypotheses; calibration picks among layout candidates using live truth.
- Motion verification covers only linear and linear+sine (2 axes); other motion needs new model code.
- Calibration must pass first and match the current process.
- Never loosen tolerance or `--k` to make a case pass. Tolerance comes from measured noise, not from the residual of the fit under test.
- Only held-out cases count as verified. `--allow-insample` results are in-sample.
- Every mutant must be killed; a survivor or `error` means the cases or port need fixing.
- Memory access is read-only. `drive` sends bounded, open-loop input (mouse only if the user opted in, checked against the Roblox client rect and topmost window), not driven by game state (except `drive press`, which reads button positions and reactions); checks are made at about 10 ms granularity, not continuously. Client-side only.
- Do not commit dumps or live traces.

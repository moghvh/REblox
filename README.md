<div align="center">

# REblox

**Reverse engineering for Roblox games, from your own running client.**

[![Tests](https://github.com/moghvh/REblox/actions/workflows/test.yml/badge.svg)](https://github.com/moghvh/REblox/actions/workflows/test.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB.svg?style=flat&logo=Python&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-only-0078D4.svg?style=flat)
[![License: MIT](https://img.shields.io/badge/License-MIT-2E7D32.svg?style=flat)](LICENSE)

</div>

## Contents

- [Overview](#overview)
- [Features](#features)
- [Getting started](#getting-started): [Prerequisites](#prerequisites), [Installation](#installation), [Usage](#usage), [Testing](#testing)
- [From game to rebuilt place](#from-game-to-rebuilt-place)
- [The decompiler](#the-decompiler)
- [What it has shown so far](#what-it-has-shown-so-far)
- [Limits](#limits)
- [Responsible use](#responsible-use)
- [Project structure](#project-structure)
- [Reference](#reference)
- [Contributing](#contributing)
- [License](#license)
- [Acknowledgments](#acknowledgments)

## Overview

REblox reads the client's memory from a separate process, recovers the game's client scripts, world, properties and animations, builds a place from them for your own Roblox Studio, and checks that place against what was recorded. It only reads the client's memory: no injection, no writes, no drivers. The optional `drive` command sends ordinary keyboard and mouse input to the game window. Every answer comes from the live client, not from web pages or offset lists, and says what it did not read.

Use it from the command line, or let a coding agent use it through its MCP server and skill. It is research tooling for Windows, at version 0.1: expect rough edges and changing commands.

## Features

| | What it does | Command |
|---|---|---|
| **Capture** | Takes a snapshot of the client and gets every loaded script and the engine's object tree out of it | `capture`, `dump` |
| **Decompile** | Turns Luau bytecode, formats 3 to 14, into readable source with REblox's own decompiler | `decompile` |
| **Search** | Finds text in recovered scripts and asset records | `search` |
| **World** | Copies objects, properties, terrain and animations | `map`, `properties`, `terrain`, `motion` |
| **Several places** | Follows the client from a lobby into the real game and captures each place, also on visits of seconds | `watch`, `places` |
| **Rebuild** | Writes a Studio project that runs the recovered client code, with a stand-in for the server | `rebuild` |
| **Check** | Compares the rebuilt place with the capture, and recovered functions with the live game | `compare`, `check`, `verify` |
| **Agents** | MCP server and skill for Claude Code, Cursor and Codex | `setup` |

A capture of a game gives a folder with every client script the game had sent, under its path in the game, and a record for each step of what was read, what was checked and what is missing.

## Getting started

### Prerequisites

- Windows, with a Roblox client of your own that is in the game you study
- Python 3.11 or newer
- several GB of free disk per capture, and 5 GiB to spare beside it
- for rebuilding: Roblox Studio with its MCP server, and [rojo](https://github.com/rojo-rbx/rojo)
- for checking recovered rules, and for the decompiler's own tests: [lune](https://github.com/lune-org/lune)

`reblox doctor` lists what is ready and what is missing.

A command that fails says why in one line. To see where in the code it failed, for a bug report, set the environment variable `REBLOX_DEBUG` to 1 and run it again.

### Installation

```powershell
git clone https://github.com/moghvh/REblox.git
cd REblox
pip install -e ".[mcp,test]"
```

To let a coding agent use it, register the MCP server and the skill:

```powershell
reblox setup
reblox setup --apply
```

The first command only shows what would be added; the second writes it, after backing up files that exist. It covers Claude Code, Cursor and Codex (`--client claude|cursor|codex`, repeatable), keeps every other entry, and `--remove --apply` takes it out again.

In Claude Code the repository can be added as a plugin instead:

```powershell
claude plugin marketplace add PATH_TO_THIS_REPOSITORY
claude plugin install reblox@reblox-local
```

The plugin starts `python -m reblox.mcp_server`, so `python` must be the interpreter you installed the package into.

### Usage

Join a game, then:

```powershell
reblox doctor
reblox capture --project mygame
reblox status --project mygame
```

`status` shows what was recovered and names the next command. To get only the scripts, without a project:

```powershell
reblox dump --out mydump
reblox search --in mydump --text FireServer
```

Keep captures outside the repository: they hold the game's code and may hold account names.

### Testing

```powershell
python -m pytest -q
```

Tests that need `lune` are skipped when it is not installed. `python tests/corpus/run.py` also checks the decompiler on ten open-source libraries; it downloads them and takes some minutes.

## From game to rebuilt place

A project is one folder per game; every command below except `doctor` takes `--project DIR`, `--place ID` (default: the first place captured) and `--json`.

1. `reblox doctor` - what is ready and what is missing, and how to fix it. No memory is scanned.
2. Join the game, then `reblox capture --project DIR` - a snapshot, every script and the engine's object tree. `status` shows what is done, missing or stale and the next command; `evidence` shows what each step read, checked and did not show. With several clients open, choose one with `--pid`. `--source FILE` takes an existing snapshot (with `--place ID`, only one of that place), `--again` takes a new one, `--only STAGES` runs some stages, `--no-held` skips the slow one. Without a readable client it stops with an error; `--place ID` works on a kept capture instead.
3. `reblox properties --project DIR` (where the engine keeps each property; it starts a Studio of its own on an empty place to measure), `terrain --project DIR` (the ground) and `motion --project DIR` (what the place animates and how, its rigs' joint faults, which animations are missing). `motion --ask` asks a Studio which animations your place is refused, and reads the clips of those that the client had loaded out of the capture.
4. `reblox rebuild --project DIR` - `DIR/rebuild/<place id>`: a Studio project that runs the game's own recovered client code, with a stand-in for the server and `place.rbxl` built with rojo. Your files under `ours/` are never overwritten. What the game had put on the captured character (hitboxes, welds, sounds, remotes) goes on each new character; the captured player's own avatar and accessories do not.
5. `reblox compare --project DIR` - how complete and how right that place is against what was captured. It runs the place in Studio; `--no-studio` compares files only. It refuses a stale or failed rebuild: run `rebuild` again, or name the file with `--built`.

A new capture makes every older result stale, so two visits are never mixed. The server's side of a game never reaches a client: the stand-in `rebuild` writes for it has to be filled in by you (or your agent).

## The decompiler

It is written in Python and needs no other program. This is its real output for a small script compiled at `-O2` without debug information, so every local and parameter below has a name that was inferred or numbered:

```lua
local Players = game:GetService("Players")
local Heal = game:GetService("ReplicatedStorage"):WaitForChild("Heal")

local v1 = function(p1, p2)
	local v2
	local v3 = p2 or 50
	for _, v in Players:GetPlayers() do
		local Character = v.Character
		if Character and Character.PrimaryPart then
			local Magnitude = (Character.PrimaryPart.Position - p1).Magnitude
			if Magnitude < v3 then
				v2 = v
				v3 = Magnitude
			end
		end
	end
	return v2
end
```

One file, printed; or a folder of `.luac` files, written to `OUT/src`:

```powershell
reblox decompile script.luac
reblox decompile --input chunks --out OUT
reblox decompile --input chunks --out OUT --check
```

`--check` compiles the source again with [lune](https://github.com/lune-org/lune) and compares what each function does before and after: both versions run on made-up values, down the same 48 choices of branches, and every call, write and result has to match in order. It writes `OUT/check.json` with the functions that differ and how much of each function was reached. A difference is worth looking at; no difference is evidence, not proof. The exit code is 3 when something differs or could not be compared.

What it does with each part of a script:

- **Kept:** what the code does, its constants, and the names of globals, fields and methods.
- **Kept only when the bytecode has debug information,** which none of the scripts captured so far had: names of locals and parameters. Otherwise they are inferred from use (`game:GetService("Players")` becomes `Players`) or numbered.
- **Kept only when the compiler wrote them down,** which depends on its settings: types of parameters, and those only roughly. A table type comes back as `{}`, a function type as `(...any) -> ...any`, and the type of an object not at all.
- **Gone for good:** comments, all other type annotations, and small functions that the compiler copied into their callers. The copied code is there, the call is not.
- **Refused:** damaged bytecode, and the experimental class constants. The error names the reason; no made-up source is written.

## What it has shown so far

Each number about a game is from one game or one recording; none says how the next game will go.

The two figures on real scripts, a game's and Roblox's own, were measured before the latest changes to how the decompiler names variables and lays out code, and have not been measured again. The figures on open-source libraries and the first ones on random programs are from the current version.

- **Decompiler, open-source libraries.** 1,323 files of ten libraries, compiled at both optimization levels Roblox uses, give 2,632 bytecodes: all of them decompiled and compile again. The comparison behind `--check` covers the 42,803 places where they create functions, and found a difference in 11. Those 11 are listed in `tests/corpus/baseline.json`, and `python tests/corpus/run.py` repeats the measurement. Seven of the files do not compile to begin with; they are listed there too.
- **Decompiler, real scripts (earlier version).** Two places of one game: all 787 readable bytecodes decompiled and compile again. One more could not be read: it belongs to no script object, is partly written over, and matches 81% of the bytes of a script that was read whole, so it is most likely an old copy of that one. Of their 8,727 functions, 5,262 (60%) compile back to the same instructions and registers, and 2,301 (26%) to the same instructions in other registers. 224 have the same instructions in another order of blocks, 247 use a shortcut for built-in functions that no public compiler writes, 677 differ in some instruction, and 16 could not be compared. A difference alone does not say whether a function behaves differently, so the comparison behind `--check` was run on all of them. The functions are created in 9,054 places, and all of those did the same in at least one of the four compiler settings tried; for 8,223 of them the comparison ran through every instruction. This is evidence on made-up values, not proof.
- **Decompiler, Roblox's own scripts (earlier version).** 1,500 picked at random from those the client loads: 1,499 decompiled; the other is damaged: pieces of other scripts lie over the first half of it, most of its table of names included. Of 7,137 functions, 5,448 (76%) compile back to the same instructions and registers and 1,306 (18%) to the same instructions in other registers. The same comparison of behaviour was run on these: the functions are created in 7,262 places, and all of those did the same in at least one of the four compiler settings tried, 6,989 of them with every instruction reached. Again evidence, not proof.
- **How the instructions of those two are counted.** Roblox's compiler is not public, so each function counts with its best result from two public compiler versions at two optimization levels, and how imports and table constants are stored is not counted as a difference.
- **Decompiler, behaviour.** The current version was run on 14,400 randomly generated programs, each compiled at two optimization levels: all 28,800 decompiled programs gave the same output as the original. A program is stopped after 3,000 lines of output, and 1,665 end in an error; the output up to that point is compared, not the error message. Earlier versions gave the same output in 15,450 runs of 5,150 other programs at three levels, and in 2,100 runs of 700 more, with error messages compared too.
- **Movement rules, checked on objects not used for the fit.** 155 of 155 held-out cases within tolerance, and 6 of 6 deliberately wrong versions caught, on each of 3 splits of a 240 s capture with 525 traces. This leaves time-step outliers out (`--trim-ends 1 --regular-tol 0.12`): 57 to 75 samples per split were dropped, and 2 more cases per split are not counted because they lost too many. Without that rule: 136 of 142, 16 not counted. It checks the fitted rule against unseen live data, not an independently written port.
- **Short visits.** A visit of 3.48 s held 153 of the 185 scripts (83%) that a later capture had and the lobby did not. Of 157 names compared, 156 were equal, 1 was missing and none were wrong.
- **Rebuilt by hand with these tools,** in private Studio places: one 2D world drawn by scripts (rules ported) and one 3D world (its own recovered client code run whole).
- **Rebuilt by `reblox rebuild`:** one 3D place of several thousand objects and several hundred scripts, nearly all of them with their whole code. Roblox refused some of its animations to the rebuilt place; most of those clips were read out of the capture, the others had not been loaded. In Studio the client code runs, and a handful of interactions were each done once, with a test script placing the character in front of the object. The server's replies to them are hand-written, not recovered. Much of the place was not tried.

## Limits

- Client side only. Server scripts never reach the client and cannot be recovered.
- The client's memory is only read. Nothing is injected, hooked or sent over the network, and Roblox's anti-cheat is not touched.
- Only what the client has loaded exists: areas, scripts and objects it never received are missing.
- Decompiled code is not the original source: names, structure and control flow may be lost or wrong. Check a rule against live values.
- Assets are referenced by id. What Roblox refuses to serve stays missing.
- A rebuild that runs does not show that it behaves like the live game; only a comparison with a recording does.
- Keep rebuilds, captures and pictures private and outside the repository: code and art belong to the game's makers.

## Responsible use

REblox is an independent project. It is not affiliated with, endorsed by or supported by Roblox Corporation; Roblox and Roblox Studio are its trademarks.

- Use it on your own client and your own account, to study, to learn, or to check your own work. Roblox's terms and the rules of a game may forbid what you do with it, and may cost you the account: reading them is up to you.
- Recovered code and art belong to the game's makers. Do not publish them, and do not publish a rebuilt game as your own.
- It is not a cheat and will not become one. `drive` is for private servers you own.
- Captures can hold other players' names. Do not share them.

## Project structure

```text
src/reblox/
  proc/        finds the client and reads its memory, or a snapshot file
  bytecode/    finds Luau bytecode, reads it, decompiles it
  layouts/     how Luau's own objects lie in memory
  graph/       live Luau strings, tables and classes
  engine/      the engine's object tree and property values
  trace/       samples values over time and fits motion to them
  verify/      checks a port against traces kept out of the fit
  check/       runs recovered functions on live states
  assets/      asset ids and embedded data blocks
  worldmap/    the built world as a Studio model
  terrain/     the ground
  motion/      rigs and animations
  places/      games made of several places, and short visits
  project/     one folder per game, its steps and their evidence
  rebuild/     the Studio project made from a capture
  compare/     the rebuilt place against the capture
  drive/       optional keyboard and mouse input, bounded
  agent/       setup and checks for coding agents
  cli.py, mcp_server.py
skills/reblox/ the skill agents read
tests/
```

## Reference

Every command also explains itself with `--help`. The sections below hold the details:

- [Agents (MCP server)](#agents-mcp-server)
- [Scripts and world of one visit (dump, search, map)](#scripts-and-world-of-one-visit-dump-search-map)
- [Games made of several places (watch, places)](#games-made-of-several-places-watch-places)
- [Checking a recovered function (check)](#checking-a-recovered-function-check)
- [Rebuilding by hand (engine ruler ... play)](#rebuilding-by-hand-engine-ruler--play)
- [Lower-level commands (in order)](#lower-level-commands-in-order)
- [Engine object tree (engine ...)](#engine-object-tree-engine-)
- [Driving input (drive, optional)](#driving-input-drive-optional)
- [Output formats, tolerance and result labels](#output-formats-tolerance-and-result-labels)

### Agents (MCP server)

<details>
<summary>Show</summary>

`reblox-mcp` (`pip install -e ".[mcp]"`, or `python -m reblox.mcp_server`) is a stdio MCP server. It runs the CLI. `reblox setup --catalog` prints its tools:

| Tool | What it does |
|---|---|
| `probe` | Find the Roblox client process and report whether it is readable. |
| `dump` | Start here for a new game: write every loaded game script as readable source, plus a function index and asset list. |
| `dump_status` | State of a dump: running, finished, failed, or unknown (started by an earlier server process and no report yet). |
| `check` | Test whether recovered functions are right: record live tables of the running game and see if the functions of the finished dump in `dump` give the values the game had next. |
| `check_status` | State of a check: running, finished, failed (a spec could not be run; the log says which), or unknown (started by an earlier server process). |
| `search` | Search the scripts of a finished dump in `out`. |
| `map` | Write the world the client has loaded to `out`: parts.jsonl and map.rbxmx (opens in Studio) for games built from parts, objects.jsonl and grids.jsonl for worlds that scripts keep in tables. |
| `read_script` | Read a decompiled script of a dump: `file` as given by `search`, from line `start`, at most 400 lines. |
| `graph_tables` | Find and decode live Luau tables whose key set includes `keys` (comma-separated names). |
| `sample` | Sample table fields over time to the trace file `out` (workspace-relative; torn-read guarded, read-only). |
| `drive_schedule` | Generate a deterministic key-excitation schedule (taps, long holds, sudden stops, reversals, diagonals, idle gaps; Space jumps only if jumps=true). |
| `drive_run` | Send a key schedule (workspace-relative JSON from drive_schedule) as ordinary keyboard input to the Roblox window. |
| `drive_record` | Run a key schedule (same non-widenable guardrails as drive_run) while sampling the Luau tables at `tables` (hex addresses) at max rate. |
| `drive_release` | Release stuck input after an aborted or killed drive run: W/A/S/D/Space plus any key or mouse button of the user-enabled set (REBLOX_ALLOW_KEYS) that the OS reports as down. |
| `fit` | Fit motion models (linear / linear+sine) to a sampled trace file (workspace-relative). |
| `job_status` | State of a project job: running, finished or failed, with its last log lines and, once over, its result. |
| `doctor` | What is ready and what is missing (client, game, Studio, tools, disk, RAM), with how to fix it. |
| `capture` | Capture the world the running client is in into the project folder: snapshot, scripts and engine objects. |
| `status` | Which places a project holds and which stages are done, stale or missing. |
| `evidence` | The latest record of every finished stage: what was read, what was checked and what it does not show. |
| `search_scripts` | Search the captured scripts of a project's place (see `search` for the arguments and the answer). |
| `read_project_script` | Read a captured script of a project's place: `file` as given by `search_scripts`. |
| `properties` | Find where the engine keeps each property, so that they can be read from the capture. |
| `terrain` | Read the terrain (the ground) out of the capture. |
| `motion` | What the place animates and how, its rigs' joint faults, which animations are missing and which of those the capture holds. |
| `rebuild` | Write a Studio project for the place under PROJECT/rebuild from what was captured. |
| `compare` | How complete and how right the rebuilt place is against what was captured. |

The project tools answer within about 15 s, with the result or with a job id for `job_status`; one heavy job runs at a time, its output kept in `PROJECT/jobs/` (`map` and `graph_tables` answer when done and count as one). `search_scripts` and `read_project_script` refuse scripts of an older capture or of a failed stage. No tool takes a process name or a command, and pids you pass are pinned to the image allowlist. The agent cannot widen the guardrails: allowed keys/mouse, an extra stop key, the duration cap and the image allowlist come only from the environment variables `REBLOX_ALLOW_KEYS`, `REBLOX_STOP_KEY`, `REBLOX_MAX_DURATION` (default 300, max 900) and `REBLOX_IMAGES`. File and project paths must stay inside `REBLOX_WORKSPACE` (default: a `runs` directory next to the repository folder).

</details>

### Scripts and world of one visit (`dump`, `search`, `map`)

<details>
<summary>Show</summary>

`snapshot --out FILE` saves process memory to a dump that every `--source` option accepts, so analysis runs offline and survives a rejoin (several GB; keep it out of the repo).

`dump --out DIR` is the one-command start for a new game: snapshot, bytecode scan, opcode table, then every loaded game script as `DIR/scripts/<path>.luau`, with `functions.jsonl` (function index) and `assets.jsonl` (asset ids) and `report.json` (counts, what was not recovered). It needs no player input, takes minutes and keeps the snapshot (several GB) in `DIR/memory.readump`. `--source FILE` reuses a snapshot, `--engine` adds Roblox's own scripts. Captured variables are named after the script their live value comes from; comments at the top of each file say what they hold. A variable used by several functions stays one shared variable; a script where that could not be kept says `NOT SHARED` at the top and is counted in `report.json`. Values a script captured are not in its bytecode, so supply them before running it. If a script's main function is no longer in memory, its functions are listed one after another. Scripts the client has not loaded and server scripts are absent.

`assets.jsonl` has one line per asset id: the live tables that hold it (owning script, path, and sheet fields such as `imageRectOffset`) and the script lines that use it. It stores ids, not files. An id kept as a bare number is not recognised, and an id seen only in engine memory is listed without an owner.

`functions calibrate --chunks DIR --out OUT` derives the client's opcode table by matching loaded functions to chunks carved from the same client version, and rejects a table below 99.9% on held-out functions. `functions list [--module M] [--function F]` lists loaded functions with script, name and line. `functions decompile --opcodes OUT/opcodes.json --module M --out DIR` rebuilds them as bytecode and decompiles them. Use these for game scripts whose serialized bytecode was already freed. In output `UPVAL_n` is a captured variable; local names are the decompiler's, not the author's. Server scripts are never in client memory.

`search --in DIR --text T [--regex] [--ignore-case] [--file PART] [--limit N]` searches the scripts of a finished dump and prints `file:line: text` with exact totals; if `T` is an asset id it also prints the record from `assets.jsonl`. Exit 1 means no match.


`map --out DIR [--source FILE] [--calibration FILE] [--no-parts] [--no-scripts] [--strings]` writes the world the client has loaded, from live memory or a snapshot. No offsets, class names or field names of a game are built in.

- Worlds made of parts: `parts.jsonl` (class, name, parent, position, rotation, size, colour, transparency, material, asset ids) and `map.rbxmx`, a model Studio can insert. The engine layout is calibrated first unless `--calibration` is given. Meshes and unions become blocks of the right size; collision flags, shapes and terrain voxels are not read. A snapshot needs `snapshot --all` for this half, because class descriptors sit in the program image. Avatars are left out.
- Worlds kept in script tables: `objects.jsonl` (every object with a class script and a position, plus lists of placements it owns) and `grids.jsonl` (integer grids such as tile layers; `first` is the first array index, `held_by` names the objects that say where the grid lies). How a cell value turns into a picture is game code: read it in the `dump`.
- `map.json` holds counts per class, the bounds and the limits. If one half gives nothing, the command prints PARTIAL and names it in `no_result`; the exit code stays 0 when the other half worked. Only loaded areas exist in client memory: move the character and run again for the rest. Numbers that identify people are never written; text values only with `--strings`. Table keys are written as they are, so a table keyed by player name contains those names.

Exit 0 if either half found something, 1 if neither did, 2 for a usage error.

`peek --addr A --len N [--zero-fill]` hex-dumps memory.

</details>

### Games made of several places (`watch`, `places`)

<details>
<summary>Show</summary>

A client holds only the place it is in, so each place of a game needs its own capture, taken while the client is there.

`watch OUT` follows the running client while you play. In each new place it copies the client's memory into RAM again and again, keeping the newest whole copy. When memory settles (never judged sooner than 20 s after the join, at the latest 60 s) it writes one `loaded` snapshot to disk. If the visit ends before that, it writes the last whole copy instead, marked `stage: early`. Such a copy needs free RAM of about the client's size plus 3 GB; with less, early snapshots go to disk, which is slower and misses more. `OUT/worlds.jsonl` logs joins, leaves, captures and launches with no join seen. It never sends input and never joins a place itself. Each snapshot takes several GB, and `watch` stops capturing when less than 5 GiB would stay free. Code a place loads after its `loaded` snapshot is not captured. When it ends it counts the captures; the exit code is 1 if captures failed and none was written.

Which place a snapshot is from comes from the client's own log file, the only source used besides process memory. It is written next to the snapshot as `FILE.world.json` (place, universe, client version, share of memory read) and copied into the dump as `world.json`. `complete: false` means less than 95% was read; `mixed: true` means the client changed place during the capture. Values not seen are marked unread.

Some places let a client in and send it back to the lobby seconds later. What such a visit gives depends on what the client had received by then. Measured on seven games, one visit each, with `watch`, which finds only functions the client has loaded, counting scripts absent from a capture of the same game's lobby:

| Copy taken after the join | Game scripts held | Not in the lobby |
|---|---|---|
| 3.1 s (partial copy) | 4 | 4 |
| 4.8 s | 2 | 2 |
| 5.4 s | 5 | 3 |
| 5.6 s | 5 | 4 |
| 8.6 s | 4 | 2 |
| 8.8 s | 260 | 257 |
| 19.1 s | 835 | 4 (the lobby ships nearly the same code) |

So `complete: true` on an early copy means the memory was read whole, not that the place had finished loading. Compare it with the lobby's dump before calling it the place's code.

#### Visits of seconds or less (`containers`, `places brief`)

The client also keeps each script it receives as one compressed block (a container), whether or not the script has run. `containers --out DIR` reads these from a running client, unpacks them, decompiles them and names them through the script objects that point at them. A container counts only when its decompressed length equals the length it states. How the resting copies are masked was a guess from general knowledge, accepted because that check then passes; it can change with a client update, and the command then finds nothing instead of returning wrong code.

`places brief --place ID --seconds N --out DIR` records a short visit, into a folder that holds no earlier one. Start it first, wait for `ready: join now`, then join. It keeps changed memory in RAM (`--ram`) and afterwards reports when each script's code arrived, counted from the join line in the client's log.

Measured on two visits to one place, entered from its lobby. Scripts new since the join, whole, by time after the join line:

| Visit 1 | Visit 2 |
|---|---|
| 1.05 s: 0 | 0.33 s: 0 |
| 1.61 s: 15 | 0.93 s: 30 |
| 2.12 s: 153 | 1.57 s: 153 |
| | 2.04 s: 154 |

So half a second after the join line gave nothing new there; most code came within about 0.7 s of the first piece. Visit 2 stopped at 3.48 s and held 153 of the 185 scripts (83%) that a later capture had and the lobby did not; the rest were loaded later. Of 157 names compared with that later capture, 156 were equal, 1 was missing and 0 were wrong. Other games, connections and computers will differ. A real kick was not tested: these visits were ordinary ones, recorded briefly. A place that refuses the join sends no code, so there is nothing to read.

`places candidates DUMP...` lists place ids the client holds, in recovered code (with file and line) or in live tables under a name that speaks of a place (`places.json`, written by `dump`), and which have no capture yet. Roblox's own scripts keep such tables too, so each find says whether the game's code uses the name. Ids of test builds can be among them. An empty list proves nothing: teleports often run on the server.

`places combine DUMP... --out DIR` puts several dumps into `DIR/combined.json` and `DIR/combined/code/`, keeping every version of every script. Pairs that differ get a `kind`: `changed` (a function loaded in both differs), `other functions loaded` or `no function in common` (each client had loaded different parts; says nothing about a change), `text` (older dumps without fingerprints). Only a change within the same place and version is a conflict.

Some places refuse a direct link and are entered only through the game's own lobby. A refused launch has no join and leaves none of the place's code: after three refused launches in a row the client held 0 game functions, against 11,352 in the lobby before. Play the lobby normally with `watch` running, or press the lobby's own buttons with `drive press` (below); the tool does not get around a refusal.

</details>

### Checking a recovered function (`check`)

<details>
<summary>Show</summary>

`check SPEC... --in DUMP --out DIR [--seconds 45 --hz 300 --states FILE]` records live tables of the running game and tests whether recovered functions give the values the game had next. It is general: a spec names any top-level function of a dumped script and the table it works on. Needs [Lune](https://github.com/lune-org/lune) (found under `~/.rokit`, on `PATH`, or with `--lune`). Writes `SPEC.states.jsonl` and `SPEC.result.json`. `--states` replays an earlier recording without the game.

```lua
return {
	name = "Spring.step", script = "ReplicatedStorage/Modules/Spring.luau",
	functions = { "step" },             -- the functions under test
	keys = { "_d", "_s", "_p0", "_v0", "_p1", "_t0" }, -- finds the tables; or root = "captured_4_1", a captured variable
	-- fields = { "_d", "child.x", "@captured_4_2" }: what to record (default: keys); "@" is a captured shared variable
	mode = "step",                      -- this state predicts the next one; "state": some fields follow from the others
	inputs = { "_t0" },                 -- what the function may see of the next state (time, new target)
	predicts = { "_p0", "_v0" },
	when = function(a, after) return true end, -- optional: which cases apply
	run = function(m, a, after)         -- must call the recovered function, never repeat its formula
		local p, v = m.fn.step(a._d, a._s, a._t0, a._p0, a._v0, a._p1, after._t0)
		return { _p0 = p, _v0 = v }
	end,
}
```

Also available: `m.clock(t)` (fixes `os.clock`), `m.set(name, v)`, `m.get(name)`, `m.script("Path.To.Script").fn`, and the spec fields `each`, `scale`, `tol`, `native`, `stub`. Allowed relative error is 1e-9 for numbers and 1e-5 for vectors and CFrames; `tol` and `scale` change that, so read the spec before trusting its result.

Read the output this way:
- `changes predicted` is the result. `watched closely` counts only pairs of states less than 8 ms apart, where the game is less likely to have written twice in between.
- The controls (nothing changes, always the most common value, inputs of another case) should be near zero. If one scores as high as the function, the test shows nothing.
- `altered copies noticed` changes one constant or operator at a time. Lines listed as not exercised are not confirmed by this recording.
- A miss can mean that the recorder skipped an update, not that the function is wrong. Prove it before saying so: if the table stores something about its previous update, list that field in `inputs`, accept only consecutive updates in `when`, and do not predict that field.
- Tables named by `keys` are looked up once, before recording starts. Objects the game creates later (a new bullet, a new character) are missed; `root` tables are looked up again during the run.
- `NOT TESTED` means no watched value changed. It is not a pass, although the exit code is 0 if something was recorded.
  A spec for which nothing was recorded fails.
- An altered copy that does not finish is stopped, and the output says how many ran.
- Recovered scripts and specs run without access to files, processes or the network.

</details>

### Rebuilding by hand (`engine ruler ... play`)

<details>
<summary>Show</summary>

`rebuild` above is the one-command route; these are its parts. They turn a snapshot into a Studio project that runs the game's own recovered client code with its own interface, models, sounds and lighting. The server's side never reaches a client; you write a stand-in for it. Tried on one 3D game; nothing is known yet about other games.

- `engine ruler CLASS... --reflect REFLECT --out LAYOUT` finds where each property is stored by placing marker objects in your own open Studio place and reading them from outside.
- `engine export ROOT... --layout LAYOUT --index INDEX --offsets OFFSETS --out DIR` writes parts of the object tree as `.rbxmx`. OFFSETS is `engine/layout.json` from `engine calibrate`; LAYOUT is what `ruler` wrote. Pictures, meshes and sounds stay asset ids. Exported texts can hold other players' names: `--blank ROOT` empties them.
- `engine held --dump DUMP --index INDEX --out DIR` writes the values, shared tables and objects every recovered script holds.
- `engine rebuild SCRIPTS --held ... --index ... --layout ... [--ours OURS] --out DIR` writes scripts plus held values as one runnable tree.
- `engine scaffold --out DIR` writes the project around it: start script, server stand-in and probes, with the parts to fill in marked `GAME`. Never overwrites.
- `engine audit --held HELD [--cache PATH --loaded FILE]` ranks recorded tables that are probably session state and lists modules the live game had loaded and the rebuild has not. A list of suspects, not a verdict.
- `engine assets FOLDER [--sample N]` asks Roblox, through your open Studio, which ids it serves; made-up ids are asked too and must fail. Refused ones (often sounds private to their owner) stay missing.
- `engine play STEP...` drives your own open Studio place through Studio's MCP server: play, input, screenshots, log, questions to either side, position recordings. Your account's name is removed from text answers; it can still be visible in screenshots.
- `reblox.check.wrong` compares a recorded walk with a rule and with deliberately wrong versions of it. A check that a wrong version also passes proves nothing.

A rebuild that runs shows that the recovered code is complete enough to run. It does not show that it behaves like the live game; only a comparison with a live recording does. Steps and known traps: `skills/reblox/SKILL.md`.

</details>

### Lower-level commands (in order)

<details>
<summary>Show</summary>

The commands below accept `--pid` (needed when several clients are open), `--name` (default `RobloxPlayerBeta.exe`), `--source FILE` (read a dump instead of a live process), `--out`, `--json`. `--out` is a directory except for `sample` (trace file, default `trace.jsonl`) and `fit` (json file). Run `reblox <cmd> --help` for the full list (`python -m reblox` works too).

1. `probe` - find the process, test read access.
2. `scan chunks [--min-version N --max-version N --min-idents N] --out DIR` - find Luau bytecode chunks; writes `DIR/chunks.jsonl`.
3. `classify [--markers FILE] --out DIR` - engine vs game chunks (`--markers` is a JSON file `{bucket: [strings]}`).
4. `carve [--addr 0x.. --size N --chunk]` - carve bytes or a chunk (omit `--addr` to scan chunks).
5. `decompile [FILE | --input DIR] [--encoded | --raw]` - decompile `DIR/chunks/*.luac`, writing `DIR/src/*.luau`. With `FILE`, one bytecode file printed as source. Default mode is auto: encoded first, retry raw. `--check` compiles the source again and lists the functions that then do something else (`check.json`); it needs lune (`--lune PATH`).
6. `assets [--tag T]... [--json-key K] [--census] [--max-block N]` - harvest tagged blocks, localization, JSON templates. `assets --ids --out DIR [--scripts DIR]` lists every asset id instead.
7. `calibrate --out DIR [--truth-from-chunks CHUNKS] [--truth-file FILE] [--sample N] [--min-truth-hit R]`
   - `--truth-from-chunks` (a `chunks.jsonl` or its directory) uses bytecode string tables as ground truth in precision mode (share of keys seen that are in the truth set). `--truth-file` (one string per line) is recall mode (share of the truth names seen as keys). Required hit ratio defaults to 0.5. Without ground truth the result carries `truth_checked=false`. `truth_checked` is true only when truth was given and calibration passed; success = `ok` true AND `truth_checked` true; `truth_given` records whether truth was supplied. Run inside a game: at the menu the client holds no game Luau, so `scan chunks` finds nothing real and calibration fails (observed live).
   - Writes `DIR/graph/calibration.json` (ok, reason, stats, layout profile, truth mode/size, and a source identity: pid + process start time for a live process, or dump sha256). Exit 0 only if it passed.
   - Re-run after every client restart: the identity no longer matches and graph/sample commands refuse.
8. `graph strings [--names-file FILE --limit N]`, `graph tables --keys k1,k2 [--where k=v]...`, `graph instances [--discover --min-count N] [--keys k1,k2]`
   - Each loads `--calibration FILE` (default `OUT/graph/calibration.json`) and exits 2 without a passing, matching calibration. A calibration with `truth_checked` false (or missing, for older files) is refused (exit 2) unless `--allow-unchecked` (debug only, warns). `--unsafe-default-layout` skips all checks with a warning; debug only. `sample` has the same two flags.
9. `sample --out FILE (--table 0xADDR | --from-graph FILE_OR_DIR [--class ID] [--where k=v]... [--limit N]) --fields NAME[=KEY] ... [--hz H (default 240) --duration S --until FIELD --elapsed-field F --stall-limit N]`
   - `--field` is an alias of `--fields`. Torn reads are rejected and counted. A table that stays unreadable (stale address) ends with stop reason `unreadable` after about 2 s of rejects; exit 1 when nothing was sampled. A nil or non-finite field rejects the sample and is named in the capture stats. Ctrl+C ends a run and still writes what was sampled (stop reason `interrupted`). One table writes `--out`; several tables write `STEM.<addr>.jsonl` per table.
9a. `discover live --out DIR [--graph DIR] [--duration S (30) --hz H (10) --per-class N (4) --max-classes M --chunks CHUNKS_DIR_OR_JSONL --raw]` (+ the calibration flags of `sample`)
   - Reads classes and instance addresses from `graph instances --discover` (`DIR/graph/classes.json`, `tables/*.jsonl`), samples every numeric/bool/vector field of N instances per class round-robin (torn-read guard as in `sample`), keeps only streaming stats, and writes `DIR/live.json` plus a top-20 table. No field/class names are used. Per field: kind, samples, distinct, changed, change rate, and a shape from values alone: `constant`, `clock` (monotonic, linear fit r2>=0.98, |slope| within 10% of 1 or 1000 per second), `counter` (non-decreasing integers), `monotonic`, `oscillating` (>=3 sign changes of the first difference; random noise lands here too), `irregular` (anything else), `insufficient` (<4 samples, or never a finite value). A nil or non-finite value is left out for that field only. Vectors use the per-component equivalent (field shape = highest-priority component).
   - Class score = mean over read instances of a_i + 0.5 * churn_fraction; a_i = max weight of the instance's changing fields (oscillating/irregular 1.0, monotonic 0.5, counter 0.15, clock 0.1, constant 0); churn_fraction = instances that vanished after being read (table gone or key set changed, checked about once a second) / instances read. `--chunks` adds a game/engine/unknown label (key strings seen only in game- vs only in engine-classified chunk string tables); reported, never filtered. A constant-speed mover (slope exactly 1 or 1000 units/s) is indistinguishable from a clock by values alone. Exit 2 on bad inputs or a refused calibration, 1 when nothing could be read.
9b. `track --out DIR --duration S --class-keys k1,k2,... --fields NAME[=KEY] ... --elapsed-field F [--static NAME[=KEY] ... --origin-static NAME] [--class-size N --lsz-extra N --min-samples N (10) --stall-time S (0.15) --hot-every S (1) --full-every S (60) --hz H --prefix P]`
   - Live tracker for short-lived or pooled objects (many tables of one key-signature class, each alive well under a second). `sample --from-graph` cannot do this: its address list is stale before it is read. `track` runs one full scan (every readable region; 20-40 s on a 3 GB client) and keeps the set current with a hot scan every `--hot-every` seconds (reads only the blocks that held known node arrays and looks for the string pointer of an anchor key; 30-100 ms) and a background full rescan every `--full-every` seconds. It tracks node arrays, not table headers: measured live, a freed table's node array is recycled for the next object of the class while the old header is already gone. Full-scan candidates are table headers whose lsizenode is plausible for the class (`--class-size N` = total key count; otherwise the subset minimum up to `--lsz-extra` (6) higher, narrowed to the observed values afterwards) whose array holds every signature key (`--class-keys` plus all `--fields`/`--static` keys, matched by name).
   - Idle arrays are probed (round-robin) with one 32-byte read of the `--elapsed-field` node. When it moves or resets, a life starts: the normal `Sampler` (double read, torn reads rejected and counted, monotone elapsed filter) records it until `elapsed_reset`, `stalled` (elapsed flat for `--stall-time`), `unreadable`, `table_gone` or `tracker_stop`. Recycled (pooled) tables can start further lives.
   - Writes one trace per life, `DIR/<prefix>.NNNNN.jsonl`, in the standard trace format (so `cases build --traces DIR` consumes them), plus `DIR/track_summary.json` (counts, stop reasons, scan and pass timings, no addresses). Lives shorter than `--min-samples` are counted but not written. A folder that already holds `<prefix>.NNNNN.jsonl` traces of an earlier run is refused. `--static` fields (e.g. `ID_FIELD`, `ORIGIN_FIELD`, `DIR_FIELD`) are read at life start and end into the header; only the field named by `--origin-static` becomes the header origin that `cases build` needs (no default: without it there is no origin), and `static_consistent` says whether start and end agreed.
   - Refuses without a passing, matching calibration (exit 2, same flags as `sample`). Exit 1 when no table matches the class or no life produced a trace; exit 0 only if at least one trace was written.
10. `fit --trace FILE [--model auto|linear|sine --pos-field F --t-field F --speed S --origin x,y[,z] --axes I,J --x-field F --y-field F --z-field F --freq-range LO,HI --no-robust]`
    - Sine phase `phi` is relative to t0 (the origin time), never absolute t. Fits are robust by default (iterative MAD clip, 4.5 scaled MAD, 3 passes); `--no-robust` disables it. The result lists `outlier_indices` and `warnings` (e.g. frequency at a search bound, no origin so phi is not reported).
11. `cases import-capture FILE --out DIR [--pos-field F --t-field F]` - convert a legacy capture json into per-object trace jsonl.
    `cases build --traces DIR_OR_JSON --out DIR [--heldout-frac F (0.3) --seed N --k K (4.0) --pos-field --t-field --x-field --y-field --z-field --axes --origin --freq-range --angle-from FIELD --input-static FIELD... --trim-ends N --regular-tol R]`
    - Splits by object, fits on the train objects only, writes held-out cases `DIR/cases/*.json` and `DIR/spec.json`. Each case has provenance (`split`, `fit_trace_sha256s`, `case_trace_sha256`, `spec_source`, `n_train`, `n_heldout`, `seed`). Held-out glitch samples are found with the held-out trace's own robust fit, dropped, and recorded. Warns when fewer than 3 held-out objects. Needs at least 2 objects. Trace files that repeat an object id are kept as separate objects, with a warning. A rebuild removes the `case_<digits>.json` files it wrote earlier; any other case left in `DIR/cases` stops it, so use a new `--out`.
    - Per-instance inputs: `--angle-from FIELD` names a trace-header `static` field (written by `track --static FIELD`, read from memory at spawn) holding the heading (a scalar angle in rad, or a vector taken in `--axes`). The spec then holds only shared dynamics (speed, t0, sine amplitude/freq/phi) plus a shared `angle_offset` (circular median of fitted heading minus static heading over train objects); the heading itself is passed to the port per case as `scenario.instance.angle` (port heading = `instance.angle + spec.angle_offset`). `--input-static F...` passes further static fields as `scenario.instance.inputs`. Provenance (`instance_inputs`) records that they come from memory and were not fitted. A missing static field is an error; lives whose static start != end are excluded and listed. Without these flags the single-spec behavior is unchanged, and a warning reports discrete heading clusters among the train fits (cases are never split automatically). A warning also fires when the static heading explains the fitted heading worse than the tolerance over the distance travelled.
    - Sample rule (opt-in, recorded in each case's provenance and in `spec.json`): `--trim-ends N` drops the first and last N samples of every life; `--regular-tol R` keeps a sample only if its adjacent time steps are within R (relative) of that life's median step. The rule looks at the time axis only, is applied identically to train fits, the noise estimate (computed on contiguous runs) and held-out cases, and lives left with fewer than 6 samples are excluded and listed. Measured on one capture (see below) the position field and `elapsed` are not in step at life boundaries and next to frame hitches; samples next to hitches are therefore not verified when `--regular-tol` is used.
12. `verify --cases DIR_OR_FILE --port-cmd 'CMD' [--cwd DIR --mutate --frame S --spec-file FILE --allow-insample]`
    - Refuses (exit 2) cases that are not held-out evidence (split not `heldout`, missing hashes, or case trace among the fit traces) unless `--allow-insample`, which labels them in-sample. A held-out case whose own fit dropped 3 or more samples in a row, or more than 3 making up over 10 %, is labelled `unverified` and refused the same way. The number of dropped, unscored samples is printed. NaN, infinite or missing port values fail. On Windows, backslashes in `--port-cmd` are kept.
    - `--mutate` runs the unmutated baseline first; if it fails nothing is concluded. Every numeric spec parameter and each origin/vector component is perturbed by a delta sized so the predicted displacement is at least 2x the case tolerance. A mutant is killed only if the port ran cleanly and a comparison failed; a crash or timeout is status `error`, not a kill. Survivors fail the run. The deltas are printed as the minimum detectable perturbation per parameter. Only shared spec params (and origin components) are mutated; `scenario.instance` inputs are data for the port and are never mutated (the shared `angle_offset` covers heading sensitivity).

</details>

### Engine object tree (`engine ...`)

<details>
<summary>Show</summary>

Most live state is in the engine's C++ objects (Instance tree: class, name, parent, children, part transforms), not in Luau tables. `engine` reads it with the same read-only RPM source. No offset is hardcoded: `engine calibrate` derives them every run from invariants and records the evidence. The MSVC x64 shapes of `std::string` (32 B, SSO when capacity is 15), `std::vector` {begin,end,cap} and the 16-byte `shared_ptr` child element are the only assumptions, and they are validated by decoding.

- `engine calibrate --out DIR [--chunks CHUNKS_JSONL_OR_DIR] [--min-truth-hit R (0.6)] [--min-nodes N (1000)]` writes `DIR/engine/layout.json`. Steps and thresholds:
  a. main module range from the module list (EnumProcessModulesEx; fallback: the largest run of touching MEM_IMAGE regions); self offset S in 8..0x40 = the one with most addresses `a` where `q(a+S)==a` and `q(a)` is in the module (numpy over private regions, needs >= min-nodes).
  b. children offset C (pointer to a vector of 16-byte elements whose first qwords are candidates, ctrl non-null) and parent offset P (0..0x1F8) maximising verified round trips `child.P == owner`.
  c. root = parent-less object with the largest verified subtree (tops found by ascending parent links from up to 50k sampled candidates, best 8 walked).
  d. name offset N: pointer to a valid printable MSVC string on >= 95 % of nodes and >= min(20, 30 % of nodes) distinct values.
  e. class descriptor D (a pointer shared by many nodes, at most half as many distinct values as nodes) and inner offset E (0..0x80) with a valid string on >= 99 % of nodes; ties go to the identifier-like names.
  f. tree checks: round trip >= 0.99, >= 1000 nodes, every class name decodes among nodes that are still objects at their address, names >= 95 %, and at most 5 % of nodes freed by the game during the run (`freed_during_run`).
  g. truth: `truth_hit` = share of the root's direct-child class names present among the string constants of the carved bytecode (`--chunks`). `truth_checked` = all tree checks pass AND `truth_hit` >= 0.6. Without `--chunks`, `truth_checked` is false.
  h. transform: per class with >= 20 instances, (P2, K) with `q(inst+P2)+K` holding an orthonormal 3x3 (|R R^T - I| < 1e-3, |det - 1| < 1e-3) plus a finite position on >= 95 % of up to 40 sampled instances (P2 0..0x3F8 step 8, K 0..0x300 step 4); every passing K is recorded (copies are not ranked), with `per_instance` (distinct targets >= 80 % of samples). A direct in-object CFrame scan is recorded too.
  `layout.json` holds the offsets, the evidence counts, the process identity (pid + start time, or dump sha) and class names only; no instance names, no addresses. Exit 0 only if `ok` and (when `--chunks` was given) `truth_checked`.
- `engine tree --out DIR [--calibration FILE] [--allow-unchecked] [--max-nodes N] [--no-redact]` writes `DIR/engine/tree.jsonl`, one node per line (`id` sequential, `parent`, `depth`, `class`, `name`, `children`). Names of `Player` instances, and of `Model`s directly under `Workspace` with a Player's name, become `<player>` unless `--no-redact`. Exit 2 for a missing, foreign-process or `truth_checked=false` layout (the last only without `--allow-unchecked`).
- `engine sample --out DIR [--duration S (10) --hz H (10) --class NAME ... --per-class N (4) --max-classes M (400) --raw]` writes `DIR/engine/sample.json` (and `engine/raw/<class>.jsonl`). Without `--class` every class in the tree is sampled. Per class: transform position/rotation shape for every recorded (P2, K) copy, plus every 4-byte slot (f32 and i32 view) and 8-byte slot (f64 view) of up to 0x1000 bytes per instance, cut at the next object header (`object_bytes`). An 8-byte slot whose f64 view is `clock` or `monotonic` is reported as one f64 field and its halves are dropped. Slots are labelled with the shapes and weights of `discover live` (`constant`, `counter`, `clock`, `monotonic`, `oscillating`, `irregular`) and ranked as `+0xNNN f32|i32|f64`. Qword pairs that look like pointers are masked and never written, so no addresses are stored.
- `engine reflect --out DIR [--chunks CHUNKS] [--min-truth-props N (20)] [--calibration FILE] [--allow-unchecked]` writes `DIR/engine/reflect.json`: the client's own class hierarchy and property tables, read from the ClassDescriptors that tree instances point at. Per class: `base`, `in_tree`, declared `properties` as `[name, value type]`, and the `inherited` count. Offsets (table, entry stride, property name/owner/type, base pointer, derived-class list) are derived per run and kept only when the checks pass: owner round trip (a property's declaring class lists that property), self declared (rejects a neighbouring table), base subset (the base's property set is a subset of the class's), derived round trip (each derived class points back), and with `--chunks` the number of property names found among bytecode string constants. Classes reached only through base or derived links are included with `in_tree: false`. No addresses are written. Property names are not yet mapped to the instance field offsets that `engine sample` reports.

</details>

### Driving input (`drive`, optional)

<details>
<summary>Show</summary>

Memory access in this tool is read-only. `drive` is separate: it sends ordinary Windows keyboard (scancode) and, only if you opt in, mouse input, like a macro tool. Commands: `drive schedule` (writes a seeded excitation schedule; sends nothing), `drive run`, `drive record` (run + sample tables: `--table ADDR`, `--follow FIELD`, required `--clock-field FIELD` and `--out DIR`; writes `input.jsonl` + `samples.jsonl` on `time.perf_counter()`), `drive release` (cleanup after a killed run), `drive press` (click on-screen buttons by name).

`drive press --out DIR` lists the buttons on screen with their path in the game's tree. `drive press Menu/PlayButton --allow-keys MouseLeft --out DIR` clicks one; several are clicked in the order given. It reads the button's rectangle from memory, moves the pointer there, and clicks only if the button's own memory changes under the pointer; otherwise it stops with an error. Two matches for a name are also an error. A menu made of buttons can so be used without moving the character. It does not check what a click achieved: list the buttons again, and check settings such as "friends only" before confirming. The first use in a client run derives the layout (about 70 s measured, about 30 s afterwards).

What is checked:
- Keys: only W/A/S/D/Space unless `--allow-keys K1,K2`. Mouse buttons (`MouseLeft`, `MouseRight`) and cursor moves are off by default and enabled the same way. No middle/extra buttons, no wheel.
- Mouse: moves are fractions in [0,1] of the Roblox client rect (re-resolved before every mouse event; out-of-range fractions are rejected; an unresolvable rect aborts with `aborted_rect`). Before a button goes down the cursor must be inside the client rect and the top-level window under the cursor must belong to the target pid, otherwise the run aborts (`aborted_rect`). This is a check made just before each event, not a continuous guarantee: a window can appear between the check and the click.
- Open loop: the schedule is validated and frozen before the run (seeded generator or file); the driver never computes input from game state. `drive press` is the exception: it takes button positions, and whether the button reacts, from memory; it reads nothing else about the game to decide.
- Duration cap 300 s (`--max-duration`, hard max 900 s). The target pid must be > 0 and, for real runs, its image must be `RobloxPlayerBeta.exe` (or an entry of the environment variable `REBLOX_IMAGES`, never a command-line value). Several matching processes without `--pid` is an error. `--source` is rejected.
- The run aborts and releases keys if the target window is not the foreground window (`aborted_focus`) or F8 (always) / `--stop-key` is pressed (`aborted_stop`); the stop key cannot be a driven key. Focus and stop are polled about every 10 ms. Background (unfocused) input does not reach Roblox gameplay. Live tests, watching the local player's body, with Roblox visible but not foreground: posted or sent window messages (WM_KEYDOWN/UP/CHAR, with or without WM_ACTIVATEAPP/WM_ACTIVATE/WM_SETFOCUS, to the top-level and every child window), AttachThreadInput to Roblox's window thread plus SetKeyboardState, and SendInput while a test window of our own was foreground (the keys reached that window, so the global key state was set) all moved the player 0 px. Roblox's GUI thread still reports its own window as active and focused while unfocused, so its gate follows the real foreground window, not thread focus state. So a real run first brings the Roblox window to the front itself (`SetForegroundWindow`, no input sent; `--no-focus` to wait for manual focus instead); switching away mid-run still aborts. A 3 s countdown follows focus, before the first input. Only one drive process at a time (lock file in the temp dir).
- Held keys/buttons are released on normal exit, exceptions, Ctrl+C, SIGTERM/SIGBREAK and interpreter exit; each forced release is logged (`"forced": true`), a failed release is retried once and otherwise makes the run `error` (`release_failed`).

Best effort only: console close/logoff events and the console control handler run on a separate thread with limited time; a hard kill (TerminateProcess, crash, power loss) cannot release anything, so run `drive release` afterwards (default: W/A/S/D/Space plus driven keys the OS reports down; `--all` sweeps every supported key and button). F8 detection uses `GetAsyncKeyState` and can miss a press if the process is starved. `--dry-run` sends nothing. Use a private server you own for anything that fires or clicks: scripted input can violate the rules of public games.

`drive record` requires `--clock-field` (torn-read guard over the root and followed tables). The result is `degraded` (with a stderr warning on every gap over 1 s) when unreadable, clock-less or identity-changed passes reach 1 % of passes, when frames (distinct clock values) that end without a good pass reach 1 % of frames seen, when a gap exceeds 1 s, or when the clock field never changes while the tables do; torn passes alone are expected at every frame boundary and are counted, not judged; a followed table whose address or key set changes is dropped as an identity mismatch. Do not use degraded recordings. Sample rows carry pass start/end times and the followed-table addresses; a heartbeat row is written at least every second and data rows are flushed at least every 0.25 s, so a hard kill loses at most about 0.25 s of rows.

</details>

### Output formats, tolerance and result labels

<details>
<summary>Show</summary>

- `graph/tables/*.jsonl`, `graph/tables/query.jsonl`: first line `{"kind":"graph_header", pid, captured_at, volatile:true, source, n, ...}`, then one `{"addr": "0x..", "fields": {...}}` row per table. Addresses are volatile and valid only for the process named in the header.
- `graph/strings.json`: `{pid, captured_at, volatile, source, "strings": {name: ["0xaddr", ...]}}`.
- `graph/meta.json` (from `graph instances --discover`): `{pid, captured_at, volatile:true, source}`. `graph/classes.json`: discovered key-set classes with counts and keys.
- Trace jsonl: header line (pid, capture stats such as rejected count and stop reason, `layout_calibrated`) then samples.

`cases build` sets the tolerance from measurement: noise = max of the second-difference MAD estimate and the clipped RMS (4.5 scaled MAD clip), each computed on the held-out traces and on the train traces, once ignoring the recorded times and once using them, the smaller of the two counting (uneven steps inflate one, clock jitter the other); tolerance = k x noise (default k = 4.0). The residual of the fit under test is reported (with a misspecification warning when it is more than 3x the noise) but never sets the tolerance.

Report each behavior as one of:

- `verified (held-out)`: held-out cases from objects not used for the fit pass, and (with `--mutate`) every mutant is killed.
- `in-sample`: fits or passes only on data the spec was derived from, or cases run with `--allow-insample`.
- `unverified`: no passing evidence, or too many samples of the case were never scored.

Also:

- Motion-model verification covers only linear and linear+sine (2 axes) families; other motion needs new model code.
- The layout candidate set (`CANDIDATE_PROFILES` in `layout.py`), the bytecode version window (`chunks.py`) and the engine/TS marker list (`classify.py`) are built-in heuristic hypotheses; calibration picks among layout candidates using live truth.
- Never commit dumps or traces; they may contain account or place ids. `*.dump`, `*.rdmp`, `*.jsonl`, `chunks/`, `cases/`, `out/`, `runs/` are git-ignored.

</details>

## Contributing

Bug reports and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems as [SECURITY.md](SECURITY.md) says, not in a public issue.

## License

[MIT](LICENSE), copyright 2026 moghvh. What it depends on is permissive: numpy and zstandard (BSD-3-Clause), mcp (MIT), psutil (BSD-3-Clause). lune and rojo (MPL-2.0) are separate programs you install yourself; nothing of them is included. The license covers this tool only, never code or art recovered from a game.

## Acknowledgments

- [REA](https://github.com/morluto/rea) for the idea of a reverse engineering tool that agents can drive. No code of it is used.
- [Luau](https://github.com/luau-lang/luau), whose published bytecode format the decompiler reads.
- [readme-ai](https://github.com/eli64s/readme-ai), which generated the outline of this page.

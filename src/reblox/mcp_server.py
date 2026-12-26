"""MCP server (stdio) exposing reblox to an agent.

Every tool runs the real CLI in a subprocess (`python -m reblox ...`), so the CLI's guardrails
apply. The agent cannot widen them: allowed keys, the extra stop key and the duration cap come only
from environment variables the USER sets (REBLOX_ALLOW_KEYS, REBLOX_STOP_KEY,
REBLOX_MAX_DURATION, default 300, max 900). File paths are confined to REBLOX_WORKSPACE (default <repo parent>/runs). Target pids must be a
RobloxPlayerBeta.exe (or REBLOX_IMAGES) process; no tool takes a process name.
No tool accepts a command to execute. `check` runs Luau: the spec it is given and the game's recovered scripts, both
without access to files, processes or the network. None exposes the uncalibrated-layout escape hatches.

The project tools (capture, properties, terrain, motion, rebuild, compare, ...) work on one project folder inside the
workspace. Long ones run as jobs: they answer within WAIT seconds, with the result or with a job id for `job_status`.
"""
import asyncio
import contextlib
import functools
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError as e:
    if (e.name or "").split(".")[0] != "mcp":
        raise
    sys.exit('error: the MCP server needs the mcp package: pip install -e ".[mcp]"')

mcp = FastMCP("reblox")
OUTPUT_LIMIT = 60000
READ_LINES = 400  # most lines one read_script call returns
SLACK = 120.0  # setup + countdown + tail + analysis slack added to every drive timeout
WAIT = 15.0  # how long a project tool waits for its job before it answers with the job id


def _tool(name: str | None = None):
    """Register `fn` as a tool that runs in a thread: one waiting on its command must not stop the server answering."""
    def add(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            return await asyncio.to_thread(fn, *args, **kwargs)
        mcp.tool(name=name)(run)
        return fn
    return add


def workspace() -> Path:
    """REBLOX_WORKSPACE, else <repo parent>/runs (computed from this file's location)."""
    env = os.environ.get("REBLOX_WORKSPACE")
    return (Path(env) if env else Path(__file__).resolve().parents[3] / "runs").resolve()


def _path(p: str | None) -> str | None:
    """Resolve `p` inside the workspace; reject anything that escapes it."""
    if p is None or p == "":
        return None
    root = workspace()
    full = (root / p).resolve()  # absolute `p` replaces root, then is checked below
    try:
        full.relative_to(root)
    except ValueError:
        raise ValueError(f"path {p!r} is outside the workspace {root}") from None
    return str(full)


def max_duration_cap() -> float:
    raw = os.environ.get("REBLOX_MAX_DURATION")
    cap = 300.0 if not raw else float(raw)
    return min(max(cap, 1.0), 900.0)


def _duration(requested: float | None) -> float:
    cap = max_duration_cap()
    if requested is None:
        return cap
    if requested > cap:
        raise ValueError(f"max_duration {requested} exceeds the configured cap {cap} (REBLOX_MAX_DURATION)")
    return requested


def _err(e: Exception) -> str:
    return json.dumps({"exit_code": None, "error": f"{type(e).__name__}: {e}"})


def _run(argv: list[str], timeout: float = 600.0, drive: bool = False) -> str:
    """Run the CLI; return JSON {exit_code, stdout, stderr} (output truncated). A timed-out drive
    command gets CTRL_BREAK (its handler releases keys), then a kill, then `drive release`."""
    cmd = [sys.executable, "-m", "reblox", *argv]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                         text=True, creationflags=flags)
    cut = lambda s: s if len(s) <= OUTPUT_LIMIT else s[:OUTPUT_LIMIT] + "\n...[truncated]"  # noqa: E731
    try:
        out, err = p.communicate(timeout=timeout)
        return json.dumps({"exit_code": p.returncode, "stdout": cut(out), "stderr": cut(err)})
    except subprocess.TimeoutExpired:
        note = f"timed out after {timeout:.0f}s"
        try:
            p.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)
            out, err = p.communicate(timeout=8)
            note += "; stopped gracefully"
        except Exception:  # noqa: BLE001
            p.kill()
            out, err = p.communicate()
            note += "; killed"
        if drive:
            try:
                rel = subprocess.run([sys.executable, "-m", "reblox", "drive", "release", *_release_args()],
                                     capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
                note += f"; drive release exit {rel.returncode}"
            except subprocess.TimeoutExpired:
                note += "; drive release TIMED OUT: run `drive release --all` by hand"
        return json.dumps({"exit_code": None, "error": note, "stdout": cut(out or ""), "stderr": cut(err or "")})


def _release_args() -> list[str]:
    ak = os.environ.get("REBLOX_ALLOW_KEYS")
    return [f"--allow-keys={ak}"] if ak else []


def _pin_pid(pid) -> str | None:
    """Error JSON unless pid is None (auto-discovery of RobloxPlayerBeta.exe) or a process whose
    image is in the user's allowlist (REBLOX_IMAGES, default RobloxPlayerBeta.exe)."""
    if pid is None:
        return None
    from .drive.backend import image_name
    from .drive.cli import allowed_images
    got = image_name(pid) if isinstance(pid, int) else None
    if got is None or got.lower() not in [x.lower() for x in allowed_images()]:
        return json.dumps({"exit_code": None, "error": f"pid {pid!r} is {got!r}, not one of "
                           f"{allowed_images()}; refused"})
    return None


def _opt(argv: list[str], flag: str, value) -> None:
    if value is not None and value != "":
        s = str(value)
        argv.append(f"{flag}={s}")  # `=` form: a value can never be parsed as another flag


def _items(vals: list[str] | None, what: str) -> list[str]:
    for v in vals or []:
        if v.startswith("-"):
            raise ValueError(f"{what} item {v!r} must not start with '-'")
    return list(vals or [])


def _target(argv: list[str], pid) -> None:
    _opt(argv, "--pid", pid)


def _guard_args(argv: list[str]) -> None:
    """User-controlled guardrail settings from the environment, never from the agent."""
    _opt(argv, "--allow-keys", os.environ.get("REBLOX_ALLOW_KEYS"))
    _opt(argv, "--stop-key", os.environ.get("REBLOX_STOP_KEY"))


@_tool()
def probe(pid: int | None = None) -> str:
    """Find the Roblox client process and report whether it is readable. Read-only.
    Returns {exit_code, stdout (JSON report), stderr}; exit_code 0 means found."""
    if (bad := _pin_pid(pid)):
        return bad
    argv = ["probe", "--json"]
    _target(argv, pid)
    return _run(argv, 60)


_dumps: dict[str, subprocess.Popen] = {}  # dumps started by this server, by output directory
_checks: dict[str, subprocess.Popen] = {}  # checks, likewise


def _start(jobs: dict[str, subprocess.Popen], full: str, argv: list[str], log_name: str) -> None:
    """Run a long command in the background at low priority, output to a log. One at a time: each reads much memory."""
    os.makedirs(full, exist_ok=True)
    flags = 0
    if sys.platform == "win32":  # child processes inherit the lower priority
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    with open(os.path.join(full, log_name), "wb") as log:
        jobs[full] = subprocess.Popen([sys.executable, "-m", "reblox", *argv], stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT, creationflags=flags)


_slot = threading.Lock()  # tools run in threads: one at a time looks for a running heavy job and starts one
_waiting: list[str] = []  # heavy commands a tool call is itself waiting for


def _idle() -> None:
    if _waiting:
        raise ValueError(f"a {_waiting[0]} is already running; wait for it to finish")
    running = (("dump", _dumps.values()), ("check", _checks.values()), ("job", [j[0] for j in _jobs.values()]))
    for what, jobs in running:
        if any(p.poll() is None for p in jobs):
            raise ValueError(f"a {what} is already running; wait for it to finish")


@contextlib.contextmanager
def _heavy(what: str):
    """Hold the one heavy-job place while a tool runs `what` to its end."""
    with _slot:
        _idle()
        _waiting.append(what)
    try:
        yield
    finally:
        _waiting.remove(what)


def _tail(file: str, lines: int = 15) -> list[str]:
    if not os.path.isfile(file):
        return []
    with open(file, encoding="utf-8", errors="replace") as f:
        return [line[:500] for line in f.read().splitlines()[-lines:]]


@_tool()
def dump(out: str, snapshot: str | None = None, pid: int | None = None) -> str:
    """Start here for a new game: write every loaded game script as readable source, plus a function
    index and asset list. Runs in the background at below-normal priority and returns at once; it takes
    many minutes, so poll `dump_status`. Then use `search` and `read_script`. `out` is a new or
    empty directory inside the workspace; it also receives a memory snapshot of several GB. `snapshot`
    reuses an earlier memory.readump instead of reading the live client. One dump at a time. Read-only,
    needs no player input."""
    snapshot = snapshot or None
    try:
        if not out:
            raise ValueError("out is required")
        full = _path(out)
        if snapshot:
            snap = _path(snapshot)
            if not os.path.isfile(snap):
                raise ValueError(f"no snapshot file at {snapshot!r}")
        elif (bad := _pin_pid(pid)):
            return bad
        argv = ["dump", "--json", f"--out={full}"]
        if snapshot:
            argv.append(f"--source={snap}")
        else:
            _target(argv, pid)
        with _slot:
            _idle()
            if os.path.exists(full) and (not os.path.isdir(full) or os.listdir(full)):
                raise ValueError(f"{out!r} is not empty; choose a new directory")
            _start(_dumps, full, argv, "dump.log")
    except (ValueError, OSError) as e:
        return _err(e)
    return json.dumps({"state": "running", "out": out})


@_tool()
def dump_status(out: str) -> str:
    """State of a dump: running, finished, failed, or unknown (started by an earlier server process and
    no report yet). Includes the last log lines and, once written, the report: how many functions were
    recovered and why others were not."""
    try:
        full = _path(out)
        if not full or not os.path.isdir(full):
            raise ValueError(f"no dump directory at {out!r}")
        report = None
        p = _dumps.get(full)
        code = p.poll() if p else None
        if (p is None or code is not None) and os.path.isfile(os.path.join(full, "report.json")):
            with open(os.path.join(full, "report.json"), encoding="utf-8") as f:
                report = json.load(f)
        if p is None:
            state = "finished" if report else "unknown"
        else:
            state = "running" if code is None else "failed" if code else "finished"
        tail = _tail(os.path.join(full, "dump.log"))
    except (ValueError, OSError) as e:
        return _err(e)
    return json.dumps({"state": state, "exit_code": code, "log": tail, "report": report})


@_tool()
def check(specs: list[str], dump: str, out: str, seconds: float = 45.0, states: str | None = None,
          pid: int | None = None) -> str:
    """Test whether recovered functions are right: record live tables of the running game and see if the
    functions of the finished dump in `dump` give the values the game had next. `specs` are Luau files in
    the workspace, one per function (format: README, "Checking a recovered function"). Runs in the background and
    returns at once; poll `check_status`. `out` receives the recorded states and one result per spec.
    `states` replays an earlier recording for a single spec instead of reading the live client. Read-only, needs no player
    input, but only values that change while recording are tested."""
    try:
        files = [_path(s) for s in _items(specs, "specs")]
        if not files or not out or not dump:
            raise ValueError("specs, dump and out are required")
        if lost := [s for s, f in zip(specs, files) if not f or not os.path.isfile(f)]:
            raise ValueError(f"no such spec: {', '.join(map(repr, lost))}")
        full, scripts = _path(out), _path(dump)
        if not os.path.isfile(os.path.join(scripts, "functions.jsonl")):
            raise ValueError(f"{dump!r} is not a finished dump")
        if not 0 < seconds <= 900:
            raise ValueError("seconds must be between 0 and 900")
        argv = ["check", *files, f"--in={scripts}", f"--out={full}", f"--seconds={seconds}"]
        if states:
            recording = _path(states)
            if len(files) > 1 or not os.path.isfile(recording):
                raise ValueError("states must be an existing recording, with a single spec")
            argv.append(f"--states={recording}")
        elif (bad := _pin_pid(pid)):
            return bad
        else:
            _target(argv, pid)
        with _slot:
            _idle()
            if os.path.exists(full) and (not os.path.isdir(full) or os.listdir(full)):
                raise ValueError(f"{out!r} is not empty; choose a new directory")
            _start(_checks, full, argv, "check.log")
    except (ValueError, OSError) as e:
        return _err(e)
    return json.dumps({"state": "running", "out": out})


@_tool()
def check_status(out: str) -> str:
    """State of a check: running, finished, failed (a spec could not be run; the log says which), or unknown (started by
    an earlier server process). `finished` means it ran, not that the functions are right: read the counts in the log.
    NOT TESTED means nothing the spec watches changed."""
    try:
        full = _path(out)
        if not full or not os.path.isdir(full):
            raise ValueError(f"no check directory at {out!r}")
        p = _checks.get(full)
        code = p.poll() if p else None
        state = "unknown" if p is None else "running" if code is None else "failed" if code else "finished"
        log = _tail(os.path.join(full, "check.log"), 400)
    except (ValueError, OSError) as e:
        return _err(e)
    return json.dumps({"state": state, "exit_code": code, "log": log})


@_tool()
def search(out: str, text: str, regex: bool = False, ignore_case: bool = False, file: str | None = None,
           limit: int = 50) -> str:
    """Search the scripts of a finished dump in `out`. `text` is literal unless regex=true; `file` keeps
    only scripts whose path contains it. stdout is JSON: hits (file, line, text) and exact totals even
    when only `limit` (max 100) are shown. An asset id also returns its record: live tables, sheet
    position, scripts. exit_code 1 means no match. Decompiled code is evidence of a rule, not proof:
    check it against live values."""
    try:
        if not out or not text:
            raise ValueError("out and text are required")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be 1 to 100")
        argv = ["search", "--json", f"--in={_path(out)}", f"--text={text}", f"--limit={limit}"]
        _opt(argv, "--file", file)
    except ValueError as e:
        return _err(e)
    if regex:
        argv.append("--regex")
    if ignore_case:
        argv.append("--ignore-case")
    return _run(argv, 300)  # the first search reads thousands of uncached files


@_tool(name="map")
def map_world(out: str, pid: int | None = None, snapshot: str | None = None, parts: bool = True,
              scripts: bool = True) -> str:
    """Write the world the client has loaded to `out`: parts.jsonl and map.rbxmx (opens in Studio) for
    games built from parts, objects.jsonl and grids.jsonl for worlds that scripts keep in tables. Reads
    the live client, or a `snapshot` file. stdout is JSON with counts and limits; map.json has all
    classes. Only loaded areas exist: move the character elsewhere and run again for the rest."""
    snapshot = snapshot or None
    if snapshot is None and (bad := _pin_pid(pid)):
        return bad
    try:
        if not out:
            raise ValueError("out is required")
        argv = ["map", "--json", f"--out={_path(out)}"]
        if snapshot is not None:
            argv.append(f"--source={_path(snapshot)}")
        if not parts:
            argv.append("--no-parts")
        if not scripts:
            argv.append("--no-scripts")
        if snapshot is None:
            _target(argv, pid)
        with _heavy("map"):
            return _run(argv, 900)
    except ValueError as e:
        return _err(e)


@_tool()
def read_script(out: str, file: str, start: int = 1, lines: int = 200) -> str:
    """Read a decompiled script of a dump: `file` as given by `search`, from line `start`, at most 400
    lines. Returns {file, start, total_lines, text}."""
    try:
        if not out or not file:
            raise ValueError("out and file are required")
        if start < 1 or not 1 <= lines <= READ_LINES:
            raise ValueError(f"start must be at least 1 and lines 1 to {READ_LINES}")
        root = Path(_path(os.path.join(out, "scripts")))
        full = (root / file).resolve()
        if not full.is_relative_to(root) or full.suffix != ".luau":
            raise ValueError(f"{file!r} is not a script of this dump")
        with open(full, encoding="utf-8", errors="replace") as f:
            all_lines = f.read().split("\n")
    except (ValueError, OSError) as e:
        return _err(e)
    text = "\n".join(all_lines[start - 1:start - 1 + lines])
    if len(text) > OUTPUT_LIMIT:
        text = text[:OUTPUT_LIMIT] + "\n...[truncated]"
    return json.dumps({"file": file, "start": start, "total_lines": len(all_lines), "text": text})


@_tool()
def graph_tables(keys: str, out: str, pid: int | None = None,
                 where: list[str] | None = None) -> str:
    """Find and decode live Luau tables whose key set includes `keys` (comma-separated names).
    `out` is a directory inside the workspace holding graph/calibration.json (from a prior
    `calibrate`; exit 2 otherwise). `where` filters like ["speed=16"]. Addresses are valid for this
    process only. Read-only."""
    if (bad := _pin_pid(pid)):
        return bad
    try:
        if not out:
            raise ValueError("out is required")
        argv = ["graph", "tables", "--json"]
        _opt(argv, "--keys", keys)
        _opt(argv, "--out", _path(out))
        for w in _items(where, "where"):
            argv.append(f"--where={w}")
        _target(argv, pid)
        with _heavy("table search"):  # it reads the whole heap
            return _run(argv)
    except ValueError as e:
        return _err(e)


@_tool()
def sample(out: str, table: str | None = None, fields: list[str] | None = None,
           from_graph: str | None = None, klass: str | None = None, limit: int | None = None,
           hz: float | None = None, duration: float | None = None, elapsed_field: str | None = None,
           pid: int | None = None) -> str:
    """Sample table fields over time to the trace file `out` (workspace-relative; torn-read guarded,
    read-only). Give `table` (hex address) or `from_graph` (+ `klass`, `limit`). `fields` are
    NAME[=KEY] strings. Requires a passing calibration."""
    if (bad := _pin_pid(pid)):
        return bad
    try:
        if not out:
            raise ValueError("out is required")
        argv = ["sample"]
        _opt(argv, "--out", _path(out))
        _opt(argv, "--table", table)
        _opt(argv, "--from-graph", _path(from_graph))
        _opt(argv, "--class", klass)
        _opt(argv, "--limit", limit)
        _opt(argv, "--hz", hz)
        _opt(argv, "--duration", duration)
        _opt(argv, "--elapsed-field", elapsed_field)
        f = _items(fields, "fields")
        if f:
            argv += ["--fields", *f]
    except ValueError as e:
        return _err(e)
    _target(argv, pid)
    return _run(argv)


@_tool()
def drive_schedule(seed: int = 0, duration: float = 60.0, keys: str = "W,A,S,D", jumps: bool = False,
                   mouse: bool = False, out: str | None = None) -> str:
    """Generate a deterministic key-excitation schedule (taps, long holds, sudden stops, reversals,
    diagonals, idle gaps; Space jumps only if jumps=true). Sends nothing. `duration` must be within
    the user-configured cap (default 300 s, max 900). Writes JSON to `out` (workspace-relative) if
    given, else returns it in stdout. mouse=true adds open-loop click patterns at fixed fractions of
    the client area; the schedule is fixed up front and can only be RUN if the user enabled
    MouseLeft via REBLOX_ALLOW_KEYS (agent cannot)."""
    try:
        cap = max_duration_cap()
        argv = ["drive", "schedule", f"--seed={seed}", f"--duration={duration}", f"--keys={keys}",
                f"--max-duration={cap}", "--json"]
        if jumps:
            argv.append("--jumps")
        if mouse:
            argv.append("--mouse")
        _opt(argv, "--out", _path(out))
        _opt(argv, "--allow-keys", os.environ.get("REBLOX_ALLOW_KEYS"))
    except ValueError as e:
        return _err(e)
    return _run(argv, 60)


def _drive_common(argv: list[str], schedule: str, dry_run: bool, max_duration: float | None) -> float:
    md = _duration(max_duration)
    if not schedule:
        raise ValueError("schedule is required")
    argv += [f"--schedule={_path(schedule)}", "--json", f"--max-duration={md}", "--wait-focus=30"]
    if dry_run:
        argv.append("--dry-run")
    _guard_args(argv)
    return md + 30.0 + SLACK


@_tool()
def drive_run(schedule: str, dry_run: bool = False, max_duration: float | None = None,
              log: str | None = None, pid: int | None = None) -> str:
    """Send a key schedule (workspace-relative JSON from drive_schedule) as ordinary keyboard input
    to the Roblox window. Guardrails the agent cannot change: keys limited to W,A,S,D,Space unless
    the user set REBLOX_ALLOW_KEYS; no mouse unless that env var enables MouseLeft/MouseRight; duration <= the user-set cap (default 300 s);
    target process must be RobloxPlayerBeta.exe (or an image in REBLOX_IMAGES); aborts and releases all keys if the window loses
    foreground (aborted_focus) or F8 is pressed (aborted_stop). The window must be foreground
    (waits up to 30 s), then a 3 s countdown precedes input. dry_run=true sends nothing. `log` = input
    log JSONL path. Use private servers."""
    if not dry_run and (bad := _pin_pid(pid)):
        return bad
    try:
        argv = ["drive", "run"]
        to = _drive_common(argv, schedule, dry_run, max_duration)
        _opt(argv, "--out", _path(log))
    except ValueError as e:
        return _err(e)
    _target(argv, pid)
    return _run(argv, to, drive=True)


@_tool()
def drive_record(schedule: str, out: str, tables: list[str], clock_field: str,
                 follow: list[str] | None = None, dry_run: bool = False, max_duration: float | None = None,
                 pid: int | None = None) -> str:
    """Run a key schedule (same non-widenable guardrails as drive_run) while sampling the Luau
    tables at `tables` (hex addresses) at max rate. `follow` names root-table fields holding table
    references to sample too (e.g. "body"). `clock_field` (required) names a root-table field that changes whenever
    game state advances; it drives the torn-read guard. Writes OUT/input.jsonl and OUT/samples.jsonl (OUT in the
    workspace) in one perf_counter clock domain. Result status "degraded" means the sampler lost
    the tables for a while: do not trust that recording. Memory side is read-only."""
    if not dry_run and (bad := _pin_pid(pid)):
        return bad
    try:
        if not out:
            raise ValueError("out is required (never defaults to the current directory)")
        if not clock_field:
            raise ValueError("clock_field is required (torn-read guard)")
        argv = ["drive", "record"]
        to = _drive_common(argv, schedule, dry_run, max_duration)
        _opt(argv, "--out", _path(out))
        for t in _items(tables, "tables"):
            argv.append(f"--table={t}")
        for f in _items(follow, "follow"):
            argv.append(f"--follow={f}")
        _opt(argv, "--clock-field", clock_field)
    except ValueError as e:
        return _err(e)
    _target(argv, pid)
    return _run(argv, to, drive=True)


@_tool()
def drive_release() -> str:
    """Release stuck input after an aborted or killed drive run: W/A/S/D/Space plus any key or mouse
    button of the user-enabled set (REBLOX_ALLOW_KEYS) that the OS reports as down. Idempotent."""
    return _run(["drive", "release", *_release_args()], 30)


@_tool()
def fit(trace: str, out: str | None = None, model: str | None = None, pos_field: str | None = None,
        t_field: str | None = None, axes: str | None = None) -> str:
    """Fit motion models (linear / linear+sine) to a sampled trace file (workspace-relative).
    Check `warnings` and `outlier_indices` in the result. Pure analysis of files."""
    try:
        argv = ["fit"]
        _opt(argv, "--trace", _path(trace))
        _opt(argv, "--out", _path(out))
    except ValueError as e:
        return _err(e)
    _opt(argv, "--model", model)
    _opt(argv, "--pos-field", pos_field)
    _opt(argv, "--t-field", t_field)
    _opt(argv, "--axes", axes)
    return _run(argv)


_jobs: dict[str, tuple[subprocess.Popen, str]] = {}  # project jobs of this server: id -> (process, folder)


def _project(project: str, place: int | None = None) -> str:
    if not project:
        raise ValueError("project is required")
    if place is not None and place <= 0:
        raise ValueError("place must be a positive place id")
    return _path(project)


def _place_dir(project: str, place: int | None) -> str:
    """The folder of a registered place (default: the main one)."""
    from .project.model import Project
    try:
        return Project(_project(project, place)).place(place).dir
    except LookupError as e:
        raise ValueError(str(e)) from None


def _command(command: str, project: str, place: int | None) -> list[str]:
    argv = [command, "--json", f"--project={_project(project, place)}"]
    _opt(argv, "--place", place)
    return argv


def _job_result(job: str, p: subprocess.Popen, folder: str) -> str:
    code = p.poll()
    state = "running" if code is None else "failed" if code else "finished"
    result = None
    if code is not None:
        with open(os.path.join(folder, "out.txt"), encoding="utf-8", errors="replace") as f:
            text = f.read()
        try:
            result = json.loads(text)
            if len(text) > OUTPUT_LIMIT:
                result = {"truncated": True, "file": os.path.join(folder, "out.txt"), "start": text[:OUTPUT_LIMIT]}
        except ValueError:
            result = text[:OUTPUT_LIMIT] + ("\n...[truncated]" if len(text) > OUTPUT_LIMIT else "") or None
    return json.dumps({"job": job, "state": state, "exit_code": code,
                       "log": _tail(os.path.join(folder, "log.txt")), "result": result})


def _job(argv: list[str], project: str) -> str:
    """Run a project command as a job (one heavy job at a time) and give it WAIT seconds to finish."""
    with _slot:
        _idle()
        n = len(_jobs) + 1
        job = f"{argv[0]}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{n}"
        folder = os.path.join(_project(project), "jobs", job)
        os.makedirs(folder, exist_ok=True)
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        with open(os.path.join(folder, "out.txt"), "wb") as out, open(os.path.join(folder, "log.txt"), "wb") as log:
            p = subprocess.Popen([sys.executable, "-m", "reblox", *argv], stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=log, creationflags=flags)
        _jobs[job] = (p, folder)
    try:
        p.wait(WAIT)
    except subprocess.TimeoutExpired:
        pass
    return _job_result(job, p, folder)


def _stage(command: str, project: str, place: int | None, flags: list[str] | None = None) -> str:
    try:
        return _job(_command(command, project, place) + (flags or []), project)
    except (ValueError, OSError) as e:
        return _err(e)


@_tool()
def job_status(job: str) -> str:
    """State of a project job: running, finished or failed, with its last log lines and, once over, its result.
    A job started by an earlier server process is unknown: ask `status` or `evidence` what it recorded."""
    if job not in _jobs:
        return json.dumps({"job": job, "state": "unknown"})
    try:
        return _job_result(job, *_jobs[job])
    except OSError as e:
        return _err(e)


@_tool()
def doctor() -> str:
    """What is ready and what is missing (client, game, Studio, tools, disk, RAM), with how to fix it. Start here.
    No memory is scanned."""
    return _run(["doctor", "--json"], 60)


@_tool()
def capture(project: str, place: int | None = None, pid: int | None = None, snapshot: str | None = None,
            again: bool = False, only: str | None = None, no_held: bool = False) -> str:
    """Capture the world the running client is in into the project folder: snapshot, scripts and engine objects.
    `project` is a directory inside the workspace. Takes minutes and several GB: poll `job_status`. `snapshot`
    takes an existing .readump instead of reading the client; `place` works on that place's kept capture, again=true
    takes a new one; `only` lists stages; no_held skips the slow one. Read-only, needs no player input."""
    snapshot = snapshot or None
    if snapshot is None and (bad := _pin_pid(pid)):
        return bad
    try:
        argv = _command("capture", project, place)
        _opt(argv, "--source", _path(snapshot))
        _opt(argv, "--only", only)
        argv += [flag for flag, on in (("--again", again), ("--no-held", no_held)) if on]
        if snapshot is None:
            _target(argv, pid)
        return _job(argv, project)
    except (ValueError, OSError) as e:
        return _err(e)


@_tool()
def status(project: str, place: int | None = None) -> str:
    """Which places a project holds and which stages are done, stale or missing."""
    try:
        return _run(_command("status", project, place), 120)
    except ValueError as e:
        return _err(e)


@_tool()
def evidence(project: str, place: int | None = None, stage: str | None = None) -> str:
    """The latest record of every finished stage: what was read, what was checked and what it does not show."""
    try:
        argv = _command("evidence", project, place)
        argv += _items([stage] if stage else [], "stage")
        return _run(argv, 120)
    except ValueError as e:
        return _err(e)


@_tool()
def search_scripts(project: str, text: str, place: int | None = None, regex: bool = False,
                   ignore_case: bool = False, file: str | None = None, limit: int = 50) -> str:
    """Search the captured scripts of a project's place (see `search` for the arguments and the answer)."""
    try:
        folder = _place_dir(project, place)
    except (ValueError, OSError) as e:
        return _err(e)
    return search(folder, text, regex, ignore_case, file, limit)


@_tool()
def read_project_script(project: str, file: str, place: int | None = None, start: int = 1, lines: int = 200) -> str:
    """Read a captured script of a project's place: `file` as given by `search_scripts`."""
    try:
        folder = _place_dir(project, place)
        from .search import not_current, stale_message
        if why := not_current(folder):
            raise ValueError(stale_message(folder, why))
    except (ValueError, OSError) as e:
        return _err(e)
    return read_script(folder, file, start, lines)


@_tool()
def properties(project: str, place: int | None = None, no_studio: bool = False, remeasure: bool = False) -> str:
    """Find where the engine keeps each property, so that they can be read from the capture. Runs as a job and
    measures in a Studio it starts on an empty place of its own; no_studio=true only uses kept measurements."""
    flags = [f for f, on in (("--no-studio", no_studio), ("--remeasure", remeasure)) if on]
    return _stage("properties", project, place, flags)


@_tool()
def terrain(project: str, place: int | None = None) -> str:
    """Read the terrain (the ground) out of the capture. Runs as a job."""
    return _stage("terrain", project, place)


@_tool()
def motion(project: str, place: int | None = None, ask: bool = False) -> str:
    """What the place animates and how, its rigs' joint faults, which animations are missing and which of those the
    capture holds. Runs as a job; ask=true also asks Roblox, through the open Studio, which animations it serves."""
    return _stage("motion", project, place, ["--ask"] if ask else [])


@_tool()
def rebuild(project: str, place: int | None = None) -> str:
    """Write a Studio project for the place under PROJECT/rebuild from what was captured. Runs as a job."""
    return _stage("rebuild", project, place)


@_tool()
def compare(project: str, place: int | None = None, no_studio: bool = False) -> str:
    """How complete and how right the rebuilt place is against what was captured. Runs as a job and runs the place
    in Studio; no_studio=true compares files only."""
    return _stage("compare", project, place, ["--no-studio"] if no_studio else [])


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

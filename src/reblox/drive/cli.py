"""CLI handlers for `drive schedule | run | record | release`. `drive run/record/release` send
keyboard input (bounded, see runner.py); everything else in reblox stays read-only."""
from __future__ import annotations

import json
import sys

from .schedule import ScheduleError, duration_of, excitation, load_schedule, save_schedule, validate_schedule


def _allow(args) -> list[str]:
    return [k for k in (getattr(args, "allow_keys", None) or "").split(",") if k.strip()]


def _no_source(args) -> bool:
    if getattr(args, "source", None):
        print("error: --source (dump files) is not supported by drive commands", file=sys.stderr)
        return False
    return True


def _resolve_pid(args, dry_run: bool) -> int | None:
    if getattr(args, "pid", None) is not None:
        if args.pid <= 0:
            print("error: --pid must be > 0", file=sys.stderr)
            return None
        return args.pid
    try:
        from ..proc.probe import find_pids
        pids = list(find_pids(args.name))
    except Exception:  # noqa: BLE001
        pids = []
    if len(pids) == 1:
        return pids[0]
    if len(pids) > 1:
        print(f"error: {len(pids)} processes named {args.name} ({', '.join(map(str, pids))}); pass --pid",
              file=sys.stderr)
        return None
    if dry_run:
        return 1
    print(f"error: no process named {args.name} (pass --pid)", file=sys.stderr)
    return None


def allowed_images() -> list[str]:
    """Image names a pid may have to be driven: RobloxPlayerBeta.exe, or the user's env allowlist
    REBLOX_IMAGES (comma-separated). Never taken from command-line / caller input."""
    import os
    env = [x.strip() for x in os.environ.get("REBLOX_IMAGES", "").split(",") if x.strip()]
    return env or ["RobloxPlayerBeta.exe"]


def _check_image(pid: int) -> bool:
    from .backend import image_name
    got = image_name(pid)
    if got is None or got.lower() not in [x.lower() for x in allowed_images()]:
        print(f"error: pid {pid} is {got!r}, not one of {allowed_images()}; refusing to drive it "
              "(other images: set REBLOX_IMAGES)", file=sys.stderr)
        return False
    return True


def _backend(args):
    from .backend import BackendUnavailable, get_backend
    try:
        return get_backend(getattr(args, "stop_key", None) or "F8")
    except (BackendUnavailable, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return None


def _print(args, res: dict) -> None:
    res = {k: v for k, v in res.items() if k != "calls"}
    print(json.dumps(res, indent=None if args.json else 2))


def cli_drive_schedule(args) -> int:
    keys = [k for k in (args.keys or "W,A,S,D").split(",") if k.strip()]
    duration = 60.0 if args.duration is None else args.duration
    try:
        sch = excitation(args.seed if args.seed is not None else 0, duration, keys, bool(args.jumps),
                         max_duration=args.max_duration, mouse=bool(args.mouse))
        # generating sends nothing; running a mouse schedule still needs the explicit opt-in
        validate_schedule(sch, allow_keys=_allow(args) + (["MouseLeft"] if args.mouse else []),
                          max_duration=args.max_duration)
    except ScheduleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    info = {"seed": sch["seed"], "steps": len(sch["steps"]), "duration": duration_of(sch), "out": args.out}
    if args.out:
        save_schedule(args.out, sch)
        print(json.dumps(info) if args.json else f"wrote {args.out}: {info['steps']} steps, last event at {info['duration']:.1f}s")
    else:
        print(json.dumps(sch, indent=None if args.json else 1))
    return 0


def _prepare(args):
    """-> (schedule, pid, backend|None, dry_run) or None after printing the problem."""
    from .runner import COUNTDOWN, check_stop_key, wait_for_focus
    dry = bool(args.dry_run)
    if not _no_source(args):
        return None
    if not args.schedule:
        print("error: --schedule FILE required", file=sys.stderr)
        return None
    try:
        sch = load_schedule(args.schedule)
        validate_schedule(sch, _allow(args), args.max_duration)
        check_stop_key(args.stop_key, _allow(args))
    except (ScheduleError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return None
    pid = _resolve_pid(args, dry)
    if pid is None:
        return None
    backend = None
    if not dry:
        if not _check_image(pid):
            return None
        backend = _backend(args)
        if backend is None:
            return None
        print(f"sending bounded keyboard input to pid {pid}; focus its window now; "
              f"press F8{'' if not args.stop_key else ' or ' + args.stop_key} to stop", file=sys.stderr)
        if not getattr(args, "no_focus", False) and backend.foreground_pid() != pid:
            # Background input does not reach Roblox gameplay (window messages, AttachThreadInput,
            # SendInput with another window foreground: all tested, no effect),
            # so the driver raises the Roblox window itself. Sends no input; focus loss mid-run still aborts.
            if backend.bring_to_front(pid):
                print(f"brought pid {pid} window to the front", file=sys.stderr)
            else:
                print(f"could not bring pid {pid} window to the front; waiting for manual focus", file=sys.stderr)
        try:
            ok = wait_for_focus(backend, pid, 10.0 if args.wait_focus is None else args.wait_focus)
        except ScheduleError as e:
            print(f"error: {e}", file=sys.stderr)
            return None
        if not ok:
            from .backend import image_name
            fg = backend.foreground_pid()
            print(f"error: pid {pid} window not in the foreground after the wait "
                  f"(foreground is pid {fg}, {image_name(fg) if fg else None!r}); nothing sent", file=sys.stderr)
            return None
    return sch, pid, backend, dry


def cli_drive_run(args) -> int:
    from .runner import COUNTDOWN, run_schedule
    prep = _prepare(args)
    if prep is None:
        return 2
    sch, pid, backend, dry = prep
    try:
        res = run_schedule(sch, pid, backend, allow_keys=_allow(args), max_duration=args.max_duration,
                           log_path=args.out, dry_run=dry, stop_key=args.stop_key,
                           countdown=0.0 if dry else COUNTDOWN)
    except ScheduleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    _print(args, res)
    return 0 if res["status"] == "completed" else 1


def cli_drive_record(args) -> int:
    from .record import record
    from .runner import COUNTDOWN, DriveBusy, instance_lock
    if not args.table:
        print("drive record: --table ADDR required (repeatable)")
        return 2
    if not args.clock_field:
        print("drive record: --clock-field FIELD is required (torn-read guard; a root-table field that "
              "changes whenever the game state advances)", file=sys.stderr)
        return 2
    if not args.out:
        print("drive record: --out DIR is required", file=sys.stderr)
        return 2
    prep = _prepare(args)
    if prep is None:
        return 2
    sch, pid, backend, dry = prep
    try:
        res = record(args, sch, backend=backend, pid=pid, allow_keys=_allow(args),
                     max_duration=args.max_duration, dry_run=dry, stop_key=args.stop_key,
                     countdown=0.0 if dry else COUNTDOWN)
    except ScheduleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    _print(args, res)
    if res.get("exit"):
        return res["exit"]
    return 0 if res["status"] == "completed" else 1


def cli_drive_release(args) -> int:
    """Key-up for every supported key. Idempotent; needs no schedule, takes no lock."""
    from .backend import release_all_keys
    b = _backend(args)
    if b is None:
        return 2
    sent = release_all_keys(b, _allow(args), bool(args.all))
    print(json.dumps({"released": sent}))
    return 0

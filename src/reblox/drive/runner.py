"""Execute a key schedule against a backend for one target pid, with guardrails.

What holds: key allowlist (default W/A/S/D/Space; extras, including the mouse buttons MouseLeft/
MouseRight and cursor moves, only via allow_keys; moves are fractions of the target window's client
rect, re-resolved before every mouse event, abort "aborted_rect" if unresolvable; the schedule is
frozen before the run: open loop, never computed from game state),
duration cap (default 300 s, hard max 900 s), pid > 0, foreground-window check before every event
and every poll slice, stop key (F8 always, plus an optional custom key, never a driven key) polled
every <= 10 ms, held keys released on normal exit, exceptions, KeyboardInterrupt, SIGINT/SIGTERM/
SIGBREAK and console close/break events (SetConsoleCtrlHandler), and at interpreter exit; a
single-instance lock for real runs; dry_run never touches the OS. What does NOT hold: a hard kill
(TerminateProcess, power loss) cannot run any code; `drive release` exists to clean up after one.
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import sys
import tempfile
import threading
import time

from .backend import Backend, FakeBackend, VirtualClock, in_rect, rect_point
from .schedule import (MOUSE_BUTTONS, ScheduleError, allowed_set, canon_key, duration_of, freeze_steps,
                       schedule_hash, validate_schedule)

POLL_INTERVAL = 0.01  # stop key + focus poll period while waiting (spec: at least every 20 ms)
MAX_WAIT_FOCUS = 60.0
COUNTDOWN = 3.0


class DriveBusy(ScheduleError):
    """Another drive process holds the single-instance lock."""


def check_stop_key(stop_key: str | None, allow_keys=()) -> None:
    """A stop key that the driver itself can press would defeat the stop (F8 is not drivable)."""
    if not stop_key:
        return
    try:
        k = canon_key(stop_key)
    except ScheduleError:
        return  # not a drivable key name (F-keys, Esc, ...)
    if k in allowed_set(allow_keys):
        raise ScheduleError(f"stop key {stop_key!r} is also a driven/allowed key")


class instance_lock:
    """Exclusive lock file in the temp dir; released by the OS if the process dies."""
    def __init__(self, name: str = "reblox_drive.lock"):
        self.path = os.path.join(tempfile.gettempdir(), name)
        self.f = None

    def __enter__(self):
        self.f = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            self.f = None
            raise DriveBusy("another drive process is running (single-instance lock)") from None
        return self

    def __exit__(self, *a):
        if self.f:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
                self.f.close()
            except OSError:
                pass
            self.f = None


def install_release_handlers(release, console_handler: bool = True):
    """Make SIGINT/SIGTERM/SIGBREAK (and, on Windows, console ctrl events incl. close/logoff) call
    `release` first. Main thread only; returns a restore() callable."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    old = {}

    def on_signal(signum, frame):
        release()
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + int(signum))

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, on_signal)
            except (ValueError, OSError):
                pass
    cb = None
    if console_handler and sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def ctrl(_evt):
            release()
            return False  # let the default handling continue after releasing

        cb = proto(ctrl)
        try:
            ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True)
        except Exception:  # noqa: BLE001
            cb = None

    def restore():
        for sig, h in old.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass
        if cb is not None:
            import ctypes
            ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, False)
    return restore


def click_allowed(backend: Backend, pid: int, rect) -> tuple[bool, str]:
    """Pre-check before a mouse button goes down: the cursor must be inside the client rect AND the
    top-level window under the cursor must belong to the target pid (so an overlapping window of
    another app is never clicked)."""
    cur = backend.cursor_pos()
    if cur is None or not in_rect(rect, *cur):
        return False, "cursor is outside the target client area"
    owner = backend.window_pid_at(*cur)
    if owner != pid:
        return False, f"topmost window under the cursor belongs to pid {owner}, not {pid}"
    return True, ""


def run_schedule(schedule, pid: int, backend: Backend | None = None, *, allow_keys=(),
                 max_duration: float | None = None, log_path: str | None = None, dry_run: bool = False,
                 clock=time.perf_counter, sleep=time.sleep, poll_interval: float = POLL_INTERVAL,
                 stop_key: str | None = None, countdown: float = 0.0, abort_event=None,
                 handlers: bool | None = None, lock: bool | None = None) -> dict:
    """Run `schedule` (dict with "steps", or a bare step list). Raises ScheduleError (nothing sent)
    for an invalid schedule / pid / disallowed key / over-cap duration / stop key that is a driven
    key / busy lock. Otherwise returns {"status": completed|aborted_focus|aborted_stop|aborted_rect|
    error, ...}. `countdown` seconds (focus + stop still polled) pass before the first input.
    `abort_event` (threading.Event) set by a companion thread aborts the run with status error.
    A key whose release fails twice is listed in result["release_failed"] and makes status error."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise ScheduleError(f"invalid target pid {pid!r}")
    # Open loop: the schedule is validated and frozen here, before anything is sent. Nothing after
    # this point (and nothing in record.py) can add, change or compute steps from sampled state.
    steps = freeze_steps(validate_schedule(schedule, allow_keys, max_duration))
    check_stop_key(stop_key, allow_keys)
    poll_interval = min(float(poll_interval), POLL_INTERVAL)
    if dry_run:
        vc = VirtualClock()
        backend, clock, sleep = FakeBackend(foreground=pid), vc.clock, vc.sleep
    if backend is None:
        raise ScheduleError("no backend given")
    real = not dry_run and not isinstance(backend, FakeBackend)
    handlers = real if handlers is None else handlers
    lock = real if lock is None else lock
    seed = schedule.get("seed") if isinstance(schedule, dict) else None
    held: set[str] = set()
    release_failed: list[str] = []
    mu = threading.RLock()           # guards held-set mutation, every send, and release
    flags = {"stop": False, "closed": False}
    log = lk = None
    restore = lambda: None  # noqa: E731
    registered = False
    status, err, events = "completed", None, 0
    t0 = clock()

    def emit(row: dict) -> None:
        if log:
            log.write(json.dumps(row) + "\n")
            log.flush()

    def release_all() -> None:  # caller holds mu
        for k in sorted(held):
            pre = clock()
            ok = False
            for _attempt in (0, 1):  # one retry
                try:
                    backend.key_up(k)
                    ok = True
                    break
                except Exception:  # noqa: BLE001
                    pass
            held.discard(k)
            if not ok:
                release_failed.append(k)
            try:
                row = {"type": "event", "t_sched": None, "t_perf_pre": pre, "t_perf": clock(),
                       "action": "up", "key": k, "forced": True}
                if not ok:
                    row["release_failed"] = True
                emit(row)
            except Exception:  # noqa: BLE001 - never let logging stop the release
                pass

    def shutdown() -> None:
        """Used by signal/console handlers and atexit (possibly from another thread): stop the main
        loop, take the lock, release, and mark closed so nothing is ever sent afterwards."""
        flags["stop"] = True
        with mu:
            release_all()
            flags["closed"] = True

    def should_abort() -> str | None:
        if flags["stop"]:
            return "aborted_stop"
        if abort_event is not None and abort_event.is_set():
            return "error"
        if backend.stop_pressed():
            return "aborted_stop"
        if backend.foreground_pid() != pid:
            return "aborted_focus"
        return None

    def wait_until(target: float) -> str | None:
        while True:
            r = should_abort()
            if r:
                return r
            rem = target - clock()
            if rem <= 0:
                return None
            sleep(min(poll_interval, rem))

    try:
        if lock:
            lk = instance_lock()
            lk.__enter__()
        log = open(log_path, "w", encoding="utf-8") if log_path else None
        atexit.register(shutdown)
        registered = True
        if handlers:
            restore = install_release_handlers(shutdown)
        t0 = clock()
        emit({"type": "header", "pid": pid, "schedule_hash": schedule_hash(steps), "seed": seed,
              "start_wall": time.time(), "start_perf": t0, "dry_run": dry_run, "n_steps": len(steps),
              "countdown": countdown})
        if countdown > 0:
            end = clock() + countdown
            shown = None
            while True:
                left = end - clock()
                if left <= 0:
                    break
                if shown != int(left) + 1 and not dry_run:
                    shown = int(left) + 1
                    print(f"keyboard input starts in {shown}...", file=sys.stderr, flush=True)
                r = should_abort()
                if r:
                    status = r
                    break
                sleep(min(poll_interval, left))
        if status == "completed":
            t0 = clock()  # schedule time zero is after the countdown
            emit({"type": "start", "start_perf": t0})
            for s in steps:
                r = wait_until(t0 + s["t"])
                if r:
                    status = r
                    break
                if s["action"] == "wait":
                    continue
                with mu:
                    if flags["closed"] or flags["stop"]:
                        status = "aborted_stop"
                        break
                    pre = clock()
                    if s["action"] == "move" or s["key"] in MOUSE_BUTTONS:
                        # Re-resolve the Roblox client rect right before every mouse event.
                        rect = backend.client_rect(pid)
                        if rect is None:
                            status, err = "aborted_rect", "client rect of the target window could not be resolved"
                            break
                        if s["action"] == "move":
                            sx, sy = rect_point(rect, s["x"], s["y"])
                            backend.mouse_move_screen(sx, sy)
                            events += 1
                            emit({"type": "event", "t_sched": s["t"], "t_perf_pre": pre, "t_perf": clock(),
                                  "action": "move", "x": s["x"], "y": s["y"], "sx": sx, "sy": sy})
                            continue
                        if s["action"] == "down":
                            ok, why = click_allowed(backend, pid, rect)
                            if not ok:
                                status, err = "aborted_rect", why
                                break
                    k = s["key"]
                    if s["action"] == "down":
                        held.add(k)  # tracked before sending so a failed send is still released
                        backend.key_down(k)
                    else:
                        backend.key_up(k)
                        held.discard(k)
                    events += 1
                    emit({"type": "event", "t_sched": s["t"], "t_perf_pre": pre, "t_perf": clock(),
                          "action": s["action"], "key": k})
        if status == "error":
            err = "aborted by companion thread (abort_event)"
    except ScheduleError:
        raise
    except KeyboardInterrupt:
        status, err = "error", "KeyboardInterrupt"
        raise
    except SystemExit:
        status, err = "error", "terminated by signal"
        raise
    except Exception as e:  # noqa: BLE001 - report, release, never leave keys down
        status, err = "error", f"{type(e).__name__}: {e}"
    finally:
        try:
            with mu:
                release_all()
                flags["closed"] = True
        finally:
            for fn in (lambda: atexit.unregister(shutdown) if registered else None, restore):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
            if release_failed:
                status = "error"
                err = (err + "; " if err else "") + f"key release failed: {release_failed}"
            try:
                emit({"type": "end", "status": status, "events": events, "t_perf": clock(), "error": err,
                      "release_failed": release_failed})
            except Exception:  # noqa: BLE001
                pass
            try:
                if log:
                    log.close()
            except Exception:  # noqa: BLE001
                pass
            if lk:
                try:
                    lk.__exit__()
                except Exception:  # noqa: BLE001
                    pass
    res = {"status": status, "events": events, "duration": clock() - t0,
           "scheduled_duration": duration_of(steps), "pid": pid, "dry_run": dry_run,
           "schedule_hash": schedule_hash(steps), "seed": seed, "log": log_path,
           "release_failed": release_failed}
    if err:
        res["error"] = err
    if dry_run:
        res["calls"] = [list(c) for c in backend.calls]
    return res


def wait_for_focus(backend: Backend, pid: int, timeout: float, clock=time.perf_counter, sleep=time.sleep) -> bool:
    """Pre-run helper (sends nothing): wait up to `timeout` s (<= 60) for pid's window to be foreground."""
    if not (0 <= timeout <= MAX_WAIT_FOCUS):
        raise ScheduleError(f"wait-focus must be within 0..{MAX_WAIT_FOCUS:.0f} s")
    end = clock() + timeout
    while True:
        if backend.foreground_pid() == pid:
            return True
        if clock() >= end:
            return False
        sleep(0.1)

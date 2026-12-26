"""Input backends. Windows: SendInput (scancode keys; opt-in mouse buttons and absolute moves that the
runner confines to the target window's client rect). FakeBackend records calls (tests, dry run).
"""
from __future__ import annotations

import sys

from .schedule import ALL_KEYS, MOUSE_BUTTONS, SCANCODES, canon_key


class BackendUnavailable(RuntimeError):
    pass


class Backend:
    def key_down(self, key: str) -> None:
        raise NotImplementedError

    def key_up(self, key: str) -> None:
        raise NotImplementedError

    def foreground_pid(self) -> int:
        """pid owning the foreground window (0 if none)."""
        raise NotImplementedError

    def stop_pressed(self) -> bool:
        raise NotImplementedError

    def bring_to_front(self, pid: int) -> bool:
        """Make pid's main (visible, top-level) window the foreground window. Sends no input.
        Returns True if pid owns the foreground window afterwards."""
        raise NotImplementedError

    # Mouse. Buttons go through key_down/key_up("MouseLeft"|"MouseRight").
    def client_rect(self, pid: int):
        """(left, top, width, height) in screen px of the client area of the foreground window
        owned by pid, or None if it cannot be resolved (minimised, not foreground, wrong owner)."""
        raise NotImplementedError

    def cursor_pos(self):
        raise NotImplementedError

    def mouse_move_screen(self, x: int, y: int) -> None:
        raise NotImplementedError

    def window_pid_at(self, x: int, y: int) -> int:
        """pid owning the top-level (GA_ROOT) window under screen point (x, y); 0 if none."""
        raise NotImplementedError

    def key_is_down(self, key: str) -> bool:
        """Async (physical or injected) down state of a key / mouse button."""
        raise NotImplementedError


def rect_point(rect, fx: float, fy: float) -> tuple[int, int]:
    """Fractions of the client rect -> absolute screen pixel, always inside the rect."""
    if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
        raise ValueError(f"fractions must be within [0, 1]: {fx}, {fy}")
    left, top, w, h = rect
    return left + int(round(fx * (w - 1))), top + int(round(fy * (h - 1)))


def in_rect(rect, x: int, y: int) -> bool:
    left, top, w, h = rect
    return left <= x < left + w and top <= y < top + h


def normalize_virtual(x: int, y: int, vs) -> tuple[int, int]:
    """Screen px -> SendInput absolute coords 0..65535 over the virtual screen vs=(vx,vy,vw,vh)."""
    vx, vy, vw, vh = vs
    return int(round((x - vx) * 65535 / max(1, vw - 1))), int(round((y - vy) * 65535 / max(1, vh - 1)))


class VirtualClock:
    """Deterministic clock for dry runs: sleep() just advances time."""
    def __init__(self) -> None:
        self.now = 1000.0

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += max(0.0, s)


class FakeBackend(Backend):
    """Records every call in `calls` as (name, arg). Hooks let tests change state mid-run:
    `foreground` / `stop` are plain attributes; `hook(backend, call_index)` runs after every
    key event; `fail_on` raises RuntimeError on the n-th key event (0-based)."""

    def __init__(self, foreground: int = 0, stop: bool = False, hook=None, fail_on: int | None = None):
        self.foreground = foreground
        self.stop = stop
        self.hook = hook
        self.fail_on = fail_on
        self.calls: list[tuple[str, str]] = []
        self.rect = (100, 100, 800, 600)   # client rect; set None to make it "unresolvable"
        self.cursor = None                 # last moved position (None = centre of rect)
        self.topmost_pid = None            # pid of the window under the cursor (None = the foreground pid)
        self.down: set[str] = set()
        self._n = 0

    def _event(self, name: str, key: str) -> None:
        n = self._n
        self._n += 1
        if self.fail_on is not None and n == self.fail_on:
            raise RuntimeError("injected failure")
        self.calls.append((name, key))
        if self.hook:
            self.hook(self, n)

    def key_down(self, key: str) -> None:
        self.down.add(key)
        self._event("down", key)

    def key_up(self, key: str) -> None:
        self.down.discard(key)
        self._event("up", key)

    def foreground_pid(self) -> int:
        return self.foreground

    def bring_to_front(self, pid: int) -> bool:
        self.calls.append(("bring_to_front", str(pid)))
        if getattr(self, "focus_refused", False):
            return False
        self.foreground = pid
        return True

    def stop_pressed(self) -> bool:
        return self.stop

    def client_rect(self, pid: int):
        return self.rect if self.foreground == pid else None

    def cursor_pos(self):
        if self.cursor is None and self.rect:
            l, t, w, h = self.rect
            return (l + w // 2, t + h // 2)
        return self.cursor

    def mouse_move_screen(self, x: int, y: int) -> None:
        self.cursor = (x, y)
        self._event("move", f"{x},{y}")

    def window_pid_at(self, x: int, y: int) -> int:
        return self.foreground if self.topmost_pid is None else self.topmost_pid

    def key_is_down(self, key: str) -> bool:
        return key in self.down


_VK = {**{f"F{i}": 0x6F + i for i in range(1, 13)}, "ESC": 0x1B, "PAUSE": 0x13, "END": 0x23}


def stop_vk(name: str) -> int:
    n = name.strip().upper()
    if n in _VK:
        return _VK[n]
    if len(n) == 1 and (n.isalpha() or n.isdigit()):
        return ord(n)
    raise ValueError(f"unsupported stop key {name!r} (F1-F12, Esc, Pause, End, or a letter/digit)")


_VK_KEYS = {**{c: ord(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"}, "Space": 0x20, "LShift": 0xA0,
            "LCtrl": 0xA2, "Tab": 0x09, "Up": 0x26, "Down": 0x28, "Left": 0x25, "Right": 0x27,
            "MouseLeft": 0x01, "MouseRight": 0x02}
_dpi_done = False


def _set_dpi_aware() -> None:
    """Once per process, before any rect / metric call: per-monitor DPI awareness, so client rects,
    cursor and virtual-screen metrics are all in physical pixels."""
    global _dpi_done
    if _dpi_done:
        return
    _dpi_done = True
    import ctypes
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


class WindowsBackend(Backend):
    def __init__(self, stop_key: str = "F8"):
        if sys.platform != "win32":
            raise BackendUnavailable("keyboard driving is only implemented on Windows")
        import ctypes
        from ctypes import wintypes
        _set_dpi_aware()
        # F8 is ALWAYS polled; a custom stop key is polled in addition.
        self._vks = sorted({stop_vk("F8"), stop_vk(stop_key or "F8")})
        self._ct = ctypes
        ULONG_PTR = ctypes.c_size_t

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class MOUSEINPUT(ctypes.Structure):  # present only to give the union its real size
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

        class _U(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        self._INPUT, self._KB, self._MI = INPUT, KEYBDINPUT, MOUSEINPUT
        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]
        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]
        self._POINT, self._RECT = POINT, RECT
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u32.SendInput.restype = wintypes.UINT
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
        u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
        u32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetWindow.restype = wintypes.HWND
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.WindowFromPoint.argtypes = [POINT]
        u32.WindowFromPoint.restype = wintypes.HWND
        u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetAncestor.restype = wintypes.HWND
        self._u32 = u32
        for vk in self._vks:  # clear the "pressed since last call" bit left by earlier presses
            u32.GetAsyncKeyState(vk)

    def _send_mouse(self, flags: int, dx: int = 0, dy: int = 0) -> None:
        inp = self._INPUT(type=0)  # INPUT_MOUSE
        inp.mi = self._MI(dx, dy, 0, flags, 0, 0)
        if self._u32.SendInput(1, self._ct.byref(inp), self._ct.sizeof(self._INPUT)) != 1:
            raise OSError(f"SendInput (mouse) failed: {self._ct.get_last_error()}")

    def _send(self, key: str, up: bool) -> None:
        key = canon_key(key)
        if key in MOUSE_BUTTONS:
            flags = {("MouseLeft", False): 0x0002, ("MouseLeft", True): 0x0004,
                     ("MouseRight", False): 0x0008, ("MouseRight", True): 0x0010}[(key, up)]
            return self._send_mouse(flags)
        sc, ext = SCANCODES[canon_key(key)]
        flags = 0x0008 | (0x0002 if up else 0) | (0x0001 if ext else 0)  # SCANCODE | KEYUP | EXTENDEDKEY
        inp = self._INPUT(type=1)  # INPUT_KEYBOARD
        inp.ki = self._KB(0, sc, flags, 0, 0)
        if self._u32.SendInput(1, self._ct.byref(inp), self._ct.sizeof(self._INPUT)) != 1:
            raise OSError(f"SendInput failed for {key}: {self._ct.get_last_error()}")

    def key_down(self, key: str) -> None:
        self._send(key, False)

    def key_up(self, key: str) -> None:
        self._send(key, True)

    def client_rect(self, pid: int):
        hwnd = self._u32.GetForegroundWindow()
        if not hwnd or self.foreground_pid() != pid or self._u32.IsIconic(hwnd):
            return None
        rc, pt = self._RECT(), self._POINT(0, 0)
        if not self._u32.GetClientRect(hwnd, self._ct.byref(rc)) or not self._u32.ClientToScreen(hwnd, self._ct.byref(pt)):
            return None
        w, h = rc.right - rc.left, rc.bottom - rc.top
        return (pt.x, pt.y, w, h) if w > 1 and h > 1 else None

    def cursor_pos(self):
        pt = self._POINT()
        return (pt.x, pt.y) if self._u32.GetCursorPos(self._ct.byref(pt)) else None

    def window_pid_at(self, x: int, y: int) -> int:
        from ctypes import wintypes
        h = self._u32.WindowFromPoint(self._POINT(x, y))
        if not h:
            return 0
        root = self._u32.GetAncestor(h, 2)  # GA_ROOT
        if not root:
            return 0
        pid = wintypes.DWORD(0)
        self._u32.GetWindowThreadProcessId(root, self._ct.byref(pid))
        return int(pid.value)

    def key_is_down(self, key: str) -> bool:
        vk = _VK_KEYS.get(canon_key(key))
        return bool(vk and self._u32.GetAsyncKeyState(vk) & 0x8000)

    def mouse_move_screen(self, x: int, y: int) -> None:
        g = self._u32.GetSystemMetrics
        vs = (g(76), g(77), g(78), g(79))  # SM_X/YVIRTUALSCREEN, SM_CX/CYVIRTUALSCREEN
        nx, ny = normalize_virtual(x, y, vs)
        self._send_mouse(0x0001 | 0x4000 | 0x8000, nx, ny)  # MOVE | VIRTUALDESK | ABSOLUTE

    def foreground_pid(self) -> int:
        from ctypes import wintypes
        hwnd = self._u32.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = wintypes.DWORD(0)
        self._u32.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return int(pid.value)

    def _main_window(self, pid: int):
        """Visible top-level window of pid; prefers Roblox's WINDOWSCLIENT class."""
        from ctypes import wintypes
        found: list[tuple[int, str]] = []

        @self._ct.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(h, _):
            p = wintypes.DWORD(0)
            self._u32.GetWindowThreadProcessId(h, self._ct.byref(p))
            if p.value == pid and self._u32.IsWindowVisible(h) and not self._u32.GetWindow(h, 4):  # GW_OWNER
                b = self._ct.create_unicode_buffer(64)
                self._u32.GetClassNameW(h, b, 64)
                found.append((h, b.value))
            return True

        self._u32.EnumWindows(cb, 0)
        for h, cls in found:
            if cls == "WINDOWSCLIENT":
                return h
        return found[0][0] if found else None

    def bring_to_front(self, pid: int) -> bool:
        import time as _t
        hwnd = self._main_window(pid)
        if not hwnd:
            return False
        if self._u32.IsIconic(hwnd):
            self._u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        self._u32.SetForegroundWindow(hwnd)
        _t.sleep(0.2)
        return self.foreground_pid() == pid

    def stop_pressed(self) -> bool:
        # 0x8000 = down now, 0x0001 = pressed since the last call (so short taps are not missed)
        return any(self._u32.GetAsyncKeyState(vk) & 0x8001 for vk in self._vks)


def get_backend(stop_key: str = "F8") -> Backend:
    return WindowsBackend(stop_key)


def image_name(pid: int) -> str | None:
    """Executable file name of `pid` (QueryFullProcessImageNameW via a PROCESS_QUERY_LIMITED_INFORMATION
    handle only), or None if it cannot be determined. Windows only."""
    if sys.platform != "win32" or not isinstance(pid, int) or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION only
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = wintypes.DWORD(len(buf))
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return None
        return buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
    finally:
        k32.CloseHandle(h)


def release_all_keys(backend: Backend, allow_keys=(), sweep_all: bool = False) -> list[str]:
    """Key-up cleanup. Default: the always-safe set (W/A/S/D/Space) unconditionally, plus any other
    key/button of the driven set (default allowlist + allow_keys) that the OS reports as down.
    sweep_all=True: key-up for every supported key and mouse button. Returns the keys sent."""
    from .schedule import DEFAULT_ALLOWED, allowed_set
    if sweep_all:
        todo = list(ALL_KEYS)
    else:
        todo = list(DEFAULT_ALLOWED)
        for k in sorted(allowed_set(allow_keys)):
            if k not in todo:
                try:
                    if backend.key_is_down(k):
                        todo.append(k)
                except Exception:  # noqa: BLE001
                    pass
    sent = []
    for k in todo:
        try:
            backend.key_up(k)
            sent.append(k)
        except Exception:  # noqa: BLE001
            pass
    return sent

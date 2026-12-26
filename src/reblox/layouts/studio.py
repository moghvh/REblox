"""A Studio of our own for measuring: started on a place file this tool wrote, driven through Roblox's Studio
MCP server, and closed again. Only the process started here is ever stopped."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import gc
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from ..studio import SERVER, WARM_UP

NO_ANSWER = "no answer from Studio:"     # starts the text of a call that says nothing about the code it ran

OPEN_WAIT = 150.0
PAGE = 40000            # Studio's server cuts long answers, so they are fetched in pieces
PAGED = """local function answer()
%s
end
local s = tostring(answer())
if #s <= %d then return s end
local home = Instance.new("Folder") home.Name = "ReaAnswer" home.Parent = game.ServerStorage
local n = math.ceil(#s / %d)
for i = 1, n do local v = Instance.new("StringValue") v.Name = tostring(i) v.Value = s:sub((i - 1) * %d + 1, i * %d) v.Parent = home end
return "REAPAGES " .. n
"""


def studio_exe() -> str:
    """The newest installed Studio; the one Studio's MCP server belongs to is the newest too."""
    found = glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Roblox\Versions\*\RobloxStudioBeta.exe"))
    if not found:
        raise RuntimeError("Roblox Studio is not installed")
    return max(found, key=os.path.getmtime)


def file_version(path: str) -> str:
    """The version Windows records in a program file, as `0.751.0.7511602`."""
    ver = ctypes.windll.version
    size = ver.GetFileVersionInfoSizeW(path, None)
    buf = ctypes.create_string_buffer(size)
    ptr, n = ctypes.c_void_p(), ctypes.c_uint()
    if not size or not ver.GetFileVersionInfoW(path, 0, size, buf) or not ver.VerQueryValueW(
            buf, "\\", ctypes.byref(ptr), ctypes.byref(n)):
        raise RuntimeError(f"{path}: no version in the file")
    v = (ctypes.c_uint32 * 4).from_address(ptr.value)
    return f"{v[2] >> 16}.{v[2] & 0xFFFF}.{v[3] >> 16}.{v[3] & 0xFFFF}"


class Studio:
    """`with Studio(place_file) as s:` then `s.run(code)`; `s.pid` is the process whose memory holds the objects."""

    def __init__(self, place: str, timeout: float = 180.0):
        self.place, self.timeout = os.path.abspath(place), timeout

    def __enter__(self) -> "Studio":
        self.loop = asyncio.new_event_loop()
        # Windows: Python complains about the server's closed pipes when it frees them; only that is silenced
        self.hook = sys.unraisablehook
        sys.unraisablehook = lambda u: None if "closed pipe" in str(u.exc_value) else self.hook(u)
        self.proc = subprocess.Popen([studio_exe(), self.place])
        self.pid = self.proc.pid
        self.queue: asyncio.Queue = asyncio.Queue()
        try:
            ready = self.loop.create_future()
            self.task = self.loop.create_task(self._serve(ready))
            self.loop.run_until_complete(ready)
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        return self

    async def _serve(self, ready) -> None:
        """One MCP connection for the whole session; it has to stay inside one task."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        bat = os.path.expandvars(SERVER)
        try:
            with tempfile.TemporaryFile("w") as err:
                params = StdioServerParameters(command="cmd.exe", args=["/c", bat])
                async with stdio_client(params, errlog=err) as (r, w), ClientSession(r, w) as s:
                    await s.initialize()
                    await asyncio.sleep(WARM_UP)
                    sid = await self._find(s)
                    ready.set_result(None)
                    while (item := await self.queue.get()) is not None:
                        code, done = item
                        try:
                            res = await asyncio.wait_for(s.call_tool("execute_luau", {
                                "datamodel_type": "Edit", "code": code, "studio_id": sid}), self.timeout)
                            done.set_result((bool(res.isError), "\n".join(getattr(c, "text", "") for c in res.content)))
                        except Exception as e:      # one failed call must not end the session
                            done.set_result((True, f"{NO_ANSWER} {type(e).__name__}: {e}"))
        except BaseException as e:
            if not ready.done():
                ready.set_exception(RuntimeError(f"no Studio session: {e}"))
            raise

    async def _find(self, s) -> str:
        """The id of the Studio that has our file open; other Studios of the user are left alone."""
        name = os.path.basename(self.place).lower()
        end = time.time() + OPEN_WAIT
        while time.time() < end:
            res = await s.call_tool("list_roblox_studios", {})
            text = "\n".join(getattr(c, "text", "") for c in res.content)
            try:
                studios = json.loads(text)["studios"]
            except (ValueError, KeyError):
                studios = []
            for st in studios:
                if name in str(st.get("name", "")).lower():
                    probe = await s.call_tool("execute_luau", {"datamodel_type": "Edit", "code": "return 1",
                                                               "studio_id": st["id"]})
                    if not probe.isError:
                        return st["id"]
            if self.proc.poll() is not None:
                raise RuntimeError("Studio closed before the place was open")
            await asyncio.sleep(3)
        raise RuntimeError(f"Studio did not open {name} within {OPEN_WAIT:.0f} s (is it signed in?)")

    def run(self, code: str) -> tuple[bool, str]:
        """(failed, what the code returned) of one piece of Luau in the open place."""
        failed, text = self._call(PAGED % (code, PAGE, PAGE, PAGE, PAGE))
        if failed or not (m := re.match(r'"?REAPAGES (\d+)', text)):
            return failed, text
        parts = []
        for i in range(1, int(m[1]) + 1):
            failed, part = self._call(f'return game.ServerStorage.ReaAnswer["{i}"].Value')
            if failed:
                return True, part
            parts.append(part)
        self._call('game.ServerStorage.ReaAnswer:Destroy() return 1')
        return False, "".join(parts)

    def _call(self, code: str) -> tuple[bool, str]:
        done = self.loop.create_future()
        self.queue.put_nowait((code, done))
        self.loop.run_until_complete(asyncio.wait({done, self.task}, return_when=asyncio.FIRST_COMPLETED))
        return done.result() if done.done() else (True, f"{NO_ANSWER} the Studio session ended")

    def __exit__(self, *exc) -> None:
        try:
            if not self.task.done():
                self.queue.put_nowait(None)
                self.loop.run_until_complete(asyncio.wait_for(self.task, 20))
        except BaseException:
            pass
        finally:
            self.proc.kill()        # our own process; the place is a throwaway file, so nothing is saved
            self.proc.wait(30)
            self.loop.close()
            gc.collect()
            sys.unraisablehook = self.hook

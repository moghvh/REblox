"""Talk to an open Roblox Studio through Roblox's own Studio MCP server (Studio installs it).

Steps are (tool, arguments) pairs run in one session; ("sleep", seconds) waits. Studio needs a few seconds
after the connection opens before it answers, so every session starts with a wait."""
from __future__ import annotations

import asyncio
import base64
import gc
import os
import sys
import tempfile

SERVER = r"%LOCALAPPDATA%\Roblox\mcp.bat"
WARM_UP = 6.0


async def _run(steps, timeout: float, shots: str | None) -> list[tuple[str, bool, list[str]]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    bat = os.path.expandvars(SERVER)
    if not os.path.isfile(bat):
        raise RuntimeError("Studio's MCP server is not installed (no mcp.bat in the Roblox folder); update Roblox Studio")
    out = []
    p = StdioServerParameters(command="cmd.exe", args=["/c", bat])
    with tempfile.TemporaryFile("w") as err:
        async with stdio_client(p, errlog=err) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await asyncio.sleep(WARM_UP)
            for name, args in steps:
                if name == "sleep":
                    await asyncio.sleep(args)
                    continue
                try:
                    res = await asyncio.wait_for(s.call_tool(name, args), timeout)
                except TimeoutError:            # the steps after it would act on a place in an unknown state
                    out.append((name, True, [f"no answer from Studio within {timeout:g} seconds; later steps not run"]))
                    break
                texts = []
                for c in res.content:
                    if c.type == "image":
                        path = os.path.join(shots or tempfile.gettempdir(), f"studio_{len(out)}.png")
                        with open(path, "wb") as f:
                            f.write(base64.b64decode(c.data))
                        texts.append(path)
                    else:
                        texts.append(getattr(c, "text", ""))
                out.append((name, bool(res.isError), texts))
    return out


def run(steps, timeout: float = 90.0, shots: str | None = None) -> list[tuple[str, bool, list[str]]]:
    # Windows: Python complains about the server's already closed pipes when it frees them; only that is silenced
    before = sys.unraisablehook
    sys.unraisablehook = lambda u: None if "closed pipe" in str(u.exc_value) else before(u)
    try:
        return asyncio.run(_run(steps, timeout, shots))
    finally:
        gc.collect()
        sys.unraisablehook = before


def edit_code(code: str) -> tuple[str, dict]:
    """A step that runs Luau in the open place while it is not playing."""
    return "execute_luau", {"datamodel_type": "Edit", "code": code}

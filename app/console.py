"""Bridge a browser xterm.js terminal to `docker exec -it <container> <cmd>` via a PTY.

Client -> server messages (JSON text):
  {"t": "i", "d": "<keystrokes>"}
  {"t": "r", "c": <cols>, "r": <rows>}
Server -> client: raw terminal bytes (binary frames).
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import signal
import struct
import termios

from fastapi import WebSocket, WebSocketDisconnect

from .clab import DEMO


def _quiet(cmd: list[str]) -> list[str]:
    """Wrap commands that print startup noise a learner would read as an error.

    FRR's vtysh warns "FD Limit set: 1048576 is stupidly large" when the
    container's open-files limit is Docker's default. containerlab can't set
    per-node ulimits, so lower it just for this process before exec'ing vtysh."""
    if cmd and os.path.basename(cmd[0]) == "vtysh":
        return ["sh", "-c", 'ulimit -n 1024 2>/dev/null; exec "$@"', "sh", *cmd]
    return cmd


async def bridge(ws: WebSocket, container: str, cmd: list[str], local: list[str] | None = None) -> None:
    """`local`: run this program here, in netincidentlab, instead of `docker exec` (the PC console)."""
    if local:
        argv = local
    elif DEMO:
        argv = ["sh"]  # demo: local shell so the UI can be exercised without a lab
    else:
        argv = ["docker", "exec", "-it", "-e", "TERM=xterm-256color", container, *_quiet(cmd)]

    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            if local:
                os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # so `-m app.…` imports
            os.execvp(argv[0], argv)
        finally:
            os._exit(127)

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[bytes] = asyncio.Queue()

    def on_readable():
        try:
            data = os.read(fd, 65536)
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(fd)
        out_q.put_nowait(data)

    loop.add_reader(fd, on_readable)

    async def to_browser():
        while True:
            data = await out_q.get()
            if not data:
                await ws.send_bytes(b"\r\n[session closed]\r\n")
                return
            await ws.send_bytes(data)

    async def from_browser():
        while True:
            msg = json.loads(await ws.receive_text())
            if msg.get("t") == "i":
                os.write(fd, msg["d"].encode())
            elif msg.get("t") == "r":
                rows, cols = int(msg["r"]), int(msg["c"])
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    tasks = [asyncio.create_task(to_browser()), asyncio.create_task(from_browser())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        for t in tasks:
            t.cancel()
        try:
            loop.remove_reader(fd)
        except Exception:
            pass
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        os.close(fd)
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        try:
            await ws.close()
        except Exception:
            pass

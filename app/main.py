"""Entry logic. Usage (via SyncSomeShi.pyw):
    (no args)    open the tray icon, idle
    --start      open the tray (if needed) and start syncing + converting
    --stop       stop everything (does nothing if the app isn't running)
    --toggle / --game-on / --game-off / --quit
"""
from __future__ import annotations

import logging
import sys

from . import ipc
from .config import Config, setup_logging

_CMDS = {"--start": "start", "--stop": "stop", "--toggle": "toggle",
         "--game-on": "game-on", "--game-off": "game-off", "--quit": "quit"}


def main(argv: list[str]) -> int:
    setup_logging()
    log = logging.getLogger("main")
    cmd = next((_CMDS[a] for a in argv if a in _CMDS), None)
    port = int(Config().get("control_port", default=48731))

    sock = ipc.try_bind(port)
    if sock is None:  # already running -> just forward the command
        ipc.send(port, cmd or "ping")
        return 0
    if cmd in ("stop", "quit", "game-off"):  # nothing running, nothing to stop
        sock.close()
        return 0
    try:
        from .tray import App
        App().run(sock, cmd)
    except Exception:  # noqa: BLE001
        log.exception("fatal")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

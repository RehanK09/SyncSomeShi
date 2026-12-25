"""Tiny localhost command channel: lets Task Scheduler talk to the running tray app."""
from __future__ import annotations

import os
import socket
import threading


def try_bind(port: int):
    """Return a listening socket if we are the first instance, else None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", port))
        s.listen(4)
        return s
    except OSError:
        s.close()
        return None


def serve(sock, handler) -> None:
    def loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    cmd = conn.recv(256).decode("utf-8", "ignore").strip()
                    conn.sendall((str(handler(cmd)) + "\n").encode())
                except Exception:  # noqa: BLE001
                    pass

    threading.Thread(target=loop, name="ipc", daemon=True).start()


def send(port: int, cmd: str, timeout: float = 3.0) -> str:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as c:
            c.sendall(cmd.encode())
            return c.recv(256).decode().strip()
    except OSError:
        return ""

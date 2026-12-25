"""Tiny localhost command channel: lets Task Scheduler & the on-demand dashboard talk to the tray app."""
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
        s.listen(8)
        return s
    except OSError:
        s.close()
        return None


def _recv_all(conn: socket.socket, limit: int = 65536) -> str:
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        data = conn.recv(4096)
        if not data:
            break
        chunks.append(data)
        total += len(data)
        if len(data) < 4096 or b"\n" in data:
            break
    return b"".join(chunks).decode("utf-8", "ignore").strip()


def serve(sock, handler) -> None:
    def loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(5)
                    cmd = _recv_all(conn)
                    resp = str(handler(cmd)) + "\n"
                    conn.sendall(resp.encode("utf-8"))
                except Exception:  # noqa: BLE001
                    pass

    threading.Thread(target=loop, name="ipc", daemon=True).start()


def send(port: int, cmd: str, timeout: float = 4.0) -> str:
    try:
        # Fast connect timeout (loopback fails in ~150ms if offline instead of 2s OS SYN retry)
        with socket.create_connection(("127.0.0.1", port), timeout=min(0.15, timeout)) as c:
            c.settimeout(timeout)
            payload = cmd if cmd.endswith("\n") else cmd + "\n"
            c.sendall(payload.encode("utf-8"))
            c.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                data = c.recv(8192)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks).decode("utf-8", "ignore").strip()
    except OSError:
        return ""

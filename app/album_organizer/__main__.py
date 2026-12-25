"""Standalone CLI & background service entrypoint: python -m app.album_organizer."""
from __future__ import annotations

import argparse
import json
import sys
import time

from app import ipc
from app.config import Config, setup_logging

from .worker import OrganizerWorker


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="SyncSomeShi Google Photos Album Organizer")
    p.add_argument("--start", action="store_true", help="Start standalone organizer daemon")
    p.add_argument("--stop", "--quit", dest="quit", action="store_true", help="Stop running organizer daemon")
    p.add_argument("--pause", action="store_true", help="Pause organizer")
    p.add_argument("--resume", action="store_true", help="Resume organizer")
    p.add_argument("--status", action="store_true", help="Print organizer status JSON")
    p.add_argument("--scan", action="store_true", help="Trigger local media scan")
    p.add_argument("--dry-run-once", action="store_true", help="Run one dry-run cycle and print result")
    args = p.parse_args(argv)

    setup_logging()
    cfg = Config()
    port = int(cfg.get("album_organizer", "organizer_port", default=48733) or 48733)

    if args.quit:
        print(ipc.send(port, json.dumps({"action": "quit"})) or '{"ok":true,"note":"not running"}')
        return 0
    if args.pause:
        print(ipc.send(port, json.dumps({"action": "pause"})))
        return 0
    if args.resume:
        print(ipc.send(port, json.dumps({"action": "resume"})))
        return 0
    if args.status:
        print(ipc.send(port, json.dumps({"action": "status"})) or '{"ok":false,"running":false}')
        return 0
    if args.scan:
        raw = ipc.send(port, json.dumps({"action": "scan"}), timeout=120.0)
        if raw:
            print(raw)
        else:
            w = OrganizerWorker(cfg=cfg)
            try:
                print(json.dumps(w.scan_local_media(), indent=2))
            finally:
                w.stop()
        return 0
    if args.dry_run_once:
        w = OrganizerWorker(cfg=cfg)
        try:
            w.scan_local_media()
            print(json.dumps(w.run_once(dry_run=True, force_now=True), indent=2))
        finally:
            w.stop()
        return 0

    sock = ipc.try_bind(port)
    if sock is None:
        print(ipc.send(port, json.dumps({"action": "status"})))
        return 0

    worker = OrganizerWorker(cfg=cfg)
    worker.start(sock=sock)
    try:
        while not worker._stop_ev.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

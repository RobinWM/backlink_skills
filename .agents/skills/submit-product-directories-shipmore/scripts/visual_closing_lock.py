#!/usr/bin/env python3
"""Host-level exclusive lock for single-foreground verification closing tasks."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, IO, Sequence


DEFAULT_VISUAL_CLOSING_LOCK_PATH = Path.home() / ".shipmore" / "visual-closing.lock"
VISUAL_CLOSING_LOCK_ENV = "SHIPMORE_VISUAL_CLOSING_LOCK_PATH"


class VisualClosingLockError(RuntimeError):
    """Raised when the host visual closing lock cannot be acquired."""


def resolve_visual_lock_path(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    raw = (os.environ.get(VISUAL_CLOSING_LOCK_ENV) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_VISUAL_CLOSING_LOCK_PATH


def _try_lock_handle(handle: IO[str]) -> bool:
    if os.name == "nt":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(" ")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_handle(handle: IO[str]) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class VisualClosingLock:
    """Cross-platform advisory lock ensuring one foreground closing task per host."""

    def __init__(
        self,
        *,
        run_item_id: str = "",
        worker_id: str = "",
        lock_path: str | Path | None = None,
    ) -> None:
        self.path = resolve_visual_lock_path(lock_path)
        self.run_item_id = (run_item_id or "").strip()
        self.worker_id = (worker_id or "").strip()
        self._handle: IO[str] | None = None

    def acquire(self, *, timeout_seconds: float = 0.0, poll_interval: float = 0.25) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            handle = open(self.path, "a+", encoding="utf-8")
            if _try_lock_handle(handle):
                metadata = {
                    "pid": os.getpid(),
                    "runItemId": self.run_item_id,
                    "workerId": self.worker_id,
                    "acquiredAtEpoch": time.time(),
                }
                self._write_metadata(handle, metadata)
                self._handle = handle
                return metadata
            handle.close()
            if time.monotonic() >= deadline:
                raise VisualClosingLockError(
                    "another process currently owns the host visual closing lock"
                )
            time.sleep(max(0.01, float(poll_interval)))

    def _write_metadata(self, handle: IO[str], metadata: dict[str, Any]) -> None:
        # On Windows msvcrt locks byte 0, so keep byte 0 untouched and store JSON from offset 1.
        handle.seek(0)
        prefix = " "
        payload = prefix + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        handle.seek(1)
        handle.truncate()
        handle.write(payload[1:])
        handle.flush()

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            _unlock_handle(self._handle)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "VisualClosingLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def read_lock_status(lock_path: str | Path | None = None) -> dict[str, Any]:
    """Probe whether the visual closing lock is currently held by another process."""
    path = resolve_visual_lock_path(lock_path)
    if not path.exists():
        return {"locked": False, "path": str(path), "holder": None}
    handle = open(path, "a+", encoding="utf-8")
    try:
        if _try_lock_handle(handle):
            _unlock_handle(handle)
            return {"locked": False, "path": str(path), "holder": None}
        handle.seek(1)
        raw = handle.read().strip()
        holder = None
        if raw:
            try:
                holder = json.loads(raw)
            except json.JSONDecodeError:
                holder = None
        return {"locked": True, "path": str(path), "holder": holder}
    finally:
        handle.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Shipmore host visual closing lock")
    parser.add_argument("--lock-path", help="Optional override lock file path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Inspect whether the visual closing lock is held")

    run_cmd = sub.add_parser("run", help="Execute a command while holding the visual closing lock")
    run_cmd.add_argument("--run-item-id", default="")
    run_cmd.add_argument("--worker-id", default=os.environ.get("BACKLINK_WORKER_ID", ""))
    run_cmd.add_argument("--timeout-seconds", type=float, default=0.0)
    run_cmd.add_argument("cmd", nargs=argparse.REMAINDER)

    args = parser.parse_args()
    try:
        if args.command == "status":
            print(json.dumps(read_lock_status(args.lock_path), ensure_ascii=False, indent=2))
            return 0
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            raise VisualClosingLockError("command is required after --")
        lock = VisualClosingLock(
            run_item_id=args.run_item_id,
            worker_id=args.worker_id,
            lock_path=args.lock_path,
        )
        lock.acquire(timeout_seconds=args.timeout_seconds)
        try:
            completed = subprocess.run(cmd, check=False)
            return completed.returncode
        finally:
            lock.release()
    except VisualClosingLockError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

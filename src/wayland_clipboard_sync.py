"""Synchronize plain-text clipboards between two Wayland sessions."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
from typing import NoReturn

LOGGER = logging.getLogger("wayland_clipboard_sync")
TEXT_MIME_TYPE = "text/plain"


@dataclass(frozen=True)
class Session:
    """Connection details for one Wayland session."""

    name: str
    wayland_display: str | None = None
    xdg_runtime_dir: str | None = None

    def environment(self) -> dict[str, str]:
        """Return an environment configured for this Wayland session."""
        env = os.environ.copy()
        if self.wayland_display is not None:
            env["WAYLAND_DISPLAY"] = self.wayland_display
        if self.xdg_runtime_dir is not None:
            env["XDG_RUNTIME_DIR"] = self.xdg_runtime_dir
        return env


class ClipboardSyncError(RuntimeError):
    """Raised when clipboard synchronization cannot continue."""


def require_executable(name: str) -> str:
    """Return an executable path or raise a helpful error."""
    path = shutil.which(name)
    if path is None:
        raise ClipboardSyncError(f"required executable not found on PATH: {name}")
    return path


def watcher_command(wl_paste: str) -> list[str]:
    """Build the wl-paste watch command used for each session."""
    return [
        wl_paste,
        "--type",
        TEXT_MIME_TYPE,
        "--watch",
        sys.executable,
        str(Path(__file__).resolve()),
        "--emit-watch-event",
    ]


def copy_command(wl_copy: str) -> list[str]:
    """Build the wl-copy command used to write clipboard data."""
    return [wl_copy, "--type", TEXT_MIME_TYPE]


def emit_watch_event() -> int:
    """Emit one length-safe JSON event for wl-paste --watch clipboard input."""
    data = sys.stdin.buffer.read()
    event = {"data_b64": base64.b64encode(data).decode("ascii")}
    sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


class ClipboardSynchronizer:
    """Coordinate watchers and peer writes for two Wayland sessions."""

    def __init__(self, left: Session, right: Session, wl_paste: str, wl_copy: str):
        self.sessions = {"left": left, "right": right}
        self.peers = {"left": "right", "right": "left"}
        self.wl_paste = wl_paste
        self.wl_copy = wl_copy
        self.ignore_events = {"left": False, "right": False}
        self.copy_lock = asyncio.Lock()

    async def run(self) -> NoReturn:
        """Run clipboard synchronization until a watcher exits or the task is cancelled."""
        watchers = {
            side: await self._start_watcher(side, session)
            for side, session in self.sessions.items()
        }
        tasks = [
            asyncio.create_task(self._consume_events(side, process))
            for side, process in watchers.items()
        ] + [
            asyncio.create_task(self._log_stderr(side, process))
            for side, process in watchers.items()
        ]

        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for process in watchers.values():
                process.terminate()
            for task in done:
                task.result()
            raise ClipboardSyncError("clipboard watcher exited unexpectedly")
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(
                *(self._wait_for_exit(process) for process in watchers.values()),
                return_exceptions=True,
            )

    async def _start_watcher(
        self, side: str, session: Session
    ) -> asyncio.subprocess.Process:
        command = watcher_command(self.wl_paste)
        LOGGER.info("starting %s watcher: %s", session.name, " ".join(command))
        return await asyncio.create_subprocess_exec(
            *command,
            env=session.environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _consume_events(
        self, side: str, process: asyncio.subprocess.Process
    ) -> None:
        if process.stdout is None:
            raise ClipboardSyncError(f"{side} watcher has no stdout pipe")

        while line := await process.stdout.readline():
            try:
                payload = json.loads(line)
                data = base64.b64decode(payload["data_b64"], validate=True)
            except (KeyError, ValueError, json.JSONDecodeError) as error:
                LOGGER.warning("ignoring malformed %s watcher event: %s", side, error)
                continue

            await self._handle_event(side, data)

        return_code = await process.wait()
        raise ClipboardSyncError(f"{side} watcher exited with status {return_code}")

    async def _handle_event(self, source_side: str, data: bytes) -> None:
        if self.ignore_events[source_side]:
            LOGGER.debug("ignoring %s event while peer write is in progress", source_side)
            return

        target_side = self.peers[source_side]
        async with self.copy_lock:
            if self.ignore_events[source_side]:
                LOGGER.debug("ignoring %s event while peer write is in progress", source_side)
                return

            self.ignore_events[target_side] = True
            try:
                await self._write_clipboard(target_side, data)
            finally:
                self.ignore_events[target_side] = False

    async def _write_clipboard(self, side: str, data: bytes) -> None:
        session = self.sessions[side]
        command = copy_command(self.wl_copy)
        LOGGER.info("writing %d bytes to %s clipboard", len(data), session.name)
        process = await asyncio.create_subprocess_exec(
            *command,
            env=session.environment(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate(data)
        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="replace").strip()
            raise ClipboardSyncError(
                f"wl-copy failed for {session.name} with status "
                f"{process.returncode}: {message}"
            )

    async def _log_stderr(
        self, side: str, process: asyncio.subprocess.Process
    ) -> None:
        if process.stderr is None:
            return
        while line := await process.stderr.readline():
            LOGGER.warning("%s watcher: %s", side, line.decode(errors="replace").rstrip())

    @staticmethod
    async def _wait_for_exit(process: asyncio.subprocess.Process) -> None:
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Synchronize plain-text clipboards between two Wayland sessions."
    )
    parser.add_argument("--left-name", default="left", help="display name for the left session")
    parser.add_argument("--right-name", default="right", help="display name for the right session")
    parser.add_argument("--left-display", help="WAYLAND_DISPLAY value for the left session")
    parser.add_argument("--right-display", help="WAYLAND_DISPLAY value for the right session")
    parser.add_argument("--left-runtime-dir", help="XDG_RUNTIME_DIR value for the left session")
    parser.add_argument("--right-runtime-dir", help="XDG_RUNTIME_DIR value for the right session")
    parser.add_argument("--wl-paste", default="wl-paste", help="path to wl-paste executable")
    parser.add_argument("--wl-copy", default="wl-copy", help="path to wl-copy executable")
    parser.add_argument("--verbose", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--emit-watch-event",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def run_sync(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    left = Session(args.left_name, args.left_display, args.left_runtime_dir)
    right = Session(args.right_name, args.right_display, args.right_runtime_dir)
    synchronizer = ClipboardSynchronizer(
        left=left,
        right=right,
        wl_paste=require_executable(args.wl_paste),
        wl_copy=require_executable(args.wl_copy),
    )
    asyncio.run(synchronizer.run())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.emit_watch_event:
        return emit_watch_event()

    try:
        return run_sync(args)
    except KeyboardInterrupt:
        return 130
    except ClipboardSyncError as error:
        print(f"wayland-clipboard-sync: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

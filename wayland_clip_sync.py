#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import signal
import sys
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

EMPTY_STATES = {"nil", "clear"}
DATA_STATES = {"data", "sensitive"}

DEFAULT_PREFER_TYPES = ",".join(
    [
        "text/plain;charset=utf-8",
        "text/plain",
        "text/html",
        "text/uri-list",
        "image/png",
        "image/jpeg",
        "image/webp",
        "text",
        "image",
        "any",
    ]
)


class SyncError(RuntimeError):
    pass


class CommandError(SyncError):
    pass


class ClipboardTooLarge(SyncError):
    pass


@dataclass(frozen=True)
class Session:
    key: str
    display: str
    runtime_dir: Optional[str]
    seat: Optional[str]


@dataclass(frozen=True)
class Payload:
    state: str
    mime: str
    data: bytes
    digest: str
    offered_types: Tuple[str, ...]


@dataclass
class ExpectedEcho:
    digest: str
    expires_at: float


@dataclass
class WriteWindow:
    start_mono: float
    end_mono: float


def parse_size(value: str) -> int:
    s = value.strip().lower().replace("_", "")
    units = {
        "k": 1024,
        "kb": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
    }
    for suffix, multiplier in sorted(units.items(), key=lambda item: len(item[0]), reverse=True):
        if s.endswith(suffix):
            number = s[: -len(suffix)]
            return int(float(number) * multiplier)
    return int(s)


def fmt_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n} B"


def normalize_state(state: str) -> str:
    if state in EMPTY_STATES:
        return "empty"
    if state in DATA_STATES:
        return "data"
    return state or "data"


def make_digest(state: str, mime: str, data: bytes) -> str:
    h = hashlib.sha256()
    normalized = normalize_state(state)
    h.update(normalized.encode("utf-8", "surrogateescape"))
    h.update(b"\0")
    if normalized == "data":
        h.update(mime.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
        h.update(data)
    return h.hexdigest()


def split_csv(value: str) -> List[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def type_matches(preference: str, offered: str) -> bool:
    p = preference.strip().lower()
    o = offered.strip().lower()
    if p == "any":
        return True
    if p == o:
        return True
    if p == "text":
        return o.startswith("text/") or o in {"utf8_string", "string", "text"}
    if p == "image":
        return o.startswith("image/")
    if p.endswith("/*"):
        return o.startswith(p[:-1])
    return False


def choose_mime(offered_types: Sequence[str], preferences: Sequence[str], fallback_type: str) -> str:
    offered = [t for t in offered_types if t]
    if not offered:
        return fallback_type
    for preference in preferences:
        for offered_type in offered:
            if type_matches(preference, offered_type):
                return offered_type
    return offered[0]


def session_env(session: Session) -> Dict[str, str]:
    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = session.display
    if session.runtime_dir:
        env["XDG_RUNTIME_DIR"] = session.runtime_dir
    elif "XDG_RUNTIME_DIR" not in env:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    return env


def common_wl_args(session: Session, primary: bool) -> List[str]:
    args: List[str] = []
    if primary:
        args.append("--primary")
    if session.seat:
        args.extend(["--seat", session.seat])
    return args


def log(args: argparse.Namespace, message: str, *, force: bool = False) -> None:
    if args.quiet and not force:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", file=sys.stderr, flush=True)


async def run_command(
    cmd: Sequence[str],
    *,
    env: Dict[str, str],
    input_data: Optional[bytes] = None,
    timeout: float,
) -> Tuple[bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(input_data), timeout=timeout)
    except asyncio.TimeoutError as exc:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise CommandError(f"command timed out: {cmd[0]}") from exc

    if proc.returncode != 0:
        stderr = err.decode("utf-8", "replace").strip()
        raise CommandError(f"{cmd[0]} exited with {proc.returncode}: {stderr}")
    return out, err


async def read_stream_limited(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ClipboardTooLarge(f"clipboard data exceeds limit: > {fmt_bytes(max_bytes)}")
        chunks.append(chunk)
    return b"".join(chunks)


async def paste_type(session: Session, mime: str, args: argparse.Namespace) -> bytes:
    cmd = [
        "wl-paste",
        *common_wl_args(session, args.primary),
        "--no-newline",
        "--type",
        mime,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=session_env(session),
    )

    assert proc.stdout is not None
    assert proc.stderr is not None
    stdout_task = asyncio.create_task(read_stream_limited(proc.stdout, args.max_bytes))
    stderr_task = asyncio.create_task(proc.stderr.read())

    try:
        out, err = await asyncio.wait_for(
            asyncio.gather(stdout_task, stderr_task), timeout=args.cmd_timeout
        )
        await proc.wait()
    except (asyncio.TimeoutError, ClipboardTooLarge):
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        raise

    if proc.returncode != 0:
        stderr = err.decode("utf-8", "replace").strip()
        raise CommandError(f"wl-paste exited with {proc.returncode}: {stderr}")
    return out


async def list_types(session: Session, args: argparse.Namespace) -> Tuple[str, ...]:
    cmd = ["wl-paste", *common_wl_args(session, args.primary), "--list-types"]
    out, _ = await run_command(cmd, env=session_env(session), timeout=args.cmd_timeout)
    text = out.decode("utf-8", "replace")
    return tuple(line.strip() for line in text.splitlines() if line.strip())


async def read_payload(session: Session, state: str, args: argparse.Namespace) -> Optional[Payload]:
    state = state or "data"
    normalized = normalize_state(state)

    if normalized == "empty":
        return Payload(
            state=state,
            mime="",
            data=b"",
            digest=make_digest(state, "", b""),
            offered_types=(),
        )

    if state == "sensitive" and not args.include_sensitive:
        log(args, f"{session.key}: sensitive clipboard ignored; use --include-sensitive to sync it")
        return None

    try:
        offered = await list_types(session, args)
    except SyncError as exc:
        log(args, f"{session.key}: failed to list MIME types: {exc}")
        return None

    mime = choose_mime(offered, split_csv(args.prefer_type), args.fallback_type)

    try:
        data = await paste_type(session, mime, args)
    except ClipboardTooLarge as exc:
        log(args, f"{session.key}: skipped too-large clipboard ({exc})")
        return None
    except asyncio.TimeoutError:
        log(args, f"{session.key}: wl-paste timed out")
        return None
    except SyncError as exc:
        log(args, f"{session.key}: failed to read clipboard: {exc}")
        return None

    return Payload(
        state=state,
        mime=mime,
        data=data,
        digest=make_digest(state, mime, data),
        offered_types=offered,
    )


async def write_payload(session: Session, payload: Payload, args: argparse.Namespace) -> None:
    cmd = ["wl-copy", *common_wl_args(session, args.primary)]
    input_data: Optional[bytes] = None

    if normalize_state(payload.state) == "empty":
        cmd.append("--clear")
    else:
        if payload.state == "sensitive":
            cmd.append("--sensitive")
        cmd.extend(["--type", payload.mime or args.fallback_type])
        input_data = payload.data

    await run_command(
        cmd,
        env=session_env(session),
        input_data=input_data,
        timeout=args.copy_timeout,
    )


def describe_payload(payload: Payload) -> str:
    if normalize_state(payload.state) == "empty":
        return "empty clipboard"
    sensitive = " sensitive" if payload.state == "sensitive" else ""
    return f"{payload.mime or 'unknown'} / {fmt_bytes(len(payload.data))}{sensitive}"


class ClipboardSyncer:
    def __init__(self, sessions: Dict[str, Session], args: argparse.Namespace) -> None:
        self.sessions = sessions
        self.args = args
        self.last_digest: Dict[str, Optional[str]] = {"a": None, "b": None}
        self.expected_echo: Dict[str, Optional[ExpectedEcho]] = {"a": None, "b": None}
        self.write_windows: Dict[str, List[WriteWindow]] = {"a": [], "b": []}
        self.target_locks: Dict[str, asyncio.Lock] = {"a": asyncio.Lock(), "b": asyncio.Lock()}

    @staticmethod
    def other(side: str) -> str:
        return "b" if side == "a" else "a"

    def cleanup_suppression(self) -> None:
        now = time.monotonic()
        for side, expected in list(self.expected_echo.items()):
            if expected is not None and expected.expires_at < now:
                self.expected_echo[side] = None
        for side, windows in self.write_windows.items():
            self.write_windows[side] = [
                w for w in windows if now - w.end_mono <= max(1.0, self.args.suppress_ttl)
            ][-20:]

    def event_was_during_write(self, side: str, event_mono: Optional[float]) -> bool:
        if event_mono is None:
            return False
        for window in self.write_windows.get(side, []):
            if window.start_mono <= event_mono <= window.end_mono:
                return True
        return False

    async def handle_event(self, item: Dict[str, object]) -> None:
        self.cleanup_suppression()

        side_obj = item.get("side")
        if side_obj not in {"a", "b"}:
            log(self.args, f"bad watcher event ignored: {item}")
            return
        src = str(side_obj)
        dst = self.other(src)
        state = str(item.get("state") or "data")
        event_mono_obj = item.get("mono")
        event_mono = event_mono_obj if isinstance(event_mono_obj, (int, float)) else None

        # This implements the requested rule: if B fires while A->B is still
        # being written, ignore B's event rather than treating it as a new source.
        if self.event_was_during_write(src, event_mono):
            log(self.args, f"{src}: ignored event triggered during write to {src}")
            return

        payload = await read_payload(self.sessions[src], state, self.args)
        if payload is None:
            return

        expected = self.expected_echo.get(src)
        now = time.monotonic()
        if expected is not None and expected.digest == payload.digest and expected.expires_at >= now:
            self.expected_echo[src] = None
            self.last_digest[src] = payload.digest
            log(self.args, f"{src}: ignored expected echo")
            return

        self.last_digest[src] = payload.digest

        if self.last_digest.get(dst) == payload.digest:
            log(self.args, f"{src}->{dst}: skipped; destination already has same payload")
            return

        async with self.target_locks[dst]:
            start_mono = time.monotonic()
            self.expected_echo[dst] = ExpectedEcho(
                digest=payload.digest,
                expires_at=start_mono + self.args.suppress_ttl,
            )
            try:
                await write_payload(self.sessions[dst], payload, self.args)
            except asyncio.TimeoutError:
                self.expected_echo[dst] = None
                log(self.args, f"{src}->{dst}: wl-copy timed out")
                return
            except SyncError as exc:
                self.expected_echo[dst] = None
                log(self.args, f"{src}->{dst}: failed to write clipboard: {exc}")
                return
            finally:
                end_mono = time.monotonic()
                self.write_windows[dst].append(WriteWindow(start_mono=start_mono, end_mono=end_mono))

            self.last_digest[dst] = payload.digest
            log(self.args, f"{src}->{dst}: synced {describe_payload(payload)}")

    async def event_loop(self, queue: "asyncio.Queue[Dict[str, object]]") -> None:
        while True:
            item = await queue.get()
            kind = item.get("kind")
            if kind == "event":
                await self.handle_event(item)
            elif kind == "watcher_exit":
                side = item.get("side")
                code = item.get("code")
                raise SyncError(f"watcher {side} exited with status {code}")
            else:
                log(self.args, f"unknown queue item ignored: {item}")


def emit_helper_main(args: argparse.Namespace) -> int:
    # wl-paste --watch gives the selected clipboard data to this helper on stdin.
    # Drain it so wl-paste can complete, but do not store it here; the parent
    # process reads the clipboard explicitly and can choose/preserve the MIME type.
    while True:
        chunk = sys.stdin.buffer.read(1024 * 1024)
        if not chunk:
            break

    state = os.environ.get("CLIPBOARD_STATE", "data")
    event = {
        "kind": "event",
        "side": args.emit,
        "state": state,
        "mono": time.monotonic(),
    }
    print(json.dumps(event, separators=(",", ":")), flush=True)
    return 0


def watcher_cmd(session: Session, args: argparse.Namespace) -> List[str]:
    script = os.path.realpath(__file__)
    python = sys.executable or "python3"
    cmd = ["wl-paste", *common_wl_args(session, args.primary)]
    if args.watch_type != "auto":
        cmd.extend(["--type", args.watch_type])
    cmd.extend(["--watch", python, script, "--emit", session.key])
    return cmd


async def read_watcher_stdout(
    session: Session,
    proc: asyncio.subprocess.Process,
    queue: "asyncio.Queue[Dict[str, object]]",
    args: argparse.Namespace,
) -> None:
    assert proc.stdout is not None
    while True:
        line = await proc.stdout.readline()
        if not line:
            code = await proc.wait()
            await queue.put({"kind": "watcher_exit", "side": session.key, "code": code})
            return
        try:
            item = json.loads(line.decode("utf-8"))
        except Exception:
            log(args, f"{session.key}: non-json watcher output ignored: {line!r}")
            continue
        await queue.put(item)


async def read_watcher_stderr(
    session: Session,
    proc: asyncio.subprocess.Process,
    args: argparse.Namespace,
) -> None:
    assert proc.stderr is not None
    while True:
        line = await proc.stderr.readline()
        if not line:
            return
        text = line.decode("utf-8", "replace").rstrip()
        if text:
            log(args, f"{session.key}/wl-paste: {text}")


async def start_watcher(
    session: Session,
    queue: "asyncio.Queue[Dict[str, object]]",
    args: argparse.Namespace,
) -> Tuple[asyncio.subprocess.Process, List[asyncio.Task[None]]]:
    cmd = watcher_cmd(session, args)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=session_env(session),
    )
    tasks = [
        asyncio.create_task(read_watcher_stdout(session, proc, queue, args)),
        asyncio.create_task(read_watcher_stderr(session, proc, args)),
    ]
    log(args, f"{session.key}: watching WAYLAND_DISPLAY={session.display}")
    return proc, tasks


async def terminate_processes(processes: Iterable[asyncio.subprocess.Process]) -> None:
    live = [p for p in processes if p.returncode is None]
    for proc in live:
        proc.terminate()
    if live:
        try:
            await asyncio.wait_for(asyncio.gather(*(p.wait() for p in live)), timeout=2.0)
        except asyncio.TimeoutError:
            for proc in live:
                if proc.returncode is None:
                    proc.kill()
            await asyncio.gather(*(p.wait() for p in live), return_exceptions=True)


def validate_tools() -> None:
    missing = [tool for tool in ("wl-copy", "wl-paste") if shutil.which(tool) is None]
    if missing:
        raise SystemExit(f"missing command(s): {', '.join(missing)}. Install wl-clipboard first.")


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Bidirectional clipboard sync between two Wayland sessions using wl-clipboard.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--a", "--a-display", dest="a_display", help="WAYLAND_DISPLAY for session A, e.g. wayland-0")
    p.add_argument("--b", "--b-display", dest="b_display", help="WAYLAND_DISPLAY for session B, e.g. wayland-1")
    p.add_argument("--a-runtime-dir", help="XDG_RUNTIME_DIR for session A")
    p.add_argument("--b-runtime-dir", help="XDG_RUNTIME_DIR for session B")
    p.add_argument("--seat", help="Wayland seat name used for both sessions")
    p.add_argument("--a-seat", help="Wayland seat name for session A; overrides --seat")
    p.add_argument("--b-seat", help="Wayland seat name for session B; overrides --seat")
    p.add_argument("--primary", action="store_true", help="sync primary selection instead of regular clipboard")
    p.add_argument(
        "--watch-type",
        default="auto",
        help='MIME/generic type passed to wl-paste --watch; use "text" for text-only, "auto" to omit --type',
    )
    p.add_argument(
        "--prefer-type",
        default=DEFAULT_PREFER_TYPES,
        help="comma-separated MIME preferences; supports text, image, type/*, any",
    )
    p.add_argument("--fallback-type", default="text/plain;charset=utf-8", help="MIME type when list-types is empty")
    p.add_argument("--max-bytes", type=parse_size, default=parse_size("50M"), help="maximum payload size to sync")
    p.add_argument("--cmd-timeout", type=float, default=5.0, help="timeout for wl-paste operations in seconds")
    p.add_argument("--copy-timeout", type=float, default=5.0, help="timeout for wl-copy operations in seconds")
    p.add_argument("--suppress-ttl", type=float, default=10.0, help="seconds to suppress expected echo events")
    p.add_argument("--include-sensitive", action="store_true", help="also sync CLIPBOARD_STATE=sensitive payloads")
    p.add_argument("--quiet", action="store_true", help="suppress normal log output")

    # Internal mode used by wl-paste --watch. Intentionally hidden.
    p.add_argument("--emit", choices=["a", "b"], help=argparse.SUPPRESS)
    return p


async def async_main(args: argparse.Namespace) -> int:
    validate_tools()

    if not args.a_display or not args.b_display:
        raise SystemExit("--a and --b are required, e.g. --a wayland-0 --b wayland-1")

    sessions = {
        "a": Session(
            key="a",
            display=args.a_display,
            runtime_dir=args.a_runtime_dir,
            seat=args.a_seat or args.seat,
        ),
        "b": Session(
            key="b",
            display=args.b_display,
            runtime_dir=args.b_runtime_dir,
            seat=args.b_seat or args.seat,
        ),
    }

    queue: asyncio.Queue[Dict[str, object]] = asyncio.Queue()
    processes: List[asyncio.subprocess.Process] = []
    tasks: List[asyncio.Task[None]] = []

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        for session in sessions.values():
            proc, proc_tasks = await start_watcher(session, queue, args)
            processes.append(proc)
            tasks.extend(proc_tasks)

        syncer = ClipboardSyncer(sessions, args)
        consumer = asyncio.create_task(syncer.event_loop(queue))
        stopper = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {consumer, stopper}, return_when=asyncio.FIRST_COMPLETED
        )

        if consumer in done:
            consumer.result()
        for task in pending:
            task.cancel()
        return 0
    finally:
        await terminate_processes(processes)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)

    if args.emit:
        return emit_helper_main(args)

    try:
        return asyncio.run(async_main(args))
    except KeyboardInterrupt:
        return 130
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

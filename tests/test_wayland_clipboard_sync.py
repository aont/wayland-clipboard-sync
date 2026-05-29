import asyncio
import base64
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import wayland_clipboard_sync as sync


class SessionTests(unittest.TestCase):
    def test_environment_overrides_wayland_variables(self):
        session = sync.Session(
            name="test", wayland_display="wayland-9", xdg_runtime_dir="/run/user/1234"
        )

        env = session.environment()

        self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-9")
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1234")


class CommandTests(unittest.TestCase):
    def test_watcher_command_uses_wl_paste_watch_and_plain_text(self):
        command = sync.watcher_command("/usr/bin/wl-paste")

        self.assertEqual(command[0:4], ["/usr/bin/wl-paste", "--type", "text/plain", "--watch"])
        self.assertIn("--emit-watch-event", command)

    def test_copy_command_uses_plain_text(self):
        self.assertEqual(sync.copy_command("/usr/bin/wl-copy"), ["/usr/bin/wl-copy", "--type", "text/plain"])


class EmitWatchEventTests(unittest.TestCase):
    def test_emit_watch_event_writes_base64_json_line(self):
        stdin = mock.Mock()
        stdin.buffer = BytesIO("hello ☃".encode())
        stdout = StringIO()

        with mock.patch.object(sync.sys, "stdin", stdin), redirect_stdout(stdout):
            result = sync.emit_watch_event()

        self.assertEqual(result, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(base64.b64decode(payload["data_b64"]), "hello ☃".encode())


class LoopPreventionTests(unittest.IsolatedAsyncioTestCase):
    async def test_peer_events_are_ignored_while_peer_write_is_in_progress(self):
        synchronizer = sync.ClipboardSynchronizer(
            left=sync.Session("left"),
            right=sync.Session("right"),
            wl_paste="wl-paste",
            wl_copy="wl-copy",
        )
        started = asyncio.Event()
        finish = asyncio.Event()
        writes = []

        async def fake_write(side, data):
            writes.append((side, data, dict(synchronizer.ignore_events)))
            started.set()
            await finish.wait()

        with mock.patch.object(synchronizer, "_write_clipboard", side_effect=fake_write):
            left_task = asyncio.create_task(synchronizer._handle_event("left", b"from-left"))
            await started.wait()

            await synchronizer._handle_event("right", b"echo-from-right")
            finish.set()
            await left_task

        self.assertEqual(writes, [("right", b"from-left", {"left": False, "right": True})])
        self.assertFalse(synchronizer.ignore_events["right"])


if __name__ == "__main__":
    unittest.main()

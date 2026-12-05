import asyncio
import base64
import json
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from wavecymatix.core.plugins.MacOSMedia import MacOSMedia


class MacOSMediaTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.ui = Mock()
        self.plugin = MacOSMedia(SimpleNamespace(macos_media={}), self.ui)

    def test_stream_diffs_update_metadata_and_delayed_artwork(self):
        self.plugin._update_metadata({
            "type": "data", "diff": False,
            "payload": {"title": "Track", "artist": "Artist", "playing": True},
        })
        self.assertTrue(self.plugin.handler_active)
        self.assertTrue(self.plugin.is_playing())
        self.ui.set_track_info.assert_called_once_with(
            title="Track", artist="Artist", album="", album_art=None
        )

        data = BytesIO()
        Image.new("RGB", (1, 1), "red").save(data, format="PNG")
        artwork = base64.b64encode(data.getvalue()).decode()
        self.plugin._update_metadata({
            "type": "data", "diff": True,
            "payload": {"artworkData": artwork, "artist": None, "playing": False},
        })
        self.assertFalse(self.plugin.is_playing())
        self.assertEqual(self.ui.set_track_info.call_args.kwargs["artist"], "")
        self.assertEqual(self.ui.set_track_info.call_args.kwargs["album_art"].mode, "RGBA")
        self.plugin._update_metadata({"type": "data", "diff": False, "payload": {}})
        self.assertFalse(self.plugin.handler_active)
        self.ui.clear_track_info.assert_called_once()

    def test_does_not_clear_track_owned_by_another_source(self):
        self.plugin._update_metadata({"type": "data", "diff": False, "payload": {}})
        self.ui.clear_track_info.assert_not_called()

    async def test_supported_commands_and_unsupported_player_command(self):
        self.plugin.handler_active = True
        self.plugin._metadata = {"supportedCommands": [
            {"id": 0, "enabled": True}, {"id": 1, "enabled": False}
        ]}
        self.plugin._adapter_command = Mock(return_value=("adapter", "send", "0"))
        process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), returncode=0)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as spawn:
            await self.plugin._invoke("play")
            await self.plugin._invoke("pause")
            await self.plugin._invoke("next")
        self.plugin._adapter_command.assert_called_once_with("send", "0")
        spawn.assert_awaited_once()

    async def test_missing_command_list_is_delegated_to_adapter(self):
        self.plugin.handler_active = True
        self.plugin._adapter_command = Mock(return_value=("adapter", "send", "5"))
        process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), returncode=0)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as spawn:
            await self.plugin._invoke("previous")
        self.plugin._adapter_command.assert_called_once_with("send", "5")
        spawn.assert_awaited_once()

    async def test_adapter_command_failure_is_logged(self):
        self.plugin.handler_active = True
        self.plugin._adapter_command = Mock(return_value=("adapter", "send", "4"))
        process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"not supported")), returncode=1)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="WARNING") as logs:
                await self.plugin._invoke("next")
        self.assertIn("not supported", logs.output[0])

    async def test_stream_process_is_terminated_and_state_cleared_on_cancel(self):
        event = json.dumps({
            "type": "data", "diff": False,
            "payload": {"title": "Track", "playing": True},
        })
        script = f"import time; print({event!r}, flush=True); time.sleep(60)"
        self.plugin._adapter_command = Mock(return_value=(sys.executable, "-u", "-c", script))
        self.plugin._running = True
        task = asyncio.create_task(self.plugin.run())
        for _ in range(100):
            if self.plugin.handler_active:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(self.plugin.handler_active)
        process = self.plugin._process
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNotNone(process.returncode)
        self.assertFalse(self.plugin.handler_active)
        self.ui.clear_track_info.assert_called_once()

    async def test_missing_adapter_configuration_is_logged(self):
        with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="ERROR"):
            await self.plugin.run()
        self.assertFalse(self.plugin.handler_active)

    async def test_clean_unexpected_exit_reports_stream_and_get_diagnostics(self):
        image = BytesIO()
        Image.new("RGB", (1, 1), "red").save(image, format="PNG")
        artwork = base64.b64encode(image.getvalue()).decode()
        events = [
            {"type": "data", "diff": False, "payload": {}},
            {"type": "data", "diff": False, "payload": {
                "bundleIdentifier": "example.player", "title": "Private title",
                "playing": True, "artworkData": artwork,
            }},
        ]
        stream_script = "; ".join(f"print({json.dumps(event)!r})" for event in events)
        get_script = f"print({json.dumps({'bundleIdentifier': 'example.player', 'title': 'Private title', 'playing': True})!r})"
        self.plugin._adapter_command = Mock(
            side_effect=lambda command, *args: (
                sys.executable, "-u", "-c", stream_script if command == "stream" else get_script
            )
        )
        self.plugin._running = True
        with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
            await self.plugin.run()
        text = "\n".join(logs.output)
        self.assertIn("stream started", text)
        self.assertIn("code 0", text)
        self.assertIn("data_events=2", text)
        self.assertIn("example.player", text)
        self.assertIn("get diagnostic", text)
        self.assertNotIn("Private title", text)
        self.assertNotIn(artwork, text)
        self.plugin._adapter_command.assert_any_call("get", "--allow-missing-title", "--no-artwork")

    async def test_nonzero_stream_exit_does_not_restart_adapter(self):
        self.plugin._adapter_command = Mock(
            return_value=(sys.executable, "-u", "-c", "import sys; print('adapter error', file=sys.stderr); sys.exit(3)")
        )
        self.plugin._running = True
        with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
            await self.plugin.run()
        text = "\n".join(logs.output)
        self.assertIn("adapter error", text)
        self.assertIn("code 3", text)
        self.assertIn("data_events=0", text)
        self.plugin._adapter_command.assert_called_once_with("stream", "--allow-missing-title")

    async def test_unexpected_help_output_has_bounded_diagnostic(self):
        self.plugin._adapter_command = Mock(side_effect=lambda command, *args: (
            sys.executable, "-u", "-c",
            "print('Usage: adapter framework command')" if command == "stream" else "print('null')",
        ))
        self.plugin._running = True
        with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
            await self.plugin.run()
        text = "\n".join(logs.output)
        self.assertIn("Usage: adapter framework command", text)
        self.assertIn("invalid_lines=1", text)
        self.assertIn("get diagnostic: no now playing session", text)

    async def test_silent_stream_reports_missing_initial_event_once(self):
        self.plugin._adapter_command = Mock(side_effect=lambda command, *args: (
            sys.executable, "-u", "-c",
            "import time; time.sleep(0.2)" if command == "stream" else "print('null')",
        ))
        self.plugin._running = True
        with patch("wavecymatix.core.plugins.MacOSMedia.INITIAL_EVENT_TIMEOUT", 0.02):
            with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
                await self.plugin.run()
        self.assertEqual(sum("has not received a valid data event" in line for line in logs.output), 1)

    async def test_get_diagnostic_timeout_terminates_process(self):
        self.plugin._adapter_command = Mock(
            return_value=(sys.executable, "-u", "-c", "import time; time.sleep(60)")
        )
        spawn = asyncio.create_subprocess_exec
        processes = []

        async def capture_process(*args, **kwargs):
            process = await spawn(*args, **kwargs)
            processes.append(process)
            return process

        with patch("wavecymatix.core.plugins.MacOSMedia.GET_DIAGNOSTIC_TIMEOUT", 0.05):
            with patch("asyncio.create_subprocess_exec", side_effect=capture_process):
                with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
                    await self.plugin._diagnose_get()
        self.assertIn("get diagnostic timed out", "\n".join(logs.output))
        self.assertIsNotNone(processes[0].returncode)

    def test_timing_only_diffs_do_not_repeat_state_logs(self):
        initial = {
            "type": "data", "diff": False,
            "payload": {"bundleIdentifier": "example.player", "title": "Track", "playing": True},
        }
        with self.assertLogs("wavecymatix.core.plugins.MacOSMedia", level="INFO") as logs:
            self.plugin._update_metadata(initial)
            for position in range(10):
                self.plugin._update_metadata({
                    "type": "data", "diff": True, "payload": {"elapsedTime": position}
                })
        self.assertEqual(sum("mediaremote-adapter state:" in line for line in logs.output), 1)

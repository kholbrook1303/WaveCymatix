import asyncio
import base64
import binascii
import json
import logging
import platform
import re
import time
from io import BytesIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from wavecymatix.lib.abstracts import AsyncService

log = logging.getLogger(__name__)
INITIAL_EVENT_TIMEOUT = 5.0
GET_DIAGNOSTIC_TIMEOUT = 5.0


class MacOSMedia(AsyncService):
    """System media integration through the mediaremote-adapter CLI."""

    SUPPORTED_PLATFORMS = {"darwin"}
    COMMANDS = {"play": 0, "pause": 1, "next": 4, "previous": 5}

    def __init__(self, config, now_playing):
        super().__init__()
        self.config = config
        self.now_playing = now_playing
        self.handler_active = False
        self.handler_playlist = False
        self._playing = False
        self._metadata = {}
        self._last_signature = None
        self._owns_track_info = False
        self._process = None
        self._commands = set()
        self._last_diagnostic_state = None

    def _adapter_command(self, *args):
        settings = getattr(self.config, "macos_media", {})
        script = settings.get("adapter_script", "")
        framework = settings.get("adapter_framework", "")
        if not script or not framework:
            log.error("macOS media requires macos_media.adapter_script and adapter_framework")
            return None
        script = Path(script).expanduser().resolve()
        framework = Path(framework).expanduser().resolve()
        if not script.is_file() or not (framework / "MediaRemoteAdapter").is_file():
            log.error("macOS media adapter script or framework not found: %s, %s", script, framework)
            return None
        return ("/usr/bin/perl", str(script), str(framework), *args)

    def _clear_state(self):
        self.handler_active = False
        self._playing = False
        self._metadata = {}
        self._last_signature = None
        self._last_diagnostic_state = None
        if self._owns_track_info:
            self.now_playing.clear_track_info()
            self._owns_track_info = False

    def _update_metadata(self, event):
        if not isinstance(event, dict) or event.get("type") != "data":
            return False
        payload = event.get("payload")
        diff = event.get("diff")
        if not isinstance(payload, dict) or not isinstance(diff, bool):
            return False
        if not diff:
            self._metadata = payload.copy()
        else:
            for key, value in payload.items():
                if value is None:
                    self._metadata.pop(key, None)
                else:
                    self._metadata[key] = value

        self.handler_active = bool(self._metadata)
        self._playing = self._metadata.get("playing") is True
        title = self._metadata.get("title") or ""
        artist = self._metadata.get("artist") or ""
        album = self._metadata.get("album") or ""
        artwork = self._metadata.get("artworkData")
        diagnostic_state = self._metadata_summary(self._metadata)
        if diagnostic_state != self._last_diagnostic_state:
            log.info("mediaremote-adapter state: %s", diagnostic_state)
            self._last_diagnostic_state = diagnostic_state
        if not (title or artist or album):
            if self._owns_track_info:
                self.now_playing.clear_track_info()
                self._owns_track_info = False
            self._last_signature = None
            return True
        signature = (self._metadata.get("bundleIdentifier"), title, artist, album, artwork)
        if signature == self._last_signature:
            return True
        image = None
        if artwork:
            try:
                with Image.open(BytesIO(base64.b64decode(artwork, validate=True))) as source:
                    image = source.convert("RGBA")
            except (ValueError, TypeError, binascii.Error, OSError, UnidentifiedImageError):
                log.warning("Failed to decode macOS media artwork", exc_info=True)
        self.now_playing.set_track_info(title=title, artist=artist, album=album, album_art=image)
        self.now_playing.display_track_info()
        self._owns_track_info = True
        self._last_signature = signature
        return True

    @staticmethod
    def _metadata_summary(metadata):
        bundle = metadata.get("bundleIdentifier")
        if not isinstance(bundle, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,200}", bundle):
            bundle = "unknown"
        commands = metadata.get("supportedCommands")
        command_count = len(commands) if isinstance(commands, list) else "unavailable"
        playing = metadata.get("playing")
        if not isinstance(playing, bool):
            playing = "unknown"
        return (
            f"active={bool(metadata)} bundle={bundle} playing={playing} "
            f"title={bool(metadata.get('title'))} artist={bool(metadata.get('artist'))} "
            f"album={bool(metadata.get('album'))} artwork={bool(metadata.get('artworkData'))} "
            f"supported_commands={command_count}"
        )

    async def _log_stderr(self, stream):
        count = 0
        async for line in stream:
            count += 1
            log.warning("mediaremote-adapter: %s", line.decode(errors="replace").rstrip())
        return count

    async def _report_initial_timeout(self, first_event):
        try:
            await asyncio.wait_for(first_event.wait(), timeout=INITIAL_EVENT_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning(
                "mediaremote-adapter stream has not received a valid data event after %.1f seconds",
                INITIAL_EVENT_TIMEOUT,
            )

    async def _diagnose_get(self):
        command = self._adapter_command("get", "--allow-missing-title", "--no-artwork")
        if command is None:
            return
        log.info("Running mediaremote-adapter get diagnostic without artwork")
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=GET_DIAGNOSTIC_TIMEOUT)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                raise
        except asyncio.TimeoutError:
            log.warning("mediaremote-adapter get diagnostic timed out after %.1f seconds", GET_DIAGNOSTIC_TIMEOUT)
            return
        except OSError:
            log.exception("Failed to start mediaremote-adapter get diagnostic")
            return
        if stderr:
            log.warning("mediaremote-adapter get diagnostic stderr: %s", stderr[:1024].decode(errors="replace").strip())
        if process.returncode != 0:
            log.warning("mediaremote-adapter get diagnostic exited with code %s", process.returncode)
            return
        try:
            data = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            log.warning("mediaremote-adapter get diagnostic returned invalid JSON (%s bytes)", len(stdout))
            return
        if data is None:
            log.info("mediaremote-adapter get diagnostic: no now playing session")
        elif isinstance(data, dict):
            log.info("mediaremote-adapter get diagnostic: %s", self._metadata_summary(data))
        else:
            log.warning("mediaremote-adapter get diagnostic returned unexpected JSON type: %s", type(data).__name__)

    async def run(self):
        command = self._adapter_command("stream", "--allow-missing-title")
        if command is None:
            return
        log.info(
            "Starting mediaremote-adapter stream: executable=%s script=%s framework=%s "
            "option=allow-missing-title macOS=%s architecture=%s",
            command[0], command[1], command[2], platform.mac_ver()[0] or "unknown", platform.machine(),
        )
        started = time.monotonic()
        try:
            self._process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )
        except OSError:
            log.exception("Failed to start mediaremote-adapter")
            return

        log.info("mediaremote-adapter stream started: pid=%s", self._process.pid)
        data_events = 0
        invalid_lines = 0
        first_event = asyncio.Event()
        timeout_task = asyncio.create_task(self._report_initial_timeout(first_event))
        stderr_task = asyncio.create_task(self._log_stderr(self._process.stderr))
        try:
            async for line in self._process.stdout:
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    invalid_lines += 1
                    if invalid_lines == 1:
                        if line.startswith(b"Usage:"):
                            log.warning("mediaremote-adapter emitted usage text: %s", line[:160].decode(errors="replace").strip())
                        else:
                            log.warning("Invalid JSON from mediaremote-adapter (%s bytes); content omitted", len(line))
                    continue
                if self._update_metadata(event):
                    data_events += 1
                    if data_events == 1:
                        first_event.set()
                        log.info("mediaremote-adapter received first data event: diff=%s", event["diff"])
                else:
                    invalid_lines += 1
                    if invalid_lines == 1:
                        log.warning("Invalid mediaremote-adapter stream event: type=%s", type(event).__name__)
            timeout_task.cancel()
            code = await self._process.wait()
            stderr_lines = await stderr_task
            if self._running:
                log.error(
                    "mediaremote-adapter stream exited unexpectedly (code %s): pid=%s elapsed=%.1fs data_events=%s invalid_lines=%s stderr_lines=%s",
                    code, self._process.pid, time.monotonic() - started, data_events, invalid_lines, stderr_lines,
                )
                self._clear_state()
                if code == 0:
                    await self._diagnose_get()
        except (OSError, ValueError):
            log.exception(
                "mediaremote-adapter stream processing failed: pid=%s elapsed=%.1fs data_events=%s invalid_lines=%s",
                self._process.pid, time.monotonic() - started, data_events, invalid_lines,
            )
            raise
        finally:
            timeout_task.cancel()
            try:
                await timeout_task
            except asyncio.CancelledError:
                pass
            if self._process.returncode is None:
                try:
                    self._process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=3)
                except asyncio.TimeoutError:
                    log.warning("mediaremote-adapter did not terminate; killing it")
                    self._process.kill()
                    await self._process.wait()
            await stderr_task
            self._process = None
            self._clear_state()

    async def _invoke(self, name):
        if not self.handler_active:
            log.info("Cannot %s: no active macOS media session", name)
            return
        command_id = self.COMMANDS[name]
        supported = self._metadata.get("supportedCommands")
        if isinstance(supported, list):
            matching = [item for item in supported if isinstance(item, dict) and item.get("id") == command_id]
            if not matching or matching[0].get("enabled") is False:
                log.info("macOS media player does not support %s", name)
                return
        command = self._adapter_command("send", str(command_id))
        if command is None:
            return
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                raise
            if process.returncode:
                log.warning("macOS media %s failed: %s", name, stderr.decode(errors="replace").strip())
            elif stderr:
                log.warning("mediaremote-adapter: %s", stderr.decode(errors="replace").strip())
        except asyncio.TimeoutError:
            log.warning("macOS media %s timed out", name)
        except OSError:
            log.exception("Failed to invoke macOS media %s", name)

    def _schedule(self, name):
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(self._start_command, name)
        else:
            log.info("Cannot %s: macOS media plugin is not running", name)

    def _start_command(self, name):
        if self._running:
            task = asyncio.create_task(self._invoke(name))
            self._commands.add(task)
            task.add_done_callback(self._command_finished)

    def _command_finished(self, task):
        self._commands.discard(task)
        if not task.cancelled() and task.exception() is not None:
            error = task.exception()
            log.error("macOS media command failed", exc_info=(type(error), error, error.__traceback__))

    def is_playing(self):
        return self._playing

    def play(self):
        self._schedule("play")

    def pause(self):
        self._schedule("pause")

    def next(self):
        self._schedule("next")

    def previous(self):
        self._schedule("previous")

    def stop(self):
        super().stop()

    async def close(self):
        tasks = tuple(self._commands)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._clear_state()

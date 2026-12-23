"""Tests for the daemon, using a fake mic, transcriber and keyhook.exe.

Run with: venv/bin/python -m unittest discover tests
"""
import base64
import gc
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
import weakref
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hook
import wispr
from transcriber import Transcriber

logging.disable(logging.CRITICAL)


def wait_for(condition):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class FakeStream:
    """A mic that delivers one second of sound as soon as it starts."""
    open_mics = 0
    failures = 0  # how many of the next starts should fail

    def __init__(self, callback, **kwargs):
        self.callback = callback
        self.started = False

    def start(self):
        if FakeStream.failures:
            FakeStream.failures -= 1
            raise wispr.sd.PortAudioError("audio server went away")
        self.started = True
        FakeStream.open_mics += 1
        self.callback(np.full((16000, 1), 0.1, dtype="float32"), 16000, None, None)

    def stop(self):
        pass

    def close(self):
        if self.started:
            self.started = False
            FakeStream.open_mics -= 1


class FakeHook:
    """Stands in for keyhook.exe: connects back, answers PING, records commands."""

    def __init__(self, port, token, answer_pings=True):
        self.commands = []
        self.closed = False
        self.answer_pings = answer_pings
        self.sock = socket.create_connection(("127.0.0.1", port))
        self.send(f"HOOK_READY {token}")
        threading.Thread(target=self._read, daemon=True).start()

    def send(self, line):
        self.sock.sendall(line.encode() + b"\r\n")  # .NET on Windows ends lines with \r\n

    def _read(self):
        try:
            for line in self.sock.makefile("r"):
                name, _, text = line.strip().partition(" ")
                if name == "PING":
                    if self.answer_pings:
                        self.send("PONG")
                else:
                    self.commands.append(
                        (name, base64.b64decode(text).decode()) if text else name)
        except OSError:
            pass
        self.closed = True

    def drop(self):
        self.sock.shutdown(socket.SHUT_RDWR)

    def close(self):
        try:
            self.drop()
        except OSError:
            pass  # already disconnected
        self.sock.close()

    def pasted(self):
        return [c[1] for c in self.commands if c[0] == "PASTE"]


class DaemonTest(unittest.TestCase):
    def setUp(self):
        FakeStream.open_mics = FakeStream.failures = 0
        self.hooks = []
        self.answer_pings = True
        self.before_hook = lambda port: None
        self.ready = Path(self.enterContext(TemporaryDirectory())) / "ready"

        def launch(*args, **kwargs):
            port, token = re.search(r" (\d+) \d+ (\w+)'$", args[-1]).groups()

            def connect():
                self.before_hook(int(port))
                self.hooks.append(FakeHook(int(port), token, self.answer_pings))
            threading.Thread(target=connect, daemon=True).start()
            return ""

        for target, name, value in [
            (hook, "run_windows", launch),
            (hook, "_install_exe", lambda: "C:\\keyhook.exe"),
            (hook, "LINK_TIMEOUT", 1),
            (wispr, "PING_INTERVAL", 0.2),
            (wispr, "READY_FILE", self.ready),
            (wispr.sd, "InputStream", FakeStream),
            (wispr.sd, "_terminate", mock.Mock()),
            (wispr.sd, "_initialize", mock.Mock()),
        ]:
            self.enterContext(mock.patch.object(target, name, value))

    def start(self):
        self.daemon = wispr.WisprDaemon()
        self.daemon.transcriber = mock.Mock()
        self.daemon.transcriber.transcribe.return_value = "Hello."
        for target in (self.daemon._transcribe_finished, self.daemon._heartbeat):
            threading.Thread(target=target, daemon=True).start()
        self.runner = threading.Thread(target=self.daemon._run_hook, daemon=True)
        self.runner.start()
        self.addCleanup(self.stop)
        self.assertTrue(wait_for(lambda: self.ready.exists() and self.hooks),
                        "hook never became ready")
        return self.hooks[-1]

    def stop(self):
        """Stop relaunching. Runs before the patches are undone, because after that a
        leftover daemon would launch the real keyhook.exe."""
        self.daemon.hook.connect = mock.Mock(side_effect=SystemExit)
        for fake in self.hooks:
            fake.close()
        self.runner.join(10)
        self.assertFalse(self.runner.is_alive(), "daemon is still running")

    def assert_soon(self, condition, message=None):
        self.assertTrue(wait_for(condition), message)

    def test_dictation(self):
        fake = self.start()
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: "RECORD_START" in fake.commands)
        self.assertEqual(FakeStream.open_mics, 1)
        fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == ["Hello."])
        self.assertIn("RECORD_STOP", fake.commands)
        self.assertEqual(FakeStream.open_mics, 0)

    def test_text_survives_the_trip(self):
        fake = self.start()
        text = "Café costs £5.\nNew line, “quotes” and 🎤."
        self.daemon.transcriber.transcribe.return_value = text
        fake.send("KEY_DOWN")
        fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == [text])

    def test_can_record_while_still_transcribing(self):
        fake = self.start()
        release = threading.Event()
        results = iter(["First.", "Second."])

        def slow(audio):
            release.wait(5)
            return next(results)
        self.daemon.transcriber.transcribe.side_effect = slow
        for _ in range(2):
            fake.send("KEY_DOWN")
            fake.send("KEY_UP")
        self.assert_soon(lambda: fake.commands.count("RECORD_STOP") == 2)
        release.set()
        self.assert_soon(lambda: fake.pasted() == ["First.", "Second."])

    def test_failed_transcription_is_shown_and_next_one_works(self):
        fake = self.start()
        self.daemon.transcriber.transcribe.side_effect = [ConnectionError("offline"), "Back."]
        for _ in range(2):
            fake.send("KEY_DOWN")
            fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == ["Back."])
        self.assertIn(("NOTIFY", "Transcription failed (ConnectionError)"), fake.commands)

    def test_hook_lost_mid_recording(self):
        fake = self.start()
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: FakeStream.open_mics == 1)
        fake.drop()
        self.assert_soon(lambda: len(self.hooks) == 2 and self.ready.exists(),
                         "hook wasn't relaunched")
        self.assertEqual(FakeStream.open_mics, 0)
        self.daemon.transcriber.transcribe.assert_not_called()

        self.hooks[1].send("KEY_DOWN")
        self.hooks[1].send("KEY_UP")
        self.assert_soon(lambda: self.hooks[1].pasted() == ["Hello."])

    def test_unresponsive_hook_is_replaced(self):
        self.answer_pings = False
        first = self.start()
        self.answer_pings = True
        self.assert_soon(lambda: len(self.hooks) == 2, "silent hook wasn't replaced")
        self.assert_soon(lambda: first.closed, "silent hook wasn't disconnected")

    def test_healthy_idle_hook_is_kept(self):
        self.start()
        time.sleep(2.5)  # well past LINK_TIMEOUT
        self.assertEqual(len(self.hooks), 1)

    def test_impostor_is_rejected(self):
        def impostor(port):
            with socket.create_connection(("127.0.0.1", port)) as s:
                s.sendall(b"HOOK_READY wrong-token\nKEY_DOWN\n")
                s.settimeout(3)
                self.assertEqual(s.recv(100), b"")  # hung up on
        self.before_hook = impostor
        fake = self.start()
        self.assertEqual(FakeStream.open_mics, 0)
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: FakeStream.open_mics == 1)

    def test_stray_connections_dont_block_the_hook(self):
        def strays(port):
            silent = socket.create_connection(("127.0.0.1", port))
            self.addCleanup(silent.close)
            reset = socket.create_connection(("127.0.0.1", port))
            reset.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
            reset.close()
        self.before_hook = strays
        with mock.patch.object(hook, "HELLO_TIMEOUT", 0.3):
            self.start()
        self.assertEqual(len(self.hooks), 1, "the hook had to be relaunched")

    def test_missed_release_is_discarded_by_the_next_press(self):
        fake = self.start()
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: FakeStream.open_mics == 1)
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: fake.commands.count("RECORD_START") == 2)
        self.assertEqual(FakeStream.open_mics, 1)
        fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == ["Hello."])
        audio = self.daemon.transcriber.transcribe.call_args.args[0]
        self.assertEqual(len(audio), 16000, "included the abandoned recording")

    def test_audio_is_freed_after_transcription(self):
        fake = self.start()
        gc.disable()  # it has to be freed without waiting for the garbage collector
        self.addCleanup(gc.enable)
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: "RECORD_START" in fake.commands)
        audio = weakref.ref(self.daemon._recording.frames[0])
        fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == ["Hello."])
        self.assert_soon(lambda: audio() is None, "audio is still in memory")

    def test_limit_closes_mic_but_waits_for_release(self):
        with mock.patch.object(wispr, "MAX_RECORDING_SECONDS", 0.3):
            fake = self.start()
            fake.send("KEY_DOWN")
            self.assert_soon(lambda: "RECORD_STOP" in fake.commands)
        self.assertEqual(FakeStream.open_mics, 0)
        time.sleep(0.3)
        self.daemon.transcriber.transcribe.assert_not_called()
        fake.send("KEY_UP")
        self.assert_soon(lambda: fake.pasted() == ["Hello."])

    def test_mic_reconnects_after_audio_restart(self):
        fake = self.start()
        FakeStream.failures = 1
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: "RECORD_START" in fake.commands)
        wispr.sd._initialize.assert_called_once()
        self.assertIn(("NOTIFY", "Microphone stuck. Reconnecting..."), fake.commands)

    def test_missing_mic_is_shown_and_recovers(self):
        fake = self.start()
        FakeStream.failures = 2
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: ("NOTIFY", "Microphone unavailable") in fake.commands)
        self.assertNotIn("RECORD_START", fake.commands)
        fake.send("KEY_UP")
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: "RECORD_START" in fake.commands)

    def test_failed_audio_restart_can_be_retried(self):
        fake = self.start()
        error = wispr.sd.PortAudioError("not available")
        # The first restart shuts audio down but can't start it again. On the next one,
        # audio is already shut down.
        wispr.sd._terminate.side_effect = [None, error]
        wispr.sd._initialize.side_effect = [error, None]
        FakeStream.failures = 2
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: ("NOTIFY", "Microphone unavailable") in fake.commands)
        fake.send("KEY_DOWN")
        self.assert_soon(lambda: "RECORD_START" in fake.commands)

    def test_text_goes_to_clipboard_if_hook_is_down(self):
        daemon = wispr.WisprDaemon()  # never connected
        daemon.transcriber = mock.Mock()
        daemon.transcriber.transcribe.return_value = "Saved."
        with mock.patch.object(wispr, "run_windows") as run:
            daemon._transcribe_and_paste([np.full((16000, 1), 0.1, dtype="float32")])
        self.assertEqual(run.call_args.kwargs["stdin"].decode("utf-16-le"), "Saved.")

    def test_hung_audio_exits_with_a_traceback(self):
        # Runs in another process, because it really does exit
        script = """
import time
from types import SimpleNamespace
import wispr

class HangingStream:
    def __init__(self, **kwargs): pass
    def start(self): {start}
    def stop(self): time.sleep(30)
    def close(self): pass

wispr.STUCK_SECONDS = 0.5
wispr.sd.InputStream = HangingStream
wispr.sd._lib = SimpleNamespace(Pa_Terminate=lambda: 0, Pa_Initialize=lambda: time.sleep(30))
daemon = wispr.WisprDaemon()
daemon._start_recording()
daemon._{action}_recording()
"""
        for name, start, action in [
            ("opening the mic", "time.sleep(30)", "finish"),
            ("restarting audio", "raise wispr.sd.PortAudioError('stuck')", "finish"),
            ("KEY_UP", "pass", "finish"),
            ("losing the hook", "pass", "discard"),
        ]:
            with self.subTest(name):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", script.format(start=start, action=action)],
                    cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Timeout", result.stderr)
                self.assertIn("_recording", result.stderr)

    def test_hung_audio_at_startup_exits_with_a_traceback(self):
        # Importing sounddevice starts PortAudio, with stderr hidden
        script = """
import faulthandler
real = faulthandler.dump_traceback_later
faulthandler.dump_traceback_later = lambda seconds, **kwargs: real(0.5, **kwargs)
import wispr
"""
        folder = self.enterContext(TemporaryDirectory())
        Path(folder, "sounddevice.py").write_text(
            "import os, time\n"
            "os.dup2(os.open(os.devnull, os.O_WRONLY), 2)\n"
            "time.sleep(10)\n")
        result = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=ROOT, timeout=30,
            env={**os.environ, "PYTHONPATH": folder}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Timeout", result.stderr)
        self.assertIn("sounddevice.py", result.stderr)


class CleanTextTest(unittest.TestCase):
    def test_clean_text(self):
        clean = Transcriber().clean_text
        for spoken, expected in [
            # Real words stay
            ("That's what it looks like.", "That's what it looks like."),
            ("Like I said, we should go.", "Like I said, we should go."),
            ("You know the answer.", "You know the answer."),
            # Fillers go
            ("Um, I think so.", "I think so."),
            ("Like, I think so.", "I think so."),
            ("I think, you know, it works.", "I think, it works."),
            ("It works, you know.", "It works."),
            ("Done. Actually, we should wait.", "Done. We should wait."),
        ]:
            with self.subTest(spoken):
                self.assertEqual(clean(spoken), expected)


if __name__ == "__main__":
    unittest.main()

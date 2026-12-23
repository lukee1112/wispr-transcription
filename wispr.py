#!/usr/bin/env python3
"""Wispr Transcription - voice dictation daemon for WSL2.

Hold a hotkey to record, release to transcribe and paste into the focused window.
run.sh keeps this running, and this keeps keyhook.exe running on the Windows side.

  main thread        runs the hook, opens and closes the mic
       | finished recordings
       v
  transcribe thread  OpenAI -> cleaned text -> hook pastes it, in the order spoken
  heartbeat thread   pings the hook

Stopping just ends the process. That closes the mic and the hook's connection.
"""
import faulthandler
import logging
import os
import queue
import sys
import threading
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler

import numpy as np

from config import (
    HOTKEY, VK_CODES, SAMPLE_RATE,
    MIN_RECORDING_SECONDS, MAX_RECORDING_SECONDS,
    SILENCE_RMS_THRESHOLD,
    DATA_DIR, LOG_FILE, READY_FILE,
    OPENAI_API_KEY,
)
from hook import HookError, HookLink, PING_INTERVAL, run_windows
from transcriber import Transcriber

logger = logging.getLogger("wispr")

STUCK_SECONDS = 15          # opening or closing the mic normally takes well under 1s
STARTUP_STUCK_SECONDS = 60  # longer, so a busy PC can't cause endless restarts
STABLE_SECONDS = 60         # a hook that lasts this long resets the relaunch delay
MAX_RELAUNCH_DELAY = 30

# A copy of stderr, because sounddevice hides the real one while it starts PortAudio
CRASH_LOG = os.dup(2)


@contextmanager
def exit_if_stuck(seconds=None):
    """Exit if this takes too long, so that run.sh starts a new daemon.

    A hung audio call can't be interrupted. This saves a traceback to stderr (run.sh
    sends it to crash.log), and works even if the call is holding Python's global lock.
    Only one can be active at a time, so use it only on the main thread.
    """
    faulthandler.dump_traceback_later(seconds or STUCK_SECONDS, exit=True, file=CRASH_LOG)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


with exit_if_stuck(STARTUP_STUCK_SECONDS):
    import sounddevice as sd  # this starts PortAudio, which can hang


class Recording:
    """One press of the hotkey: an open mic and the audio captured so far."""

    def __init__(self):
        self.frames = []
        self.started = time.monotonic()
        self._stream = None

    @property
    def is_open(self) -> bool:
        return self._stream is not None

    @exit_if_stuck()
    def open(self, notify):
        try:
            self._open_stream()
        except sd.PortAudioError as e:
            # The audio server may have restarted, such as after the PC wakes from sleep
            logger.warning(f"Could not open the mic, reconnecting to audio: {e}")
            notify("Microphone stuck. Reconnecting...")
            try:
                sd._terminate()
            except sd.PortAudioError:
                pass  # still shut down from an earlier restart that failed
            sd._initialize()
            self._open_stream()

    def _open_stream(self):
        stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            blocksize=1024, callback=self._on_audio,
        )
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        self._stream = stream

    def _on_audio(self, indata, frames, time_info, status):
        if status:
            logger.warning(f"Audio status: {status}")
        self.frames.append(indata.copy())

    @exit_if_stuck()
    def close(self):
        """Release the mic. Safe to call more than once."""
        stream, self._stream = self._stream, None
        if stream:
            stream.stop()
            stream.close()


class WisprDaemon:
    def __init__(self):
        self.transcriber = Transcriber()
        self.hook = HookLink()
        self._recording = None  # only used on the main thread
        self._finished = queue.Queue()

    def notify(self, message: str):
        """Show a short message on the Windows desktop."""
        self.hook.send("NOTIFY", message)

    # ── Recording (main thread) ────────────────────────────────

    def _handle_event(self, event: str):
        if event == "KEY_DOWN":
            self._start_recording()
        elif event == "KEY_UP":
            self._finish_recording()
        elif event == "PONG":
            self._check_limit()  # these arrive every few seconds
        elif event == "PASTE_FAILED":
            logger.error("Windows could not paste the text (see wispr_keyhook.log)")
        else:
            logger.warning(f"Unexpected message from the hook: {event!r}")

    def _start_recording(self):
        # If there's already a recording, its release was missed. Nobody asked for that
        # audio to be uploaded and pasted.
        self._discard_recording()
        recording = Recording()
        try:
            recording.open(self.notify)
        except Exception as e:
            logger.error(f"Could not open the mic: {e}", exc_info=True)
            self.notify("Microphone unavailable")
            return
        self._recording = recording
        self.hook.send("RECORD_START")
        logger.info("Recording started")

    def _check_limit(self):
        """Close the mic at the time limit, in case KEY_UP never arrives.

        The audio isn't transcribed until KEY_UP, because the release may have been
        missed.
        """
        recording = self._recording
        if (recording and recording.is_open
                and time.monotonic() - recording.started > MAX_RECORDING_SECONDS):
            recording.close()
            self.hook.send("RECORD_STOP")
            logger.warning(f"Recording hit the {MAX_RECORDING_SECONDS}s limit, mic closed")
            self.notify("Recording limit reached. Release the key to transcribe.")

    def _finish_recording(self):
        recording, self._recording = self._recording, None
        if recording:
            recording.close()
            self.hook.send("RECORD_STOP")
            self._finished.put(recording.frames)

    def _discard_recording(self):
        recording, self._recording = self._recording, None
        if recording:
            recording.close()
            logger.warning("Discarded a recording that was still in progress")

    # ── Transcription (its own thread) ─────────────────────────

    def _transcribe_finished(self):
        while True:
            try:
                # Not kept in a variable, which would hold the audio until the next one
                self._transcribe_and_paste(self._finished.get())
            except Exception as e:
                logger.error(f"Transcription failed: {e}", exc_info=True)
                self.notify(f"Transcription failed ({type(e).__name__})")

    def _transcribe_and_paste(self, frames: list):
        if not frames:
            logger.warning("No audio captured")
            self.notify("No audio captured")
            return

        audio = np.concatenate(frames, axis=0)[:, 0]
        duration = len(audio) / SAMPLE_RATE
        logger.info(f"Recording duration: {duration:.1f}s")
        if duration < MIN_RECORDING_SECONDS:
            logger.info("Recording too short, ignoring")
            self.notify("Recording too short")
            return

        rms = np.sqrt(np.dot(audio, audio) / len(audio))
        if rms < SILENCE_RMS_THRESHOLD:
            logger.info(f"Audio too quiet (RMS={rms:.6f}), likely silence")
            self.notify("No speech detected")
            return

        text = self.transcriber.transcribe(audio)
        if not text.strip(". \t\n"):
            logger.info("No speech detected in transcription output")
            self.notify("No speech detected")
            return

        logger.info(f"Output: '{text}'")
        if self.hook.send("PASTE", text):
            logger.info("Sent to Windows to paste")
        else:
            # The hook is being relaunched. By the time it's back, another window may
            # have focus, so leave the text on the clipboard instead of pasting it.
            run_windows("clip.exe", stdin=text.encode("utf-16-le"), timeout=5)
            logger.warning("Hook not connected, text copied to the clipboard only")

    # ── Keeping things running ─────────────────────────────────

    def _heartbeat(self):
        while True:
            time.sleep(PING_INTERVAL)
            self.hook.send("PING")

    def _run_hook(self):
        """Keep keyhook.exe connected, relaunching it whenever the link is lost."""
        delay = 1
        while True:
            started = time.monotonic()
            try:
                self.hook.connect(VK_CODES[HOTKEY])
                logger.info("Ready, keyboard hook connected")
                READY_FILE.touch()  # start.sh waits for this
                self.notify("Wispr is ready")
                for event in self.hook.events():
                    self._handle_event(event)
                logger.warning("Keyboard hook disconnected")
            except HookError as e:
                logger.error(f"Could not start the keyboard hook: {e}")

            READY_FILE.unlink(missing_ok=True)
            self.hook.close()
            self._discard_recording()
            if time.monotonic() - started > STABLE_SECONDS:
                delay = 1
            logger.info(f"Relaunching the keyboard hook in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, MAX_RELAUNCH_DELAY)

    def run(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3),
                logging.StreamHandler(sys.stdout),
            ],
        )
        faulthandler.enable()  # run.sh saves stderr, so native crashes leave a trace
        logger.info("=" * 50)
        logger.info(f"Wispr Transcription starting (PID {os.getpid()})")

        # Restarting can't fix these, and EX_CONFIG tells run.sh not to try
        if HOTKEY not in VK_CODES:
            logger.error(f"Unknown HOTKEY {HOTKEY!r} in config.py. "
                         f"Options: {', '.join(VK_CODES)}")
            sys.exit(os.EX_CONFIG)
        if not OPENAI_API_KEY:
            logger.error("OPENAI_API_KEY is not set. Add it to .env.")
            sys.exit(os.EX_CONFIG)

        self.transcriber.load_model()

        for target in (self._transcribe_finished, self._heartbeat):
            threading.Thread(target=target, daemon=True).start()
        self._run_hook()


if __name__ == "__main__":
    WisprDaemon().run()

# Wispr Transcription — Claude Notes

## What This Is
Voice dictation daemon for WSL2. Hold a hotkey → records mic → OpenAI API transcribes → pastes text into focused window. Needs `OPENAI_API_KEY` in `.env`.

## Architecture

```
 start.sh (always a clean restart, reports ready or failed)
    └─ run.sh              hidden WSL session, restarts the daemon if it crashes
         └─ wispr.py  ◄──── TCP, PING/PONG every 5s ────►  keyhook.exe (Windows)
            mic → OpenAI → text                            hotkey, REC sign, messages, paste
            relaunches a lost hook                         reinstalls its hook every 2s
```

**Failure policy: replace, don't repair.** Anything that breaks or goes quiet exits, and the layer above starts a new one.

| Failure | What handles it |
|---|---|
| Windows drops the keyboard hook, or another app gets ahead of it | `keyhook.exe` reinstalls it every 2s, unless key events are still arriving |
| `keyhook.exe` crashes or hangs | Disconnect, or no PONG for 20s → `wispr.py` kills any old copy and relaunches it |
| WSL or the daemon dies | Disconnect, or no PING for 20s → `keyhook.exe` exits, so it can't keep swallowing the hotkey |
| Key release missed (UAC prompt, locked PC) | Repeats stopping for 5s, or a session change, counts as a release. If another key interrupted the repeats, the next press discards the old recording, and `MAX_RECORDING_SECONDS` closes the mic |
| Mic won't open after sleep or an audio restart | PortAudio is restarted, then one retry |
| An audio call hangs | `exit_if_stuck` exits the daemon after 15s (60s while it starts up), with a traceback in `crash.log` → `run.sh` restarts it |
| The daemon crashes | `run.sh` restarts it (2s delay, growing to 60s). The traceback goes to `crash.log` |
| The terminal or app that started Wispr closes | Wispr has its own hidden WSL session |

### Key files
| File | Purpose |
|---|---|
| `wispr.py` | Daemon: recording, transcription queue, hook relaunching |
| `hook.py` | Launches `keyhook.exe`, TCP link. **The protocol is documented at the top** |
| `keyhook.cs` | Windows side (source). **The thread diagram is at the top** |
| `keyhook.exe` | Compiled hook (built by `build.sh`, not in git) |
| `transcriber.py` | OpenAI client and filler-word cleanup |
| `config.py` | Hotkey, API, audio settings |
| `start.sh` / `stop.sh` / `run.sh` | Lifecycle |
| `interop.sh` | Sourced by scripts that run Windows programs. Restores a lost connection to Windows |
| `autostart.sh` | Windows sign-in autostart (Startup folder shortcut) |
| `tests/` | Daemon tests with a fake mic, transcriber and hook |

## How to Run
```bash
./install.sh        # first time only
./start.sh          # start or restart (rebuilds keyhook.exe if keyhook.cs is newer)
./stop.sh           # stop
./smoke_test.sh     # check everything, including the tests
venv/bin/python -m unittest discover tests   # tests only
```

Logs: `wispr.log` and `crash.log` in `~/.local/share/wispr-transcription/`. On Windows, `%TEMP%\wispr_keyhook.log`, plus `.old.log` for the previous run.

## Known Issues / Gotchas
- **The hook thread must never wait.** Windows silently removes a `WH_KEYBOARD_LL` hook if its callback is slow (1s at most). On 2026-11-30, creating the REC sign on that thread took 1.1s, which killed the hook and left the mic on. Keep all other work off that thread. In the hook log, a "keys seen" count that stops rising means a dead hook.
- **The hotkey is swallowed on purpose.** Otherwise a lone Alt press opens the menu bar in Electron apps (Claude, VS Code). If Windows has seen any of a hold (a press or repeat got past the hook), it must see the release too, or it thinks Alt is stuck down. `HandleHotkey` checks this.
- **`keyhook.cs` must be plain ASCII and C# 5.** `build.sh` uses the compiler built into Windows, so no `$""`, `?.` or `nameof`. Don't add `using System.Threading;` because its `Timer` clashes with the Windows Forms one.
- **`REPEATS_STOPPED_MS` must be more than `2 * REFRESH_MS`**, or a dropped hook looks like a release and splits a dictation.
- **Only the main thread may open or close the mic.** `exit_if_stuck` uses a single process-wide timer.
- **`SendInput` needs a full-size `INPUT`** (40 bytes on 64-bit), so its union must include `MOUSEINPUT`.
- **Launch `keyhook.exe` with `Start-Process`, not `schtasks`.** Scheduled tasks can run in session 0, where keyboard hooks get no input.
- **Networking modes:** in NAT mode (the default), Windows reaches WSL at its own IP. In mirrored mode it uses `127.0.0.1`. The hook tries both. The port is briefly open on all interfaces, so the hook has to send a one-time token.
- **WSL interop sockets** belong to a terminal session and disappear with it. `run_windows()` and `interop.sh` fall back to `/run/WSL/1_interop`.
- **Audio:** needs `PULSE_SERVER=unix:/mnt/wslg/PulseServer`. `run.sh` sets it.
- **Tests must stop their daemon before their patches are undone.** Otherwise a leftover daemon launches the real `keyhook.exe`.

## Working Principles

- **Simplicity first**: Make every change as simple as possible. Touch minimal code.
- **No laziness**: Find root causes. No temporary fixes or workarounds.
- **Minimal impact**: Only change what's necessary. Avoid collateral damage.
- **Plan before building**: Use plan mode for any non-trivial task (3+ steps or architectural decisions). If something goes sideways, stop and re-plan — don't keep pushing.
- **Prove it works**: Never call a task done without verifying via logs, tests, or direct demonstration.
- **Demand elegance**: For non-trivial changes, ask "is there a more elegant way?" — but skip this for simple obvious fixes.
- **Fix bugs autonomously**: When given a bug report or failing test, just fix it. Point at logs/errors and resolve them without asking for hand-holding.
- **Run `/simplify` after non-trivial changes**: Review changed code for reuse, quality, and efficiency before calling it done.
- **Capture lessons**: After any correction, update `MEMORY.md` with the pattern to avoid repeating it.
- **Scope challenge before building**: Ask "what already exists that solves this?" and "what's the minimum change to achieve the goal?" before writing code.
- **Failure modes**: For each new codepath, identify one realistic way it fails in production (timeout, race condition, silent error, etc.) and confirm it's either tested or handled.
- **Defer explicitly**: When skipping something intentionally, note it and why — in a comment, in the plan, or in `MEMORY.md`. Undocumented deferrals become forgotten debt.
- **ASCII diagrams**: Use them for non-trivial data flow, state machines, and processing pipelines — in plans and in code comments where behavior isn't obvious.

## Config
Edit `config.py`, then run `./start.sh`:
- `HOTKEY` — default is `"Alt_R"` (Right Alt)
- `WHISPER_LANGUAGE` — default `"en"`
- `API_TIMEOUT_SECONDS` — default `60`, per attempt
- `MAX_RECORDING_SECONDS` — default `300`. The mic closes after this

# Wispr Transcription

Voice dictation for WSL2. Hold a hotkey to record, then release it to transcribe your
speech and paste the text into whichever window has focus. Recordings are transcribed by
the OpenAI API, so you need an API key.

## Quick Start

```bash
./install.sh                              # One-time setup
echo 'OPENAI_API_KEY=sk-...' > .env       # Your key from platform.openai.com/api-keys
./start.sh                                # Start (or restart) Wispr
```

| Command | What it does |
|---|---|
| `./start.sh` | Starts Wispr, or restarts it if it's running. Rebuilds the keyboard hook if needed, then reports whether Wispr is ready |
| `./stop.sh` | Stops Wispr |
| `./smoke_test.sh` | Checks everything Wispr needs |
| `./autostart.sh on` or `off` | Chooses whether Wispr starts when you sign in to Windows (`install.sh` turns it on) |

## Usage

1. Click into any text box.
2. **Hold Right Alt** and speak. A red **REC** sign shows at the top right of your main screen.
3. **Release Right Alt**. The text is pasted, and stays on your clipboard.

You can start another dictation while the last one is still being transcribed. They're
pasted in the order you spoke them.

Problems such as "Microphone unavailable" or "No speech detected" appear briefly where
the REC sign does. While Wispr is running, Right Alt only works for dictation.

## Configuration

Settings are in `config.py`. Run `./start.sh` after changing them.

| Setting | Default | Description |
|---|---|---|
| `HOTKEY` | `"Alt_R"` | Key to hold. `config.py` lists the options |
| `WHISPER_LANGUAGE` | `"en"` | Language you speak |
| `API_TIMEOUT_SECONDS` | `60` | How long to wait for OpenAI, per attempt (up to 3 attempts) |
| `MIN_RECORDING_SECONDS` | `0.5` | Ignore recordings shorter than this |
| `MAX_RECORDING_SECONDS` | `300` | Close the mic after this long. What you've said is transcribed when you release the key |

## Troubleshooting

**If anything seems stuck, run `./start.sh`.** It always does a clean restart. For other
problems, `./smoke_test.sh` checks each part and suggests fixes.

| Log | Contents |
|---|---|
| `~/.local/share/wispr-transcription/wispr.log` | Main log. **Includes the text of everything you dictate** |
| `~/.local/share/wispr-transcription/crash.log` | Crashes and audio hangs since Wispr last started |
| `%TEMP%\wispr_keyhook.log` (Windows) | Keyboard hook. It records when you use the hotkey and how many keys were pressed, but never which other keys |
| `%TEMP%\wispr_keyhook.old.log` (Windows) | The keyboard hook's previous run |

## How It Works

```
 start.sh
    └─ run.sh              hidden WSL session, restarts the daemon if it crashes
         └─ wispr.py  ◄──── TCP, checked every 5s ────►  keyhook.exe (Windows)
            mic → OpenAI → text                          hotkey, REC sign, paste
            relaunches a lost keyhook.exe                refreshes its hook every 2s
```

| File | Purpose |
|---|---|
| `wispr.py` | Daemon: recording, transcription, keeping the hook running |
| `hook.py` | Launches `keyhook.exe` and talks to it |
| `keyhook.cs` | Windows side: hotkey, REC sign, sounds, messages, clipboard, paste |
| `transcriber.py` | OpenAI transcription and filler-word removal |
| `config.py` | Settings |
| `run.sh` | Keeps the daemon running (launched by `start.sh`) |
| `interop.sh` | Restores a script's connection to Windows if its terminal has lost it |
| `build.sh` | Compiles `keyhook.cs` with the compiler built into Windows |
| `tests/` | Automated tests. They use fakes, so they need no mic, OpenAI key or Windows |

## Requirements

Windows 11 and WSL2 with WSLg, which provides the microphone.

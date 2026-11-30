#!/bin/bash
# Start Wispr, or restart it if it's already running, then report whether it's working.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
INSTALL_DIR="$PWD"
DATA_DIR="$HOME/.local/share/wispr-transcription"
READY_TIMEOUT=60
. ./interop.sh

fail() {
    echo
    echo "PROBLEM: $1"
    # Keep the window open long enough to read when started from a shortcut
    [ -t 0 ] && read -rt 60 -p "Press Enter to close."
    exit 1
}

supervisor_running() {
    pgrep -u "$UID" -xf "/bin/bash $INSTALL_DIR/run\.sh" > /dev/null
}

[ -x venv/bin/python3 ] || fail "Wispr isn't installed yet. Run ./install.sh first."

# Build before stopping anything, so a failed build leaves the running copy alone
if [ keyhook.cs -nt keyhook.exe ]; then  # also true if keyhook.exe doesn't exist
    ./build.sh || fail "The keyboard hook didn't build. Any running copy was left alone."
fi

./stop.sh

# Run in a hidden WSL session of its own. Closing this window, Claude, or VS Code then
# can't stop Wispr or cut it off from Windows, and the session keeps WSL running.
distro="${WSL_DISTRO_NAME:+'-d','$WSL_DISTRO_NAME',}"
if powershell.exe -NoProfile -NonInteractive -Command \
        "Start-Process wsl.exe -WindowStyle Hidden -ArgumentList $distro'--exec','$INSTALL_DIR/run.sh'"; then
    for _ in {1..40}; do
        supervisor_running && break
        sleep 0.25
    done
fi
if ! supervisor_running; then
    echo "Could not open a hidden WSL session, so running from this one instead."
    setsid nohup "$INSTALL_DIR/run.sh" > /dev/null 2>&1 < /dev/null &
    sleep 1
fi

echo "Starting Wispr Transcription..."
for ((i = 0; i < READY_TIMEOUT * 4; i++)); do
    if [ -f "$DATA_DIR/ready" ]; then
        echo "Wispr Transcription is ready"
        exit 0
    fi
    supervisor_running || break
    sleep 0.25
done

echo
echo "Recent log:"
tail -n 8 "$DATA_DIR/wispr.log" 2> /dev/null
tail -n 8 "$DATA_DIR/crash.log" 2> /dev/null
if supervisor_running; then
    fail "Wispr isn't ready after ${READY_TIMEOUT}s. It will keep trying in the background."
else
    fail "Wispr stopped while starting. The log above should say why."
fi

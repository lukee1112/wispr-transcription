#!/bin/bash
# Stop the daemon, run.sh, and the Windows keyboard hook.
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$INSTALL_DIR/interop.sh"

# Matches whole command lines, so a reused PID can't be mistaken for Wispr. run.sh comes
# first so that it can't restart the daemon. start.sh and smoke_test.sh use these too.
PATTERNS=("/bin/bash $INSTALL_DIR/run\.sh" "[^ ]*python3 wispr\.py")

running() {
    for pattern in "${PATTERNS[@]}"; do
        pgrep -u "$UID" -xf "$pattern" > /dev/null && return 0
    done
    return 1
}

send_signal() {
    for pattern in "${PATTERNS[@]}"; do
        pkill "-$1" -u "$UID" -xf "$pattern"
    done
}

if running; then
    send_signal TERM
    for _ in {1..20}; do
        running || break
        sleep 0.25
    done
    if running; then
        send_signal KILL  # stuck, for example in an audio call
        sleep 0.5
    fi
    echo "Wispr Transcription stopped"
else
    echo "Wispr Transcription is not running"
fi
rm -f "$HOME/.local/share/wispr-transcription/ready"

# The hook exits when its daemon does. This catches one that's stuck or from an old version.
powershell.exe -NoProfile -Command \
    "Get-Process wispr_keyhook* -ErrorAction SilentlyContinue | Stop-Process -Force" \
    > /dev/null 2>&1 || true

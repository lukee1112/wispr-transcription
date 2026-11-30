#!/bin/bash
# Check that everything Wispr needs is working. Safe to run while Wispr is running.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'
FAILED=0

# check <name> <how to fix it> <command...>
check() {
    local name="$1" fix="$2" output
    shift 2
    if output=$("$@" 2>&1); then
        echo -e "  ${GREEN}PASS${NC}  $name"
    else
        echo -e "  ${RED}FAIL${NC}  $name: $fix"
        [ -n "$output" ] && echo "$output" | tail -n 3 | sed 's/^/          /'
        FAILED=$((FAILED + 1))
    fi
}

# The ready file alone isn't enough, because a crash or reboot can leave it behind
is_running() {
    pgrep -u "$UID" -xf "[^ ]*python3 wispr\.py" > /dev/null &&
        venv/bin/python3 -c "import config, sys; sys.exit(not config.READY_FILE.exists())"
}

export PULSE_SERVER="${PULSE_SERVER:-unix:/mnt/wslg/PulseServer}"

echo "Wispr Transcription smoke test"
check "Python packages" "run ./install.sh" \
    venv/bin/python3 -c "import numpy, openai, sounddevice"
check "OpenAI key is set" "add OPENAI_API_KEY=sk-... to .env" \
    venv/bin/python3 -c "import config, sys; sys.exit(not config.OPENAI_API_KEY)"
check "Microphone" "restart your PC, which also restarts WSL's audio" \
    venv/bin/python3 -c "import sounddevice; sounddevice.query_devices(kind='input')"
check "Windows programs run from WSL" "restart your PC, which also restarts WSL" \
    venv/bin/python3 -c "import hook; hook.run_windows(hook.POWERSHELL, '-NoProfile', '-Command', 'exit 0')"
check "Keyboard hook is built and up to date" "run ./build.sh" \
    test ! keyhook.cs -nt keyhook.exe
check "Automated tests" "see the output below" \
    venv/bin/python3 -W ignore::ResourceWarning -m unittest discover tests
check "Wispr is running and connected" "run ./start.sh" \
    is_running

echo
if [ "$FAILED" -eq 0 ]; then
    echo -e "${GREEN}All checks passed${NC}"
else
    echo -e "${RED}Failed checks: $FAILED${NC}"
    exit 1
fi

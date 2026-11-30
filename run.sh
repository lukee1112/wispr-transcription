#!/bin/bash
# Keeps the daemon running and restarts it if it crashes. start.sh launches this.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
DATA_DIR="$HOME/.local/share/wispr-transcription"
mkdir -p "$DATA_DIR"

# Only one copy at a time. Unlike a PID file, a lock can't be left behind by a crash.
exec 9>"$DATA_DIR/lock"
flock -n 9 || exit 0

exec 2>"$DATA_DIR/crash.log"  # errors from before the daemon's own log is open
export PULSE_SERVER="${PULSE_SERVER:-unix:/mnt/wslg/PulseServer}"

daemon=
trap 'trap "" TERM INT HUP; [ -n "$daemon" ] && kill "$daemon" && wait "$daemon"; exit 0' TERM INT HUP

delay=2
while true; do
    started=$SECONDS
    rm -f "$DATA_DIR/ready"  # a crash leaves it behind
    venv/bin/python3 wispr.py > /dev/null &
    daemon=$!
    wait "$daemon"
    code=$?
    daemon=

    # 0 means it was stopped on purpose. 78 (EX_CONFIG) means a bad setting or API key.
    if [ "$code" -eq 0 ] || [ "$code" -eq 78 ]; then
        exit "$code"
    fi

    [ $((SECONDS - started)) -gt 60 ] && delay=2
    echo "$(date '+%F %T') wispr.py exited with code $code, restarting in ${delay}s" >&2
    sleep "$delay" 9>&- &
    wait $!
    delay=$((delay < 30 ? delay * 2 : 60))
done

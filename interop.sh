# Sourced by the scripts that run Windows programs.

PATH="$PATH:/mnt/c/Windows/System32:/mnt/c/Windows/System32/WindowsPowerShell/v1.0"

# WSL reaches Windows through a socket that belongs to one terminal session, and it stops
# working when that session closes. If ours has, use the one that lasts as long as WSL.
if ! timeout 10 cmd.exe /c exit > /dev/null 2>&1; then
    export WSL_INTEROP=/run/WSL/1_interop
fi

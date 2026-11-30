#!/bin/bash
# Choose whether Wispr starts when you sign in to Windows.
# Usage: ./autostart.sh on|off
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$INSTALL_DIR/interop.sh"

# Startup folder shortcut. A Linux autostart entry wouldn't work, because WSL has no
# desktop session to run it and isn't running when Windows starts.
LINK="(Join-Path ([Environment]::GetFolderPath('Startup')) 'Wispr Transcription.lnk')"

case "${1:-}" in
    on)
        distro="${WSL_DISTRO_NAME:+-d $WSL_DISTRO_NAME }"
        powershell.exe -NoProfile -Command "
            \$ErrorActionPreference = 'Stop'
            \$link = (New-Object -ComObject WScript.Shell).CreateShortcut($LINK)
            \$link.TargetPath = \"\$env:SystemRoot\\System32\\wsl.exe\"
            \$link.Arguments = '$distro--exec $INSTALL_DIR/start.sh'
            \$link.WindowStyle = 7
            \$link.Save()" || { echo "Could not turn on autostart"; exit 1; }
        echo "Wispr will start when you sign in to Windows (turn off: ./autostart.sh off)"
        ;;
    off)
        powershell.exe -NoProfile -Command \
            "Remove-Item $LINK -ErrorAction SilentlyContinue; exit 0" \
            || { echo "Could not turn off autostart"; exit 1; }
        echo "Wispr won't start when you sign in to Windows"
        ;;
    *)
        echo "Usage: ./autostart.sh on|off"
        exit 1
        ;;
esac

#!/bin/bash
# One-time setup. Safe to run again.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

step() { echo -e "${YELLOW}[$1/4]${NC} $2"; }

if ! grep -qi microsoft /proc/version; then
    echo "Wispr Transcription needs WSL2: its keyboard hook runs on Windows."
    exit 1
fi

step 1 "Installing system packages (asks for your WSL password)..."
sudo apt-get update -qq
sudo apt-get install -y -qq \
    python3 python3-pip python3-venv \
    portaudio19-dev libasound2-plugins \
    > /dev/null

step 2 "Installing Python packages..."
python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt

step 3 "Building the keyboard hook..."
chmod +x ./*.sh
./build.sh

step 4 "Setting Wispr to start when you sign in to Windows..."
rm -f "$HOME/.config/autostart/wispr-transcription.desktop"  # older versions; never ran on WSL
./autostart.sh on || echo "Continuing without it. To try again: ./autostart.sh on"

echo ""
echo -e "${GREEN}Installation complete${NC}"
if ! venv/bin/python3 -c "import config, sys; sys.exit(not config.OPENAI_API_KEY)"; then
    echo "  Next:    add your OpenAI key to .env, as OPENAI_API_KEY=sk-..."
fi
echo "  Check:   ./smoke_test.sh"
echo "  Start:   ./start.sh"

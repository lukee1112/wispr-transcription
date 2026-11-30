#!/bin/bash
# Compile keyhook.cs into keyhook.exe with the C# compiler built into Windows.
# start.sh runs this automatically when keyhook.cs has changed.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
. ./interop.sh

CSC='C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
WIN_DIR="$(wslpath -w "$PWD")" || exit 1

# Build under another name, so a failed build never replaces a working keyhook.exe
rm -f keyhook.new.exe
if powershell.exe -NoProfile -Command \
        "& '$CSC' /nologo /target:winexe /reference:System.Windows.Forms.dll '/out:$WIN_DIR\\keyhook.new.exe' '$WIN_DIR\\keyhook.cs'" \
        && [ -s keyhook.new.exe ]; then
    mv keyhook.new.exe keyhook.exe
    echo "Built keyhook.exe"
else
    rm -f keyhook.new.exe
    echo "Could not build keyhook.exe (see any errors above)"
    exit 1
fi

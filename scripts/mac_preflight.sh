#!/bin/bash
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
[ -x "$CHROME" ] || { echo "Chrome not installed"; exit 1; }
MAC=$(sw_vers -productVersion); MAJOR=${MAC%%.*}
CV=$("$CHROME" --version | awk '{print $3}' | cut -d. -f1)
echo "macOS $MAC, Chrome $CV, playwright $(python -c 'import importlib.metadata as m; print(m.version("playwright"))')"
if [ "$MAJOR" -lt 13 ] && [ "$CV" -gt 150 ]; then
  echo "Chrome $CV needs macOS 13+, stay on Chrome 150"
  exit 1
fi

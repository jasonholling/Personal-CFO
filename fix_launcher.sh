#!/bin/bash
# Run this once to (re)create the Desktop launcher on your Mac.
# The launcher just calls start.sh, so there is one startup script to maintain.
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="$HOME/Desktop/Start Personal CFO.command"
printf '#!/bin/bash\nexec "%s/start.sh"\n' "$REPO_DIR" > "$LAUNCHER"
chmod +x "$LAUNCHER"
echo "Launcher fixed. Double-click 'Start Personal CFO' on your Desktop."

#!/bin/sh
# Render the launchd templates into ~/Library/LaunchAgents and load them. Safe to re-run.
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
PYTHON=${MACH_PYTHON:-/opt/homebrew/bin/python3}
MACH_HOME="$HOME/.machinations"
CONFIG=${MACH_CONFIG:-$MACH_HOME/config.toml}
AGENTS="$HOME/Library/LaunchAgents"
LABELS="machd digest reflect"

mkdir -p "$MACH_HOME/logs" "$AGENTS"

if [ ! -e "$CONFIG" ]; then
    mkdir -p "$(dirname "$CONFIG")"
    cp "$REPO/config.example.toml" "$CONFIG"
    echo "created $CONFIG from config.example.toml; edit it before relying on it"
fi

render() {
    "$PYTHON" - "$1" "$2" "$PYTHON" "$REPO" "$HOME" "$CONFIG" <<'PY'
import re, sys
from xml.sax.saxutils import escape
src, dst, python, repo, home, config = sys.argv[1:7]
values = {"PYTHON": python, "REPO": repo, "HOME": home, "CONFIG": config}
text = open(src).read()
text = re.sub(r"\{\{(\w+)\}\}", lambda m: escape(values[m.group(1)]), text)
open(dst, "w").write(text)
PY
}

for name in $LABELS; do
    label="com.machinations.$name"
    target="$AGENTS/$label.plist"
    render "$REPO/launchd/$label.plist.tmpl" "$target"
    # Unload a previous copy first so re-running picks up changes. bootout returns before
    # the old job is gone, and bootstrap fails while it is still there: wait, up to 10 s.
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    tries=0
    while launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 && [ "$tries" -lt 50 ]; do
        sleep 0.2
        tries=$((tries + 1))
    done
    launchctl bootstrap "gui/$(id -u)" "$target"
    echo "loaded $label"
done

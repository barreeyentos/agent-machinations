#!/bin/sh
# Unload the launchd jobs and remove their plists. Leaves ~/.machinations (database, config, logs) alone.
set -eu

AGENTS="$HOME/Library/LaunchAgents"

for name in machd digest reflect; do
    label="com.machinations.$name"
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f "$AGENTS/$label.plist"
    echo "removed $label"
done

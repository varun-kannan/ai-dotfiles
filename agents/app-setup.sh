#!/usr/bin/env bash
# Chat apps take instructions through account settings, not a file the app reads.
# This prints the paste step.
set -euo pipefail
. "$AGENT_DIR/agent.env"

src="$(cd "$AGENT_DIR/../.." && pwd)/rules/paste-into-chat-ui.txt"
chars=$(sed -n '3,$p' "$src" | wc -c | tr -d ' ')
echo "  manual  $APP_NAME reads instructions from account settings. Paste once per account:"
echo "          text:  everything below the marker line in rules/paste-into-chat-ui.txt ($chars chars)"
echo "          where: $APP_SETTINGS"
echo "          copy:  sed -n '3,\$p' '$src' | pbcopy"

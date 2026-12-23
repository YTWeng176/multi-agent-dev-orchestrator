#!/bin/zsh
set -eu
if [[ "${TERM_PROGRAM:-}" != iTerm.app && -z "${ITERM_SESSION_ID:-}" ]]; then
  exec /usr/bin/open -b com.googlecode.iterm2 "${0:A}"
fi
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
exec "$HOME/.local/bin/dev-agents" claude --reconnect

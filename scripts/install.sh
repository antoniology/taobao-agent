#!/usr/bin/env bash
# One-command installer for the Taobao agent (macOS / Linux).
# Usage: curl -fsSL https://raw.githubusercontent.com/antoniology/taobao-agent/main/scripts/install.sh | bash
set -euo pipefail

REPO="${TAOBAO_AGENT_REPO:-https://github.com/antoniology/taobao-agent.git}"
DIR="${TAOBAO_AGENT_DIR:-$HOME/.taobao-agent}"
PYTHON="${PYTHON:-python3}"

log() { printf '\n==> %s\n' "$*"; }

command -v "$PYTHON" >/dev/null 2>&1 || {
  echo "Python 3 was not found. Install Python 3.10+ and re-run." >&2
  exit 1
}
"$PYTHON" - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10+ required; found %s" % sys.version.split()[0])
PY

if [ -d "$DIR/.git" ]; then
  log "Updating $DIR"
  git -C "$DIR" pull --ff-only
elif [ -f "$DIR/server.py" ]; then
  log "Using existing install at $DIR"
elif command -v git >/dev/null 2>&1; then
  log "Cloning into $DIR"
  git clone --depth 1 "$REPO" "$DIR"
else
  log "git not found; downloading archive"
  TMP="$(mktemp -d)"
  URL="${REPO%.git}/archive/refs/heads/main.tar.gz"
  curl -fsSL "$URL" | tar -xz -C "$TMP"
  mkdir -p "$DIR"
  cp -R "$TMP"/taobao-agent-main/. "$DIR"/
  rm -rf "$TMP"
fi

log "Creating virtualenv"
"$PYTHON" -m venv "$DIR/.venv"
"$DIR/.venv/bin/python" -m pip install --upgrade pip
log "Installing dependencies"
"$DIR/.venv/bin/python" -m pip install -e "$DIR"

if [ -z "${TAOBAO_SKIP_BROWSER:-}" ]; then
  log "Installing Playwright Chromium"
  "$DIR/.venv/bin/python" -m playwright install chromium
fi

if [ -z "${TAOBAO_SKIP_AGENTS:-}" ]; then
  if command -v claude >/dev/null 2>&1; then
    log "Registering Claude Code MCP server 'taobao-agent'"
    claude mcp remove taobao-agent -s user >/dev/null 2>&1 || true
    claude mcp add -s user taobao-agent -- "$DIR/.venv/bin/python" "$DIR/server.py"
  else
    echo "Claude Code CLI not found. Add this to your MCP config:"
    printf '{"mcpServers":{"taobao-agent":{"command":"%s","args":["%s"]}}}\n' \
      "$DIR/.venv/bin/python" "$DIR/server.py"
  fi

  PI_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
  if [ -d "$PI_DIR" ] || command -v pi >/dev/null 2>&1; then
    log "Installing pi extension"
    mkdir -p "$PI_DIR/extensions"
    if [ -f "$PI_DIR/extensions/taobao.ts" ]; then
      cp "$PI_DIR/extensions/taobao.ts" "$PI_DIR/extensions/taobao.ts.bak"
    fi
    cp "$DIR/integrations/pi/taobao.ts" "$PI_DIR/extensions/taobao.ts"
  fi
fi

BIN="$HOME/.local/bin"
mkdir -p "$BIN"
cat > "$BIN/taobao-agent" <<WRAP
#!/usr/bin/env sh
exec "$DIR/.venv/bin/python" -m taobao_agent "\$@"
WRAP
chmod +x "$BIN/taobao-agent"

log "Installed"
echo "CLI:   $BIN/taobao-agent"
echo "Login: $BIN/taobao-agent login --wait 180"
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "Note: add $BIN to PATH to run 'taobao-agent' from anywhere." ;;
esac

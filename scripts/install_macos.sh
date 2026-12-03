#!/bin/bash
# Installs (or updates) get.sms natively on a Mac, without Docker, as a
# startup service like get.ekyc's: it starts at boot (before anyone logs in),
# runs as you (not root), and macOS restarts it if it ever stops.
#
#   scripts/install_macos.sh              install or update, then start
#   scripts/install_macos.sh --uninstall  stop it and remove the service
#                                         (keeps .env and data/)
#
# Asks for your Mac password once (sudo), for the startup service. Safe to run
# again: it never replaces secrets already in .env. It does not touch
# Cloudflare: point your tunnel's hostname (e.g. sms.getcdn.link) at
# http://localhost:<port> (SMS_PORT in .env, 8510 unless set).
set -euo pipefail

LABEL="link.getcdn.sms"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
OLD_AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"  # the login-time agent of an earlier setup
ME="$(id -un)"
DEFAULT_PORT=8510

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || die "this script is for macOS; on Linux or a NAS use docker compose (see README)."
[ "$(id -u)" != 0 ] || die "run it as yourself, not with sudo: it asks for the password itself."

stop_service() {
  # The earlier login-time agent, if any.
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$OLD_AGENT"
  sudo launchctl bootout "system/$LABEL" 2>/dev/null || true
  # bootout returns before the job is gone; bootstrapping too soon fails with error 5
  for _ in $(seq 1 20); do sudo launchctl print "system/$LABEL" >/dev/null 2>&1 || break; sleep 0.5; done
}

say "Asking for your Mac password, for the startup service…"
sudo -v

if [ "${1:-}" = "--uninstall" ]; then
  stop_service
  sudo rm -f "$PLIST"
  say "Stopped get.sms and removed the startup service. .env and data/ are kept."
  exit 0
fi

cd "$ROOT"

# --- Python 3.11 or newer (macOS's own python3 is too old) ---------------------
PY=""
for c in python3.13 python3.12 python3.11 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$(command -v "$c")"
    break
  fi
done
if [ -z "$PY" ]; then
  command -v brew >/dev/null 2>&1 || die "Python 3.11+ is needed. Install Homebrew (https://brew.sh), then run: brew install python@3.12"
  say "Installing Python 3.12 with Homebrew"
  brew install python@3.12
  PY="$(brew --prefix)/bin/python3.12"
fi
say "Python: $PY ($("$PY" -V 2>&1))"

# --- dependencies -------------------------------------------------------------------
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  say "Creating .venv"
  rm -rf .venv
  "$PY" -m venv .venv
fi
say "Installing dependencies"
.venv/bin/pip install --quiet --disable-pip-version-check -r requirements.txt

# --- .env: secrets made once, never replaced ----------------------------------------
[ -f .env ] || { cp .env.example .env; chmod 600 .env; say "Created .env from .env.example"; }

env_get() { sed -n "s/^$1=//p" .env | tail -1; }
env_set() {  # replace KEY=... or append it; the value never goes to the terminal
  if grep -q "^$1=" .env; then
    local tmp; tmp="$(mktemp)"
    awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k{print k "=" v; next} {print}' .env > "$tmp" && cat "$tmp" > .env && rm -f "$tmp"
  else
    printf '%s=%s\n' "$1" "$2" >> .env
  fi
}

if [ "$(env_get SMS_ADMIN_TOKEN | tr -d '[:space:]' | wc -c | tr -d ' ')" -lt 24 ]; then
  env_set SMS_ADMIN_TOKEN "$(openssl rand -hex 32)"
  say "Made SMS_ADMIN_TOKEN (see it with: grep ^SMS_ADMIN_TOKEN $ROOT/.env)"
fi
if [ -z "$(env_get SMS_STORAGE_KEY | tr -d '[:space:]')" ]; then
  env_set SMS_STORAGE_KEY "$(openssl rand -base64 32)"
  NEW_STORAGE_KEY=1
fi
[ -n "$(env_get SMS_DATA_DIR)" ] || env_set SMS_DATA_DIR "$ROOT/data"
PORT="$(env_get SMS_PORT)"
PORT="${PORT:-$DEFAULT_PORT}"
[ -n "$(env_get SMS_PORT)" ] || env_set SMS_PORT "$PORT"
if grep -q '^TUNNEL_TOKEN=' .env; then  # only for the Docker tunnel profile
  tmp="$(mktemp)"; grep -v '^TUNNEL_TOKEN=' .env > "$tmp"; cat "$tmp" > .env; rm -f "$tmp"
fi
chmod 600 .env

DATA_DIR="$(env_get SMS_DATA_DIR)"
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"
LOG="$DATA_DIR/getsms.log"

# --- the port must be free (or already ours) ----------------------------------------
stop_service
pkill -f "uvicorn app.main:app --host 127.0.0.1 --port $PORT" 2>/dev/null || true  # one started by hand
sleep 1
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN | sed -n '1,3p' >&2
  die "port $PORT is already used by another program. Set SMS_PORT in .env to a free port, update the tunnel to match, and run this again."
fi

# --- startup service ----------------------------------------------------------------------
BREW="$(/opt/homebrew/bin/brew --prefix 2>/dev/null || /usr/local/bin/brew --prefix 2>/dev/null || echo /opt/homebrew)"
PATHS="$BREW/bin:$BREW/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"  # git, for updates from the console
TMP_PLIST="$(mktemp)"
cat > "$TMP_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>UserName</key><string>$ME</string>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>ProgramArguments</key><array>
    <string>$ROOT/.venv/bin/uvicorn</string><string>app.main:app</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>$PORT</string>
    <string>--proxy-headers</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$PATHS</string>
    <key>HOME</key><string>$HOME</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
EOF
plutil -lint "$TMP_PLIST" >/dev/null
sudo install -o root -g wheel -m 644 "$TMP_PLIST" "$PLIST"
rm -f "$TMP_PLIST"
for _ in 1 2 3 4 5; do
  sudo launchctl bootstrap system "$PLIST" 2>/dev/null && break
  sleep 2
done
sudo launchctl print "system/$LABEL" >/dev/null 2>&1 || sudo launchctl bootstrap system "$PLIST"  # shows the error

# --- check ------------------------------------------------------------------------------
say "Starting get.sms on http://127.0.0.1:$PORT"
for _ in $(seq 1 20); do
  # Only get.sms's own answer counts, not another program that took the port meanwhile.
  if body="$(curl -fsS "http://127.0.0.1:$PORT/health" 2>/dev/null)" && \
     printf '%s' "$body" | grep -q '"service":"get.sms"'; then
    say "Running: $body"
    say "It now starts by itself at boot and restarts if it stops."
    PUBLIC="$(env_get SMS_PUBLIC_URL)"
    say "Console: http://127.0.0.1:$PORT/admin${PUBLIC:+  ·  $PUBLIC/admin (through your tunnel)}"
    if [ "${NEW_STORAGE_KEY:-0}" = 1 ]; then
      printf '\n\033[33mBack up SMS_STORAGE_KEY from %s/.env now\033[0m (password manager, not chat or git):\n' "$ROOT"
      printf 'without it the stored message text cannot be read.\n'
    fi
    exit 0
  fi
  sleep 1
done
printf '\nget.sms did not answer. Last lines of %s:\n' "$LOG" >&2
tail -20 "$LOG" >&2 || true
exit 1

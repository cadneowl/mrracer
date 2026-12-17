#!/bin/sh
# Keep the radar server on the server in step with this checkout.
#
#   deploy/sync.sh            deploy the committed HEAD (refuses uncommitted changes)
#   deploy/sync.sh --dirty    deploy the working tree as it is
#   deploy/sync.sh status     what runs there now
#   deploy/sync.sh logs       the last lines of radar's and Caddy's logs
#
# Code goes to ~/radar. Never touched: ~/radar/.venv, ~/radar-config (config.yaml,
# Caddyfile — edited from Settings), ~/radar-data (database, logs),
# ~/.config/radar/env (secrets) and ~/repos (refreshed nightly by radar-pull-repos.timer).
# The database migrates itself when radar starts.
# Host and key: RADAR_VM / RADAR_VM_KEY / RADAR_URL override the defaults.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
# the target lives in deploy/local.env (not committed), or in the environment
[ -f "$HERE/local.env" ] && . "$HERE/local.env"
HOST=${RADAR_VM:?set RADAR_VM (and RADAR_URL) in deploy/local.env or the environment}
KEY=${RADAR_VM_KEY:-$HOME/.ssh/id_ed25519_ekbvm}
URL=${RADAR_URL:-https://$HOST:8443}
SSH="ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=15"
cd "$(dirname "$0")/.."

remote() { $SSH "$HOST" "$@"; }

status() {
  echo "local:    $(git rev-parse --short HEAD) $(git rev-parse --abbrev-ref HEAD)$(git diff --quiet HEAD -- || echo ' (uncommitted changes)')"
  remote 'printf "deployed: "; cat ~/radar/DEPLOYED 2>/dev/null || echo "unknown"
    printf "services: "; systemctl --user is-active radar radar-caddy | tr "\n" " "; echo
    printf "linger:   "; loginctl show-user "$(id -un)" -p Linger --value
    for r in ~/repos/*/; do printf "repo:     %s %s\n" "$(basename "$r")" "$(git -C "$r" log -1 --format="%h %cs")"; done
    systemctl --user list-timers --no-legend radar-pull-repos.timer | awk "{print \"next pull: \" \$1, \$2, \$3}"'
  printf "healthz:  "; curl -sk -o /dev/null -w "%{http_code}\n" --max-time 10 "$URL/healthz"
}

case "${1:-}" in
  status) status; exit 0 ;;
  logs) remote 'tail -n 40 ~/radar-data/logs/radar.log; echo ---; tail -n 10 ~/radar-data/logs/caddy.log'; exit 0 ;;
esac

DIRTY=0
for a in "$@"; do
  case "$a" in
    --dirty) DIRTY=1 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
REV=$(git rev-parse --short HEAD)
BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [ $DIRTY = 1 ]; then
  # tracked and new files, as git sees them (ignored files such as config.yaml and .env stay home)
  git ls-files -co --exclude-standard | while IFS= read -r f; do [ -e "$f" ] && echo "$f"; done \
    | tar -cf - -T - | tar -x -C "$STAGE"
  git diff --quiet HEAD -- || REV="$REV+uncommitted"
else
  if ! git diff --quiet HEAD -- || [ -n "$(git ls-files -o --exclude-standard)" ]; then
    echo "uncommitted changes here: commit them, or deploy them anyway with --dirty" >&2
    exit 1
  fi
  git archive HEAD | tar -x -C "$STAGE"
fi
[ "$BRANCH" = main ] || echo "note: deploying branch $BRANCH, not main"

echo "deploying $REV ($BRANCH) to $HOST"
rsync -az --delete -e "$SSH" \
  --exclude /.venv --exclude /DEPLOYED --exclude __pycache__ \
  "$STAGE/" "$HOST:radar/"

remote "set -e
  mkdir -p ~/radar-data/logs ~/radar-config ~/.config/systemd/user ~/.config/radar
  cd ~/radar
  ~/.local/bin/uv sync --quiet
  # first deploy only: seed the files a deploy otherwise never touches
  [ -e ~/radar-config/config.yaml ] || sed \"s|/home/REPLACE_USER|\$HOME|\" deploy/config.server.yaml > ~/radar-config/config.yaml
  [ -e ~/radar-config/Caddyfile ] || cp deploy/Caddyfile ~/radar-config/Caddyfile
  [ -e ~/.config/radar/env ] || install -m 600 deploy/env.example ~/.config/radar/env
  cp deploy/radar.service deploy/radar-caddy.service deploy/radar-pull-repos.service deploy/radar-pull-repos.timer ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --quiet radar radar-caddy
  systemctl --user enable --quiet --now radar-pull-repos.timer
  systemctl --user is-active --quiet radar-caddy || systemctl --user start radar-caddy
  printf '%s %s %s\n' '$REV' '$BRANCH' \"\$(date -u +%FT%TZ)\" > DEPLOYED
  systemctl --user restart radar
  for i in \$(seq 1 30); do curl -sf -o /dev/null http://127.0.0.1:8078/healthz && break; sleep 1; done
  curl -sf -o /dev/null http://127.0.0.1:8078/healthz || { echo 'radar did not come up:'; tail -n 30 ~/radar-data/logs/radar.log; exit 1; }
  set -a; . ~/.config/radar/env; set +a
  ~/.local/bin/uv run --no-sync radar --config ~/radar-config/config.yaml validate 2>&1 | tail -n 1"
status

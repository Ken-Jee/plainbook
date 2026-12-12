#!/bin/sh
# The one-line Docker install, end to end: an empty folder with only compose.yaml (no secrets folder, no .env,
# no build), `docker compose up -d`, the setup code from the log, a password made with it, and the hardening.
# Usage: [PLAINBOOK_VERSION=TAG] tools/test-compose.sh
# Needs ghcr.io/ken-jee/plainbook:${PLAINBOOK_VERSION:-latest} on this machine: pulled, or built with
#   docker buildx build --target prebuilt --build-context dist=DIST -t ghcr.io/ken-jee/plainbook:TAG --load .
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
dir=$(mktemp -d)
cp "$root/compose.yaml" "$dir/"
project=pbcomposetest$$
port=$(( 20000 + $$ % 10000 ))
url="http://127.0.0.1:$port"
pw='correct-horse-battery-9'
export MONEYHUB_PORT=$port
dc() { docker compose -p "$project" --project-directory "$dir" -f "$dir/compose.yaml" "$@"; }
cleanup() { dc down -v --remove-orphans >/dev/null 2>&1 || true; rm -r "$dir"; }
trap cleanup EXIT
fail() { echo "FAIL: $*"; dc logs --no-color | tail -n 40; exit 1; }
ok() { echo "ok - $*"; }
status() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$@" || true; }
post() { status -H 'Content-Type: application/json' -H "Origin: $url" -d "$2" "$url$1"; }

(cd "$dir" && ls -A) | grep -qvx compose.yaml && fail "the folder should hold only compose.yaml"
dc up -d
n=0
until [ "$(status "$url/api/health")" = 200 ] || [ $n -ge 60 ]; do sleep 1; n=$((n + 1)); done
[ "$(status "$url/api/health")" = 200 ] || fail "health"
ok "started from compose.yaml alone; health 200"

code=$(dc logs --no-color app | sed -n 's/.*setup code to create one: \([A-Z0-9-]*\).*/\1/p' | tail -n 1)
[ -n "$code" ] || fail "no setup code in the app's log"
ok "setup code in the log: $code"
curl -s "$url/" | grep -qi '<title>[^<]*Plainbook' || fail "sign-in page"
ok "sign-in page loads"
[ "$(post /api/setup "{\"code\":\"$code\",\"password\":\"$pw\"}")" = 200 ] || fail "setup with the logged code"
[ "$(post /api/login "{\"password\":\"$pw\"}")" = 200 ] || fail "sign-in"
ok "setup code works; password made; sign-in works"
dc exec -T app plainbook setup-code | grep -q "created in the app already" || fail "setup-code after a password exists"
ok "setup-code refuses once a password exists"
dc exec -T app plainbook --version | grep -q '^plainbook [0-9]' || fail "plainbook --version in the image"
dc exec -T app moneyhub --version | grep -q '^moneyhub [0-9]' || fail "moneyhub --version in the image"
ok "the image answers to plainbook and to moneyhub"

for s in app sync jobs; do
  id=$(dc ps -q "$s")
  [ -n "$id" ] || fail "$s is not running"
  [ "$(docker inspect -f '{{.State.Running}}' "$id")" = true ] || fail "$s is not running"
  [ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.Config.User}}' "$id")" = "true [ALL] moneyhub" ] \
    || fail "$s is not hardened: $(docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.Config.User}}' "$id")"
  mounts=$(docker inspect -f '{{range .Mounts}}{{.Destination}} {{end}}' "$id")
  case $s:$mounts in
    sync:*/bank-key*) ;;
    sync:*) fail "sync has no bank-key volume" ;;
    *:*/bank-key*) fail "$s mounts the bank key" ;;
  esac
  case $s:$mounts in *:*/run/secrets*) fail "$s has a secrets mount" ;; esac
done
ok "app, sync and jobs run read-only, all capabilities dropped, as user moneyhub; only sync has the bank key"
n=0
until dc exec -T app test -f /helper/helper.json || [ $n -ge 30 ]; do sleep 1; n=$((n + 1)); done
dc exec -T app test -f /helper/helper.json || fail "the sync worker never published its key"
ok "the sync worker published its key to the app"
dc stop app sync jobs
dc run --rm -T app sh -ec '
  mkdir -p /data/receipts
  photo=$(mktemp /data/receipts/large-test-XXXXXX)
  truncate -s +65M "$photo"
  plainbook backup --out /data/restore-test
  set -- /data/restore-test/*.tar.gz
  test -f "$1"
  plainbook restore "$1" --dry-run --reset-access
  echo changed > "$photo"
  plainbook restore "$1" --force --reset-access
  test "$(wc -c < "$photo")" -eq 68157440
' || fail "restore a backup larger than /tmp"
ok "checked and restored a backup over 64 MiB on the data volume"
echo "ALL CHECKS PASSED"

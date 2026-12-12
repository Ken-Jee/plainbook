#!/bin/sh
# End-to-end tests for the one-line installer (install.sh) against a locally built release archive.
#
#   tools/test-install.sh DIST [CASE ...]
#       In fresh containers, each as a throwaway user. CASEs: any image name (default ubuntu:24.04,
#       debian:12, fedora:44), and "systemd" (Ubuntu 24.04 booted with systemd: user services, crash
#       restart, and a restart of the whole container). Needs Docker. The systemd case runs a privileged
#       container that can write the host's cgroups (systemd needs them), so run it on a test machine.
#   PLAINBOOK_TEST_HOST=1 tools/test-install.sh --host DIST
#       Right here, as the current user (the release workflow does this on each runner, including macOS).
#       It installs real background services, so it refuses without PLAINBOOK_TEST_HOST=1: never on a
#       machine someone uses.
#
# DIST holds plainbook-<target>.tar.gz for this machine (tools/release/build-linux.sh or pack.sh writes it).
# The archive is repacked with this checkout's install.sh, then install.sh, the archive and a SHA256SUMS are
# served over HTTP, and the installer is run the way the README says: curl -fsSL .../install.sh | sh.
# The checks themselves are in tests/install/check.sh.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
host=''
[ "${1:-}" = --host ] && { host=1; shift; }
dist=$(cd "${1:?usage: tools/test-install.sh [--host] DIST [CASE ...]}" && pwd)
shift

case $(uname -s)-$(uname -m) in
  Linux-x86_64) target=x86_64-unknown-linux-musl ;;
  Linux-aarch64) target=aarch64-unknown-linux-musl ;;
  Darwin-x86_64) target=x86_64-apple-darwin ;;
  Darwin-arm64) target=aarch64-apple-darwin ;;
  *) echo "test-install.sh: no release target for $(uname -s) $(uname -m)" >&2; exit 2 ;;
esac
archive=$dist/plainbook-$target.tar.gz
[ -f "$archive" ] || { echo "test-install.sh: missing $archive" >&2; exit 2; }

sha() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
work=$(mktemp -d)
mkdir "$work/bad" "$work/longer"
cp "$root/install.sh" "$work/"

# repack DIR [PAD]: the archive again, holding this checkout's install.sh (PAD bytes longer, if given),
# with its SHA256SUMS
repack() {
  stage=$(mktemp -d)
  (cd "$stage" && gzip -dc "$archive" | tar -xf -)
  # A different Linux binary for testing the no-downgrade path. ELF ignores trailing bytes.
  if [ "${3:-}" = changed ]; then printf '\n' >> "$stage/plainbook-$target/moneyhub"; fi
  {
    sed -n 1p "$root/install.sh"
    if [ -n "${2:-}" ]; then
      i=0
      while [ $i -lt "$2" ]; do echo "# padding for the update test, so this install.sh is longer"; i=$((i + 60)); done
    fi
    sed 1d "$root/install.sh"
  } > "$stage/plainbook-$target/install.sh"
  (cd "$stage" && tar -cf - "plainbook-$target") | gzip -n > "$1/plainbook-$target.tar.gz"
  rm -r "$stage"
  (cd "$1" && sha "plainbook-$target.tar.gz" > SHA256SUMS)
}
repack "$work"
repack "$work/longer" 1000
if [ "$(uname -s)" = Linux ]; then
  mkdir "$work/changed"
  repack "$work/changed" 1000 changed
fi
cp "$work/plainbook-$target.tar.gz" "$work/bad/"
sed 's/^[0-9a-f]\{8\}/00000000/' "$work/SHA256SUMS" > "$work/bad/SHA256SUMS"
chmod -R a+rX "$work"

started=''   # what to clean up: "pid:N", "container:NAME", "network:NAME"
cleanup() {
  for thing in $started; do
    case $thing in
      pid:*) kill "${thing#pid:}" 2>/dev/null || true ;;
      container:*) docker rm -f "${thing#container:}" >/dev/null 2>&1 || true ;;
      network:*) docker network rm "${thing#network:}" >/dev/null 2>&1 || true ;;
    esac
  done
  rm -r "$work"
}
trap cleanup EXIT

serve() {  # serve ADDRESS: serve $work over HTTP on ADDRESS, and set base to its URL
  port=$(( 20000 + $$ % 10000 ))
  (cd "$work" && exec python3 -m http.server --bind "$1" "$port") >/dev/null 2>&1 &
  started="pid:$! $started"
  base="http://$1:$port"
  n=0
  until curl -fs -o /dev/null "$base/SHA256SUMS" || [ $n -ge 20 ]; do sleep 1; n=$((n + 1)); done
}

if [ -n "$host" ]; then
  [ "${PLAINBOOK_TEST_HOST:-}" = 1 ] || {
    echo "test-install.sh --host installs real services for $(id -un); set PLAINBOOK_TEST_HOST=1 on a throwaway machine" >&2
    exit 2
  }
  serve 127.0.0.1
  sh "$root/tests/install/check.sh" "$base" "${PLAINBOOK_TEST_PORT:-18151}"
  exit
fi

[ $# -gt 0 ] || set -- ubuntu:24.04 debian:12 fedora:44
net=pb-install-test-$$
docker network create "$net" >/dev/null
started="network:$net"
# Served on the network's gateway address: the containers reach it, nothing outside this machine does.
serve "$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "$net")"

# As root: get curl (the one-liner needs it) and a user. Then run the checks as that user.
prepare='set -e
command -v curl >/dev/null || { (apt-get update -qq && apt-get install -y -qq curl ca-certificates) >/dev/null 2>&1 \
  || dnf -y -q install curl >/dev/null 2>&1 || apk add -q curl >/dev/null; }
command -v useradd >/dev/null && useradd -m tester || adduser -D tester'

results=''
for case_ in "$@"; do
  echo "=================== $case_"
  name=$net-$(echo "$case_" | tr -c 'a-z0-9\n' '-')
  if [ "$case_" = systemd ]; then
    image=pb-install-test-systemd
    docker build -q -t "$image" -f "$root/tests/install/systemd.Dockerfile" "$root/tests/install" >/dev/null
    docker run -d --name "$name" --network "$net" --privileged --cgroupns=host \
      -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock \
      -v "$root/tests/install/check.sh:/check.sh:ro" "$image" >/dev/null
    started="container:$name $started"
    # As if tester had signed in once and turned on lingering. XDG_RUNTIME_DIR stays unset, like in a
    # `su` shell, so the installer has to find the user's systemd by itself.
    docker exec "$name" sh -c 'n=0; until [ -S /run/systemd/private ] || [ $n -ge 30 ]; do sleep 1; n=$((n + 1)); done
      systemctl is-system-running --wait >/dev/null 2>&1; loginctl enable-linger tester
      n=0; until [ -S "/run/user/$(id -u tester)/bus" ] || [ $n -ge 30 ]; do sleep 1; n=$((n + 1)); done'
    as_tester="docker exec -u tester -w /home/tester -e EXPECT_MODE=systemd $name"
    # The rest of the checks uninstall at the end, so install once more afterwards for the reboot check.
    if $as_tester sh /check.sh "$base" \
      && $as_tester sh -c "curl -fsSL $base/install.sh | PLAINBOOK_NO_BROWSER=1 PLAINBOOK_DOWNLOAD_BASE=$base sh" \
      && docker restart "$name" >/dev/null \
      && docker exec "$name" sh -c 'n=0; until curl -fs -o /dev/null http://127.0.0.1:8151/api/health || [ $n -ge 60 ];
           do sleep 1; n=$((n + 1)); done; curl -fs http://127.0.0.1:8151/api/health' \
      && echo && echo "ok - after a restart of the whole machine it starts by itself"; then
      results="$results
PASS $case_"
    else
      results="$results
FAIL $case_"
    fi
    docker rm -f "$name" >/dev/null
    [ -n "${KEEP_IMAGE:-}" ] || docker rmi "$image" >/dev/null 2>&1 || true
  else
    docker run -d --init --name "$name" --network "$net" -v "$root/tests/install/check.sh:/check.sh:ro" \
      "$case_" sleep infinity >/dev/null
    started="container:$name $started"
    if docker exec "$name" sh -c "$prepare" \
      && docker exec -u tester -w /home/tester -e EXPECT_MODE=background "$name" sh /check.sh "$base"; then
      results="$results
PASS $case_"
    else
      results="$results
FAIL $case_"
    fi
    docker rm -f "$name" >/dev/null
  fi
done
echo "=================== summary$results"
case $results in *FAIL*) exit 1 ;; esac

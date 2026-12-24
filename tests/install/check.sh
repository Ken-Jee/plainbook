#!/bin/sh
# One end-to-end run of the one-line installer, as the current user: install, sign-in page, setup code,
# create a password with it, update in place, uninstall keeping the data, reinstall, delete everything.
# Usage: sh tests/install/check.sh BASE_URL [PORT]
#   BASE_URL serves install.sh, SHA256SUMS and plainbook-<target>.tar.gz (tools/test-install.sh sets it up),
#   plus bad/ with a SHA256SUMS that does not match, and longer/ with an archive whose install.sh is longer.
# EXPECT_MODE=systemd|launchd|background also checks how the services were set up.
# Run it only as a throwaway user or on a throwaway machine: it installs real background services.
set -eu
base=$1
port=${2:-8151}
url="http://127.0.0.1:$port"
pw='correct-horse-battery-9'
export PLAINBOOK_NO_BROWSER=1
case $(uname -s) in
  Darwin) prog="$HOME/Library/Application Support/Plainbook"
          unit="$HOME/Library/LaunchAgents/local.plainbook.app.plist" ;;
  *) prog="${XDG_DATA_HOME:-$HOME/.local/share}/plainbook"
     unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/plainbook.service" ;;
esac
# systemctl --user, leaving XDG_RUNTIME_DIR unset for the installer (it must find the user's systemd itself)
user_systemctl() { XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)} systemctl --user "$@"; }
cmd="$HOME/.local/bin/plainbook"

fail() { echo "FAIL: $*"; exit 1; }
ok() { echo "ok - $*"; }
status() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$@" || true; }
post() { status -H 'Content-Type: application/json' -H "Origin: $url" -d "$2" "$url$1"; }
login() { post /api/login "{\"password\":\"$1\"}"; }
setup() { post /api/setup "{\"code\":\"$1\",\"password\":\"$2\"}"; }  # not inline: macOS sh (bash 3.2) misreads \" inside "$(...)"
installer() { curl -fsSL "$base/install.sh" | PLAINBOOK_DOWNLOAD_BASE=$base sh -s -- "$@"; }
conf="$HOME/.config/plainbook"
mark=.made-by-plainbook-installer
refused() {  # refused TEXT ARGS...: the installer stops, with TEXT in its message (left in $out)
  want=$1; shift
  if out=$(installer "$@" 2>&1); then echo "$out"; fail "installer $* did not stop"; fi
  echo "$out" | grep -q -e "$want" || { echo "$out"; fail "installer $*: no '$want' in the message"; }
}

echo "== a download cut short runs nothing"
no_last_line() { sed '$d'; }
cut_after_main() { sed '$d' | sed '$s/^main.*/main/'; }
first_lines() { head -n 100; }
for cut in no_last_line cut_after_main first_lines; do
  if out=$(curl -fsSL "$base/install.sh" | $cut | PLAINBOOK_DOWNLOAD_BASE=$base sh -s -- --port "$port" 2>&1); then
    echo "$out"; fail "an install.sh cut short ($cut) exited 0"
  fi
  if echo "$out" | grep -q Downloading; then echo "$out"; fail "an install.sh cut short ($cut) ran"; fi
done
[ ! -e "$prog" ] && [ ! -e "$conf" ] && [ ! -e "$cmd" ] || fail "an install.sh cut short left files behind"
ok "an install.sh cut short anywhere, even right after 'main', runs nothing"

echo "== bad --version and --port values are refused"
for v in 'v0.0.0/../../../other/repo' '1.2' 'v1.2.3-' 'v1.2.3-rc/1' 'v1.2.3-../x' 'v1.2.3+b1' 'v1.2.3;id' 'latest'; do
  refused "wants a release like" --version "$v"
done
for p in 08151 0 65536 123456 80a; do refused "from 1 to 65535" --port "$p"; done
# A pre-release is a good --version: the port, checked next, is what stops these.
for v in v0.2.0-rc.1 0.2.0-beta-2; do refused "from 1 to 65535" --version "$v" --port 0; done
[ ! -e "$prog" ] && [ ! -e "$conf" ] || fail "a refused option left files behind"
ok "--version (pre-releases too) and --port are checked before anything else happens"

echo "== folders and commands the installer did not make stop the install"
mkdir -p "$conf"
printf 'synthetic-key\n' > "$conf/bank.key"
refused "already holds a bank key" --port "$port"
[ "$(cat "$conf/bank.key")" = synthetic-key ] || fail "the existing bank key changed"
[ ! -e "$prog" ] && [ ! -e "$cmd" ] || fail "the refused install left files behind"
rm "$conf/bank.key"
refused "did not make it" --port "$port"
rmdir "$conf"
mkdir -p "$(dirname "$cmd")"
echo 'echo someone else' > "$cmd"
refused "is not Plainbook's command" --port "$port"
[ "$(cat "$cmd")" = 'echo someone else' ] || fail "a command that isn't Plainbook's was replaced"
rm "$cmd"
ok "an existing bank key, settings folder or plainbook command stops the install, unchanged"

echo "== a Plainbook set up by hand: install stops, uninstall leaves it alone"
# Its own program folder, a unit or LaunchAgent, and (with systemd) that service running.
mkdir -p "$prog/bin" "$prog/data" "$(dirname "$unit")"
echo 'hand-made program' > "$prog/bin/moneyhub"
for f in LICENSE NOTICES VERSION install.sh; do echo "hand-made $f" > "$prog/$f"; done
echo 'hand-made data' > "$prog/data/mine.db"
if [ "${EXPECT_MODE:-}" = systemd ]; then
  printf '[Service]\nExecStart=/bin/sleep 100000\n' > "$unit"
  user_systemctl daemon-reload
  user_systemctl start plainbook.service
else
  echo 'hand-made service file' > "$unit"
fi
snapshot() { find "$prog" "$(dirname "$unit")" -exec ls -ld {} + | awk '{ print $1, $5, $NF }'; }
before=$(snapshot)
refused "not written by this installer" --port "$port"
echo "$out" | grep -qx "  $unit" || { echo "$out"; fail "the refusal did not name $unit"; }
out=$(installer --uninstall 2>&1) || { echo "$out"; fail "uninstall of a hand-made setup exited non-zero"; }
echo "$out"
echo "$out" | grep -q "nothing was removed" || fail "uninstall did not say it removed nothing"
[ "$before" = "$(snapshot)" ] || { printf '%s\n--\n%s\n' "$before" "$(snapshot)"; fail "uninstall changed a hand-made setup"; }
if [ "${EXPECT_MODE:-}" = systemd ]; then
  [ "$(user_systemctl is-active plainbook.service)" = active ] || fail "uninstall stopped a hand-made service"
  user_systemctl stop plainbook.service
fi
rm "$unit"
rm -r "$prog"
[ "${EXPECT_MODE:-}" != systemd ] || user_systemctl daemon-reload
ok "a hand-made unit and program folder stop the install, and --uninstall leaves them as they were"

echo "== a damaged download is refused"
if out=$(curl -fsSL "$base/install.sh" | PLAINBOOK_DOWNLOAD_BASE=$base/bad sh -s -- --port "$port" 2>&1); then
  echo "$out"; fail "installed despite a SHA-256 mismatch"
fi
echo "$out" | grep -q "SHA-256 mismatch" || { echo "$out"; fail "no mismatch message"; }
[ ! -e "$prog/bin/moneyhub" ] || fail "a damaged download left a program behind"
ok "SHA-256 mismatch stops the install, nothing installed"

echo "== install"
out=$(installer --port "$port" 2>&1) || { echo "$out"; fail "install exited non-zero"; }
echo "$out"
code=$(echo "$out" | sed -n 's/.*Setup code: *\([A-Z0-9-]*\).*/\1/p')
[ -n "$code" ] || fail "no setup code printed"
ok "setup code printed: $code"
echo "$out" | grep -q "^  Open: *$url$" || fail "address not printed"
ok "address printed"
[ "$(status "$url/api/health")" = 200 ] || fail "health is not 200"
ok "health 200"
page=$(curl -s --max-time 5 "$url/")
echo "$page" | grep -qi '<title>[^<]*Plainbook' || fail "the sign-in page did not load"
ok "sign-in page loads"
curl -s "$url/api/login" | grep -q '"auth":"setup"' || fail "a fresh install should ask for setup"
ok "fresh install asks for the setup code"
if [ -n "${EXPECT_MODE:-}" ]; then
  [ "$(cat "$prog/services")" = "$EXPECT_MODE" ] || fail "services are $(cat "$prog/services"), expected $EXPECT_MODE"
  ok "services run under $EXPECT_MODE"
fi
"$cmd" --version | grep -q '^plainbook [0-9]' || fail "plainbook --version"
ok "plainbook --version: $("$cmd" --version)"
"$cmd" help | grep -q '^plainbook start | stop' && "$cmd" --help | grep -q '^ *backup ' || fail "plainbook help does not list every command"
"$cmd" help restore | grep -q '^usage: plainbook restore' || fail "plainbook help restore"
"$cmd" help start | grep -q '^plainbook start | stop' || fail "plainbook help start"
[ "$("$cmd" help typo 2>&1)" = "plainbook: unknown command 'typo'. Run plainbook --help for the list." ] || fail "plainbook help typo"
ok "plainbook help lists every command"
"$prog/bin/moneyhub" --version | grep -q '^moneyhub [0-9]' || fail "the program's old name, moneyhub, stopped working"
ok "the old name still works: $("$prog/bin/moneyhub" --version)"
"$cmd" status

echo "== create the password with the setup code"
[ "$(post /api/setup '{"code":"WRONG-CODE-0000","password":"'"$pw"'"}')" != 200 ] || fail "a wrong setup code was accepted"
[ "$(setup "$code" "$pw")" = 200 ] || fail "the printed setup code did not work"
[ "$(login "$pw")" = 200 ] || fail "sign-in with the new password"
ok "setup code works once; password made; sign-in works"

echo "== the workers run"
n=0
until [ -f "$HOME/.config/plainbook/helper/helper.json" ] || [ $n -ge 30 ]; do sleep 1; n=$((n + 1)); done
[ -f "$HOME/.config/plainbook/helper/helper.json" ] || fail "the sync worker never published its key"
ok "the sync worker started and published its key"
case ${EXPECT_MODE:-} in
  systemd)
    XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
    export XDG_RUNTIME_DIR
    for u in plainbook plainbook-sync plainbook-jobs; do
      [ "$(systemctl --user is-active "$u")" = active ] || fail "$u is not active"
    done
    ok "all three systemd user services are active"
    pid=$(systemctl --user show -p MainPID --value plainbook)
    kill -9 "$pid"
    n=0
    until [ "$(status "$url/api/health")" = 200 ] && [ "$(systemctl --user show -p MainPID --value plainbook)" != "$pid" ] \
      || [ $n -ge 30 ]; do sleep 1; n=$((n + 1)); done
    [ "$(status "$url/api/health")" = 200 ] || fail "systemd did not restart the app after a crash"
    ok "systemd restarts the app after a crash" ;;
  background)
    [ "$("$cmd" status | grep -c ': running')" = 3 ] || fail "not all three background processes run"
    ok "all three background processes run" ;;
esac

# Fail real commands once, in a throwaway background install only. The retry must
# keep the original credentials, port and installer, with all three processes alive.
if [ "$(cat "$prog/services")" = background ]; then
  faults="$HOME/faults"
  mkdir "$faults"
  cp "$prog/install.sh" "$faults/original"
  for tool in cp mv curl nohup sleep; do
    {
      echo '#!/bin/sh'
      echo "real=$(command -v "$tool")"
      cat <<'EOF'
case "$fault:${0##*/}:$*" in
  copy:cp:*/NOTICES*|switch:mv:*"/install.sh"|worker:nohup:*" schedule "*)
    if mkdir "$HOME/faults/hit" 2>/dev/null; then exit 1; fi ;;
  health:curl:*":$fault_port/api/health") echo 000; exit 0 ;;
  health:sleep:1|stop:sleep:1) exec "$real" 0.1 ;;
esac
exec "$real" "$@"
EOF
    } > "$faults/$tool"
    chmod +x "$faults/$tool"
  done
  for fault in stop copy switch worker health; do
    echo "== failed $fault during update"
    if [ "$fault" = stop ]; then
      stalled=$(head -n 1 "$prog/run/sync.pid")
      kill -STOP "$stalled"
    fi
    result=0
    out=$(curl -fsSL "$base/install.sh" | PATH="$faults:$PATH" fault="$fault" fault_port="$((port+1))" PLAINBOOK_DOWNLOAD_BASE=$base/longer sh -s -- --port "$((port+1))" 2>&1) || result=$?
    if [ "$fault" = stop ]; then
      kill -CONT "$stalled" || fail "lost the stalled worker"
      [ "$(head -n 1 "$prog/run/sync.pid")" = "$stalled" ] || fail "lost the surviving PID"
      sleep 1
      "$cmd" start
    fi
    [ "$result" != 0 ] || fail "ignored $fault failure"
    [ "$(cksum < "$prog/install.sh")" = "$(cksum < "$faults/original")" ] || fail "$fault changed the installer"
    case $fault in copy|switch|worker) [ -d "$faults/hit" ] || fail "did not inject $fault" ;; esac
    [ ! -d "$faults/hit" ] || rmdir "$faults/hit"
    [ "$(login "$pw")" = 200 ] || { echo "$out"; fail "lost sign-in after $fault"; }
    [ "$("$cmd" status | grep -c ': running')" = 3 ] || fail "missing process after $fault"
    ok "recovered from $fault failure"
  done
  if [ "$(uname -s)" = Linux ]; then
    echo "== keep the old program after a different binary fails health checks"
    if out=$(curl -fsSL "$base/install.sh" | PATH="$faults:$PATH" fault=health fault_port="$port" PLAINBOOK_DOWNLOAD_BASE=$base/changed sh 2>&1); then
      fail "ignored failed health check on a changed program"
    fi
    echo "$out" | grep -q "Restore the saved copy before you go back" || { echo "$out"; fail "missing recovery instructions"; }
    [ "$(status "$url/api/health")" != 200 ] || fail "automatically downgraded after possible migration"
    set -- "$prog"/.update-*/previous
    [ -x "$1/bin/moneyhub" ] && [ -f "$1/plainbook.env" ] || fail "missing recovery files"
    PLAINBOOK_DOWNLOAD_BASE=$base/changed "$cmd" update
    [ "$(login "$pw")" = 200 ] || fail "could not retry the new program"
    ok "kept the previous files and retried without a downgrade"
  fi
fi

echo "== an interrupted update gives safe recovery steps"
mkdir "$prog/.updating"
refused 'rmdir .*\.updating'
[ -d "$prog/.updating" ] || fail "the installer removed a lock it did not own"
rmdir "$prog/.updating"
ok "the installer explains how to clear an abandoned lock"

echo "== update in place keeps the data"
out=$(installer 2>&1) || { echo "$out"; fail "update exited non-zero"; }
echo "$out"
echo "$out" | grep -q "Your data is kept" || fail "update did not say the data is kept"
echo "$out" | grep -q "Setup code" && fail "update showed a setup code although a password exists"
echo "$out" | grep -q "^  Open: *$url$" || fail "update forgot the port"
[ "$(status "$url/api/health")" = 200 ] || fail "health after update"
[ "$(login "$pw")" = 200 ] || fail "the password did not survive the update"
ok "update kept the port and the password"

echo "== an update to a longer install.sh, through the installed plainbook update"
# The installed install.sh replaces itself while it runs; the shell must keep reading the old one.
out=$(PLAINBOOK_DOWNLOAD_BASE=$base/longer "$cmd" update 2>&1) || { echo "$out"; fail "plainbook update exited non-zero"; }
echo "$out"
[ "$(echo "$out" | grep -c 'and running')" = 1 ] || fail "plainbook update did not run exactly once"
if echo "$out" | grep -qi -e 'syntax error' -e 'not found' -e 'unexpected'; then fail "plainbook update printed a shell error"; fi
grep -q 'padding for the update test' "$prog/install.sh" || fail "the longer install.sh was not installed"
[ "$(status "$url/api/health")" = 200 ] || fail "health after plainbook update"
[ "$(login "$pw")" = 200 ] || fail "the password did not survive plainbook update"
ok "plainbook update replaced its own install.sh with a longer one and ran once"

echo "== settings are read as data, never run"
cp "$conf/plainbook.env" "$conf/plainbook.env.orig"
# shellcheck disable=SC2016 # the $ signs are meant literally
odd='Tr0ub4dor&3 horse $1word;touch $HOME/pwned'
printf 'MONEYHUB_PASSWORD=%s\n' "$odd" >> "$conf/plainbook.env"
"$cmd" restart
[ "$(login "$odd")" = 200 ] || fail "a password with &, spaces, \$ and ; was not taken as written"
[ ! -e "$HOME/pwned" ] || fail "a settings value ran as a command"
cp "$conf/plainbook.env.orig" "$conf/plainbook.env"
# shellcheck disable=SC2016
quoted='quoted  pass $HOME'
printf 'MONEYHUB_PASSWORD="%s"\n' "$quoted" >> "$conf/plainbook.env"
"$cmd" restart
[ "$(login "$quoted")" = 200 ] || fail "a quoted value was not taken as written"
cp "$conf/plainbook.env.orig" "$conf/plainbook.env"
rm "$conf/plainbook.env.orig"
"$cmd" restart
# A password in the settings replaced the one made in the app for good, so it asks for setup again.
curl -s "$url/api/login" | grep -q '"auth":"setup"' || fail "emptying the password setting should ask for setup"
code=$("$cmd" setup-code | sed -n 's/^setup code \([A-Z0-9-]*\).*/\1/p')
[ "$(setup "$code" "$pw")" = 200 ] || fail "plainbook setup-code did not work"
[ "$(login "$pw")" = 200 ] || fail "sign-in with the password made again"
ok "values with &, spaces, \$ and ; are taken as written"

echo "== settings: export, space at the end, and the names the plainbook command uses itself"
cp "$conf/plainbook.env" "$conf/plainbook.env.orig"
alt=$((port + 1))
{ echo 'n=abc'; echo 'prog=/nonexistent'; echo 'conf=/nonexistent'; echo 'pb__prog=/nonexistent'
  printf 'export MONEYHUB_PORT=%s  \n' "$alt"; } >> "$conf/plainbook.env"
out=$("$cmd" --version 2>&1) || { echo "$out"; fail "plainbook --version with settings named n, prog and conf"; }
[ "$(echo "$out" | grep -c "skipped line [0-9]* of .*plainbook.env")" = 1 ] || { echo "$out"; fail "the pb__ setting, and only it, should be skipped"; }
"$cmd" restart
[ "$(status "http://127.0.0.1:$alt/api/health")" = 200 ] || fail "export MONEYHUB_PORT=N with a space after it was not used"
out=$(installer 2>&1) || { echo "$out"; fail "update with export MONEYHUB_PORT exited non-zero"; }
echo "$out" | grep -q "^  Open: *http://127.0.0.1:$alt$" || { echo "$out"; fail "the installer did not read export MONEYHUB_PORT"; }
out=$(installer --port "$port" 2>&1) || { echo "$out"; fail "update with --port exited non-zero"; }
echo "$out" | grep -q "^  Open: *$url$" || { echo "$out"; fail "--port did not move it back"; }
if grep -q "$alt" "$conf/plainbook.env"; then cat "$conf/plainbook.env"; fail "--port left the export line"; fi
cp "$conf/plainbook.env.orig" "$conf/plainbook.env"
rm "$conf/plainbook.env.orig"
"$cmd" restart
[ "$(login "$pw")" = 200 ] || fail "sign-in after the settings checks"
ok "the command and the installer both read 'export MONEYHUB_PORT=N ', and settings can't change the command's own variables"

echo "== stop and start"
"$cmd" stop
[ "$(status "$url/api/health")" != 200 ] || fail "still answering after plainbook stop"
"$cmd" start
[ "$(status "$url/api/health")" = 200 ] || fail "not answering after plainbook start"
ok "plainbook stop / start"

echo "== plainbook demo runs apart from the install"
demo=http://127.0.0.1:8152
"$cmd" demo > "$HOME/demo.log" 2>&1 &
demo_pid=$!
n=0; until [ "$(status "$demo/api/health")" = 200 ] || [ $n -ge 60 ]; do sleep 1; n=$((n + 1)); done
[ "$(status "$demo/api/health")" = 200 ] || { cat "$HOME/demo.log"; fail "the demo did not answer on $demo"; }
curl -s "$demo/api/login" | grep -q '"auth":"pin"' || fail "the demo should ask for its PIN, not this install's password"
[ "$(status -H 'Content-Type: application/json' -H "Origin: $demo" -d '{"pin":"demo"}' "$demo/api/login")" = 200 ] \
  || fail "the demo PIN did not work"
[ "$(login "$pw")" = 200 ] || fail "the app stopped working while the demo ran"
[ ! -e "$prog/data/demo" ] || fail "the demo wrote into this install's data folder"
kill -TERM "$demo_pid"
wait "$demo_pid" || true
[ "$(status "$demo/api/health")" != 200 ] || fail "the demo is still answering after it was stopped"
! ls -d "${TMPDIR:-/tmp}"/plainbook-demo.* >/dev/null 2>&1 || fail "the demo left its folder behind"
[ "$(status "$url/api/health")" = 200 ] || fail "stopping the demo stopped the app"
ok "plainbook demo: its own PIN and port, the app untouched, its folder deleted when stopped"

echo "== uninstall keeps the data"
out=$(installer --uninstall 2>&1) || { echo "$out"; fail "uninstall exited non-zero"; }
echo "$out"
sleep 1
[ "$(status "$url/api/health")" != 200 ] || fail "still answering after uninstall"
[ ! -e "$cmd" ] || fail "the plainbook command is still there"
[ ! -e "$prog/bin/moneyhub" ] && [ ! -L "$prog/bin/plainbook" ] || fail "the program is still there"
[ -f "$prog/data/hub.sqlite" ] || fail "uninstall removed the data"
ok "uninstall stopped it, removed the program and kept the data"

echo "== reinstall over a hand-made unit needs --force, and finds the old data"
mkdir -p "$(dirname "$unit")"
echo 'hand-made service file' > "$unit"
refused "not written by this installer" --port "$port"
[ "$(cat "$unit")" = 'hand-made service file' ] || fail "the refused reinstall changed the hand-made unit"
out=$(installer --force 2>&1) || { echo "$out"; fail "reinstall with --force exited non-zero"; }
if [ "$(cat "$prog/services")" = background ]; then
  rm "$unit"   # not used without systemd or launchd
else
  grep -q 'written by the Plainbook installer' "$unit" || fail "--force did not replace the hand-made unit"
fi
[ "$(login "$pw")" = 200 ] || fail "the password did not survive uninstall and reinstall"
ok "reinstall: stops at a hand-made unit, --force replaces it; same port, same password"

echo "== --delete-data refuses folders the installer did not make"
cp "$conf/$mark" "$prog/$mark.saved"
rm "$conf/$mark"
refused "deletes only folders this installer made" --uninstall --delete-data
echo "$out" | grep -qx "  $conf" || { echo "$out"; fail "the refusal did not name $conf"; }
[ "$(status "$url/api/health")" = 200 ] && [ -f "$conf/plainbook.env" ] && [ -e "$cmd" ] \
  || fail "the refused --delete-data changed something"
cp "$prog/$mark.saved" "$conf/$mark"
rm "$prog/$mark.saved"
ok "--delete-data stops, changing nothing, at a folder without the installer's mark"

echo "== uninstall --delete-data"
refused "nothing was removed" --uninstall --delete-data
[ -f "$prog/data/hub.sqlite" ] && [ -f "$cmd" ] || fail "unattended deletion changed something"
PLAINBOOK_CONFIRM_DELETE="$prog" installer --uninstall --delete-data
[ ! -e "$prog" ] || fail "$prog is still there"
[ ! -e "$HOME/.config/plainbook" ] || fail "settings are still there"
[ "$(status "$url/api/health")" != 200 ] || fail "still answering"
ok "--delete-data removed everything"
echo "ALL CHECKS PASSED"

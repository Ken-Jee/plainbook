#!/bin/sh
# Plainbook installer for Linux and macOS. No root needed; everything goes in your home folder.
#
#   curl -fsSL https://github.com/Ken-Jee/plainbook/releases/latest/download/install.sh | sh
#   curl -fsSL https://github.com/Ken-Jee/plainbook/releases/latest/download/install.sh | sh -s -- --port 8200
#
# Options:
#   --version vX.Y.Z   install that release instead of the latest (or a pre-release: v0.2.0-rc.1)
#   --port N           serve on 127.0.0.1:N (default 8151; kept from the last install)
#   --uninstall        stop Plainbook and remove the program; your data stays
#   --delete-data      with --uninstall: also delete your data, settings and bank key
#   --force            use folders that this installer did not make (see below)
# Run it again to update: the program is replaced, your data is kept.
#
# It downloads plainbook-<target>.tar.gz and SHA256SUMS from the GitHub release, checks the archive's
# SHA-256, and sets the app, the bank sync worker and the jobs worker to run in the background: systemd
# user services on Linux, LaunchAgents on macOS, or plain background processes where neither works.
# The installed `plainbook` command runs the app's command line with this install's settings, and
# `plainbook start|stop|restart|status|update|uninstall` controls it.
#
# It marks the folders it makes, and stops if your settings folder (~/.config/plainbook) or its program
# folder already exists without that mark, for example from a Plainbook you set up by hand: a second
# bank sync worker must not run on the same bank key. It also stops at a plainbook*.service unit or a
# local.plainbook.* LaunchAgent that it did not write. --force uses such folders and replaces such
# files anyway; --delete-data never deletes the folders, and --uninstall never touches the files.
#
# PLAINBOOK_DOWNLOAD_BASE=URL fetches the archive and SHA256SUMS from URL instead (for tests).
# PLAINBOOK_TARGET=x86_64-apple-darwin (or another archive's target) picks the download (for tests).
# PLAINBOOK_NO_BROWSER=1 skips opening the browser.
# All of the script is one { ... } block, so the shell reads it to the end before running any of it: a
# download cut short runs nothing, and an update can replace this file while it runs.
{
set -eu

REPO=Ken-Jee/plainbook
RELEASES="https://github.com/$REPO/releases"
DEFAULT_PORT=8151
NL='
'

say() { printf '%s\n' "$*"; }
die() { printf 'Plainbook: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() { sed -n '2,13s/^# \{0,1\}//p' "$0" 2>/dev/null || say "See https://github.com/$REPO#install"; }

unit_name() { if [ "$1" = app ]; then echo plainbook; else echo "plainbook-$1"; fi; }
label() { echo "local.plainbook.$1"; }
args_for() {
  case $1 in
    app) echo serve ;;
    sync) echo sync --watch ;;
    jobs) echo schedule --jobs push,receipts,backup,audit,uploads ;;
  esac
}

# Text in single quotes for sh, safe for any path.
shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
# An XDG folder from the environment, which the spec says to ignore unless it is an absolute path.
xdg() { case ${1:-} in /*) echo "$1" ;; *) echo "$2" ;; esac; }

# A MONEYHUB_PORT= line in the settings, with or without `export `, as the plainbook command reads it.
port_line='^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}MONEYHUB_PORT='
current_port() {
  p=''
  [ -f "$settings" ] && p=$(sed -n "s/${port_line}[\"']\{0,1\}\([0-9]*\).*/\2/p" "$settings" | tail -n 1)
  echo "${p:-$DEFAULT_PORT}"
}

# --- Folders this installer made -------------------------------------------------------------------
# Each folder the installer makes gets this file. Only marked folders are ever deleted, and an install
# stops at an unmarked one unless --force is given.
owner_file=.made-by-plainbook-installer
owned() { [ ! -L "$1" ] && [ -f "$1/$owner_file" ]; }
make_dir() {  # make_dir DIR: make DIR and mark it, or leave an existing DIR as it is
  [ -d "$1" ] && return 0
  mkdir -p "$1"
  printf 'This folder was made by the Plainbook installer; "--uninstall --delete-data" may delete it.\n' > "$1/$owner_file"
}

# The systemd unit or LaunchAgent this installer writes for a service, and whether a file is its own.
service_file() {
  if [ "$os" = mac ]; then echo "$agents/$(label "$1").plist"; else echo "$units/$(unit_name "$1").service"; fi
}
ours() { [ -f "$1" ] && [ ! -L "$1" ] && grep -q "$marker" "$1" 2>/dev/null; }

check_folders() {  # stop before touching a setup this installer did not make
  [ -z "$force" ] || return 0
  # Units and LaunchAgents are checked every time: the installer's own always carry its mark.
  foreign=''
  for s in $services; do
    f=$(service_file "$s")
    if [ -e "$f" ] || [ -L "$f" ]; then ours "$f" || foreign="$foreign$NL  $f"; fi
  done
  [ -z "$foreign" ] || die "these files were not written by this installer (perhaps a Plainbook you set up
by hand):$foreign
Nothing was changed. Move them aside, or run the installer again with --force to replace them."
  # An update of an install this installer made (perhaps with --force) needs no second look.
  [ ! -f "$prog/services" ] || return 0
  if [ -e "$conf" ] && ! owned "$conf"; then
    if [ -f "$conf/bank.key" ]; then
      die "$conf already holds a bank key from a Plainbook that this installer did not set up.
A second bank sync worker must not run on it, so nothing was changed. Stop that Plainbook first and
move the folder aside, or run the installer again with --force to use it as it is."
    fi
    die "$conf already exists and this installer did not make it (perhaps a Plainbook you set up by
hand). Nothing was changed. Move it aside, or run the installer again with --force to use it as it is."
  fi
  if [ -e "$prog" ] && ! owned "$prog"; then
    die "$prog already exists and this installer did not make it. Nothing was changed. Move it aside, or
run the installer again with --force to use it as it is."
  fi
  if [ -e "$cmd" ] && ! grep -q "$marker" "$cmd" 2>/dev/null; then
    die "$cmd already exists and is not Plainbook's command. Nothing was changed. Move it aside, or run
the installer again with --force to replace it."
  fi
}

# --- Downloads -------------------------------------------------------------------------------------
# curl refuses a redirect to plain http. GNU Wget 1 has no option for that (its --https-only is only for
# recursive downloads), so this follows the redirects itself and stops at one that is not https.
# BusyBox wget (Alpine) CANNOT insist on https: it follows every redirect by itself, and may not check
# certificates either. There only the SHA-256 check in install() is left. It catches a damaged download, but
# not someone on the way who replaces SHA256SUMS as well. With curl installed, this path is not used.
fetch_wget() {  # fetch_wget URL FILE
  if [ -n "${PLAINBOOK_DOWNLOAD_BASE:-}" ] || ! wget --help 2>&1 | grep -q max-redirect; then
    wget -q -O "$2" "$1"
    return
  fi
  # Wget2 (Fedora) can insist, but reports success when it refuses a redirect: then there is no file.
  if wget --version 2>&1 | grep -q Wget2; then
    wget -q --https-only -O "$2" "$1" && [ -s "$2" ]
    return
  fi
  url=$1 hops=0
  while [ $hops -lt 10 ]; do
    case $url in
      https://*) ;;
      *) say "Plainbook: the download was sent on to an address that is not https: $url" >&2; return 1 ;;
    esac
    if said=$(LC_ALL=C wget -S --max-redirect=0 -O "$2" "$url" 2>&1); then return 0; fi
    url=$(printf '%s\n' "$said" | tr -d '\r' | sed -n 's/^ *[Ll]ocation: *\([^ ]*\).*/\1/p' | tail -n 1)
    [ -n "$url" ] || { printf '%s\n' "$said" | tail -n 3 >&2; return 1; }
    hops=$((hops + 1))
  done
  return 1
}

fetch() {  # fetch URL FILE
  if have curl; then
    if [ -n "${PLAINBOOK_DOWNLOAD_BASE:-}" ]; then
      curl -fsSL --retry 3 --proto '=https,http,file' -o "$2" "$1"
    else
      curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$2" "$1"
    fi
  elif have wget; then fetch_wget "$1" "$2"
  else die "this needs curl or wget to download Plainbook"
  fi
}

sha256() {
  if have sha256sum; then sha256sum "$1" | cut -d ' ' -f 1
  elif have shasum; then shasum -a 256 "$1" | cut -d ' ' -f 1
  elif have openssl; then openssl dgst -sha256 -r "$1" | cut -d ' ' -f 1
  else die "this needs sha256sum, shasum or openssl to check the download"
  fi
}

http_status() {  # the HTTP status of a local URL, or 000 when nothing answers; never through a proxy
  if have curl; then curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 3 "$1" 2>/dev/null || true
  elif (unset http_proxy HTTP_PROXY all_proxy ALL_PROXY; wget -q -O /dev/null -T 3 "$1") 2>/dev/null; then echo 200
  else echo 000
  fi
}

port_in_use() {
  if have curl; then
    curl -s --noproxy '*' -o /dev/null --max-time 2 "http://127.0.0.1:$1/" 2>/dev/null; [ $? -ne 7 ]
  else
    [ "$(http_status "http://127.0.0.1:$1/")" != 000 ]
  fi
}

target() {
  case $(uname -m) in
    x86_64|amd64) cpu=x86_64 ;;
    aarch64|arm64) cpu=aarch64 ;;
    *) die "there is no Plainbook download for this processor ($(uname -m)) yet" ;;
  esac
  if [ "$os" = mac ]; then
    # A shell running under Rosetta reports x86_64 on an Apple silicon Mac.
    [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = 1 ] && cpu=aarch64
    echo "$cpu-apple-darwin"
  else
    echo "$cpu-unknown-linux-musl"
  fi
}

# --- Services --------------------------------------------------------------------------------------
systemd_ok() {
  have systemctl || return 1
  [ -d /run/systemd/system ] || return 1
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    # Shells started with su or sudo often miss this; the user's manager may still be there.
    [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$(id -u)" ] || return 1
    XDG_RUNTIME_DIR="/run/user/$(id -u)"
    export XDG_RUNTIME_DIR
    systemctl --user show-environment >/dev/null 2>&1 || return 1
  fi
}

launchd_ok() { launchctl print "gui/$(id -u)" >/dev/null 2>&1; }

pick_mode() {  # sets mode (not in a subshell: systemd_ok may set XDG_RUNTIME_DIR)
  if [ "${PLAINBOOK_SERVICES:-}" = background ]; then mode=background
  elif [ "$os" = linux ] && systemd_ok; then mode=systemd
  elif [ "$os" = mac ] && launchd_ok; then mode=launchd
  else mode=background
  fi
}

recorded_mode() { cat "$prog/services" 2>/dev/null || true; }

linger_on() { [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)" = yes ]; }

write_systemd() {
  # systemd reads " and \ in ExecStart as quoting; refuse rather than guess.
  case $cmd in *'"'*|*\\*|*"$NL"*) die "your home folder's path has a \", \\ or line break, which systemd can't take" ;; esac
  # systemd expands % and $ in ExecStart, so double them.
  exe=$(printf '%s' "$cmd" | sed -e 's/%/%%/g' -e 's/\$/$$/g')
  mkdir -p "$units"
  for s in $services; do
    cat > "$units/$(unit_name "$s").service" <<EOF
# Plainbook $s, $marker.
[Unit]
Description=Plainbook ($s)
Documentation=https://github.com/$REPO

[Service]
ExecStart="$exe" $(args_for "$s")
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
EOF
  done
}

write_launchd() {
  make_dir "$logs"
  mkdir -p "$agents"
  for s in $services; do
    args=''
    for a in $(args_for "$s"); do args="$args<string>$a</string>"; done
    cat > "$agents/$(label "$s").plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!-- Plainbook $s, $marker. -->
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$(label "$s")</string>
  <key>ProgramArguments</key><array><string>$(xml "$cmd")</string>$args</array>
  <key>EnvironmentVariables</key><dict><key>HOME</key><string>$(xml "$HOME")</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>Umask</key><integer>63</integer>
  <key>StandardOutPath</key><string>$(xml "$logs/$s.log")</string>
  <key>StandardErrorPath</key><string>$(xml "$logs/$s.log")</string>
</dict>
</plist>
EOF
  done
}

running() {  # running PID: the process exists and is not a zombie waiting to be reaped
  kill -0 "$1" 2>/dev/null || return 1
  [ ! -r "/proc/$1/stat" ] || ! grep -q '^[0-9]* (.*) Z' "/proc/$1/stat" 2>/dev/null
}

proc_start() {  # when PID started, to tell it from a later process that got the same PID
  if [ -r "/proc/$1/stat" ]; then sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d ' ' -f 20
  else ps -p "$1" -o lstart= 2>/dev/null || true
  fi
}

pid_alive() {  # pid_alive FILE: the process in FILE is still the Plainbook program that was started
  [ -f "$1" ] || return 1
  pid=$(sed -n 1p "$1" 2>/dev/null) || return 1
  case $pid in ''|0*|*[!0-9]*) return 1 ;; esac
  running "$pid" || return 1
  started_at=$(sed -n 2p "$1" 2>/dev/null)
  [ -z "$started_at" ] || [ "$(proc_start "$pid")" = "$started_at" ] || return 1
  if [ -r "/proc/$pid/cmdline" ]; then tr '\0' ' ' < "/proc/$pid/cmdline"
  else ps -p "$pid" -o args= 2>/dev/null
  fi | grep -q -e moneyhub -e plainbook
}

start_services() {  # start_services MODE
  case $1 in
    systemd)
      for s in $services; do systemctl --user enable --quiet "$(unit_name "$s").service"; done
      # Clear systemd's crash-loop guard first: several restarts close together would trip it.
      for s in $services; do systemctl --user reset-failed "$(unit_name "$s").service" 2>/dev/null || true; done
      for s in $services; do systemctl --user start "$(unit_name "$s").service"; done ;;
    launchd)
      for s in $services; do
        launchctl print "gui/$(id -u)/$(label "$s")" >/dev/null 2>&1 && continue
        # Right after a bootout, bootstrap can fail for a moment.
        n=0
        until launchctl bootstrap "gui/$(id -u)" "$agents/$(label "$s").plist" 2>/dev/null; do
          n=$((n + 1))
          if [ $n -ge 5 ]; then
            launchctl load -w "$agents/$(label "$s").plist" || die "macOS refused to start Plainbook ($s); see $logs"
            break
          fi
          sleep 1
        done
      done ;;
    background)
      mkdir -p "$prog/run"
      make_dir "$logs"
      for s in $services; do
        pidfile="$prog/run/$s.pid"
        pid_alive "$pidfile" && continue
        # shellcheck disable=SC2046 # args_for gives separate words on purpose
        if have setsid; then
          setsid nohup "$cmd" $(args_for "$s") >> "$logs/$s.log" 2>&1 < /dev/null &
        else
          nohup "$cmd" $(args_for "$s") >> "$logs/$s.log" 2>&1 < /dev/null &
        fi
        printf '%s\n%s\n' "$!" "$(proc_start "$!")" > "$pidfile"
      done ;;
  esac
}

wait_stopped() {
  n=0
  while running "$1" && [ $n -lt 20 ]; do sleep 1; n=$((n + 1)); done
  ! running "$1"
}

stop_services() {  # stop_services MODE [SERVICES]: all three, or those named
  list=${2-$services}
  case $1 in
    systemd)
      systemd_ok || { say "Cannot reach the systemd user manager."; return 1; }
      for s in $list; do
        unit="$(unit_name "$s").service"
        pid=$(systemctl --user show --all -p MainPID --value "$unit") || return 1
        systemctl --user stop "$unit" || return 1
        # An unloaded unit can lose its MainPID property. Check the PID we saw
        # before stopping, and reject a restart or an unreachable manager.
        status=$(systemctl --user is-active "$unit") || :
        case $status in
          inactive|failed) ;;
          *) say "Cannot confirm $unit stopped (state: ${status:-unknown})."; return 1 ;;
        esac
        case $pid in
          0|'') ;;
          *[!0-9]*) say "Could not read the process ID for $unit."; return 1 ;;
          *) wait_stopped "$pid" || { say "$unit is still running (PID $pid)."; return 1; } ;;
        esac
      done ;;
    launchd)
      launchd_ok || return 1
      for s in $list; do
        job="gui/$(id -u)/$(label "$s")"
        if details=$(launchctl print "$job" 2>/dev/null); then
          pid=$(printf '%s\n' "$details" | awk '$1=="pid" && $2=="=" { print $3; exit }')
          launchctl bootout "$job" || return 1
          [ -z "$pid" ] || wait_stopped "$pid" || return 1
          if launchctl print "$job" >/dev/null 2>&1; then return 1; fi
        fi
      done ;;
    background)
      for s in $list; do
        pidfile="$prog/run/$s.pid"
        if pid_alive "$pidfile"; then
          kill "$pid" 2>/dev/null || ! running "$pid" || return 1
          wait_stopped "$pid" || return 1
        fi
        rm -f "$pidfile" || return 1
      done ;;
    *) return 1 ;;
  esac
}

remove_services() {  # remove_services MODE: stop and remove the services this installer set up
  case $1 in
    background) stop_services background; return 0 ;;
  esac
  # Only units and LaunchAgents that this installer wrote: a hand-made plainbook.service stays as it is.
  units_ours=''
  for s in $services; do ! ours "$(service_file "$s")" || units_ours="$units_ours $s"; done
  [ -n "$units_ours" ] || return 0
  stop_services "$1" "$units_ours"
  case $1 in
    systemd)
      for s in $units_ours; do
        systemctl --user disable --quiet "$(unit_name "$s").service" 2>/dev/null || true
        rm -f "$(service_file "$s")"
      done
      systemctl --user daemon-reload 2>/dev/null || true ;;
    launchd)
      for s in $units_ours; do rm -f "$(service_file "$s")"; done ;;
  esac
  removed=1
}

show_status() {
  mode=$(recorded_mode)
  [ -n "$mode" ] || die "Plainbook is not installed here"
  case $mode in
    systemd) systemctl --user --no-pager status plainbook plainbook-sync plainbook-jobs 2>&1 | grep -E '●|Active:' || true ;;
    launchd) for s in $services; do
               if launchctl print "gui/$(id -u)/$(label "$s")" >/dev/null 2>&1; then say "$s: loaded"; else say "$s: not loaded"; fi
             done ;;
    background) for s in $services; do
                  if pid_alive "$prog/run/$s.pid"; then say "$s: running"; else say "$s: stopped"; fi
                done ;;
  esac
  p=$(current_port)
  say "http://127.0.0.1:$p/api/health: $(http_status "http://127.0.0.1:$p/api/health")"
}

service_pids() {
  for s in $services; do
    case $mode in
      systemd)
        unit="$(unit_name "$s").service"
        systemctl --user is-active --quiet "$unit" || return 1
        pid=$(systemctl --user show -p MainPID --value "$unit") || return 1 ;;
      launchd)
        pid=$(launchctl print "gui/$(id -u)/$(label "$s")" 2>/dev/null | awk '$1=="pid" && $2=="=" { print $3; exit }') ;;
      background) pid_alive "$prog/run/$s.pid" || return 1 ;;
    esac
    case $pid in ''|0|*[!0-9]*) return 1 ;; esac
    running "$pid" || return 1
    echo "$pid"
  done
}

upgrading() { (pid_alive "$data/upgrading"); }  # a new program is saving a copy of the data and upgrading it

wait_healthy() {  # two consecutive healthy samples with the same app, sync and jobs processes
  n=0 previous='' waited=0
  while [ $n -lt 60 ]; do
    if upgrading; then
      # A large database on a slow computer takes a while. That time does not count.
      [ $waited -gt 0 ] || say "Saving a copy of your data, then upgrading it. This can take a few minutes..."
      [ $waited -lt "${PLAINBOOK_UPGRADE_WAIT:-900}" ] || return 1
      waited=$((waited + 1)) n=$((n - 1)) previous=''
    elif [ "$(http_status "http://127.0.0.1:$1/api/health")" = 200 ] && current=$(service_pids); then
      [ "$current" != "$previous" ] || return 0
      previous=$current
    else
      previous=''
      if [ "$mode" = background ] && [ $n -ge 2 ] && ! service_pids >/dev/null; then return 1; fi
    fi
    sleep 1
    n=$((n + 1))
  done
  return 1
}

where_logs() {
  case $1 in
    systemd) echo "journalctl --user -u plainbook -u plainbook-sync -u plainbook-jobs" ;;
    *) echo "the logs in $logs" ;;
  esac
}

# --- The command line ------------------------------------------------------------------------------
write_command() {
  mkdir -p "$bindir"
  {
    printf "#!/bin/sh\n# Plainbook's command line, %s (running it again rewrites this file).\n" "$marker"
    printf 'pb__prog=%s\npb__conf=%s\npb__port=%s\n' "$(shq "$prog")" "$(shq "$conf")" "$DEFAULT_PORT"
    cat <<'EOF'
case "${1:-}" in
  help) case "${2:-}" in ''|start|stop|restart|status|update|uninstall) ;; *) exec "$pb__prog/bin/plainbook" "$@" ;; esac ;;
esac
case "${1:-}" in
  ''|-h|--help|help)
    echo 'plainbook start | stop | restart | status   control the app and its two background workers'
    echo 'plainbook update | uninstall                 run the installer again, or remove Plainbook'
    echo 'plainbook demo                               try it with made-up data on port 8152; your own data is not touched'
    echo "plainbook COMMAND ...                        any other Plainbook command, with this install's settings,"
    echo '                                             for example: plainbook setup-code, plainbook backup'
    echo
    exec "$pb__prog/bin/plainbook" --help ;;
  start|stop|restart|status|update|uninstall) pb__action=$1; shift; exec sh "$pb__prog/install.sh" "--$pb__action" "$@" ;;
esac

# Settings files hold NAME=value lines, read as data, never run: a value is taken as written (one pair
# of quotes around it is dropped, and so is space at either end), so $, &, ; and spaces need no
# escaping. # starts a comment line. This script's own variables start with pb__, which settings can't.
pb__cr=$(printf '\r')
pb__load() {
  [ -f "$1" ] || return 0
  pb__n=0
  while IFS= read -r pb__line || [ -n "$pb__line" ]; do
    pb__n=$((pb__n + 1))
    pb__line=${pb__line%"$pb__cr"}
    pb__line=${pb__line#"${pb__line%%[![:space:]]*}"}
    pb__line=${pb__line%"${pb__line##*[![:space:]]}"}
    case $pb__line in
      ''|'#'*) continue ;;
      export[[:space:]]*) pb__line=${pb__line#export}; pb__line=${pb__line#"${pb__line%%[![:space:]]*}"} ;;
    esac
    pb__name=${pb__line%%=*}
    case $pb__line in *=*) ;; *) pb__name='' ;; esac
    case $pb__name in
      ''|[0-9]*|*[!A-Za-z0-9_]*|pb__*) echo "plainbook: skipped line $pb__n of $1 (not NAME=value)" >&2; continue ;;
    esac
    pb__value=${pb__line#*=}
    case $pb__value in \"*\"|\'*\') pb__value=${pb__value#?}; pb__value=${pb__value%?} ;; esac
    export "$pb__name=$pb__value"
  done < "$1"
}

# plainbook demo: made-up data in a new folder, deleted when the demo stops, on a port of its own and with
# none of this install's settings (no password, no alerts, no bank key or sync helper: HOME is that folder).
if [ "${1:-}" = demo ]; then
  shift
  pb__app=$(MONEYHUB_PORT=$pb__port; pb__load "$pb__conf/plainbook.env" 2>/dev/null; printf '%s' "$MONEYHUB_PORT")
  pb__dport=8152
  [ "$pb__app" != 8152 ] || pb__dport=8153
  pb__tmp=$(mktemp -d "${TMPDIR:-/tmp}/plainbook-demo.XXXXXX") || { echo "plainbook demo: could not make a temporary folder" >&2; exit 1; }
  pb__pid=''
  pb__stop() {
    trap '' INT TERM HUP
    if [ -n "$pb__pid" ]; then kill "$pb__pid" 2>/dev/null; wait "$pb__pid" 2>/dev/null; fi
    chmod -R u+w "$pb__tmp" 2>/dev/null
    rm -r "$pb__tmp" 2>/dev/null
    exit "$1"
  }
  trap 'pb__stop 130' INT
  trap 'pb__stop 143' TERM
  trap 'pb__stop 129' HUP
  echo "Plainbook demo, with made-up data. Your own Plainbook and its data are not touched."
  echo "Press Ctrl-C to stop it; the demo's data is deleted then."
  env -i PATH="$PATH" HOME="$pb__tmp" TMPDIR="$pb__tmp" ${LANG+"LANG=$LANG"} ${LC_ALL+"LC_ALL=$LC_ALL"} ${TZ+"TZ=$TZ"} \
    MONEYHUB_DATA_DIR="$pb__tmp" MONEYHUB_BIND=127.0.0.1 MONEYHUB_PORT="$pb__dport" "$pb__prog/bin/plainbook" demo "$@" &
  pb__pid=$!
  wait "$pb__pid"
  pb__code=$?
  pb__pid=''
  [ "$pb__code" = 0 ] || echo "plainbook demo: it stopped. If port $pb__dport is busy, pick another: plainbook demo --port 8160" >&2
  pb__stop "$pb__code"
fi

MONEYHUB_DATA_DIR="$pb__prog/data" MONEYHUB_BIND=127.0.0.1 MONEYHUB_PORT=$pb__port
export MONEYHUB_DATA_DIR MONEYHUB_BIND MONEYHUB_PORT
pb__load "$pb__conf/plainbook.env"
# Bank keys: only the bank sync worker reads sync.env (the app refuses to start with them).
case "${1:-}" in sync|link) pb__load "$pb__conf/sync.env" ;; esac
exec "$pb__prog/bin/plainbook" "$@"
EOF
  } > "$cmd.new"
  chmod 755 "$cmd.new"
  mv -f "$cmd.new" "$cmd"
}

write_settings() {  # write_settings PORT
  make_dir "$conf"
  chmod 700 "$conf"
  if [ ! -f "$settings" ]; then
    cat > "$settings" <<EOF
# Plainbook settings for the app and its workers, one NAME=value per line. Values are taken as written:
# no quotes or escapes needed. Bank keys go in sync.env next to this file: only the bank sync worker
# reads it. Every setting: https://github.com/$REPO/blob/main/docs/reference.md#settings
# After a change, run: plainbook restart
MONEYHUB_PORT=$1
EOF
  elif [ "$(current_port)" != "$1" ]; then
    if grep -q "$port_line" "$settings"; then
      sed "s/$port_line.*/MONEYHUB_PORT=$1/" "$settings" > "$settings.new"
      mv -f "$settings.new" "$settings"
    else
      echo "MONEYHUB_PORT=$1" >> "$settings"
    fi
  fi
  chmod 600 "$settings"
}

open_browser() {
  [ -z "${PLAINBOOK_NO_BROWSER:-}" ] || return 0
  if [ "$os" = mac ]; then
    [ -z "${SSH_CONNECTION:-}" ] && open "$1" >/dev/null 2>&1 || true
  elif [ -n "${WSL_DISTRO_NAME:-}" ]; then
    have wslview && wslview "$1" >/dev/null 2>&1 &
  elif [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && have xdg-open; then
    xdg-open "$1" >/dev/null 2>&1 &
  fi
}

# Shorter to type when ~/.local/bin is on PATH.
cmd_hint() {
  case ":$PATH:" in
    *":$bindir:"*) echo plainbook ;;
    *) printf '%s' "$cmd" | sed "s|^$HOME/|~/|" ;;
  esac
}

# The version in a `moneyhub --version` line ("moneyhub 0.1.0"; "plainbook 0.1.0" also counts).
version_of() { sed -n -e 's/^moneyhub //p' -e 's/^plainbook //p'; }

# Keep a complete private copy of both sets of files. Live databases, bank keys and
# sync.env are never part of the switch.
install_files() {  # install_files ACTION
  for f in bin/moneyhub bin/plainbook install.sh LICENSE NOTICES services; do "$1" "$f" "$prog/$f"; done
  "$1" command "$cmd"
  "$1" plainbook.env "$settings"
  if [ "$mode" != background ]; then
    for s in $services; do "$1" "$(basename "$(service_file "$s")")" "$(service_file "$s")"; done
  fi
}

save_file() {
  if [ -f "$2" ] || [ -L "$2" ]; then cp -pP "$2" "$prior/$1"; fi
}

switch_file() {
  rm -f "$2.new"
  if [ -f "$source_dir/$1" ] || [ -L "$source_dir/$1" ]; then
    cp -pP "$source_dir/$1" "$2.new"
    mv -f "$2.new" "$2"
  else
    rm -f "$2"  # absent in the previous installation
  fi
}

prepare_install() {
  case $new_version in ''|*[!A-Za-z0-9.-]*) die "unexpected program version" ;; esac
  stage=$(mktemp -d "$prog/.update-$new_version.XXXXXX")
  next="$stage/new" prior="$stage/previous"
  mkdir -p "$next/bin" "$prior/bin" "$prog/bin" "$bindir"
  install_files save_file
  save_file VERSION "$prog/VERSION"
  cp "$new/moneyhub" "$next/bin/moneyhub"
  chmod 755 "$next/bin/moneyhub"
  ln -s moneyhub "$next/bin/plainbook"
  for f in install.sh LICENSE NOTICES; do cp "$new/$f" "$next/$f"; chmod 644 "$next/$f"; done
  echo "$mode" > "$next/services"
  echo "$new_version" > "$next/VERSION"
  if [ -f "$settings" ]; then cp "$settings" "$next/plainbook.env"; fi
  (settings="$next/plainbook.env"; write_settings "$port")
  (cmd="$next/command"; write_command)
  case $mode in
    systemd) mkdir -p "$units"; (units=$next; write_systemd) ;;
    launchd) mkdir -p "$agents"; (agents=$next; write_launchd) ;;
  esac
  [ "$("$next/bin/moneyhub" --version | version_of)" = "$new_version" ] || die "staged program did not run"
  sh -n "$next/command"
  sh -n "$next/install.sh"
}

recover_install() {
  if [ "$phase" = starting ]; then
    stop_services "$mode" || die "could not stop all new services. Keep $stage and stop them before retrying."
    # A different binary may already have migrated the databases.
    if [ ! -f "$prior/bin/moneyhub" ] || [ "$(sha256 "$prior/bin/moneyhub")" != "$binary_hash" ]; then
      say "Plainbook $new_version is installed, but it is stopped. Your data is still in $data."
      say "  Try again:     $(cmd_hint) start"
      say "  See why:       $(where_logs "$mode")"
      copy=$(ls -td "$data"/backups/moneyhub-before-v"$new_version"-* 2>/dev/null | head -n 1)
      if [ -n "$copy" ]; then say "  Saved copy:    $copy"; fi
      say "  Older program: $stage/previous. Restore the saved copy before you go back to it:"
      say "                 https://github.com/$REPO/blob/main/docs/install.md#go-back-to-the-older-version"
      exit 1
    fi
    phase=switching
  fi
  if [ "$phase" = switching ]; then
    source_dir=$prior
    install_files switch_file
    switch_file VERSION "$prog/VERSION"
    if [ "$mode" = systemd ]; then systemctl --user daemon-reload; fi
  fi
  if [ -n "$old_mode" ]; then
    start_services "$old_mode"
    if [ "$phase" != stopping ]; then
      wait_healthy "$old_port" || die "check the previous services with $(cmd_hint) status and keep $stage"
      say "The previous version and settings are back in use."
    fi
  fi
}

finish_install() {
  trap - EXIT HUP INT TERM
  rm -r "$tmp" ${tmp2:+"$tmp2"} 2>/dev/null || true
  if [ -n "$phase" ]; then
    say "The update did not finish. If recovery fails, the saved files are in $stage."
    set +e
    (set -e; recover_install)
    recovered=$?
    set -e
    if [ "$recovered" != 0 ]; then stage=''; fi
  fi
  if [ -n "$locked" ]; then rmdir "$prog/.updating"; fi
  if [ -n "$stage" ]; then rm -r "$stage"; fi
  exit "$1"
}

# --- Actions -----------------------------------------------------------------------------------------
install() {
  if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ] && [ -z "${PLAINBOOK_ALLOW_ROOT:-}" ]; then
    die "run this without sudo: Plainbook installs for your own user and needs no root"
  fi
  if ! have tar || ! have gzip; then die "this needs tar and gzip to unpack the download"; fi
  check_folders
  tgt=${PLAINBOOK_TARGET:-$(target)}
  asset="plainbook-$tgt.tar.gz"
  if [ -n "${PLAINBOOK_DOWNLOAD_BASE:-}" ]; then base=${PLAINBOOK_DOWNLOAD_BASE%/}
  elif [ -n "$version" ]; then base="$RELEASES/download/$version"
  else base="$RELEASES/latest/download"
  fi

  tmp=$(mktemp -d 2>/dev/null || mktemp -d -t plainbook)
  tmp2='' stage='' phase='' locked=''
  trap 'finish_install "$?"' EXIT
  trap 'exit 1' HUP INT TERM
  say "Downloading Plainbook${version:+ $version} for $tgt..."
  fetch "$base/$asset" "$tmp/$asset" || die "could not download $base/$asset"
  fetch "$base/SHA256SUMS" "$tmp/SHA256SUMS" || die "could not download $base/SHA256SUMS"
  want=$(awk -v f="$asset" '$2 == f || $2 == "*" f { print $1 }' "$tmp/SHA256SUMS")
  [ -n "$want" ] || die "SHA256SUMS has no line for $asset"
  [ "$(sha256 "$tmp/$asset")" = "$want" ] || die "the download is damaged or was changed (SHA-256 mismatch); nothing was installed"
  (cd "$tmp" && gzip -dc "$asset" | tar -xf -) || die "could not unpack $asset"
  new="$tmp/plainbook-$tgt"
  new_version=$("$new/moneyhub" --version 2>/dev/null | version_of)
  if [ -z "$new_version" ]; then
    # The temporary folder may not allow running programs (mounted noexec); try once from home.
    tmp2=$(mktemp -d "$HOME/.plainbook-download.XXXXXX")
    cp "$new/moneyhub" "$tmp2/moneyhub"
    new_version=$("$tmp2/moneyhub" --version 2>/dev/null | version_of)
    [ -n "$new_version" ] || die "the downloaded program does not run on this computer; nothing was changed"
  fi

  umask 077
  make_dir "$prog"
  if ! mkdir "$prog/.updating" 2>/dev/null; then
    [ -d "$prog/.updating" ] || die "could not create the update lock in $prog. Check the folder permissions."
    die "another update may be running. Wait for it to finish. If it was interrupted and no update is running, run this command and then retry:
  rmdir $(shq "$prog/.updating")"
  fi
  locked=1
  old_version=$(cat "$prog/VERSION" 2>/dev/null || true)
  old_mode=$(recorded_mode)
  old_port=$(current_port)
  [ -n "$port" ] || port=$old_port
  # Use the manager that owns the running services.
  case $old_mode in
    '') pick_mode ;;
    systemd|launchd|background) mode=$old_mode ;;
    *) die "unknown service manager in $prog/services" ;;
  esac
  mkdir -p "$data"
  [ "$os" = mac ] || make_dir "$logs"
  chmod 700 "$prog" "$data"
  prepare_install
  binary_hash=$(sha256 "$next/bin/moneyhub")
  [ -n "$binary_hash" ] || die "could not check the staged program"
  if [ -n "$old_mode" ]; then
    phase=stopping
    stop_services "$old_mode" || die "could not stop all previous services. Check $(cmd_hint) status before retrying."
  fi
  phase=stopped
  if port_in_use "$port"; then
    die "something else is using port $port. Run the installer again with another port: ... | sh -s -- --port $((port + 1))"
  fi
  phase=switching
  source_dir=$next
  install_files switch_file
  if [ "$mode" = systemd ]; then systemctl --user daemon-reload; fi
  phase=starting
  start_services "$mode"
  url="http://127.0.0.1:$port"
  if ! wait_healthy "$port"; then
    if upgrading; then
      # Stopping it now would only make it start over.
      switch_file VERSION "$prog/VERSION"
      phase=''
      die "Plainbook $new_version is installed and still upgrading your data. Leave it running, and open $url later. To check on it: $(cmd_hint) status"
    fi
    die "the app or a worker did not start. See $(where_logs "$mode")"
  fi
  switch_file VERSION "$prog/VERSION"
  phase=''

  code_line=$("$cmd" setup-code 2>&1 || true)
  code=$(printf '%s\n' "$code_line" | sed -n 's/^setup code \([A-Z0-9-]*\).*/\1/p')

  say ""
  if [ -z "$old_version" ]; then say "Plainbook $new_version is installed and running."
  elif [ "$old_version" = "$new_version" ]; then say "Plainbook $new_version is reinstalled and running. Your data is kept."
  else say "Plainbook is updated from $old_version to $new_version and running. Your data is kept."
  fi
  say ""
  say "  Open:        $url"
  if [ -n "$code" ]; then
    say "  Setup code:  $code   (enter it once, to create your password)"
  elif grep -q '^MONEYHUB_NO_AUTH=1' "$settings" 2>/dev/null; then
    say "  Sign-in is off (MONEYHUB_NO_AUTH=1 in $settings): anyone who can use this computer can open it."
  elif printf '%s' "$code_line" | grep -q "server's settings"; then
    say "  Sign in with the password or PIN in $settings"
  else
    say "  Sign in with your password."
  fi
  say ""
  c=$(cmd_hint)
  case $mode in
    systemd)
      if linger_on; then
        say "It starts by itself when this computer starts."
      elif loginctl enable-linger --no-ask-password >/dev/null 2>&1; then
        say "It starts by itself when this computer starts (lingering is now on for $(id -un))."
      else
        say "It starts by itself when you sign in. To keep it running while you're signed out: sudo loginctl enable-linger $(id -un)"
      fi ;;
    launchd) say "It starts by itself when you sign in to this Mac." ;;
    background) say "It won't start by itself after a restart on this system. Start it again with: $c start" ;;
  esac
  say "Update: run the same line again. Stop: $c stop. Remove: $c uninstall"
  open_browser "$url"
}

confirm() {
  # Unattended deletion needs a second, explicit confirmation tied to this folder.
  [ "${PLAINBOOK_CONFIRM_DELETE:-}" != "$prog" ] || return 0
  (exec </dev/tty) 2>/dev/null || return 1
  printf '%s [y/N] ' "$1" > /dev/tty
  read -r answer < /dev/tty || return 1
  case $answer in [Yy]*) return 0 ;; *) return 1 ;; esac
}

uninstall() {
  if [ -n "$delete_data" ]; then
    # Check first, so that a refusal changes nothing.
    keep=''
    for d in "$prog" "$conf"; do
      if [ -e "$d" ] || [ -L "$d" ]; then owned "$d" || keep="$keep$NL  $d"; fi
    done
    [ -z "$keep" ] || die "--delete-data deletes only folders this installer made, and these it did not:$keep
Nothing was removed. Delete them yourself if you mean to, or run --uninstall without --delete-data."
    say "This deletes $prog (including your data) and $conf (settings and bank key)."
    confirm "Delete Plainbook and both folders?" \
      || die "nothing was removed"
  fi
  mode=$(recorded_mode)
  # The program folder is this installer's when it carries the mark or the install record (an install
  # made with --force has only the record).
  if [ -n "$mode" ] || owned "$prog"; then prog_ours=1; else prog_ours=''; fi
  if [ -n "$mode" ]; then
    remove_services "$mode"
  else
    # No record: still clear what an earlier install left behind, but only what it wrote.
    if [ "$os" = linux ] && systemd_ok; then remove_services systemd; fi
    if [ "$os" = mac ]; then remove_services launchd; fi
    [ -z "$prog_ours" ] || remove_services background
  fi
  if ours "$cmd"; then rm -f "$cmd"; removed=1; fi
  if [ -n "$prog_ours" ]; then
    for f in bin/plainbook bin/moneyhub bin/moneyhub.new install.sh install.sh.new LICENSE NOTICES VERSION services; do rm -f "$prog/$f"; done
    for d in "$prog/bin" "$prog/run"; do [ ! -d "$d" ] || rmdir "$d" 2>/dev/null || true; done
    removed=1
  fi
  if owned "$logs"; then rm -r "$logs" 2>/dev/null || true; fi
  if [ -z "$removed" ] && [ -z "$delete_data" ]; then
    say "Found no Plainbook that this installer set up here, so nothing was removed."
    [ ! -e "$prog" ] || say "$prog was left as it is: this installer did not make it."
    return 0
  fi
  if [ -n "$delete_data" ]; then
    left=''
    for d in "$prog" "$conf"; do
      [ -e "$d" ] || continue
      chmod -R u+w "$d" 2>/dev/null || true
      rm -r "$d" 2>/dev/null || true
      [ ! -e "$d" ] || left="$left$NL  $d"
    done
    [ -z "$left" ] || die "Plainbook is stopped and removed, but these could not be deleted:$left"
    say "Plainbook is removed, with your data, settings and bank key."
  else
    say "Plainbook is removed. Your data is kept in $data"
    say "and your settings in $conf. To delete them too, run the installer with --uninstall --delete-data."
  fi
  if [ "$mode" = systemd ] && linger_on; then
    say "Lingering stays on for $(id -un); to turn it off: loginctl disable-linger"
  fi
}

main() {
  action=install version='' port='' delete_data='' force='' removed=''
  while [ $# -gt 0 ]; do
    case $1 in
      --version) [ $# -ge 2 ] || die "--version needs a value, like v0.1.0"; version=$2; shift ;;
      --version=*) version=${1#*=} ;;
      --port) [ $# -ge 2 ] || die "--port needs a number"; port=$2; shift ;;
      --port=*) port=${1#*=} ;;
      --uninstall) action=uninstall ;;
      --delete-data) delete_data=1 ;;
      --force) force=1 ;;
      --update) action=install ;;
      --start|--stop|--restart|--status) action=${1#--} ;;
      -h|--help) usage; exit 0 ;;
      *) die "unknown option $1 (try --help)" ;;
    esac
    shift
  done
  case $version in
    '') ;;
    *[!A-Za-z0-9.-]*) die "--version wants a release like v0.1.0, not '$version'" ;;
    *) printf '%s\n' "$version" | grep -Eq '^v?[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z][0-9A-Za-z.-]*)?$' \
         || die "--version wants a release like v0.1.0, not '$version'"
       version=v${version#v} ;;
  esac
  case $port in
    '') ;;
    0*|*[!0-9]*|??????*) die "--port wants a number from 1 to 65535, not '$port'" ;;
    *) [ "$port" -le 65535 ] || die "--port wants a number from 1 to 65535, not '$port'" ;;
  esac
  [ -z "$delete_data" ] || [ "$action" = uninstall ] || die "--delete-data only goes with --uninstall"
  [ -n "${HOME:-}" ] && [ -d "$HOME" ] || die "HOME is not set to a folder"

  case $(uname -s) in
    Linux) os=linux ;;
    Darwin) os=mac ;;
    MINGW*|MSYS*|CYGWIN*) die "on Windows, run this in PowerShell instead: irm $RELEASES/latest/download/install.ps1 | iex" ;;
    *) die "this installer supports Linux and macOS, not $(uname -s). See https://github.com/$REPO/blob/main/docs/install.md" ;;
  esac
  if [ "$os" = mac ]; then
    prog="$HOME/Library/Application Support/Plainbook"
    logs="$HOME/Library/Logs/Plainbook"
  else
    prog="$(xdg "${XDG_DATA_HOME:-}" "$HOME/.local/share")/plainbook"
    logs="$prog/logs"
  fi
  data="$prog/data"
  conf="$HOME/.config/plainbook"   # also where the sync worker keeps the bank key, by default
  settings="$conf/plainbook.env"
  bindir="$HOME/.local/bin"
  cmd="$bindir/plainbook"
  units="$(xdg "${XDG_CONFIG_HOME:-}" "$HOME/.config")/systemd/user"
  agents="$HOME/Library/LaunchAgents"
  services="app sync jobs"
  marker="written by the Plainbook installer"

  case $action in
    install) install ;;
    uninstall) uninstall ;;
    start|restart)
      mode=$(recorded_mode)
      [ -n "$mode" ] || die "Plainbook is not installed here"
      [ "$action" = start ] || stop_services "$mode"
      start_services "$mode"
      p=$(current_port)
      if ! wait_healthy "$p"; then
        ! upgrading || die "Plainbook is still upgrading your data. Leave it running, and open http://127.0.0.1:$p later."
        die "Plainbook did not answer on port $p. See $(where_logs "$mode")"
      fi
      say "Plainbook is running at http://127.0.0.1:$p" ;;
    stop)
      mode=$(recorded_mode)
      [ -n "$mode" ] || die "Plainbook is not installed here"
      stop_services "$mode"
      say "Plainbook is stopped. Start it again with: $(cmd_hint) start" ;;
    status) show_status ;;
  esac
}

main "$@"; exit
}

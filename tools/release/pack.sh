#!/bin/sh
# Pack one release archive: plainbook-<target>.tar.gz with the program (as plainbook, and as moneyhub, its old
# name), the installer and the license files.
# Usage: tools/release/pack.sh TARGET PATH/TO/moneyhub PATH/TO/NOTICES OUTDIR
set -eu
target=$1 bin=$2 notices=$3 out=$4
cd "$(dirname "$0")/../.."
root=$(pwd)
version=$(sed -n 's/^version = "\(.*\)"/\1/p' rust/crates/server/Cargo.toml | head -n 1)
got=$("$bin" --version 2>/dev/null || true)
case $target in *-linux-*) [ "$got" = "moneyhub $version" ] || { echo "pack.sh: $bin says '$got', expected 'moneyhub $version'" >&2; exit 1; } ;; esac
stage=$(mktemp -d)
trap 'rm -r "$stage"' EXIT
dir=$stage/plainbook-$target
mkdir "$dir"
cp "$bin" "$dir/moneyhub"
cp "$notices" "$dir/NOTICES"
cp "$root/LICENSE" "$root/install.sh" "$dir/"
chmod 755 "$dir/moneyhub" "$dir/install.sh"
ln -s moneyhub "$dir/plainbook"
mkdir -p "$out"
out=$(cd "$out" && pwd)
# Owned by root in the archive, whoever packed it.
if tar --version 2>/dev/null | grep -q GNU; then owner='--owner=0 --group=0'; else owner='--uid 0 --gid 0'; fi
# shellcheck disable=SC2086 # two flags on purpose
(cd "$stage" && tar $owner --numeric-owner -cf - "plainbook-$target") | gzip -n -9 > "$out/plainbook-$target.tar.gz"
echo "wrote $out/plainbook-$target.tar.gz ($version)"

#!/bin/sh
# Fail unless a release archive holds the program under both names: plainbook, and moneyhub (its old name,
# kept for scripts), with plainbook a link to moneyhub, next to install.sh, LICENSE and NOTICES.
# Usage: tools/release/check-archive.sh PATH/TO/plainbook-<target>.tar.gz
set -eu
archive=${1:?usage: tools/release/check-archive.sh ARCHIVE}
top=$(basename "$archive" .tar.gz)
list=$(gzip -dc "$archive" | tar -tvf -)
for f in moneyhub install.sh LICENSE NOTICES; do
  printf '%s\n' "$list" | grep -q "^-.* $top/$f\$" || { echo "check-archive.sh: $archive has no file $top/$f" >&2; exit 1; }
done
printf '%s\n' "$list" | grep -q "^l.* $top/plainbook -> moneyhub\$" \
  || { echo "check-archive.sh: $archive has no link $top/plainbook -> moneyhub" >&2; exit 1; }
echo "$archive holds plainbook and moneyhub"

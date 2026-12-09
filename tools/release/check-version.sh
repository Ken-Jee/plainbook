#!/bin/sh
# Fail unless the release tag (v0.1.0) matches the version in rust/crates/server/Cargo.toml (0.1.0),
# which is what `plainbook --version` prints.
# Usage: tools/release/check-version.sh TAG
set -eu
cd "$(dirname "$0")/../.."
tag=${1:?usage: tools/release/check-version.sh TAG}
version=$(sed -n 's/^version = "\(.*\)"/\1/p' rust/crates/server/Cargo.toml | head -n 1)
[ "$tag" = "v$version" ] || { echo "tag $tag does not match the program's version $version (rust/crates/server/Cargo.toml)" >&2; exit 1; }
echo "tag $tag matches version $version"

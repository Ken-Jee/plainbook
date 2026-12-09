#!/bin/sh
# Build the static Linux release program for this machine's CPU, in Docker, and pack it.
# Usage: tools/release/build-linux.sh OUTDIR
# Writes OUTDIR/<arch>/{moneyhub,NOTICES} (amd64 or arm64; the image build reads these)
# and OUTDIR/plainbook-<target>.tar.gz (what install.sh downloads).
set -eu
out=${1:?usage: tools/release/build-linux.sh OUTDIR}
cd "$(dirname "$0")/../.."
case $(uname -m) in
  x86_64|amd64) arch=amd64 target=x86_64-unknown-linux-musl ;;
  aarch64|arm64) arch=arm64 target=aarch64-unknown-linux-musl ;;
  *) echo "build-linux.sh: unsupported CPU $(uname -m)" >&2; exit 1 ;;
esac
jobs=${CARGO_BUILD_JOBS:-$(nproc 2>/dev/null || echo 2)}
DOCKER_BUILDKIT=1 docker build --target static-bin --build-arg "CARGO_BUILD_JOBS=$jobs" \
  --output "type=local,dest=$out/$arch" .
tools/release/pack.sh "$target" "$out/$arch/moneyhub" "$out/$arch/NOTICES" "$out"

#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ( $1 != portal-web && $1 != operator-dashboard ) || ! $2 =~ ^sha256:[a-f0-9]{64}$ ]]; then
  echo "Usage: $0 {portal-web|operator-dashboard} sha256:<image-digest>" >&2
  exit 2
fi

app=$1
digest=$2
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
image="ghcr.io/cloud4-final/jammy-application/$app@$digest"
out="$root/build/$app"
mkdir -p "$out"
tmp=$(mktemp -d "$out/.fetch.XXXXXX")
container=""
cleanup() {
  if [[ -n "$container" ]]; then
    docker rm "$container" >/dev/null
  fi
  rm -rf -- "$tmp"
}
trap cleanup EXIT
docker pull --platform linux/arm64 "$image"
container=$(docker create --platform linux/arm64 "$image")
docker cp "$container:/$app" "$tmp/app"
file -b "$tmp/app" | grep -Eq 'ELF 64-bit.*ARM aarch64'
install -m 755 "$root/lambda/web/run.sh" "$tmp/run.sh"
chmod 755 "$tmp/app"
(
  cd "$tmp"
  shasum -a 256 app run.sh > SHA256SUMS
  shasum -a 256 -c SHA256SUMS
)
mv "$tmp/app" "$tmp/run.sh" "$tmp/SHA256SUMS" "$out/"

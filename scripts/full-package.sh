#!/usr/bin/env bash
# Make a self-contained sideload zip by adding the locally built Linux services
# to the official Decky CLI package.
set -euo pipefail
cd "$(dirname "$0")/.."

NAME=$(jq -r '.name' plugin.json)
SRC_ZIP="out/${NAME}.zip"
OUT="$PWD/Decky-musiczzz.full.zip"
[[ -f "$SRC_ZIP" ]] || { echo "missing $SRC_ZIP (build the plugin first)" >&2; exit 1; }
[[ -f target/release/player && -f target/release/provider ]] || {
  echo "missing target/release/player or provider (run scripts/build-rust.sh first)" >&2
  exit 1
}

python3 scripts/check-binaries.py target/release/player target/release/provider
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/zip/$NAME/bin"
unzip -q "$SRC_ZIP" -d "$work/zip"
cp target/release/player target/release/provider "$work/zip/$NAME/bin/"
chmod 0755 "$work/zip/$NAME/bin/player" "$work/zip/$NAME/bin/provider"
rm -rf "$work/zip/$NAME/README.md"
if [[ -f LICENSE-QPLAYER.md ]]; then
  cp LICENSE-QPLAYER.md "$work/zip/$NAME/LICENSE-QPLAYER.md"
fi
jq 'del(.remote_binary)' "$work/zip/$NAME/package.json" > "$work/package.json"
mv "$work/package.json" "$work/zip/$NAME/package.json"
rm -f "$OUT"
(cd "$work/zip" && zip -qr -X "$OUT" "$NAME")

echo "full-package: done -> $OUT"

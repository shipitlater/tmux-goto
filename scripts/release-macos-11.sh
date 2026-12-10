#!/bin/sh
# Run the same release assets on a macOS 11 machine over SSH.
# The caller has all four assets and SHA256SUMS in dist/. The remote machine
# needs Python 3, tmux 3.8, and support for both Apple architectures (Rosetta
# on arm64). Configure SSH keys and known_hosts on the calling runner.
set -eu

[ "$#" -eq 1 ] || { printf '%s\n' 'usage: release-macos-11.sh SSH_HOST' >&2; exit 1; }
host=$1
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
plugin_dir=$(CDPATH='' cd -- "$script_dir/.." && pwd)
cd "$plugin_dir"

for file in VERSION scripts/release-assets.sh scripts/release-linux-minimum.sh \
  dist/SHA256SUMS dist/tmux-goto-aarch64-apple-darwin \
  dist/tmux-goto-x86_64-apple-darwin dist/tmux-goto-aarch64-unknown-linux-gnu \
  dist/tmux-goto-x86_64-unknown-linux-gnu; do
  [ -f "$file" ] || { printf 'release-assets: missing %s\n' "$file" >&2; exit 1; }
done

archive=$(mktemp)
trap 'rm -f "$archive"' EXIT
tar -czf "$archive" VERSION scripts/release-assets.sh scripts/release-linux-minimum.sh \
  dist/SHA256SUMS dist/tmux-goto-aarch64-apple-darwin \
  dist/tmux-goto-x86_64-apple-darwin dist/tmux-goto-aarch64-unknown-linux-gnu \
  dist/tmux-goto-x86_64-unknown-linux-gnu

ssh -o BatchMode=yes -- "$host" 'set -eu
work=$(mktemp -d /tmp/tmux-goto-release.XXXXXXXX)
trap '\''rm -rf "$work"'\'' EXIT
tar -xzf - -C "$work"
cd "$work"
(cd dist && shasum -a 256 -c SHA256SUMS)
# Artifact downloads do not retain executable permissions.
chmod 0755 dist/tmux-goto-aarch64-apple-darwin dist/tmux-goto-x86_64-apple-darwin
sh scripts/release-assets.sh macos-11
(cd dist && shasum -a 256 -c SHA256SUMS)
' < "$archive"

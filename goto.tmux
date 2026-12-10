#!/bin/sh
# TPM entry point. The bootstrap verifies the pinned binary before install.
#
# run-shell opens view mode when this script exits non-zero, and TPM discards
# its output. Rejections print an English line on stderr and exit 0. Direct
# execution still leaves that line on stderr.

set -eu

plugin_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) || {
  echo "tmux-goto: cannot resolve the plugin directory" >&2
  exit 0
}

fail() {
  printf '%s\n' "$1" >&2
  exit 0
}

if [ "$#" -ne 0 ]; then
  # Not a TPM option rejection. A non-zero status would still open view mode
  # if this script were started with run-shell.
  fail "tmux-goto: unsupported arguments"
fi

exec sh "$plugin_dir/scripts/bootstrap-binary.sh"

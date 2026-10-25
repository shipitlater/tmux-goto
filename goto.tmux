#!/bin/sh
# TPM entry point. Resolve this plugin directory and Python 3.10+, then let
# Python validate settings and install or remove the picker binding.
#
# run-shell opens view mode when this script exits non-zero, and TPM discards
# its output. Rejections print an English line on stderr and exit 0. Direct
# execution still leaves that line on stderr.

set -eu

plugin_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || {
  echo "tmux-goto: cannot resolve the plugin directory" >&2
  exit 0
}

fail() {
  printf '%s\n' "$1" >&2
  exit 0
}

if ! command -v python3 >/dev/null 2>&1; then
  fail "tmux-goto: Python 3.10 or newer is required"
fi

python3_bin=$(command -v python3)
version=$("$python3_bin" -B -c 'import sys; print("%d.%d" % sys.version_info[:2])') || {
  fail "tmux-goto: Python 3.10 or newer is required"
}

major=${version%%.*}
minor=${version#*.}
minor=${minor%%.*}
case "$major" in
  ''|*[!0-9]*) fail "tmux-goto: Python 3.10 or newer is required" ;;
esac
case "$minor" in
  ''|*[!0-9]*) fail "tmux-goto: Python 3.10 or newer is required" ;;
esac
if [ "$major" -lt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -lt 10 ]; }; then
  fail "tmux-goto: Python 3.10 or newer is required"
fi

command=install
if [ "${1:-}" = "uninstall" ]; then
  command=uninstall
  shift
fi
if [ "$#" -ne 0 ]; then
  # Not a TPM option rejection. A non-zero status would still open view mode
  # if this script were started with run-shell.
  fail "tmux-goto: unsupported arguments"
fi

"$python3_bin" -B "$plugin_dir/tmux-goto.py" "$command" || exit 0

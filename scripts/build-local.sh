#!/bin/sh
# Build tmux-goto from this plugin checkout and place bin/tmux-goto.
#
# The plugin root is the parent of this script, resolved from the script's
# own path, so the caller's working directory does not matter. VERSION is
# read once before the build and that string is pinned. The build command is
# exactly: cargo build --release --locked --target-dir target
#
# The release binary is copied to a unique file under bin/, set to mode 0755,
# and accepted only when its --version stdout is the pinned VERSION plus one
# newline. Placement then uses scripts/place-binary.sh in local mode with no
# follow-up command. That script owns the shared lock, the VERSION recheck,
# and the rename. See its header for the lock protocol and the exit statuses
# this script passes through.
#
# Exit contract: any failure exits non-zero with one English line on stderr
# and leaves an existing bin/tmux-goto in place. Status 10, 11, and 13 are
# passed through from place-binary.sh. Other failures exit 1. SIGINT exits
# 130 and SIGTERM exits 143, with the line "tmux-goto: local build
# interrupted". Owned candidate files are removed. A placement lock this
# process does not own is not removed. Child processes this script spawned
# are killed and waited for.

set -eu

final_status=0
plugin_dir=
script_dir=
pinned=
candidate=
cargo_pid=
place_pid=
ver_pid=
ver_out=
ver_exp=
random_hex=

fail() {
  final_status=1
  printf '%s\n' "$1" >&2
  exit 1
}

kill_tree() {
  kt_root=$1
  if [ -z "$kt_root" ]; then
    return 0
  fi
  kt_members=$kt_root
  kt_guard=0
  while [ "$kt_guard" -lt 30 ]; do
    kt_guard=$((kt_guard + 1))
    kt_progress=0
    kt_snapshot=$kt_members
    for kt_pid in $kt_snapshot; do
      kt_kids=$(ps -A -o pid= -o ppid= 2>/dev/null | awk -v parent="$kt_pid" '$2 == parent { print $1 }' || true)
      for kt_kid in $kt_kids; do
        case " $kt_members " in
          *" $kt_kid "*) ;;
          *)
            kt_members="$kt_members $kt_kid"
            kt_progress=1
            ;;
        esac
      done
    done
    if [ "$kt_progress" -eq 0 ]; then
      break
    fi
  done
  for kt_pid in $kt_members; do
    kill "$kt_pid" 2>/dev/null || true
  done
  wait "$kt_root" 2>/dev/null || true
  return 0
}

read_version_file() {
  rv_path=$1
  if [ ! -f "$rv_path" ]; then
    return 1
  fi
  rv_text=$(cat -- "$rv_path" 2>/dev/null) || return 1
  rv_cr=$(printf '\r')
  rv_text=${rv_text%"$rv_cr"}
  printf '%s' "$rv_text"
}

do_cleanup() {
  if [ -n "$ver_pid" ]; then
    kill_tree "$ver_pid" || true
    ver_pid=
  fi
  if [ -n "$cargo_pid" ]; then
    kill_tree "$cargo_pid" || true
    cargo_pid=
  fi
  if [ -n "$place_pid" ]; then
    kill_tree "$place_pid" || true
    place_pid=
  fi
  if [ -n "$candidate" ] && [ -e "$candidate" ]; then
    rm -f -- "$candidate" || true
  fi
  if [ -n "$ver_out" ]; then
    rm -f -- "$ver_out" || true
  fi
  if [ -n "$ver_exp" ]; then
    rm -f -- "$ver_exp" || true
  fi
  return 0
}

on_interrupt() {
  final_status=$1
  printf '%s\n' "tmux-goto: local build interrupted" >&2
  exit "$final_status"
}

trap 'on_interrupt 130' INT
trap 'on_interrupt 143' TERM
trap 'do_cleanup; exit "$final_status"' EXIT

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || fail "tmux-goto: cannot resolve the plugin directory"
plugin_dir=$(CDPATH= cd -- "$script_dir/.." && pwd) || fail "tmux-goto: cannot resolve the plugin directory"

pinned=$(read_version_file "$plugin_dir/VERSION") || fail "tmux-goto: cannot read VERSION"
if [ -z "$pinned" ]; then
  fail "tmux-goto: cannot read VERSION"
fi

if ! cd -- "$plugin_dir"; then
  fail "tmux-goto: cannot enter the plugin directory"
fi

if ! mkdir -p -- "$plugin_dir/bin"; then
  fail "tmux-goto: cannot create the bin directory"
fi

cargo build --release --locked --target-dir target >/dev/null 2>&1 </dev/null &
cargo_pid=$!
set +e
wait "$cargo_pid"
cargo_rc=$?
set -e
cargo_pid=
if [ "$cargo_rc" -ne 0 ]; then
  fail "tmux-goto: local build failed"
fi

random_hex=$(od -An -N4 -tx4 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
if [ -z "$random_hex" ]; then
  random_hex=$$
fi
candidate="$plugin_dir/bin/.placing-$$-$random_hex"

if ! cp -- "$plugin_dir/target/release/tmux-goto" "$candidate" 2>/dev/null; then
  fail "tmux-goto: cannot copy the release binary"
fi

if ! chmod 0755 "$candidate" 2>/dev/null; then
  fail "tmux-goto: cannot set the candidate mode"
fi

ver_out="$plugin_dir/bin/.placing-$$.ver"
ver_exp="$plugin_dir/bin/.placing-$$.exp"
"$candidate" --version > "$ver_out" 2>/dev/null </dev/null &
ver_pid=$!
set +e
wait "$ver_pid"
ver_rc=$?
set -e
ver_pid=
if [ "$ver_rc" -ne 0 ]; then
  fail "tmux-goto: cannot execute the candidate"
fi
if ! printf '%s\n' "$pinned" > "$ver_exp"; then
  fail "tmux-goto: cannot execute the candidate"
fi
if ! cmp -s "$ver_exp" "$ver_out"; then
  fail "tmux-goto: candidate version does not match VERSION"
fi
rm -f -- "$ver_out" "$ver_exp" || true
ver_out=
ver_exp=

sh "$script_dir/place-binary.sh" local "$plugin_dir" "$pinned" "$candidate" &
place_pid=$!
set +e
wait "$place_pid"
place_status=$?
set -e
place_pid=
if [ "$place_status" -ne 0 ]; then
  final_status=$place_status
  exit "$place_status"
fi

final_status=0
exit 0

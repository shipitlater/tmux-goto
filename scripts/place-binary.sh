#!/bin/sh
# Shared binary placement for scripts/build-local.sh and the task 14 bootstrap.
#
# Usage:
#   place-binary.sh local|download PLUGIN_ROOT PINNED_VERSION CANDIDATE [--] [command [args...]]
#   place-binary.sh download PLUGIN_ROOT PINNED_VERSION -- [command [args...]]
#
# The caller creates CANDIDATE on the same filesystem as PLUGIN_ROOT/bin
# (the build and download paths use a unique name inside bin/), sets mode
# 0755, and checks that "CANDIDATE --version" writes PINNED_VERSION followed
# by one newline to stdout. This script does not chmod, download, checksum,
# or invoke install itself. A "--" before the optional command is not part of
# the command. Arguments after it, or after CANDIDATE when "--" is omitted,
# are executed directly, with no shell evaluation.
#
# The second form has no candidate. It is only valid in download mode. Inside
# the lock it re-reads VERSION and checks the existing bin/tmux-goto. When
# that binary already prints PINNED_VERSION, the optional command runs inside
# the same hold. When it does not, the lock is released and the script exits
# 15 with no stderr so the caller can download outside the lock. local mode
# cannot omit the candidate.
#
# Lock protocol
# - Mechanism: exclusive lock directory created with mkdir. The lock path is
#   PLUGIN_ROOT/.tmux-goto-place.lock. mkdir fails when the directory already
#   exists, so only one caller owns it. POSIX sh only. The flock command is
#   not used.
# - Acquire wait limit: LOCK_ACQUIRE_WAIT_SECONDS (30). A waiter retries about
#   once a second and gives up after that many seconds of sleep. The critical
#   section is the VERSION recheck, the download-mode check of an existing
#   binary, rename, and the optional command. Thirty seconds lets a waiter
#   outlast an install running inside that hold.
# - Ownership token: PLUGIN_ROOT/.tmux-goto-place.lock/owner. Line 1 is the
#   owner pid. Line 2 is that process's start time from `ps -o lstart=` run
#   with LC_ALL=C and TZ=UTC. Writers and readers pin both. LC_ALL=C alone
#   does not make the timestamp identical, because ps still formats lstart in
#   the process TZ. A waiter whose locale or timezone differs from the
#   owner's still sees one timestamp.
#   The token is written immediately after mkdir, by renaming a temporary file
#   into place. A lock with no token is treated as live until the wait limit
#   elapses, covering the owner still writing it.
# - Interrupt cleanup: EXIT, INT, and TERM kill and wait for child processes
#   this script spawned, remove this process's candidate and version temp
#   files, and remove the lock directory only when the owner token still
#   matches this pid and start time. A lock whose token does not match is
#   left in place. INT and TERM do not write a message; the caller owns the
#   user-facing line.
# - Orphan reclaim: the recorded owner is gone when kill -0 fails, when
#   `ps -o state=` shows a zombie (state Z; SIGKILL skipped its trap and
#   kill -0 still succeeds), or when the pid is alive but its start time
#   differs from the token. One waiter renames the lock directory to
#   PLUGIN_ROOT/.tmux-goto-place.reclaim.<pid>.<random>. That rename is the
#   step only one waiter can win. The winner reads the token again. If the
#   owner is a live process with the same start time, the directory is renamed
#   back and is not deleted. Otherwise the renamed directory is removed and
#   the waiter retries mkdir. A live owner is not stolen: a matching live pid
#   and start time is never deleted. If the lock disappears and a new owner
#   recreates it before the rename, the post-rename check sees that new live
#   token and puts the directory back.
# - PID reuse assumption: `ps -o lstart=` with LC_ALL=C and TZ=UTC stays the
#   same for the life of a process and changes when the kernel reuses a pid. kill -0
#   succeeding is not proof of ownership. A reused pid has a different start
#   time and may be reclaimed. A zombie is dead even though kill -0 succeeds.
#   If the start time cannot be read, a live kill -0 blocks reclaim until that
#   pid exits. That can delay placement. It does not take a live owner's lock.
#
# Exit status (stable; task 14 maps these at the goto.tmux boundary):
#   0   Renamed CANDIDATE onto bin/tmux-goto. The optional command, if any,
#       ran inside the lock and exited 0. The lock is released on the way out.
#   10  VERSION inside the lock differs from PINNED_VERSION. The candidate is
#       removed. Existing bin/tmux-goto is untouched. The optional command is
#       not run. Task 14 maps this to exit 0 and must not install.
#   11  The lock was not acquired within LOCK_ACQUIRE_WAIT_SECONDS. The
#       candidate is removed. The existing binary and any other owner's lock
#       are untouched. The optional command is not run. Task 14 maps this to
#       exit 0 and must not install.
#   12  download mode only: bin/tmux-goto already prints PINNED_VERSION. A
#       candidate, if one was passed, is removed and the existing bytes stay.
#       The optional command, if any, ran inside the lock and exited 0. No
#       stderr from this script. The no-candidate form uses this same outcome.
#   13  The candidate could not be renamed into place, or the arguments were
#       unusable. The candidate is removed when it is not bin/tmux-goto.
#       The existing binary is untouched. The optional command is not run.
#   14  The optional command exited non-zero after outcome 0 or 12. A rename
#       is not rolled back. The lock is released. This script writes no stderr
#       line; the command owns the message.
#   15  download mode, no candidate: VERSION still matches, but bin/tmux-goto
#       does not print PINNED_VERSION. The lock is released. The existing
#       binary is untouched. The optional command is not run. No stderr. The
#       caller may download outside the lock and call again with a candidate.
#   130 Interrupted by SIGINT. Owned temp files, the follow-up child, and an
#       owned lock are removed.
#   143 Interrupted by SIGTERM. Owned temp files, the follow-up child, and an
#       owned lock are removed.
#
# stdout is empty aside from whatever the optional command writes. Status 10,
# 11, and 13 each write one English line to stderr. Status 0, 12, and 14 write
# nothing from this script. local mode replaces bin/tmux-goto even when that
# file already prints PINNED_VERSION. download mode does not. A later caller
# whose pinned string differs from the VERSION file re-read inside the lock
# does not overwrite the binary a newer VERSION already placed. The lock stays
# held through the optional command and is released only after that command
# returns or this process is interrupted.

set -eu

LOCK_ACQUIRE_WAIT_SECONDS=30

final_status=0
mode=
plugin_dir=
pinned=
candidate=
omit_candidate=0
dest=
lock_dir=
lock_owned=0
my_lstart=
random_hex=
ver_pid=
ver_out=
ver_exp=
cmd_pid=
waited=0

finish() {
  final_status=$1
  if [ "$#" -ge 2 ]; then
    printf '%s\n' "$2" >&2
  fi
  exit "$final_status"
}

process_lstart() {
  # Pin locale and timezone. LC_ALL=C alone still follows the process TZ.
  LC_ALL=C TZ=UTC ps -p "$1" -o lstart= 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true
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

owner_is_live() {
  ol_pid=$1
  ol_lstart=$2
  case "$ol_pid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  if ! kill -0 "$ol_pid" 2>/dev/null; then
    return 1
  fi
  ol_state=$(ps -p "$ol_pid" -o state= 2>/dev/null | tr -d '[:space:]' || true)
  case "$ol_state" in
    Z*) return 1 ;;
  esac
  if [ -z "$ol_lstart" ]; then
    return 0
  fi
  ol_actual=$(process_lstart "$ol_pid")
  if [ -z "$ol_actual" ]; then
    return 0
  fi
  if [ "$ol_actual" = "$ol_lstart" ]; then
    return 0
  fi
  return 1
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

remove_candidate() {
  if [ -n "$candidate" ] && [ "$candidate" != "$dest" ] && [ -e "$candidate" ]; then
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

release_owned_lock() {
  if [ "$lock_owned" != 1 ]; then
    return 0
  fi
  lock_owned=0
  if [ ! -d "$lock_dir" ]; then
    return 0
  fi
  rel_pid=$(sed -n '1p' "$lock_dir/owner" 2>/dev/null || true)
  rel_lstart=$(sed -n '2p' "$lock_dir/owner" 2>/dev/null || true)
  if [ "$rel_pid" = "$$" ] && [ "$rel_lstart" = "$my_lstart" ]; then
    rm -rf -- "$lock_dir" || true
  fi
  return 0
}

do_cleanup() {
  if [ -n "$ver_pid" ]; then
    kill_tree "$ver_pid" || true
    ver_pid=
  fi
  if [ -n "$cmd_pid" ]; then
    kill_tree "$cmd_pid" || true
    cmd_pid=
  fi
  release_owned_lock || true
  remove_candidate || true
  return 0
}

write_owner_token() {
  wt_tmp="$lock_dir/owner.tmp.$$"
  if ! printf '%s\n%s\n' "$$" "$my_lstart" > "$wt_tmp"; then
    rm -f -- "$wt_tmp" || true
    return 1
  fi
  if ! mv -- "$wt_tmp" "$lock_dir/owner" 2>/dev/null; then
    rm -f -- "$wt_tmp" || true
    return 1
  fi
  return 0
}

reclaim_dead_lock() {
  rd_allow_missing=$1
  if [ ! -d "$lock_dir" ]; then
    return 1
  fi
  rd_pid=
  rd_lstart=
  if [ -f "$lock_dir/owner" ]; then
    rd_pid=$(sed -n '1p' "$lock_dir/owner" 2>/dev/null || true)
    rd_lstart=$(sed -n '2p' "$lock_dir/owner" 2>/dev/null || true)
    if owner_is_live "$rd_pid" "$rd_lstart"; then
      return 1
    fi
  else
    if [ "$rd_allow_missing" != 1 ]; then
      return 1
    fi
  fi
  rd_dest="$plugin_dir/.tmux-goto-place.reclaim.$$.$random_hex.$waited"
  if ! mv -- "$lock_dir" "$rd_dest" 2>/dev/null; then
    return 1
  fi
  rd_pid=
  rd_lstart=
  if [ -f "$rd_dest/owner" ]; then
    rd_pid=$(sed -n '1p' "$rd_dest/owner" 2>/dev/null || true)
    rd_lstart=$(sed -n '2p' "$rd_dest/owner" 2>/dev/null || true)
  fi
  if owner_is_live "$rd_pid" "$rd_lstart"; then
    if [ ! -e "$lock_dir" ]; then
      mv -- "$rd_dest" "$lock_dir" 2>/dev/null || true
    fi
    return 1
  fi
  rm -rf -- "$rd_dest" || true
  return 0
}

acquire_lock() {
  waited=0
  while :; do
    if mkdir "$lock_dir" 2>/dev/null; then
      if write_owner_token; then
        lock_owned=1
        return 0
      fi
      rm -rf -- "$lock_dir" || true
      return 1
    fi
    allow_missing=0
    if [ "$waited" -ge "$LOCK_ACQUIRE_WAIT_SECONDS" ]; then
      allow_missing=1
    fi
    if reclaim_dead_lock "$allow_missing"; then
      continue
    fi
    if [ "$waited" -ge "$LOCK_ACQUIRE_WAIT_SECONDS" ]; then
      return 1
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

same_device() {
  sd_a=$1
  sd_b=$2
  if [ "$(uname -s)" = "Darwin" ]; then
    sd_da=$(stat -f %d -- "$sd_a" 2>/dev/null) || return 1
    sd_db=$(stat -f %d -- "$sd_b" 2>/dev/null) || return 1
  else
    sd_da=$(stat -c %d -- "$sd_a" 2>/dev/null) || return 1
    sd_db=$(stat -c %d -- "$sd_b" 2>/dev/null) || return 1
  fi
  [ "$sd_da" = "$sd_db" ]
}

stdout_is_pinned() {
  sp_target=$1
  sp_expect=$2
  ver_out="$plugin_dir/bin/.placing-$$.ver"
  ver_exp="$plugin_dir/bin/.placing-$$.exp"
  ver_pid=
  "$sp_target" --version > "$ver_out" 2>/dev/null </dev/null &
  ver_pid=$!
  sp_rc=0
  set +e
  wait "$ver_pid"
  sp_rc=$?
  set -e
  ver_pid=
  if [ "$sp_rc" -ne 0 ]; then
    rm -f -- "$ver_out" "$ver_exp" || true
    ver_out=
    ver_exp=
    return 1
  fi
  if ! printf '%s\n' "$sp_expect" > "$ver_exp"; then
    rm -f -- "$ver_out" "$ver_exp" || true
    ver_out=
    ver_exp=
    return 1
  fi
  if ! cmp -s "$ver_exp" "$ver_out"; then
    rm -f -- "$ver_out" "$ver_exp" || true
    ver_out=
    ver_exp=
    return 1
  fi
  rm -f -- "$ver_out" "$ver_exp" || true
  ver_out=
  ver_exp=
  return 0
}

run_followup() {
  if [ "$#" -eq 0 ]; then
    return 0
  fi
  "$@" &
  cmd_pid=$!
  fu_rc=0
  set +e
  wait "$cmd_pid"
  fu_rc=$?
  set -e
  cmd_pid=
  if [ "$fu_rc" -ne 0 ]; then
    return 1
  fi
  return 0
}

if [ "$#" -lt 3 ]; then
  finish 13 "tmux-goto: cannot place the binary"
fi

mode_arg=$1
root_arg=$2
pinned=$3
shift 3

omit_candidate=0
cand_arg=
if [ "$#" -eq 0 ]; then
  finish 13 "tmux-goto: cannot place the binary"
fi
if [ "$1" = "--" ]; then
  omit_candidate=1
  shift
else
  cand_arg=$1
  shift
  if [ "$#" -ge 1 ]; then
    if [ "$1" = "--" ]; then
      shift
    fi
  fi
fi

if [ "$omit_candidate" -eq 0 ]; then
  cand_dir=$(CDPATH= cd -- "$(dirname -- "$cand_arg")" && pwd) || cand_dir=
  if [ -n "$cand_dir" ]; then
    cand_base=$(basename -- "$cand_arg") || cand_base=
    if [ -n "$cand_base" ]; then
      candidate="$cand_dir/$cand_base"
    fi
  fi
fi

plugin_dir=$(CDPATH= cd -- "$root_arg" && pwd) || plugin_dir=
if [ -n "$plugin_dir" ]; then
  dest="$plugin_dir/bin/tmux-goto"
  lock_dir="$plugin_dir/.tmux-goto-place.lock"
fi
if [ -z "$dest" ] && [ -n "$candidate" ]; then
  case "$candidate" in
    */bin/tmux-goto) dest=$candidate ;;
  esac
fi

my_lstart=$(process_lstart $$)
random_hex=$(od -An -N4 -tx4 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
if [ -z "$random_hex" ]; then
  random_hex=$$
fi

trap 'final_status=130; exit 130' INT
trap 'final_status=143; exit 143' TERM
trap 'do_cleanup; exit "$final_status"' EXIT

case "$mode_arg" in
  local|download) mode=$mode_arg ;;
  *) finish 13 "tmux-goto: cannot place the binary" ;;
esac

if [ -z "$plugin_dir" ]; then
  finish 13 "tmux-goto: cannot resolve the plugin directory"
fi
if [ -z "$pinned" ]; then
  finish 13 "tmux-goto: cannot place the binary"
fi
if [ "$omit_candidate" -eq 1 ]; then
  if [ "$mode" != "download" ]; then
    finish 13 "tmux-goto: cannot place the binary"
  fi
elif [ -z "$candidate" ] || [ ! -f "$candidate" ] || [ "$candidate" = "$dest" ]; then
  finish 13 "tmux-goto: cannot place the binary"
fi

if ! acquire_lock; then
  finish 11 "tmux-goto: timed out waiting for the placement lock"
fi

current=$(read_version_file "$plugin_dir/VERSION") || current=
if [ "$current" != "$pinned" ]; then
  finish 10 "tmux-goto: VERSION changed before the binary was placed"
fi

if [ "$omit_candidate" -eq 1 ]; then
  if [ -e "$dest" ] && stdout_is_pinned "$dest" "$pinned"; then
    if ! run_followup "$@"; then
      finish 14
    fi
    finish 12
  fi
  finish 15
fi

if [ "$mode" = "download" ] && [ -e "$dest" ]; then
  if stdout_is_pinned "$dest" "$pinned"; then
    remove_candidate || true
    if ! run_followup "$@"; then
      finish 14
    fi
    finish 12
  fi
fi

if [ ! -d "$plugin_dir/bin" ] || ! same_device "$candidate" "$plugin_dir/bin"; then
  finish 13 "tmux-goto: cannot place the binary"
fi

if ! mv -- "$candidate" "$dest" 2>/dev/null; then
  finish 13 "tmux-goto: cannot place the binary"
fi

if ! run_followup "$@"; then
  finish 14
fi

finish 0

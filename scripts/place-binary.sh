#!/bin/sh
# Shared binary placement for scripts/build-local.sh and the download bootstrap.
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
# - Mechanism: mkdir plus uniquely named owner tokens inside
#   PLUGIN_ROOT/.tmux-goto-place.lock. A caller enters only after publishing
#   its complete token and observing no other entries. POSIX sh only.
# - Acquire wait limit: LOCK_ACQUIRE_WAIT_SECONDS (30). A waiter retries about
#   once a second and gives up after that many seconds of sleep. The critical
#   section is the VERSION recheck, the download-mode check of an existing
#   binary, rename, and the optional command. Thirty seconds lets a waiter
#   outlast an install running inside that hold.
# - Ownership token: .tmux-goto-place.lock/owner.<pid>.<random>. Line 1 is the
#   owner pid. Line 2 is that process's start time from `ps -o lstart=` run
#   with LC_ALL=C and TZ=UTC. Writers and readers pin both. LC_ALL=C alone
#   does not make the timestamp identical, because ps still formats lstart in
#   the process TZ. A waiter whose locale or timezone differs from the
#   owner's still sees one timestamp.
#   The token is prepared beside the directory on the same filesystem and
#   atomically renamed into place after mkdir. An empty directory is left
#   alone until the wait limit.
#   If an empty directory is removed and recreated while a publisher is
#   paused, both publishers may place tokens there. Neither may enter while
#   the other's token exists; a conflicting publisher removes only its own
#   token and retries. A holder keeps its token through the entire hold.
# - Interrupt cleanup: EXIT, INT, and TERM kill and wait for child processes
#   this script spawned, remove this process's candidate and version temp
#   files, and remove only this process's token. rmdir removes the shared
#   directory only if empty. Other tokens are left in place. INT and TERM
#   do not write a message; the caller owns the
#   user-facing line.
# - Orphan reclaim: the recorded owner is gone when kill -0 fails, when
#   `ps -o state=` shows a zombie (state Z; SIGKILL skipped its trap and
#   kill -0 still succeeds), or when the pid is alive but its start time
#   differs from the token. Waiters unlink only that dead owner's uniquely
#   named token, then try rmdir on the shared directory. A delayed unlink
#   cannot touch a new owner's different token, and rmdir cannot remove a
#   directory containing it. No shared directory is renamed or recursively
#   deleted. The legacy `owner` token is also recognized for orphan recovery;
#   new callers never publish that reusable name.
# - PID reuse assumption: `ps -o lstart=` with LC_ALL=C and TZ=UTC stays the
#   same for the life of a process and changes when the kernel reuses a pid. kill -0
#   succeeding is not proof of ownership. A reused pid has a different start
#   time and may be reclaimed. A zombie is dead even though kill -0 succeeds.
#   If the start time cannot be read, a live kill -0 blocks reclaim until that
#   pid exits. That can delay placement. It does not take a live owner's lock.
#
# Exit status (stable; callers map these at the goto.tmux boundary):
#   0   Renamed CANDIDATE onto bin/tmux-goto. The optional command, if any,
#       ran inside the lock and exited 0. The lock is released on the way out.
#   10  VERSION inside the lock differs from PINNED_VERSION. The candidate is
#       removed. Existing bin/tmux-goto is untouched. The optional command is
#       not run. The bootstrap maps this to exit 0 and must not install.
#   11  The lock was not acquired within LOCK_ACQUIRE_WAIT_SECONDS. The
#       candidate is removed. The existing binary and any other owner's lock
#       are untouched. The optional command is not run. The bootstrap maps
#       this to exit 0 and must not install.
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
lock_created=0
owner_token=
owner_tmp=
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
  if [ -n "$owner_tmp" ]; then
    rm -f -- "$owner_tmp" || true
  fi
  return 0
}

release_owned_lock() {
  if [ "$lock_created" != 1 ]; then
    return 0
  fi
  lock_created=0
  rel_pid=$(sed -n '1p' "$owner_token" 2>/dev/null || true)
  rel_lstart=$(sed -n '2p' "$owner_token" 2>/dev/null || true)
  if [ "$rel_pid" = "$$" ] && [ "$rel_lstart" = "$my_lstart" ]; then
    rm -f -- "$owner_token" || true
  fi
  rmdir "$lock_dir" 2>/dev/null || true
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
  owner_tmp="$plugin_dir/.tmux-goto-place.owner.$$.$random_hex"
  if ! printf '%s\n%s\n' "$$" "$my_lstart" > "$owner_tmp"; then
    return 1
  fi
  if ! mv -- "$owner_tmp" "$owner_token" 2>/dev/null; then
    return 1
  fi
  owner_tmp=
  return 0
}

reclaim_dead_lock() {
  rd_allow_missing=$1
  if [ ! -d "$lock_dir" ]; then
    return 1
  fi
  rd_removed=0
  for rd_token in "$lock_dir/owner" "$lock_dir"/owner.*; do
    [ -f "$rd_token" ] || continue
    rd_pid=$(sed -n '1p' "$rd_token" 2>/dev/null || true)
    rd_lstart=$(sed -n '2p' "$rd_token" 2>/dev/null || true)
    if owner_is_live "$rd_pid" "$rd_lstart"; then
      continue
    fi
    rm -f -- "$rd_token" || return 1
    rd_removed=1
  done
  if [ "$rd_removed" = 1 ] || [ "$rd_allow_missing" = 1 ]; then
    rmdir "$lock_dir" 2>/dev/null && return 0
  fi
  return 1
}

acquire_lock() {
  waited=0
  while :; do
    if mkdir "$lock_dir" 2>/dev/null; then
      lock_created=1
      if write_owner_token; then
        al_conflict=0
        for al_entry in "$lock_dir"/*; do
          if [ "$al_entry" != "$owner_token" ]; then
            al_conflict=1
          fi
        done
        if [ "$al_conflict" = 0 ] && [ -f "$owner_token" ]; then
          return 0
        fi
      fi
      release_owned_lock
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
owner_token="$lock_dir/owner.$$.$random_hex"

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

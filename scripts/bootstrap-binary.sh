#!/bin/sh
# Download the pinned release binary and place bin/tmux-goto.
#
# The plugin root is the parent of this script, resolved from the script's
# own path, so the caller's working directory does not matter. VERSION is
# read once and that string is pinned. The Rust binary prints the same line
# followed by one newline.
#
# When bin/tmux-goto --version already matches, curl and checksum tools are
# not required and the network is not used. VERSION and the binary are read
# again inside the shared placement lock, and install runs there. If the
# binary no longer matches once the lock is held, the lock is released and
# this script falls through to the download below. The lock is not held
# during download. scripts/place-binary.sh owns the lock.
#
# The asset comes from uname -s and uname -m. Unsupported OS or architecture
# is not downloaded. origin is the stored remote.origin.url, normalized to a
# GitHub owner/repo. url.*.insteadOf is not applied. The asset URL is
# https://github.com/<owner>/<repo>/releases/download/v<VERSION>/<asset>
# and the sibling SHA256SUMS file. The release tag is the letter v plus the
# pinned VERSION string. There is no latest-release lookup and no cargo build
# fallback.
#
# curl --disable is the first curl argument. Both downloads share one 30
# second deadline. Each request gets the time still left as --max-time. When
# none is left, the next request is not started. An interrupt kills and
# reaps curl.
#
# The download is a unique file under bin/, not bin/tmux-goto. Checksum, mode
# 0755, and --version are checked before placement. place-binary.sh does not
# chmod and does not recheck the candidate. install is
#   place-binary.sh download ROOT PINNED CANDIDATE -- BIN/tmux-goto install
# and runs only inside the lock, and only for a verified candidate or for a
# binary the lock recheck already accepted.
#
# Any failure exits 0 with one English line on stderr and keeps the previous
# bin/tmux-goto. Success exits 0 and writes nothing to stdout. Placer statuses
# 10, 11, and 13 already wrote the line. Status 14 keeps the placed bytes and
# adds no second line. goto.tmux delegates to this script.

set -eu

final_status=0
plugin_dir=
script_dir=
pinned=
installed=
candidate=
sums_file=
asset=
hash_kind=
curl_pid=
hash_pid=
ver_pid=
place_pid=
place_status=0
curl_rc=0
ver_out=
ver_exp=
pre_out=
pre_exp=
hash_file=
curl_err=
deadline=0

fail() {
  final_status=0
  printf '%s\n' "$1" >&2
  exit 0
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

remove_temps() {
  if [ -n "$candidate" ] && [ "$candidate" != "$installed" ] && [ -e "$candidate" ]; then
    rm -f -- "$candidate" || true
  fi
  if [ -n "$sums_file" ]; then
    rm -f -- "$sums_file" || true
  fi
  if [ -n "$ver_out" ]; then
    rm -f -- "$ver_out" || true
  fi
  if [ -n "$ver_exp" ]; then
    rm -f -- "$ver_exp" || true
  fi
  if [ -n "$pre_out" ]; then
    rm -f -- "$pre_out" || true
  fi
  if [ -n "$pre_exp" ]; then
    rm -f -- "$pre_exp" || true
  fi
  if [ -n "$hash_file" ]; then
    rm -f -- "$hash_file" || true
  fi
  if [ -n "$curl_err" ]; then
    rm -f -- "$curl_err" || true
  fi
  return 0
}

do_cleanup() {
  if [ -n "$ver_pid" ]; then
    kill_tree "$ver_pid" || true
    ver_pid=
  fi
  if [ -n "$hash_pid" ]; then
    kill_tree "$hash_pid" || true
    hash_pid=
  fi
  if [ -n "$curl_pid" ]; then
    kill_tree "$curl_pid" || true
    curl_pid=
  fi
  if [ -n "$place_pid" ]; then
    kill_tree "$place_pid" || true
    place_pid=
  fi
  remove_temps || true
  return 0
}

on_interrupt() {
  final_status=0
  printf '%s\n' "tmux-goto: download interrupted" >&2
  exit 0
}

capture_version() {
  cv_target=$1
  cv_out=$2
  "$cv_target" --version > "$cv_out" 2>/dev/null </dev/null &
  ver_pid=$!
  cv_rc=0
  set +e
  wait "$ver_pid"
  cv_rc=$?
  set -e
  ver_pid=
  if [ "$cv_rc" -ne 0 ]; then
    return 1
  fi
  return 0
}

version_file_matches() {
  vm_out=$1
  vm_expect=$2
  vm_exp=$3
  if ! printf '%s\n' "$vm_expect" > "$vm_exp"; then
    return 1
  fi
  if ! cmp -s "$vm_exp" "$vm_out"; then
    return 1
  fi
  return 0
}

binary_matches() {
  bm_target=$1
  bm_expect=$2
  if [ ! -f "$bm_target" ] || [ ! -x "$bm_target" ]; then
    return 1
  fi
  pre_out="$plugin_dir/bin/.placing-$$.prever"
  pre_exp="$plugin_dir/bin/.placing-$$.preexp"
  if ! capture_version "$bm_target" "$pre_out"; then
    rm -f -- "$pre_out" "$pre_exp" || true
    pre_out=
    pre_exp=
    return 1
  fi
  if ! version_file_matches "$pre_out" "$bm_expect" "$pre_exp"; then
    rm -f -- "$pre_out" "$pre_exp" || true
    pre_out=
    pre_exp=
    return 1
  fi
  rm -f -- "$pre_out" "$pre_exp" || true
  pre_out=
  pre_exp=
  return 0
}

slug_part_ok() {
  sp=$1
  if [ -z "$sp" ] || [ "$sp" = "." ] || [ "$sp" = ".." ]; then
    return 1
  fi
  sp_rest=$sp
  while [ -n "$sp_rest" ]; do
    sp_c=$(printf '%.1s' "$sp_rest")
    case "$sp_c" in
      [ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-]) ;;
      *) return 1 ;;
    esac
    sp_rest=${sp_rest#"$sp_c"}
  done
  return 0
}

normalize_origin() {
  og_url=$1
  case "$og_url" in
    *[[:space:]]*|*\?*|*'#'*) return 1 ;;
  esac
  case "$og_url" in
    */) og_url=${og_url%/} ;;
  esac
  case "$og_url" in
    *.git) og_url=${og_url%.git} ;;
  esac
  og_path=
  case "$og_url" in
    https://*)
      og_rest=${og_url#https://}
      case "$og_rest" in
        *@*) og_rest=${og_rest#*@} ;;
      esac
      case "$og_rest" in
        */*)
          og_host=${og_rest%%/*}
          og_path=${og_rest#*/}
          ;;
        *) return 1 ;;
      esac
      if [ "$og_host" != "github.com" ]; then
        return 1
      fi
      ;;
    git@github.com:*)
      og_path=${og_url#git@github.com:}
      case "$og_path" in
        *'@'*|*':'*) return 1 ;;
      esac
      ;;
    *) return 1 ;;
  esac
  case "$og_path" in
    ''|*/*/*|*'/'*'/'*|*'/'|/*) return 1 ;;
  esac
  og_owner=${og_path%%/*}
  og_repo=${og_path#*/}
  if [ -z "$og_owner" ] || [ -z "$og_repo" ] || [ "$og_owner" = "$og_path" ]; then
    return 1
  fi
  if ! slug_part_ok "$og_owner"; then
    return 1
  fi
  if ! slug_part_ok "$og_repo"; then
    return 1
  fi
  printf '%s\n' "$og_owner/$og_repo"
  return 0
}

is_hex64() {
  hx=$1
  if [ "${#hx}" -ne 64 ]; then
    return 1
  fi
  case "$hx" in
    *[!0123456789abcdefABCDEF]*) return 1 ;;
  esac
  return 0
}

select_asset() {
  os_name=$(uname -s 2>/dev/null) || os_name=
  arch_name=$(uname -m 2>/dev/null) || arch_name=
  case "$os_name:$arch_name" in
    Darwin:arm64) asset=tmux-goto-aarch64-apple-darwin ;;
    Darwin:x86_64) asset=tmux-goto-x86_64-apple-darwin ;;
    Linux:aarch64) asset=tmux-goto-aarch64-unknown-linux-gnu ;;
    Linux:x86_64) asset=tmux-goto-x86_64-unknown-linux-gnu ;;
    *) fail "tmux-goto: unsupported platform" ;;
  esac
}

run_curl() {
  rc_url=$1
  rc_out=$2
  curl_rc=1
  rc_now=$(date +%s 2>/dev/null) || rc_now=
  case "$rc_now" in
    ''|*[!0-9]*)
      curl_rc=1
      return 0
      ;;
  esac
  rc_left=$((deadline - rc_now))
  if [ "$rc_left" -le 0 ]; then
    curl_rc=2
    return 0
  fi
  curl --disable \
    --proto '=https' \
    --proto-redir '=https' \
    --location \
    --fail \
    --connect-timeout 5 \
    --max-time "$rc_left" \
    --output "$rc_out" \
    -- \
    "$rc_url" \
    </dev/null >/dev/null 2>"$curl_err" &
  curl_pid=$!
  set +e
  wait "$curl_pid"
  curl_rc=$?
  set -e
  curl_pid=
  return 0
}

invoke_place() {
  sh "$script_dir/place-binary.sh" "$@" </dev/null &
  place_pid=$!
  set +e
  wait "$place_pid"
  place_status=$?
  set -e
  place_pid=
  return 0
}

finish_from_place() {
  case "$place_status" in
    0|12)
      final_status=0
      exit 0
      ;;
    10|11|13|14)
      final_status=0
      exit 0
      ;;
    130|143)
      fail "tmux-goto: download interrupted"
      ;;
    *)
      fail "tmux-goto: cannot place the binary"
      ;;
  esac
}

parse_sums() {
  sums_good=0
  sums_bad=0
  sums_hash=
  sums_cr=$(printf '\r')
  sums_suffix="  $asset"
  while IFS= read -r sums_line || [ -n "$sums_line" ]; do
    sums_line=${sums_line%"$sums_cr"}
    if [ -z "$sums_line" ]; then
      continue
    fi
    case "$sums_line" in
      *"$sums_suffix")
        sums_part=${sums_line%"$sums_suffix"}
        if is_hex64 "$sums_part"; then
          sums_good=$((sums_good + 1))
          sums_hash=$sums_part
        else
          sums_bad=$((sums_bad + 1))
        fi
        ;;
      *" $asset"|*"*$asset")
        sums_bad=$((sums_bad + 1))
        ;;
    esac
  done < "$sums_file"
  if [ "$sums_bad" -gt 0 ]; then
    fail "tmux-goto: checksum is malformed"
  fi
  if [ "$sums_good" -eq 0 ]; then
    fail "tmux-goto: checksum is missing"
  fi
  if [ "$sums_good" -gt 1 ]; then
    fail "tmux-goto: checksum is duplicated"
  fi
  return 0
}

trap 'on_interrupt' INT
trap 'on_interrupt' TERM
trap 'do_cleanup; exit "$final_status"' EXIT

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || fail "tmux-goto: cannot resolve the plugin directory"
plugin_dir=$(CDPATH= cd -- "$script_dir/.." && pwd) || fail "tmux-goto: cannot resolve the plugin directory"
installed="$plugin_dir/bin/tmux-goto"

pinned=$(read_version_file "$plugin_dir/VERSION") || fail "tmux-goto: cannot read VERSION"
if [ -z "$pinned" ]; then
  fail "tmux-goto: cannot read VERSION"
fi

if binary_matches "$installed" "$pinned"; then
  invoke_place download "$plugin_dir" "$pinned" -- "$installed" install
  if [ "$place_status" -ne 15 ]; then
    finish_from_place
  fi
fi

select_asset

origin=$(git -C "$plugin_dir" config --get remote.origin.url 2>/dev/null) || fail "tmux-goto: cannot read the plugin origin"
if [ -z "$origin" ]; then
  fail "tmux-goto: cannot read the plugin origin"
fi
slug=$(normalize_origin "$origin") || fail "tmux-goto: unsupported plugin origin"
if [ -z "$slug" ]; then
  fail "tmux-goto: unsupported plugin origin"
fi
owner=${slug%%/*}
repo=${slug#*/}

if ! command -v curl >/dev/null 2>&1; then
  fail "tmux-goto: curl is not available"
fi
if command -v sha256sum >/dev/null 2>&1; then
  hash_kind=sha256sum
elif command -v shasum >/dev/null 2>&1; then
  hash_kind=shasum
else
  fail "tmux-goto: checksum tool is not available"
fi

if ! mkdir -p -- "$plugin_dir/bin"; then
  fail "tmux-goto: cannot create the bin directory"
fi

random_hex=$(od -An -N4 -tx4 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
if [ -z "$random_hex" ]; then
  random_hex=$$
fi
candidate="$plugin_dir/bin/.placing-$$-$random_hex"
sums_file="$plugin_dir/bin/.placing-$$-$random_hex.sums"
curl_err="$plugin_dir/bin/.placing-$$.curlerr"
asset_url="https://github.com/$owner/$repo/releases/download/v$pinned/$asset"
sums_url="https://github.com/$owner/$repo/releases/download/v$pinned/SHA256SUMS"

now=$(date +%s 2>/dev/null) || fail "tmux-goto: download failed"
case "$now" in
  ''|*[!0-9]*) fail "tmux-goto: download failed" ;;
esac
deadline=$((now + 30))

run_curl "$sums_url" "$sums_file"
if [ "$curl_rc" -ne 0 ]; then
  fail "tmux-goto: download failed"
fi
run_curl "$asset_url" "$candidate"
if [ "$curl_rc" -ne 0 ]; then
  fail "tmux-goto: download failed"
fi

if [ ! -f "$sums_file" ] || [ ! -f "$candidate" ]; then
  fail "tmux-goto: download failed"
fi

parse_sums

hash_file="$plugin_dir/bin/.placing-$$.hash"
if [ "$hash_kind" = "sha256sum" ]; then
  sha256sum -- "$candidate" > "$hash_file" 2>/dev/null </dev/null &
else
  shasum -a 256 -- "$candidate" > "$hash_file" 2>/dev/null </dev/null &
fi
hash_pid=$!
hash_rc=0
set +e
wait "$hash_pid"
hash_rc=$?
set -e
hash_pid=
if [ "$hash_rc" -ne 0 ]; then
  fail "tmux-goto: cannot verify the checksum"
fi
got_line=$(cat -- "$hash_file" 2>/dev/null) || got_line=
got_hash=${got_line%%[[:space:]]*}
rm -f -- "$hash_file" || true
hash_file=
if ! is_hex64 "$got_hash"; then
  fail "tmux-goto: cannot verify the checksum"
fi
want_hash=$(printf '%s' "$sums_hash" | tr 'ABCDEF' 'abcdef')
got_hash=$(printf '%s' "$got_hash" | tr 'ABCDEF' 'abcdef')
if [ "$want_hash" != "$got_hash" ]; then
  fail "tmux-goto: checksum does not match"
fi

if ! chmod 0755 "$candidate" 2>/dev/null; then
  fail "tmux-goto: cannot set the candidate mode"
fi
mode_os=$(uname -s 2>/dev/null) || mode_os=
mode_now=
if [ "$mode_os" = "Darwin" ]; then
  mode_now=$(stat -f %OLp -- "$candidate" 2>/dev/null) || mode_now=
else
  mode_now=$(stat -c %a -- "$candidate" 2>/dev/null) || mode_now=
fi
case "$mode_now" in
  755|0755) ;;
  *) fail "tmux-goto: cannot set the candidate mode" ;;
esac

ver_out="$plugin_dir/bin/.placing-$$.ver"
ver_exp="$plugin_dir/bin/.placing-$$.exp"
if ! capture_version "$candidate" "$ver_out"; then
  fail "tmux-goto: cannot execute the candidate"
fi
if ! version_file_matches "$ver_out" "$pinned" "$ver_exp"; then
  fail "tmux-goto: candidate version does not match VERSION"
fi
rm -f -- "$ver_out" "$ver_exp" || true
ver_out=
ver_exp=

invoke_place download "$plugin_dir" "$pinned" "$candidate" -- "$installed" install
finish_from_place

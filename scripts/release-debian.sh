#!/bin/sh
# Build or execute one Linux release target inside Debian 10 (glibc 2.28).
#
# The outer script pins the image by digest and mounts this repository at
# /src. This file is POSIX sh and runs as root in that container.
#
# Actions:
#   compile TARGET   cross- or native-compile the release binary and test
#                    harnesses, then reject glibc symbol versions above 2.28
#   verify TARGET    native compile, cargo test --release, ABI check, and the
#                    minimum-environment smoke test of dist/tmux-goto-TARGET
#   execute TARGET   run already built test harnesses, then the ABI check and
#                    the minimum-environment smoke test. A skipped cargo test
#                    exits 1 after the smoke test.
#   smoke TARGET     ABI check and minimum-environment smoke test only. This
#                    does not run cargo test and does not report it as passed.
#
# Debian 10's tmux package is 2.8. This project requires tmux 3.8, so verify,
# execute, and smoke install that package and also build the pinned tmux 3.8
# source tarball against this image's glibc. /opt/tmux/bin is placed first on PATH.
# /usr/bin/tmux stays the distro package.

set -eu

TMUX_VERSION=3.8
TMUX_URL=https://github.com/tmux/tmux/releases/download/3.8/tmux-3.8.tar.gz
TMUX_SHA256=e79c699c7e949dccd0a4a125e17b8d1261e311b16979dbc8eb34542f3966d82e

action=${1:-}
target=${2:-}
plugin=/src

log() {
  printf '%s\n' "release-assets: $*"
}

fail() {
  printf '%s\n' "release-assets: $*" >&2
  exit 1
}

version_le() {
  vl_left=$1
  vl_right=$2
  vl_old=$IFS
  IFS=.
  # shellcheck disable=SC2086
  set -- $vl_left
  vl_a1=${1:-0}
  vl_a2=${2:-0}
  vl_a3=${3:-0}
  # shellcheck disable=SC2086
  set -- $vl_right
  vl_b1=${1:-0}
  vl_b2=${2:-0}
  vl_b3=${3:-0}
  IFS=$vl_old
  if [ "$vl_a1" -lt "$vl_b1" ]; then
    return 0
  fi
  if [ "$vl_a1" -gt "$vl_b1" ]; then
    return 1
  fi
  if [ "$vl_a2" -lt "$vl_b2" ]; then
    return 0
  fi
  if [ "$vl_a2" -gt "$vl_b2" ]; then
    return 1
  fi
  [ "$vl_a3" -le "$vl_b3" ]
}

chown_outputs() {
  if [ -z "${HOST_UID:-}" ]; then
    return 0
  fi
  chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" \
    "$plugin/target" "$plugin/dist" /home/builder /opt/tmux 2>/dev/null || true
}

trap chown_outputs EXIT

if [ -z "$action" ] || [ -z "$target" ]; then
  fail "usage: release-debian.sh compile|verify|execute|smoke TARGET"
fi

case "$action" in
  compile|verify|execute|smoke) ;;
  *) fail "unknown action $action" ;;
esac

case "$(uname -m)" in
  aarch64|arm64) host_arch=aarch64 ;;
  x86_64|amd64) host_arch=x86_64 ;;
  *) fail "unsupported container architecture $(uname -m)" ;;
esac

case "$target" in
  aarch64-unknown-linux-gnu) want_arch=aarch64 ;;
  x86_64-unknown-linux-gnu) want_arch=x86_64 ;;
  *) fail "unsupported Linux target $target" ;;
esac

if [ "$action" != compile ] && [ "$host_arch" != "$want_arch" ]; then
  fail "$action requires a container that can execute $target"
fi

log "image ${RELEASE_IMAGE:-unspecified}"
log "container $(uname -m) glibc $(ldd --version | awk 'NR == 1 { print $NF }')"
log "action $action target $target"

printf '%s\n' \
  "deb http://archive.debian.org/debian buster main" \
  "deb http://archive.debian.org/debian-security buster/updates main" \
  > /etc/apt/sources.list
mkdir -p /etc/apt/sources.list.d.off
for apt_extra in /etc/apt/sources.list.d/*; do
  if [ -e "$apt_extra" ]; then
    mv "$apt_extra" /etc/apt/sources.list.d.off/
  fi
done
printf '%s\n' 'Acquire::Check-Valid-Until "false";' > /etc/apt/apt.conf.d/99no-check-valid
apt-get update

packages="ca-certificates curl binutils"
case "$action" in
  compile|verify)
    packages="$packages build-essential pkg-config"
    ;;
esac
case "$action" in
  verify|execute|smoke)
    packages="$packages build-essential pkg-config python3 procps libevent-dev libncurses-dev bison tmux locales"
    ;;
esac
if [ "$host_arch" != "$want_arch" ]; then
  case "$want_arch" in
    aarch64) packages="$packages gcc-aarch64-linux-gnu libc6-dev-arm64-cross" ;;
    x86_64) packages="$packages gcc-x86-64-linux-gnu libc6-dev-amd64-cross" ;;
  esac
fi

# shellcheck disable=SC2086
apt-get install -y --no-install-recommends $packages

libc_version=$(dpkg-query -W -f '${Version}' libc6)
log "libc6 $libc_version"
case "$libc_version" in
  2.28-*) ;;
  *) fail "container libc6 is $libc_version, expected 2.28" ;;
esac

# Debian 10 keeps these in /bin. The release tests spawn /usr/bin/true and
# /usr/bin/touch.
for tool in true false touch sleep; do
  if [ ! -e "/usr/bin/$tool" ] && [ -e "/bin/$tool" ]; then
    ln -s "/bin/$tool" "/usr/bin/$tool"
  fi
done

if [ "$action" = verify ] || [ "$action" = execute ] || [ "$action" = smoke ]; then
  if ! locale -a 2>/dev/null | grep -qi 'en_US.utf8'; then
    printf '%s\n' 'en_US.UTF-8 UTF-8' >> /etc/locale.gen
    locale-gen
  fi
  export LANG=en_US.UTF-8
  export LC_ALL=en_US.UTF-8
  log "locale $LANG"
  if [ -x /usr/bin/tmux ]; then
    log "distro tmux $(/usr/bin/tmux -V) at /usr/bin/tmux"
  fi
fi

if [ "$host_arch" != "$want_arch" ]; then
  case "$want_arch" in
    aarch64)
      export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc
      export CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc
      export AR_aarch64_unknown_linux_gnu=aarch64-linux-gnu-ar
      log "linker $CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER"
      ;;
    x86_64)
      export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=x86_64-linux-gnu-gcc
      export CC_x86_64_unknown_linux_gnu=x86_64-linux-gnu-gcc
      export AR_x86_64_unknown_linux_gnu=x86_64-linux-gnu-ar
      log "linker $CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER"
      ;;
  esac
fi

prepare_rust() {
  export RUSTUP_HOME=/home/builder/.rustup
  export CARGO_HOME=/home/builder/.cargo
  export PATH="$CARGO_HOME/bin:$PATH"
  mkdir -p "$RUSTUP_HOME" "$CARGO_HOME"
  # rustup compares HOME with root's passwd entry and refuses a mismatch.
  if ! grep -q '^root:[^:]*:[^:]*:[^:]*:[^:]*:/home/builder:' /etc/passwd; then
    grep -v '^root:' /etc/passwd > /tmp/passwd.tail
    printf '%s\n' 'root:x:0:0:root:/home/builder:/bin/sh' | cat - /tmp/passwd.tail > /etc/passwd
    rm -f /tmp/passwd.tail
  fi
  if ! "$CARGO_HOME/bin/rustc" --version 2>/dev/null | grep -q ' 1\.99\.1 '; then
    log "installing rustup toolchain 1.99.1"
    curl --disable --proto '=https' --proto-redir '=https' --tlsv1.2 \
      --fail --location --connect-timeout 20 --max-time 180 \
      -o /tmp/rustup-init.sh https://sh.rustup.rs
    sh /tmp/rustup-init.sh -y --default-toolchain 1.99.1 --profile minimal --no-modify-path
    rm -f /tmp/rustup-init.sh
  fi
  # rust-toolchain.toml selects 1.99.1. --locked refuses a drifted lock file.
  rustup target add "$target"
  log "rustc $($CARGO_HOME/bin/rustc --version)"
  unset RUSTFLAGS
  unset CARGO_ENCODED_RUSTFLAGS
}

prepare_tmux() {
  export PATH="/opt/tmux/bin:$PATH"
  if [ -x /opt/tmux/bin/tmux ] && [ "$(/opt/tmux/bin/tmux -V)" = "tmux $TMUX_VERSION" ]; then
    log "using cached tmux $(/opt/tmux/bin/tmux -V)"
    return 0
  fi
  log "building tmux $TMUX_VERSION from $TMUX_URL"
  rm -rf /tmp/tmux-src
  mkdir -p /tmp/tmux-src /opt/tmux
  # /opt/tmux is a mount point, so remove the previous install without
  # unmounting it.
  find /opt/tmux -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  curl --disable --proto '=https' --proto-redir '=https' --tlsv1.2 \
    --fail --location --connect-timeout 20 --max-time 180 \
    -o /tmp/tmux-src/tmux.tar.gz "$TMUX_URL"
  echo "$TMUX_SHA256  tmux.tar.gz" | (cd /tmp/tmux-src && sha256sum -c -)
  tar -xzf /tmp/tmux-src/tmux.tar.gz -C /tmp/tmux-src
  (
    cd /tmp/tmux-src/tmux-$TMUX_VERSION
    ./configure --prefix=/opt/tmux
    make -j"$(getconf _NPROCESSORS_ONLN)"
    make install
  )
  if [ "$(/opt/tmux/bin/tmux -V)" != "tmux $TMUX_VERSION" ]; then
    fail "built tmux reports $(/opt/tmux/bin/tmux -V)"
  fi
  log "built tmux $(/opt/tmux/bin/tmux -V) linked with $(ldd /opt/tmux/bin/tmux | awk '/libc\.so/ { print $1, $3 }')"
}

copy_asset() {
  mkdir -p "$plugin/dist"
  install -m 0755 "$plugin/target/$target/release/tmux-goto" \
    "$plugin/dist/tmux-goto-$target"
  log "asset $plugin/dist/tmux-goto-$target"
}

check_machine() {
  machine=$(readelf -h "$1" | awk '/Machine:/ { print }')
  log "$machine"
  case "$want_arch" in
    aarch64)
      printf '%s\n' "$machine" | grep -q 'AArch64' || fail "expected an AArch64 binary"
      interp=$(readelf -l "$1" | awk '/interpreter:/ { print $NF }' | tr -d ']')
      [ "$interp" = /lib/ld-linux-aarch64.so.1 ] || fail "unexpected interpreter $interp"
      ;;
    x86_64)
      printf '%s\n' "$machine" | grep -q 'X86-64' || fail "expected an x86_64 binary"
      interp=$(readelf -l "$1" | awk '/interpreter:/ { print $NF }' | tr -d ']')
      [ "$interp" = /lib64/ld-linux-x86-64.so.2 ] || fail "unexpected interpreter $interp"
      ;;
  esac
}

check_glibc() {
  symbol_file=$(mktemp)
  objdump -T "$1" | grep -o 'GLIBC_[0-9][0-9.]*' | cut -c 7- | sort -u > "$symbol_file"
  if [ ! -s "$symbol_file" ]; then
    fail "no glibc symbol versions in $1"
  fi
  highest=
  while IFS= read -r symbol_version; do
    log "glibc symbol version $symbol_version"
    if ! version_le "$symbol_version" 2.28; then
      fail "GLIBC_$symbol_version exceeds 2.28"
    fi
    if [ -z "$highest" ] || ! version_le "$symbol_version" "$highest"; then
      highest=$symbol_version
    fi
  done < "$symbol_file"
  rm -f "$symbol_file"
  log "glibc symbol versions do not exceed 2.28 (highest $highest)"
}

# Native kernels return an error from posix_spawn when the file does not
# exist. OrbStack and qemu-user instead start a child that exits 127, which
# makes Command::spawn disagree with a real machine.
posix_spawn_missing_is_error() {
  ps_check_dir=$(mktemp -d)
  cat > "$ps_check_dir/check.c" <<'EOF'
#include <spawn.h>
#include <sys/wait.h>

extern char **environ;

int main(void) {
    const char *path = "/no/such/tmux-goto-missing-executable";
    char *const argv[] = {(char *)path, (char *)0};
    pid_t child = 0;
    int status = 0;
    if (posix_spawn(&child, path, (const posix_spawn_file_actions_t *)0,
                    (const posix_spawnattr_t *)0, argv, environ) != 0) {
        return 0;
    }
    if (waitpid(child, &status, 0) < 0 || !WIFEXITED(status)) {
        return 1;
    }
    return WEXITSTATUS(status) != 127 ? 0 : 1;
}
EOF
  if ! cc -O2 -o "$ps_check_dir/check" "$ps_check_dir/check.c"; then
    rm -rf "$ps_check_dir"
    return 1
  fi
  "$ps_check_dir/check"
  ps_rc=$?
  rm -rf "$ps_check_dir"
  return "$ps_rc"
}

run_direct_tests() {
  found=0
  for test_bin in "$plugin/target/$target/release/deps"/*; do
    if [ ! -f "$test_bin" ]; then
      continue
    fi
    case "$test_bin" in
      *.d|*.rlib|*.rmeta|*.o) continue ;;
    esac
    magic=$(od -An -t x1 -N 4 "$test_bin" | tr -d ' \n')
    if [ "$magic" != 7f454c46 ]; then
      continue
    fi
    if [ ! -x "$test_bin" ]; then
      chmod 0755 "$test_bin"
    fi
    # deps/ also contains the product binary. Only test harnesses accept --list.
    if ! "$test_bin" --list >/dev/null 2>&1; then
      continue
    fi
    found=1
    log "cargo test harness $test_bin --test-threads=1"
    "$test_bin" --test-threads=1
  done
  if [ "$found" -eq 0 ]; then
    fail "no release test harnesses for $target"
  fi
}

case "$action" in
  compile|verify) prepare_rust ;;
esac
case "$action" in
  verify|execute|smoke) prepare_tmux ;;
esac

cd "$plugin"

case "$action" in
  compile)
    log "cargo test --release --locked --target $target --no-run"
    cargo test --release --locked --target "$target" --no-run
    log "cargo build --release --locked --target $target"
    cargo build --release --locked --target "$target"
    copy_asset
    check_machine "$plugin/dist/tmux-goto-$target"
    check_glibc "$plugin/dist/tmux-goto-$target"
    ;;
  verify)
    # One thread: terminal and picker tests install process-wide signal handlers.
    log "cargo test --release --locked --target $target -- --test-threads=1"
    cargo test --release --locked --target "$target" -- --test-threads=1
    log "cargo build --release --locked --target $target"
    cargo build --release --locked --target "$target"
    copy_asset
    check_machine "$plugin/dist/tmux-goto-$target"
    check_glibc "$plugin/dist/tmux-goto-$target"
    log "minimum environment $plugin/dist/tmux-goto-$target"
    sh "$plugin/scripts/release-linux-minimum.sh" "$plugin/dist/tmux-goto-$target"
    ;;
  execute)
    tests_ran=0
    if posix_spawn_missing_is_error; then
      run_direct_tests
      tests_ran=1
    else
      log "release tests not executed for $target: posix_spawn reports a missing executable as exit 127"
      log "user-mode emulation cannot run this suite; a native machine must run cargo test"
    fi
    check_machine "$plugin/dist/tmux-goto-$target"
    check_glibc "$plugin/dist/tmux-goto-$target"
    log "minimum environment $plugin/dist/tmux-goto-$target"
    sh "$plugin/scripts/release-linux-minimum.sh" "$plugin/dist/tmux-goto-$target"
    if [ "$tests_ran" -eq 0 ]; then
      exit 1
    fi
    ;;
  smoke)
    log "release tests not executed for $target"
    check_machine "$plugin/dist/tmux-goto-$target"
    check_glibc "$plugin/dist/tmux-goto-$target"
    log "minimum environment $plugin/dist/tmux-goto-$target"
    sh "$plugin/scripts/release-linux-minimum.sh" "$plugin/dist/tmux-goto-$target"
    ;;
esac

if [ "$action" = smoke ]; then
  log "smoke finished for $target without release tests"
else
  log "$action $target passed"
fi

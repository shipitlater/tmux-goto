#!/bin/sh
# Build the four tmux-goto release assets and SHA256SUMS.
#
# Pins, recorded for the commands below:
#   Rust toolchain 1.99.1 (rust-toolchain.toml) and Cargo.lock (--locked)
#   Debian 10.13 amd64
#     debian:10.13@sha256:2a0c1b9175adf759420fe0fbd7f5b449038319171eb76554bb76cbe172b62b42
#   Debian 10.13 arm64
#     debian:10.13@sha256:fba020fe61e2b15959ef887ea67c7fc61f77943d074889debe8d92e29402191f
#   Apt inside those images uses archive.debian.org buster, whose libc6 is
#   glibc 2.28. Linux links with that image's gcc, not the CI runner's libc.
#   tmux 3.8 source tarball sha256
#     e79c699c7e949dccd0a4a125e17b8d1261e311b16979dbc8eb34542f3966d82e
#     built inside the same image because Debian 10's tmux package is 2.8
#   macOS deployment target 11.0 for both architectures
#   Development machine used to record the SDK (do not substitute another):
#     Xcode 27.2 (build 27B52)
#     MacOSX SDK 27.2
#     /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX27.2.sdk
#   The macOS build fails unless xcodebuild and the SDK report this pin.
#
# Commands:
#   sh scripts/release-assets.sh all
#     On Darwin: both Apple targets, then the Linux targets.
#     On Linux: the Linux targets. The other architecture's cargo test is not
#     run here, so this command exits 1 before SHA256SUMS.
#     sh scripts/release-assets.sh sums writes SHA256SUMS when all four assets
#     are already present.
#   sh scripts/release-assets.sh linux
#     Native architecture: cargo test, ABI check, Debian 10 smoke test.
#     The other architecture is cross-compiled and smoke-tested. Its cargo
#     test is not run, so this command exits 1 and does not log PASS for it.
#   sh scripts/release-assets.sh linux-native
#     cargo test, ABI check, and Debian 10 smoke test for this machine only.
#   sh scripts/release-assets.sh linux-foreign
#     Cross-compile the other architecture and smoke-test it in Debian 10.
#     Does not run or pass that architecture's release tests.
#   sh scripts/release-assets.sh macos
#     Fails when an asset cannot be executed, or when Xcode or the SDK is not
#     the recorded pin.
#   sh scripts/release-assets.sh macos-11
#     Runs the minimum-environment smoke test only when sw_vers is 11.
#     Any other version exits 1. An asset that cannot be executed also exits 1.
#   sh scripts/release-assets.sh sums
#
# Per target, where that architecture can execute:
#   cargo test --release --locked --target TARGET -- --test-threads=1
#   cargo build --release --locked --target TARGET
# A skipped cargo test or a skipped minimum-environment run exits 1. The log
# says the run did not happen, and the target is not logged as PASS.
#
# Assets are written to dist/, which is gitignored:
#   tmux-goto-aarch64-apple-darwin
#   tmux-goto-x86_64-apple-darwin
#   tmux-goto-aarch64-unknown-linux-gnu
#   tmux-goto-x86_64-unknown-linux-gnu
# SHA256SUMS is sha256sum text format: hash, two spaces, asset name.

set -eu

DEBIAN_10_AMD64_IMAGE=debian:10.13@sha256:2a0c1b9175adf759420fe0fbd7f5b449038319171eb76554bb76cbe172b62b42
DEBIAN_10_ARM64_IMAGE=debian:10.13@sha256:fba020fe61e2b15959ef887ea67c7fc61f77943d074889debe8d92e29402191f
MACOSX_DEPLOYMENT_TARGET_PIN=11.0

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
plugin_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
# Ignore a caller-supplied target directory so the assets and test binaries
# are the files under this repository.
export CARGO_TARGET_DIR="$plugin_dir/target"

log() {
  printf '%s\n' "release-assets: $*"
}

fail() {
  printf '%s\n' "release-assets: $*" >&2
  exit 1
}

asset_path() {
  printf '%s\n' "$plugin_dir/dist/tmux-goto-$1"
}

file_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{ print $1 }'
  else
    shasum -a 256 "$1" | awk '{ print $1 }'
  fi
}

docker_host_platform() {
  docker_arch=$(docker info --format '{{.Architecture}}')
  case "$docker_arch" in
    aarch64|arm64) printf '%s\n' linux/arm64 ;;
    x86_64|amd64) printf '%s\n' linux/amd64 ;;
    *) fail "unsupported Docker architecture $docker_arch" ;;
  esac
}

image_for_platform() {
  case "$1" in
    linux/arm64) printf '%s\n' "$DEBIAN_10_ARM64_IMAGE" ;;
    linux/amd64) printf '%s\n' "$DEBIAN_10_AMD64_IMAGE" ;;
    *) fail "unknown Docker platform $1" ;;
  esac
}

docker_debian() {
  dd_platform=$1
  dd_image=$2
  dd_action=$3
  dd_target=$4
  dd_cache="$plugin_dir/target/release-cache/$(printf '%s\n' "$dd_platform" | tr '/' '-')"
  mkdir -p "$dd_cache/home" "$dd_cache/tmux" "$plugin_dir/dist" "$plugin_dir/target"
  log "docker run --platform $dd_platform $dd_image sh scripts/release-debian.sh $dd_action $dd_target"
  docker run --rm \
    --platform "$dd_platform" \
    -v "$plugin_dir:/src" \
    -v "$dd_cache/home:/home/builder" \
    -v "$dd_cache/tmux:/opt/tmux" \
    -w /src \
    -e HOME=/home/builder \
    -e DEBIAN_FRONTEND=noninteractive \
    -e RELEASE_IMAGE="$dd_image" \
    -e HOST_UID="$(id -u)" \
    -e HOST_GID="$(id -g)" \
    -e CARGO_TERM_COLOR=never \
    -e RUST_BACKTRACE=1 \
    "$dd_image" \
    sh /src/scripts/release-debian.sh "$dd_action" "$dd_target"
}

target_for_platform() {
  case "$1" in
    linux/arm64) printf '%s\n' aarch64-unknown-linux-gnu ;;
    linux/amd64) printf '%s\n' x86_64-unknown-linux-gnu ;;
    *) fail "unknown Docker platform $1" ;;
  esac
}

require_docker() {
  command -v docker >/dev/null 2>&1 || fail "docker is required to build the Linux assets"
  log "Linux build image amd64 $DEBIAN_10_AMD64_IMAGE"
  log "Linux build image arm64 $DEBIAN_10_ARM64_IMAGE"
}

linux_native() {
  ln_host=$(docker_host_platform)
  ln_image=$(image_for_platform "$ln_host")
  ln_target=$(target_for_platform "$ln_host")
  docker_debian "$ln_host" "$ln_image" verify "$ln_target"
  log "PASS $ln_target"
}

linux_foreign() {
  lf_host=$(docker_host_platform)
  case "$lf_host" in
    linux/arm64)
      lf_target=x86_64-unknown-linux-gnu
      lf_platform=linux/amd64
      ;;
    linux/amd64)
      lf_target=aarch64-unknown-linux-gnu
      lf_platform=linux/arm64
      ;;
    *) fail "unknown Docker platform $lf_host" ;;
  esac
  lf_image=$(image_for_platform "$lf_platform")
  lf_host_image=$(image_for_platform "$lf_host")
  docker_debian "$lf_host" "$lf_host_image" compile "$lf_target"
  docker_debian "$lf_platform" "$lf_image" smoke "$lf_target"
  log "release tests not executed for $lf_target: this machine is $lf_host"
  log "a native machine must run cargo test"
}

linux_release() {
  require_docker
  linux_native
  linux_foreign
  fail "release tests were not executed for the other Linux architecture"
}

ensure_rustup() {
  export PATH="$HOME/.cargo/bin:$PATH"
  if ! command -v rustup >/dev/null 2>&1; then
    log "installing rustup"
    curl --disable --proto '=https' --proto-redir '=https' --tlsv1.2 \
      --fail --location --connect-timeout 20 --max-time 180 \
      -o /tmp/tmux-goto-rustup-init.sh https://sh.rustup.rs
    sh /tmp/tmux-goto-rustup-init.sh -y --default-toolchain 1.99.1 --profile minimal
    rm -f /tmp/tmux-goto-rustup-init.sh
    # shellcheck disable=SC1091
    . "$HOME/.cargo/env"
  fi
  rustup toolchain install 1.99.1
  rustup target add aarch64-apple-darwin x86_64-apple-darwin
}

can_execute() {
  ce_bin=$1
  ce_err=$(mktemp)
  set +e
  "$ce_bin" --version >/dev/null 2>"$ce_err"
  ce_rc=$?
  set -e
  if [ "$ce_rc" -eq 0 ]; then
    rm -f "$ce_err"
    return 0
  fi
  if [ "$ce_rc" -eq 126 ] || [ "$ce_rc" -eq 127 ] ||
    grep -E -q 'Bad CPU type|Exec format error|cannot execute' "$ce_err"
  then
    rm -f "$ce_err"
    return 1
  fi
  cat "$ce_err" >&2
  rm -f "$ce_err"
  fail "$ce_bin --version failed with status $ce_rc"
}

not_executed() {
  log "NOT EXECUTED: $1"
  exit 1
}

check_version_file() {
  cv_bin=$1
  cv_out=$(mktemp)
  cv_exp=$(mktemp)
  IFS= read -r cv_version < "$plugin_dir/VERSION" || fail "cannot read VERSION"
  cv_cr=$(printf '\r')
  cv_version=${cv_version%"$cv_cr"}
  "$cv_bin" --version > "$cv_out"
  printf '%s\n' "$cv_version" > "$cv_exp"
  if ! cmp -s "$cv_exp" "$cv_out"; then
    rm -f "$cv_out" "$cv_exp"
    fail "--version does not match VERSION for $cv_bin"
  fi
  rm -f "$cv_out" "$cv_exp"
  log "--version matches VERSION for $(basename "$cv_bin")"
}

check_macos_minos() {
  cm_bin=$1
  cm_file=$(mktemp)
  if xcrun vtool -show-build "$cm_bin" > "$cm_file" 2>/dev/null; then
    log "vtool $(basename "$cm_bin")"
  else
    otool -l "$cm_bin" > "$cm_file"
    log "otool $(basename "$cm_bin")"
  fi
  cm_count=0
  cm_bad=0
  cm_minos=
  while IFS= read -r cm_line; do
    case "$cm_line" in
      *"minos "*)
        cm_minos=${cm_line##*minos }
        cm_count=$((cm_count + 1))
        case "$cm_minos" in
          11.0|11.0.0) ;;
          *) cm_bad=1 ;;
        esac
        log "minos $cm_minos"
        ;;
    esac
  done < "$cm_file"
  rm -f "$cm_file"
  if [ "$cm_count" -eq 0 ] || [ "$cm_bad" -ne 0 ]; then
    fail "minimum OS metadata is not 11.0 for $cm_bin"
  fi
  log "minimum OS metadata is 11.0 for $(basename "$cm_bin")"
}

macos_target() {
  mt_target=$1
  log "MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET_PIN cargo build --release --locked --target $mt_target"
  (
    unset RUSTFLAGS
    unset CARGO_ENCODED_RUSTFLAGS
    export MACOSX_DEPLOYMENT_TARGET="$MACOSX_DEPLOYMENT_TARGET_PIN"
    export SDKROOT="$macos_sdk"
    cargo build --release --locked --target "$mt_target"
  )
  mt_asset=$(asset_path "$mt_target")
  mkdir -p "$plugin_dir/dist"
  install -m 0755 "$plugin_dir/target/$mt_target/release/tmux-goto" "$mt_asset"
  check_macos_minos "$mt_asset"
  if can_execute "$mt_asset"; then
    log "cargo test --release --locked --target $mt_target -- --test-threads=1"
    (
      unset RUSTFLAGS
      unset CARGO_ENCODED_RUSTFLAGS
      export MACOSX_DEPLOYMENT_TARGET="$MACOSX_DEPLOYMENT_TARGET_PIN"
      export SDKROOT="$macos_sdk"
      cargo test --release --locked --target "$mt_target" -- --test-threads=1
    )
    check_version_file "$mt_asset"
    log "PASS $mt_target"
  else
    not_executed "$mt_target tests and --version (this kernel cannot execute the binary)"
  fi
}

macos_release() {
  [ "$(uname -s)" = Darwin ] || fail "macOS assets must be built on Darwin"
  command -v xcrun >/dev/null 2>&1 || fail "xcrun is required"
  macos_sdk=$(xcrun --sdk macosx --show-sdk-path)
  macos_sdk_version=$(xcrun --sdk macosx --show-sdk-version)
  macos_xcode=$(xcodebuild -version)
  log "Xcode:"
  printf '%s\n' "$macos_xcode"
  macos_xcode_ok=0
  macos_build_ok=0
  while IFS= read -r macos_line; do
    case "$macos_line" in
      "Xcode 27.2") macos_xcode_ok=1 ;;
      "Build version 27B52") macos_build_ok=1 ;;
    esac
  done <<EOF
$macos_xcode
EOF
  if [ "$macos_xcode_ok" -ne 1 ] || [ "$macos_build_ok" -ne 1 ]; then
    fail "Xcode is not 27.2 (build 27B52)"
  fi
  if [ "$macos_sdk_version" != 27.2 ]; then
    fail "MacOSX SDK is not 27.2 (found $macos_sdk_version)"
  fi
  log "MacOSX SDK $macos_sdk_version at $macos_sdk"
  log "MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET_PIN"
  ensure_rustup
  cd "$plugin_dir"
  macos_target aarch64-apple-darwin
  macos_target x86_64-apple-darwin
}

write_sums() {
  ws_names="aarch64-apple-darwin x86_64-apple-darwin aarch64-unknown-linux-gnu x86_64-unknown-linux-gnu"
  ws_file="$plugin_dir/dist/SHA256SUMS"
  mkdir -p "$plugin_dir/dist"
  : > "$ws_file"
  for ws_target in $ws_names; do
    ws_asset="$plugin_dir/dist/tmux-goto-$ws_target"
    if [ ! -f "$ws_asset" ]; then
      fail "missing asset tmux-goto-$ws_target"
    fi
    ws_hash=$(file_sha256 "$ws_asset")
    printf '%s  %s\n' "$ws_hash" "tmux-goto-$ws_target" >> "$ws_file"
  done
  ws_seen=0
  while IFS= read -r ws_line; do
    ws_hash=$(printf '%s\n' "$ws_line" | awk '{ print $1 }')
    ws_name=$(printf '%s\n' "$ws_line" | awk '{ print $2 }')
    ws_expect=$(printf '%s  %s' "$ws_hash" "$ws_name")
    if [ "$ws_line" != "$ws_expect" ]; then
      fail "SHA256SUMS line is not hash, two spaces, asset name: $ws_line"
    fi
    ws_len=$(printf '%s' "$ws_hash" | wc -c | tr -d ' ')
    if [ "$ws_len" -ne 64 ]; then
      fail "SHA256SUMS hash is not 64 hex characters: $ws_line"
    fi
    case "$ws_hash" in
      *[!0-9a-f]*) fail "SHA256SUMS hash is not lowercase hex: $ws_line" ;;
    esac
    ws_again=$(file_sha256 "$plugin_dir/dist/$ws_name")
    [ "$ws_again" = "$ws_hash" ] || fail "SHA256SUMS does not match $ws_name"
    ws_seen=$((ws_seen + 1))
  done < "$ws_file"
  [ "$ws_seen" -eq 4 ] || fail "SHA256SUMS does not have four lines"
  log "SHA256SUMS"
  cat "$ws_file"
}

macos_11() {
  m11_version=$(sw_vers -productVersion)
  case "$m11_version" in
    11|11.*)
      log "macOS 11 minimum environment on $m11_version"
      command -v tmux >/dev/null 2>&1 || fail "tmux 3.8 is required"
      [ "$(tmux -V)" = "tmux 3.8" ] || fail "tmux 3.8 is required, found $(tmux -V)"
      for m11_target in aarch64-apple-darwin x86_64-apple-darwin; do
        m11_asset=$(asset_path "$m11_target")
        if [ ! -f "$m11_asset" ]; then
          fail "missing $m11_asset; build it before the macOS 11 run"
        fi
        if ! can_execute "$m11_asset"; then
          not_executed "$m11_target on this macOS 11 machine"
        fi
        sh "$script_dir/release-linux-minimum.sh" "$m11_asset"
      done
      ;;
    *)
      printf '%s\n' \
        "macOS 11 minimum-environment execution was not performed." \
        "This machine reports macOS $m11_version, not macOS 11." >&2
      exit 1
      ;;
  esac
}

sums_if_complete() {
  for sc_target in aarch64-apple-darwin x86_64-apple-darwin aarch64-unknown-linux-gnu x86_64-unknown-linux-gnu; do
    if [ ! -f "$(asset_path "$sc_target")" ]; then
      log "SHA256SUMS not written; tmux-goto-$sc_target is absent"
      return 0
    fi
  done
  write_sums
}

command_name=${1:-all}
case "$command_name" in
  all)
    if [ "$(uname -s)" = Darwin ]; then
      macos_release
    fi
    linux_release
    sums_if_complete
    ;;
  linux) linux_release ;;
  linux-native)
    require_docker
    linux_native
    ;;
  linux-foreign)
    require_docker
    linux_foreign
    ;;
  macos) macos_release ;;
  macos-11) macos_11 ;;
  sums) write_sums ;;
  *) fail "usage: release-assets.sh all|linux|linux-native|linux-foreign|macos|macos-11|sums" ;;
esac

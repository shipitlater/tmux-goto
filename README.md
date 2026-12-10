# tmux-goto

Interactive navigation and picker for tmux sessions, windows, and panes.

Press the configured key (Tab by default) to open a modal picker that lists
every session, window, and pane on the server. Move through the tree, search
incrementally, rename entries in place, and jump straight to the target.

## Features

- Session / window / pane tree picker with incremental search
- In-picker rename for sessions, windows, and panes
- Pending-bell marks (`[!]`) with optional bell sound
- Hook install/remove controls from inside the picker
- No Python or Rust required at runtime when the matching binary is installed

## Requirements

- tmux 3.8 or newer
- A POSIX shell for the TPM entry point
- A `bin/tmux-goto` binary matching the plugin `VERSION`

When that binary is missing or has a different version, the entry point
downloads and verifies the matching release asset. That path additionally
needs `git`, `curl`, and either `sha256sum` or `shasum`. An installed matching
binary runs without any of those tools.

Supported release assets:

| Platform | Architectures | Minimum environment |
| --- | --- | --- |
| macOS | arm64, x86_64 | macOS 11.0 |
| Linux | aarch64, x86_64 | glibc 2.28 |

Other platforms and architectures are not downloaded by the bootstrap.

## Installation

### With TPM

```tmux
set-environment -g TMUX_PLUGIN_MANAGER_PATH "~/.tmux/plugins/"
set -g @plugin 'shipitlater/tmux-goto'
set -g @goto-key 'Tab'
run '~/.tmux/plugins/tpm/tpm'
```

One platform limit comes from TPM itself: TPM lists and executes `*.tmux`
files without quoting them, so the full plugin path (including the home
directory) must not contain spaces, tabs, or newlines. This plugin does not
patch TPM or add a symlink to work around that.

`@goto-key` is applied when TPM installs or reloads the plugin; reload after
changing it. An empty value binds no key. Hooks you create, replace, or unset
in your configuration are likewise picked up on reload: run `goto.tmux` again
after such a change. Events from before the reload are not replayed.

TPM can delete plugin files, but bindings, hooks, and options already
registered in a running server remain. Removing those remnants is your
responsibility; the hook controls below are optional, not a prerequisite.

### From a local checkout

Building from source needs Rust. The toolchain is pinned in
`rust-toolchain.toml`.

```sh
git clone https://github.com/shipitlater/tmux-goto
cd tmux-goto
sh scripts/build-local.sh
```

This builds the release binary and places it at `bin/tmux-goto`, verifying
its `--version` against `VERSION`. Use this when download tools are
unavailable, or when your install path contains spaces: running `goto.tmux`,
`goto-hooks`, or `bin/tmux-goto` directly supports such paths (a socket path
may also contain commas, spaces, and quotes).

## Usage

Open the picker with the configured key (`Tab` by default).

| Key | Action |
| --- | --- |
| `j`/`k`, Up/Down | Select the next/previous row |
| Enter | Jump to the selected session, window, or pane |
| `q`, Esc | Quit the picker (Esc first cancels an active search) |
| `/` | Search mode |
| `r` | Rename the selected row |
| `m` | Goto Hooks menu |

### Direct execution

```sh
/path/to/bin/tmux-goto \
  --socket "$socket" \
  --client "$tty" \
  --session "$session" \
  --window "$window" \
  --pane "$pane"
```

## Search in the picker

Press `/` to search. Typing filters the tree as you go.

- Left/Right moves the text cursor; Home/End or Ctrl+A/Ctrl+E jumps to the ends
- Backspace deletes before the cursor, Delete after it
- Ctrl+U deletes to the start, Ctrl+K deletes to the end
- Up/Down selects a result, Enter moves to it, Esc cancels the search

## Rename in the picker

Press `r` in normal mode to edit the selected row.

- Sessions use their native tmux name.
- Windows use the configured `@goto-window-name-option` local option, or
  their native name when no option is configured.
- Panes require `@goto-pane-name-option`; without it the picker shows setup
  guidance instead of an editor.

The first row shows the storage target and its current value, initially
selected. Typing replaces the selection; Left/Right, Home/End, Backspace,
Delete, and Ctrl+U edit and clear. Enter saves, Esc cancels. Empty input
removes a local custom name and restores the display fallback; native session
and window names cannot be empty. Spaces, quotes, Unicode, and tmux format
text are stored as literal name data; control characters are rejected. tmux
may normalize native names by its own rules.

Errors keep the editor open. Saving refreshes names, details, and search data
for every linked window row, keeping the selection by ID. Renaming a native
window turns off its `automatic-rename`, as tmux normally does; editing a user
option leaves that setting alone. In search mode `r` stays a search character,
and in the Hooks menu it still means remove.

## Hook controls in the picker

Press `m` in normal mode to open the Goto Hooks menu. It applies to the whole
current server, not only the selected row.

- `Install Goto Hooks` (`i`): register or refresh the Goto hooks.
- `Remove Goto Hooks` (`r`): remove the reserved Goto hook entries and their
  runtime enable flags. Other hook entries, your settings, and the picker
  binding stay in place.
- Up/Down or `j`/`k` selects, Enter runs, Esc or `q` returns to the picker.

Removal is a one-time operation, not a persistent disabled state. Reloading
the plugin registers hooks again, and a later picker handoff may prepare its
internal close hooks. Restarting the tmux server clears its in-memory
registrations.

The same shared implementation runs from any working directory:

```sh
/path/to/goto-hooks install --socket "$socket" --server-pid "$server_pid"
/path/to/goto-hooks remove --socket "$socket" --server-pid "$server_pid"
```

The script verifies the supplied server identity and changes only the
reserved Goto hook names. It does not bind keys, delete plugin files, or act
as a TPM removal callback.

## Options

Set user options with `set -g`. Runtime bell state and handler enable flags
are server options (`set -s`); binding and hook ownership are not stored.

| Option | Default | Explicit empty value | When it applies |
| --- | --- | --- | --- |
| `@goto-key` | `Tab` | do not bind a key | install and reload |
| `@goto-bell-sound` | `on` | invalid; playback fails | when playback is requested |
| `@goto-bell-sound-file` | bundled `sounds/bell.wav` | bundled `sounds/bell.wav` | when playback is requested |
| `@goto-window-name-option` | no custom window name | no custom window name | when the picker starts |
| `@goto-pane-name-option` | no custom pane name | no custom pane name | when the picker starts |

`@goto-bell-sound` is `on` or `off`. `@goto-bell-sound-file` is an absolute
path or a `~/` path for the current user; `~user`, relative paths, and
environment variables are not expanded. A file name may contain spaces or
quotes; it is one path, not a shell command.

A name option enables custom names by selecting one user-option key matching
`@[A-Za-z0-9_][A-Za-z0-9_-]*`. Unset or empty disables that custom name. Pick
any key you like; no particular key is required. The picker reads only the
local window or pane value and leaves your existing user options untouched.
A local value that is only spaces still counts as set; when custom names are
off, the original window name and the pane process, title, and path stay
searchable.

An invalid key or name option stops install before a new binding is added.
Running `goto.tmux` directly prints that error on stderr and exits 0; TPM
does not show it on the client status line while loading the plugin. An
invalid audio option does not block the picker. Previous key bindings are
left in place when `@goto-key` changes; the plugin does not save or restore
them.

## Bells and sound

A pane with an unacknowledged bell shows `[!]` in the gutter of its row, and
the selected pane shows `Bell: pending`. Session and window rows show no
mark. While the picker is open it polls every bell server option in one pass
every 250 ms and redraws only when marks change.

Opening the picker acknowledges the original pane's existing bell when that
pane passes the same terminal-focus check used to suppress audio below.
Bells received while the picker is open remain pending.

The plugin does not set, save, or restore `pane-border-format`. To show the
same mark on a pane border, add this fragment to the format you already use:

```tmux
#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}
```

The bell hook records the mark before requesting background audio on the tmux
server's host. macOS uses `/usr/bin/afplay`; Linux tries `pw-play`, `paplay`,
and `aplay` in that order. Missing players, unreadable files, and unavailable
devices leave the mark and picker working. One server plays at most one sound
at a time (overlapping requests are dropped), playback is limited to 10
seconds, and locks live in `/tmp/tmux-goto-audio-<uid>`.

Plugin audio is skipped, and the pane's bell mark is cleared, when a client
has reported terminal focus-in, still has focus, and is displaying the bell
pane as its input pane. This needs tmux's `focus-events on` and a terminal
that delivers focus reports; the plugin never enables that option. Focus-out
or detach invalidates the observation.

Set `@goto-bell-sound off` to skip plugin audio for new requests. The plugin
keeps your native `bell-action`, `visual-bell`, and `monitor-bell` settings;
to use only plugin audio, set `bell-action none` yourself.

The bundled `sounds/bell.wav` is a 0.3-second, mono, 16-bit PCM WAV generated
for this plugin without external samples. It is dedicated to the public
domain under
[CC0 1.0 Universal](https://creativecommons.org/publicdomain/zero/1.0/); that
dedication applies to the WAV file.

## Development

```sh
sh scripts/build-local.sh
cargo test --locked
cargo test --release --locked
sh -n goto.tmux
sh -n scripts/bootstrap-binary.sh
sh -n scripts/build-local.sh
sh -n scripts/place-binary.sh
sh -n scripts/release-assets.sh
sh -n scripts/release-debian.sh
sh -n scripts/release-linux-minimum.sh
sh -n scripts/release-macos-11.sh
```

The `VERSION` file is the user-facing version and is embedded in the binary
at build time. Keep it in sync with the version in `Cargo.toml` when
releasing.

Tests create owned temporary tmux servers with explicit `-S` sockets and use
fake audio players or disable plugin audio. They do not use your running
server or personal tmux configuration. Black-box integration tests require
tmux 3.8 and a built `bin/tmux-goto`.

## Releasing

1. Set `VERSION` and the `Cargo.toml` version to the same `X.Y.Z`.
2. Commit and merge to `main`.
3. Create a tag with exactly that string, no `v` prefix, and push it:

   ```sh
   git tag 1.0.0
   git push origin 1.0.0
   ```

The release workflow then builds and tests all four assets on native
runners, writes `SHA256SUMS`, and creates a GitHub Release for the tag with
the four binaries and the checksums. The exact tag name matters: the
bootstrap downloads from `releases/download/<VERSION>/...`, so the tag must
equal `VERSION`.

Linux assets are built and tested in a Debian 10 (glibc 2.28) image per
architecture; macOS assets are built with deployment target 11.0 and tested
on a current macOS runner. Running a macOS 11 binary on macOS 11 itself is
verified only when a maintainer dispatches the workflow manually with the
macOS 11 validation input on a host that provides it; that execution is
otherwise unverified, and building with target 11.0 does not verify it.

## Verification scope

| Area | How it is verified |
| --- | --- |
| Rust unit and integration tests | `cargo test` on Linux (x86_64, arm64) and macOS (arm64, x86_64 via Rosetta) |
| Linux minimum environment | Native test run and smoke test inside the Debian 10 image (glibc 2.28, tmux 3.8 built from source) |
| macOS deployment target | `minos` metadata checked to be 11.0 for both Apple assets |
| Release bootstrap | Downloaded `SHA256SUMS` verification and `--version` match before placement |
| tmux integration | Isolated `-S` socket servers created by the tests; no use of your running server |

# tmux-goto

Interactive navigation and picker for tmux sessions, windows, and panes. Press the configured key (Tab by default) to open a modal picker over every session, window, and pane on the server, then search, rename in place, and jump straight to the target.

## Features

- Session / window / pane tree picker with incremental search and in-picker rename
- Pending-bell marks (`[!]`) with optional bell sound
- Hook install/remove controls from inside the picker
- No Python or Rust required at runtime when the matching binary is installed

## Requirements

- tmux 3.8 or newer
- A POSIX shell for the TPM entry point
- A `bin/tmux-goto` binary matching the plugin `VERSION`

When that binary is missing or has a different version, the entry point downloads and verifies the matching release asset, which additionally needs `git`, `curl`, and either `sha256sum` or `shasum`. An installed matching binary runs without any of those tools.

| Platform | Architectures | Minimum environment |
| --- | --- | --- |
| macOS | arm64, x86_64 | macOS 11.0 deployment target (execution unverified) |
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

`@goto-key` applies on install and reload; reload after changing it, and use an empty value to bind no key. One limit comes from TPM itself: it executes `*.tmux` files without quoting them, so the full plugin path must not contain spaces, tabs, or newlines. TPM can also delete plugin files while bindings, hooks, and options registered in a running server remain; cleaning those up is your responsibility (the hook controls below are optional).

### From a local checkout

Building from source needs Rust (the toolchain is pinned in `rust-toolchain.toml`). This also works when download tools are unavailable or the install path contains spaces.

```sh
git clone https://github.com/shipitlater/tmux-goto
cd tmux-goto
sh scripts/build-local.sh
```

This builds the release binary, verifies its `--version` against `VERSION`, and places it at `bin/tmux-goto`. Running `goto.tmux`, `goto-hooks`, or `bin/tmux-goto` directly supports paths with spaces or quotes.

## Usage

Open the picker with the configured key.

| Key | Action |
| --- | --- |
| `j`/`k`, Up/Down | Select the next/previous row |
| Enter | Jump to the selected session, window, or pane |
| `q`, Esc | Quit (Esc first cancels an active search) |
| `/` | Search mode |
| `r` | Rename the selected row |
| `m` | Goto Hooks menu |

Running the binary directly is also supported: `/path/to/bin/tmux-goto --socket "$socket" --client "$tty" --session "$session" --window "$window" --pane "$pane"`.

### Search

Press `/`; typing filters the tree as you go. Left/Right moves the text cursor, Home/End or Ctrl+A/Ctrl+E jumps to the ends, Backspace/Delete delete around the cursor, Ctrl+U/Ctrl+K delete to the start/end, Enter jumps to the selection, and Esc cancels the search.

### Rename

Press `r` in normal mode to edit the selected row. Sessions use their native tmux name and cannot be empty. Windows use the `@goto-window-name-option` local option when configured, otherwise their native name. Panes require `@goto-pane-name-option`. The editor starts with the current value selected; Enter saves, Esc cancels, and empty input removes a local custom name. Names are stored as literal data (spaces, quotes, and Unicode are fine; control characters are rejected). Renaming a native window turns off `automatic-rename`, as tmux normally does.

### Hook controls

Press `m` to open the Goto Hooks menu for the whole server: `i` installs or refreshes the hooks, `r` removes the reserved Goto entries and their enable flags (your other hooks, settings, and the picker binding stay). Removal is one-time only; reloading the plugin registers hooks again. The same operations run from any directory via `/path/to/goto-hooks install|remove --socket "$socket" --server-pid "$server_pid"`.

## Options

Set user options with `set -g`.

| Option | Default | Explicit empty value | When it applies |
| --- | --- | --- | --- |
| `@goto-key` | `Tab` | do not bind a key | install and reload |
| `@goto-bell-sound` | `on` | invalid; playback fails | when playback is requested |
| `@goto-bell-sound-file` | bundled `sounds/bell.wav` | bundled `sounds/bell.wav` | when playback is requested |
| `@goto-window-name-option` | no custom window name | no custom window name | when the picker starts |
| `@goto-pane-name-option` | no custom pane name | no custom pane name | when the picker starts |

A name option selects which local user-option key holds the custom name, for example:

```tmux
set -g @goto-window-name-option '@window_name'
set -g @goto-pane-name-option '@pane_name'
```

Any key matching `@[A-Za-z0-9_][A-Za-z0-9_-]*` works; unset or empty disables custom names. These keys pair well with [tmux-glacier](https://github.com/shipitlater/tmux-glacier), which saves user options together with the session, so custom window and pane names survive a save/restore cycle.

`@goto-bell-sound` is `on` or `off`. `@goto-bell-sound-file` takes an absolute path or a `~/` path (no `~user`, relative paths, or environment variables; spaces and quotes in the file name are fine). An invalid key or name option stops install before a new binding is added; an invalid audio option does not block the picker.

## Bells and sound

A pane with an unacknowledged bell shows `[!]` in its row gutter, and the selected pane shows `Bell: pending`. Opening the picker acknowledges the bell of the pane you came from (subject to the focus check below); bells received while the picker is open stay pending. The plugin sets `pane-border-format` only on the picker pane itself; it never adds bell marks to your other panes' borders. To show the same mark on a pane border, add this fragment to your own format:

```tmux
#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}
```

When a bell fires, the plugin plays a sound on the server host (`/usr/bin/afplay` on macOS; `pw-play`, `paplay`, then `aplay` on Linux), at most one at a time per server and limited to 10 seconds. Missing players or unreadable files never break the mark or the picker. Set `@goto-bell-sound off` to disable audio; your native `bell-action` and related settings are left alone.

Audio is skipped (and the mark cleared) when a client is focused on that pane as its input pane with focus reports enabled (`focus-events on`) — the plugin never enables that option itself. The bundled `sounds/bell.wav` is generated for this plugin and dedicated to the public domain under [CC0 1.0 Universal](https://creativecommons.org/publicdomain/zero/1.0/).

## Development

```sh
sh scripts/build-local.sh
cargo test --locked
cargo test --release --locked
sh -n goto.tmux scripts/*.sh
```

The `VERSION` file is the user-facing version embedded in the binary at build time; keep it in sync with `Cargo.toml`. Tests create isolated tmux servers on explicit `-S` sockets with fake audio players, never touch your running server, and require tmux 3.8 plus a built `bin/tmux-goto`.

## Releasing

1. Set `VERSION` and the `Cargo.toml` version to the same `X.Y.Z`.
2. Commit and merge to `main`.
3. Tag `v` plus that string and push it: `git tag v1.0.0 && git push origin v1.0.0`.

The release workflow builds and tests all four assets on native runners, writes `SHA256SUMS`, and creates a GitHub Release for the tag. The tag must be `v` plus `VERSION` because the bootstrap downloads from `releases/download/v<VERSION>/...`. Linux assets are built and tested in a Debian 10 (glibc 2.28) image per architecture; macOS assets use deployment target 11.0 and are tested on a current macOS runner. Executing the macOS assets on macOS 11 itself is verified only when a maintainer dispatches the workflow manually with that validation input on a suitable host.

## Verification scope

| Area | How it is verified |
| --- | --- |
| Rust tests | `cargo test` on Linux (x86_64, arm64) and macOS (arm64, x86_64 via Rosetta) |
| Linux minimum environment | Native test run and smoke test in the Debian 10 image (glibc 2.28, tmux 3.8 built from source) |
| macOS deployment target | `minos` metadata checked to be 11.0 for both Apple assets |
| Release bootstrap | `SHA256SUMS` verification and `--version` match before placement |
| tmux integration | Isolated `-S` socket servers created by the tests |

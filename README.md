# tmux-goto

Interactive navigation and picker for tmux sessions, windows, and panes.

## Requirements

- tmux 3.8 or newer, with modal panes, `pane-bell`, and option iteration on the running server
- a POSIX shell for the TPM entry point
- the `bin/tmux-goto` binary matching the plugin's `VERSION`

When that binary is missing or has a different version, the entry point also needs `git`, `curl`, and either `sha256sum` or `shasum` to download and verify the matching release. An installed matching binary runs without Python, Rust, or download tools. For local development, `sh scripts/build-local.sh` builds and places it using the pinned Rust toolchain.

## Install with TPM

TPM runs the executable `goto.tmux` in the plugin directory. The plugin path must not contain spaces, tabs, or newlines. TPM lists and executes `*.tmux` files without quoting them, and this plugin does not patch TPM or add a symlink to hide a path that TPM cannot run.

That limit applies to the full directory path after `~` is expanded. A home directory that itself contains a space is outside what TPM can install.

```tmux
set-environment -g TMUX_PLUGIN_MANAGER_PATH "~/.tmux/plugins/"
set -g @plugin 'OWNER/tmux-goto'
set -g @goto-key 'Tab'
run '~/.tmux/plugins/tpm/tpm'
```

`@goto-key` is applied when TPM installs or reloads the plugin. Reload after changing it. An empty value skips binding a key. Previous keys are left in place when the setting changes. The plugin does not save or restore previous bindings.

Creating, replacing, or unsetting a local hook array is also picked up at install and reload. Run `goto.tmux` again after that change. A new session, window, or pane that only inherits existing hooks does not need a reload. Events from before the reload are not replayed.

TPM removes plugin files. Bindings, hooks, and options already registered in a running server may remain; managing those remnants is the user's responsibility. The optional hook controls below are not a prerequisite for deleting the plugin.

## Hook controls in the picker

Press `m` in normal mode to open the picker’s Goto Hooks menu. It applies to the current server, including every session and pane, rather than only the selected row.

- `Install Goto Hooks` (`i`): register or refresh the Goto hooks.
- `Remove Goto Hooks` (`r`): remove the reserved Goto hook entries and their runtime enable flags. Other hook entries, user settings, and the picker binding stay in place.
- Up/Down or `j`/`k` selects an action, Enter runs it, and Esc or `q` returns to the picker. The menu displays the result or an error without leaving raw mode.

Removal is a one-time operation, not a persistent disabled state. Reloading the plugin registers hooks again; a later picker handoff may prepare its internal close hooks. There is no deletion watcher, ownership history, or cancellation of other running jobs. Restarting the tmux server clears its in-memory registrations.

The menu and plugin bootstrap call the binary's shared hook implementation. The `goto-hooks` wrapper also runs directly from any working directory:

```sh
/path/to/goto-hooks install --socket "$socket" --server-pid "$server_pid"
/path/to/goto-hooks remove --socket "$socket" --server-pid "$server_pid"
```

The script verifies the supplied server identity and changes only the reserved Goto hook names. Repeated operations use the same named entries. The script does not bind or unbind keys, delete plugin files, or act as a TPM removal callback.

## Direct execution

Running `goto.tmux`, `goto-hooks`, or `bin/tmux-goto` directly supports an install path that contains spaces or quotes. A socket path may contain commas, spaces, and quotes. Those paths are separate from the TPM limit above.

```sh
/path/to/bin/tmux-goto \
  --socket "$socket" \
  --client "$tty" \
  --session "$session" \
  --window "$window" \
  --pane "$pane"
```

## Options

Set user options with `set -g`. Runtime bell state and handler enable flags use server options (`set -s`); binding and hook ownership records are not stored.

| Option | Default | Explicit empty value | When it applies |
| --- | --- | --- | --- |
| `@goto-key` | `Tab` | do not bind a key | install and reload |
| `@goto-bell-sound` | `on` | invalid; playback fails | when playback is requested |
| `@goto-bell-sound-file` | bundled `sounds/bell.wav` | bundled `sounds/bell.wav` | when playback is requested |
| `@goto-window-name-option` | no custom window name | no custom window name | when the picker starts |
| `@goto-pane-name-option` | no custom pane name | no custom pane name | when the picker starts |

`@goto-bell-sound` is `on` or `off`. `@goto-bell-sound-file` is an absolute path or a `~/` path for the current user. `~user`, relative paths, and environment variables are not expanded. A file name may contain spaces or quotes; it is one path, not a shell command.

A name option explicitly enables custom names by choosing one user-option key matching `@[A-Za-z0-9_][A-Za-z0-9_-]*`. Unset or empty disables that custom name. Choose your own key; no particular key is required. The picker reads only the local window or pane value and leaves existing user options untouched. A local value that is only spaces still counts as set. The original window name, and the pane process, title, and path, stay searchable when the custom name is off.

An invalid key or name option stops install before a new binding is added. Running `goto.tmux` directly prints that error on stderr and exits 0. TPM does not show it on the client status line while loading the plugin. An invalid audio option does not block the picker.

## Search in the picker

Press `/` to search. Left/Right moves the text cursor. Home/End or Ctrl+A/Ctrl+E moves to the start or end of the query. Backspace deletes the character before the cursor, and Delete removes the character after it. Ctrl+U deletes from the cursor to the start, and Ctrl+K deletes from the cursor to the end.

Up/Down selects a result, Enter moves to it, and Esc cancels the search.

## Rename in the picker

Press `r` in normal mode to edit the selected row. Sessions use their native tmux name. Windows use the configured local name option, or their native name when no option is configured. Panes require `@goto-pane-name-option`; the picker shows setup guidance when it is unset or empty.

The first row shows the storage target and its actual current value, initially selected. Typing replaces the selection. Left/Right, Home/End, Backspace, and Delete edit the value; Ctrl+U clears it. Enter saves and Esc cancels. Empty input removes a local custom name and restores its display fallback; native session and window names cannot be empty. Spaces, quotes, Unicode, and tmux format text are passed as literal name data. Control characters are rejected. tmux may normalize native names according to its own naming rules.

Errors keep the input open. Saving refreshes names, details, and search data for every linked window row, retaining the selected session, window, or pane by ID. The configured option keys stay fixed until the next picker starts. Renaming a native window turns off its `automatic-rename`, as tmux normally does; editing a user option leaves that setting alone. In search mode, `r` remains a search character. The Hooks menu keeps `r` for removal.

## Bells

A pane with an unacknowledged bell shows `[!]` in the gutter of its row. The selected pane also shows `Bell: pending`. Session and window rows do not show that mark. While the picker is open it polls every bell server option in one pass on a 250ms interval. A poll that becomes due during another tmux request waits until that request finishes. The list redraws only when those marks change. Moving the cursor or editing the search does not clear a bell.

Opening the picker acknowledges the original pane's existing bell when that pane passes the same terminal focus and input check used to suppress audio below. The check runs before the modal takes input, including after returning focus to the terminal without changing panes. Unknown focus, focus-out, or disabled focus reports keep the mark. Bells received while the picker is open remain pending.

The plugin does not set, save, or restore `pane-border-format`. To show the same mark on a pane border, add this fragment to the format you already use:

```tmux
#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}
```

The picker list updates from the server options on its own. It does not wait for a pane border redraw. tmux draws the fragment when it redraws that border. On tmux 3.8 the first border paint after the bell option changes can still show the previous text. A later redraw shows the mark, and `refresh-client` shows the current mark on the paint it requests.

The bell hook records the mark before requesting background audio on the tmux server's host. macOS uses `/usr/bin/afplay`. Linux tries installed `pw-play`, `paplay`, and `aplay` in that order, stopping after the first successful playback. Missing players, unreadable files, decoding errors, and unavailable devices leave the mark and picker working. File paths must name readable regular files.

Audio options are read for every request. One server plays at most one sound at a time; overlapping requests are dropped. Playback, including Linux fallbacks, is limited to 10 seconds. The player has detached standard IO. A supervisor stops and reaps it on timeout or worker exit before releasing the server's lock. Locks live in `/tmp/tmux-goto-audio-<uid>`, a user-private directory independent of session environment variables. They use the socket path reported by the server and its PID, so connection aliases share one lock. Locks are not unlinked after each playback.

Plugin audio is automatically skipped, and the pane's bell mark is cleared, when a client has reported terminal focus-in, still has focus, and is displaying the bell pane as its input pane. One matching attached client is enough, including a client viewing a linked window. A different window or pane, focus-out, a modal picker, copy mode, or a client outside its normal input table does not count as input to that pane. Read-only, suspended, and control-mode clients do not count either. The check runs immediately before playback and applies to every `pane-bell`, without identifying agents.

This requires tmux's server option `focus-events on` and a terminal that delivers focus reports. The plugin never enables it. tmux initializes clients as focused, so that flag alone is insufficient: audio continues until an actual focus-in event is observed for that attachment. Unknown focus state, missing reports, or failed queries keep audio enabled. Focus-out and detach invalidate the observation; a new attachment must report focus-in again. After changing `focus-events`, detach and reattach clients as required by tmux. Removing Goto hooks clears their focus observations. The mark is cleared before audio settings or the playback lock are consulted, so `@goto-bell-sound off` or an overlapping playback does not keep it. The hook records the mark first, so it can show for a moment before the request clears it. When the conditions are not met, the mark stays. Suppression does not perform a visit acknowledgement. Native bell settings still apply, so native audio may sound even when plugin audio is skipped.

Set `@goto-bell-sound off` to skip new plugin audio requests. The plugin keeps native `bell-action`, `visual-bell`, and `monitor-bell` settings. To use only plugin audio, set `bell-action none` yourself. For an English diagnostic and a nonzero exit code on audio failure, run the internal command with the intended server's identity:

```sh
/path/to/bin/tmux-goto sound --socket "$socket" --server-pid "$server_pid"
```

Add `--pane '%123'` with the bell pane's ID to apply the same focus check to a direct audio request. Requests without a pane ID keep playing under the audio settings.

The bundled `sounds/bell.wav` was generated for tmux-goto without external samples: a 0.3-second, mono, 16-bit PCM WAV at 44,100 Hz, combining 880 Hz and 1,320 Hz sine waves with a short attack and exponential decay. It is dedicated to the public domain under [CC0 1.0 Universal](https://creativecommons.org/publicdomain/zero/1.0/). This dedication applies to the WAV file.

## Tests

From this directory:

```sh
sh scripts/build-local.sh
cargo test --locked
cargo test --release --locked
cargo build --locked --example handoff-driver
python3 -m unittest discover -s tests
sh -n goto.tmux
```

Python 3.10 or newer is used by development fixtures and the retained Python regression baseline, not by the plugin runtime. The black-box integration tests require a built `bin/tmux-goto`; the release bootstrap test also requires the four validated assets and `SHA256SUMS` in `dist/`, or in `TMUX_GOTO_RELEASE_ASSETS`.

The handoff scenarios call the Rust library through `target/debug/examples/handoff-driver`. Set `TMUX_GOTO_HANDOFF_DRIVER` to use a separately built native driver. This development fixture is not installed or included in release assets.

The TPM upgrade test additionally requires `TMUX_GOTO_PREVIOUS_ASSETS` pointing to a different validated release. It uses those actual bytes with a loopback HTTPS fixture and the real TPM loader, updater, and cleaner. Without that variable the upgrade test is explicitly skipped.

The tests create owned temporary servers with explicit `-S` sockets and use fake audio players or disable plugin audio. They do not use your running server or personal tmux configuration.

TPM is cloned for its loader test unless `TMUX_GOTO_TPM_SOURCE` names a local Git checkout. The optional Glacier integration test requires `TMUX_GOTO_GLACIER_SOURCE` at commit `82270d180477f90f9912f7a1b624040a64a8fdca`; it is skipped when that variable is unset. Both local sources are read with `git archive` at a fixed commit, copied into temporary fixtures, and never executed from their original install directories. The tests print the commits they use.

To include Glacier and use an existing TPM checkout without a network fetch:

```sh
export TMUX_GOTO_TPM_SOURCE=/path/to/tpm
export TMUX_GOTO_GLACIER_SOURCE=/path/to/tmux-glacier
python3 -m unittest discover -s tests
sh -n goto.tmux
```

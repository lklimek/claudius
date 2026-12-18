---
name: headless-gui
description: "This skill should be used when launching, reading, driving or visually verifying a desktop GUI app on a headless Linux machine (testing a GUI change, reproducing a UI bug, capturing screenshots as evidence). It starts a private virtual display with its own accessibility bus, reads widgets from the accessibility tree before pixels, and waits on UI state instead of sleeping."
allowed-tools: Read, Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py check), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py start *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py status *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py env *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py stop *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py shot *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py window *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py close *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py *)
---

# Headless GUI

Drive a real GUI app without a physical display: the skill starts its own X server, window manager and AT-SPI accessibility bus, never touching the user's desktop or a shared display. Locate and read widgets from the **accessibility tree first**; use screenshots **second**, for pixels and as a fresh look before acting on a changed screen.

`${CLAUDE_PLUGIN_ROOT}` is expanded by Claude; other hosts use the installed plugin's directory. Never pass an unresolved placeholder to a shell.

**Setup principle:** do setup through the app's CLI/API from the same build when one exists; drive only the screens under test. Keep one process per data directory: run the CLI before the GUI starts or after it closes.

## Prerequisites

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py check
```

Lists missing tools as an apt line (`xvfb openbox dbus-daemon libglib2.0-bin xdotool scrot xclip at-spi2-core python3-pyatspi`). Installing needs root: hand the user the line, never install implicitly. `at-spi2-core` is needed even though nothing starts it explicitly: the first `org.a11y.Bus` call on the session bus activates the accessibility bus, and without the package the tree stays empty.

GUI runtime libraries on a machine without a GPU (egui/winit-class apps): `mesa-vulkan-drivers libvulkan1 libegl1 libgl1 libxkbcommon-x11-0 libxcursor1 libxrandr2 libxi6 libx11-xcb1 fonts-dejavu-core`. Read the app's startup error first: it names the missing library.

## Session lifecycle

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py start --name task-1 [--size 1280x800]
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py run --session task-1 --detach --log app.log --isolate /abs/existing/dir -- ./my-app
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py run --session task-1 -- xdotool key Escape
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py window PID --session task-1 [--size WxH]
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py status --session task-1
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py close PID --session task-1 [--timeout 60]
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py stop --session task-1 [--grace 60]
```

- `start` picks a free display number (`-displayfd`), a private D-Bus session bus (and with it the a11y bus) and a private runtime dir; the user's display, buses and settings are never touched. A second `start` with a live name refuses; without `--name` the session is called `default`: always pass a unique one (`task-<id>`).
- **Every other command needs `--session NAME`** (or `HEADLESS_GUI_SESSION`), also with a single session: a sole session may be another task's. An empty name is an error. Stop only what your task started.
- `run` executes any command inside the session and is deliberately not pre-approved: expect a permission prompt. It scrubs the caller's display, Wayland, compositor, bus and settings variables (by name and prefix, any case, all `XDG_*`) and pins the X11 backends and the state directory, so helpers an app starts bind to this session. A plain `run` still passes the caller's other variables, secrets included: use `--isolate DIR` (an existing absolute directory) for any app with user data or credentials: minimal environment (`HOME=DIR`, `PATH`, `LANG`, `BROWSER=/bin/true`, the session variables, your `--env K=V` pairs). Never attach to a running instance of the user's. `--detach` loses the exit status: poll its pid. Without `--log` a detached app logs into the session directory, deleted by `stop`.
- `run` exits with the command's status (a signal N: 128+N) and **125** for its own failures (no session, bad option, cannot start); other commands: `0` ok, `1` no live session, `2` error.
- Shell state does not persist between Bash calls: prefix each call with `session.py run --session N --`; or, for short helper commands, `ENVSNIP=$(session.py env --session N) || exit 1; eval "$ENVSNIP"` (it unsets the caller's desktop variables). Apps started that way are not stopped by `stop`: launch apps with `run`.
- `stop` sends SIGTERM to apps started with `run`, waits up to `--grace` (default 60 s), then SIGKILL, then stops Openbox, the bus and Xvfb. Always stop when done, also after failures.

## Locate and read: accessibility tree first

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py --session task-1 --list                       # apps on the session's a11y bus
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py my-app --session task-1 --grep "save" --visible # [role] 'label' @(x,y wxh) center=(cx,cy)
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py my-app --session task-1 --focused              # who has the focus
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py my-app --session task-1 --role entry --states --values
```

- `--states` adds FOCUSED/ENABLED/CHECKED/SELECTED/SHOWING; `--values` adds entry text (passwords, unnamed and secret-named entries print `***`; an unnamed entry's text is never its label; a password's name is never printed, only `***`, so find passwords by `--role "password text"`); `--visible` keeps nodes showing inside their window and the scroll panes the toolkit exposes; `--role ROLE`, `--nth N` (counts visible nodes, like `wait_for`), `--limit N` narrow the list. `--nth`/`--visible` print nothing and exit 2 unless the whole tree was readable (retry). Exit 1: nothing matched a filter.
- Prefer acting by label: `wait_for.py --click` / `--invoke`. Raw coordinates: click the printed `center` with `session.py run --session task-1 -- xdotool mousemove CX CY sleep 0.3 click 1`. Type after clicking a field: `xdotool type --delay 40 -- "text"`; keys: `xdotool key ctrl+a Tab Return`; scroll: `xdotool click --repeat 10 5` (4 = up).
- The app must expose accessibility; GTK and Qt follow the environment `run` sets, others (AccessKit) may need a flag: check its docs. Empty app list: accessibility off, window not focused, or the app crashed. `dbind-WARNING` lines are harmless.
- Only the current frame is exposed. One text can appear as both `label` and `button`: choose with `--role`.
- Read values (balances, identifiers, addresses) from the tree or the app's copy control plus `session.py run --session task-1 -- xclip -selection clipboard -o`; never transcribe long identifiers from an image.

## Windows and input

- After launch: `session.py window PID --session task-1` waits for the app's window (stops early if the app died), sizes it slightly under the screen so borders stay visible, moves it to 10,0 and activates it. `window` and `close` act only on apps `run` started (or their descendants).
- Before raw input: `xdotool windowactivate --sync WIN`; add `--clearmodifiers` to `key`/`type`. Hover about 0.3 s between `mousemove` and `click`: immediate-mode toolkits need a frame with the pointer over a widget (`wait_for.py --click` does this).

## After launch: is it healthy?

`kill -0 PID`; a screenshot (below; one flat color means nothing is drawn yet); `grep -E 'panicked at|FATAL:|Segmentation fault|Traceback' app.log`. Re-check after a few seconds: some apps die after the first frame.

## Wait on state, not time

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --app my-app --label "regex" --timeout 120      # appears; prints center and "match N of M"
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --app my-app --label "Loading" --gone --timeout 600
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --app my-app --label "^Next$" --role "push button" --nth 2 --click
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --app my-app --label "^Next$" --invoke          # AT-SPI action: no pointer
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --screen-stable 2 --timeout 30 [--region X,Y,W,H]
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --session task-1 --screen-change --timeout 30
```

Exit `0` reached, `1` timeout, `2` error (no session, app not on the bus or crashed, bad arguments). Only showing nodes count as present. `--click` skips matches that are empty, outside the screen or clipped by their window or an exposed scroll pane; `--invoke` needs a showing node with an action and ignores geometry. Both act on the N-th usable match (`--nth`, default first), and only on a completely read tree. A timeout says why: no match, or which matches were skipped and for what reason. `--gone` needs a completely read tree and a sighting first (else TIMEOUT "never seen"); add `--allow-unseen` when the label may have vanished before the first look. Prefer `--label`: spinners keep `--screen-*` from settling. Confirm each action's effect before the next step. Run long waits in the background, not as a long foreground sleep.

## egui / AccessKit

- The tree trails the screen by 3-5 s after a transition: gate each step with `wait_for --label NEW`, never dump right after a click.
- Windows and popups come as role `dialog` without extents; egui exposes no scroll pane, so a node scrolled out of view still reads as showing and `--visible`/`--click` cannot tell: prefer `--invoke`, or scroll it into view and check a screenshot before a coordinate click.
- Layout shifts (banners, validation text, scroll offset, late dialogs) move coordinates: act by label; `--invoke` also reaches popups drawn under a dialog and widgets behind occlusion.
- Many widgets are unlabeled; password entries have an empty label: find them with `--role "password text"` or `--focused`. A revealed password becomes a plain entry.

## Screenshots, secrets, evidence

- `session.py shot FILE --session task-1 [--mask-role ROLE]... [--mask-label REGEX]...`, then view with `Read`. It paints black over password entries, unnamed entries, entries named like secrets (recovery phrase, seed, password, private key, api key, any `token` except names, symbols, amounts, balances and ids of a token UI, pin, ...) and the nodes you name, using the accessibility tree. **Labels are never masked**: a secret shown as plain text (a label, a revealed value) needs `--mask-label REGEX` or `--mask-role label`. The capture stays in memory and the file appears only once masked (mode 0600). `shot` refuses, writing nothing, on an app without nodes, a partly unreadable tree, a secret without extents, a visible window whose pid has no accessibility app (only seen when the app sets `_NET_WM_PID`) or a window list or window pid that cannot be read, or a tree that changed during the capture: `wait_for` the new screen, then retry. `--no-mask` skips masking: never for shared evidence. A secret the tree does not expose is not masked: skip that shot.
- Re-capture or `--grep` before every click on a screen that may have changed. Never copy secret-bearing files into evidence, logs or PRs.
- Before reporting a broken control: reproduce 3-5 times, find a working sibling control, check the app log at that time, read the source gating. Keep screenshots plus a short index (step, expectation, result) outside the source tree; use `visual-diff` for annotated galleries.

## Graceful shutdown

An app with a database can need up to a minute to exit. `session.py close PID --session task-1` sends the user's close (Alt+F4) to its window, waits up to `--timeout` and reports whether the process exited (exit 1, not killed, when it did not; the exit status is not available, read the app log). Then `stop`: it terminates apps first and waits `--grace`, but never rely on SIGKILL for apps that persist state.

## Limitations

Protects against accidents and collisions with the user's desktop or other sessions, not against hostile processes of the same user.
- `stop` ends only processes `session.py` recorded (pid and start time): a daemon that leaves its process group, an app that outlives the launcher it was started through, or a process started from `env` exports is not stopped.
- A state directory path with characters outside `A-Za-z0-9/._-` (`HEADLESS_GUI_HOME`) works for the session bus but at-spi does not escape its own address: apps may not reach the accessibility bus.
- `--env` cannot set display, bus or other desktop variables; `start` refuses a state directory it did not create.
- The X display has no authorization cookie; it is not network-reachable (`-nolisten tcp`) but any local process of the user can connect.
- `a11y_dump`, `wait_for` and `shot` reads can block past `--timeout` while the app hangs.

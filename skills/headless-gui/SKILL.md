---
name: headless-gui
description: "This skill should be used when launching, reading, driving or visually verifying a desktop GUI app on a headless Linux machine (testing a GUI change, reproducing a UI bug, capturing screenshots as evidence). It starts a private virtual display with its own accessibility bus, reads widgets from the accessibility tree before pixels, and waits on UI state instead of sleeping."
allowed-tools: Read, Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py check), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py start *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py status *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py env *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py stop *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py *)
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
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py run --session task-1 --detach --log app.log -- ./my-app
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py run --session task-1 -- xdotool key Escape
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py status --session task-1
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/session.py stop --session task-1 [--grace 60]
```

- `start` picks a free display number (`-displayfd`), a private D-Bus session bus (and with it the a11y bus) and a private runtime dir; the user's display, buses and settings are never touched. A second `start` with a live name refuses.
- **Unique `--name` per task** (`task-<id>`), then `--session NAME` on every command (or `HEADLESS_GUI_SESSION`). Without it a command uses the only session and refuses when several exist, so stop only what your task started.
- `run` executes any command inside the session and is deliberately not pre-approved: expect a permission prompt. It scrubs the caller's display, Wayland, compositor-socket, bus and settings variables and pins the X11 backends. `--isolate DIR --env K=V` starts the app with a minimal environment (`HOME=DIR`, `PATH`, `LANG`, `BROWSER=/bin/true`, the session variables, your pairs): use it for apps with user data. Never attach to a running instance of the user's. `--detach` loses the exit status: poll its pid. Without `--log` a detached app logs into the session directory, deleted by `stop`.
- Shell state does not persist between Bash calls: prefix each call with `session.py run --`; or, for short helper commands, `ENVSNIP=$(session.py env --session N) || exit 1; eval "$ENVSNIP"` (it unsets the caller's desktop variables). Apps started that way are not stopped by `stop`: launch apps with `run`.
- `stop` sends SIGTERM to apps started with `run`, waits up to `--grace` (default 60 s), then SIGKILL, then stops Openbox, the bus and Xvfb. Always stop when done, also after failures.
- Exit codes: `0` ok, `1` no live session, `2` error; `run` returns the command's own status.

## Locate and read: accessibility tree first

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py --list                      # apps on the session's a11y bus
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/a11y_dump.py my-app --grep "save"        # [role] 'label' @(x,y wxh) center=(cx,cy)
```

- Click the printed `center`: `session.py run -- xdotool mousemove CX CY sleep 0.3 click 1`. Type after clicking a field: `xdotool type --delay 40 -- "text"`; keys: `xdotool key ctrl+a Tab Return`; scroll: `xdotool click --repeat 10 5` (4 = up).
- The app must expose accessibility; GTK and Qt follow the environment `run` sets, others (AccessKit) may need a flag: check its docs. Empty app list: accessibility off, window not focused, or the app crashed. `dbind-WARNING` lines are harmless.
- Only the current frame is exposed and the tree can lag after a transition. One text can appear as both `label` and `button`: choose by role. Toolkits list elements cut off outside the window as showing: check the center lies inside the window before clicking.
- Read values (balances, identifiers, addresses) from the tree or the app's copy control plus `session.py run -- xclip -selection clipboard -o`; never transcribe long identifiers from an image.

## Windows and input

- Wait for the window, stopping early if the app died: `session.py run -- sh -c 'for i in $(seq 120); do xdotool search --onlyvisible --pid PID && exit 0; kill -0 PID 2>/dev/null || exit 2; sleep 1; done; exit 1'` (0 mapped, 2 died, 1 timeout).
- Size it slightly under the screen so borders stay visible (1280x800: `xdotool windowsize WIN 1260 780 windowmove WIN 10 0`).
- Before input: `xdotool windowactivate --sync WIN`; add `--clearmodifiers` to `key`/`type`. Hover about 0.3 s between `mousemove` and `click`: immediate-mode toolkits need a frame with the pointer over a widget (`wait_for.py --click` does this).

## After launch: is it healthy?

`kill -0 PID`; screenshot the window center (`session.py run -- scrot -o -a X,Y,W,H shot.png`, view with `Read`; one flat color means nothing is drawn yet); `grep -E 'panicked at|FATAL:|Segmentation fault|Traceback' app.log`. Re-check after a few seconds: some apps die after the first frame.

## Wait on state, not time

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --app my-app --label "regex" --timeout 120      # appears; prints center
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --app my-app --label "Loading" --gone --timeout 600
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --app my-app --label "^Next$" --click           # wait, then click its center
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --screen-stable 2 --timeout 30 [--region X,Y,W,H]
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/headless-gui/wait_for.py --screen-change --timeout 30
```

Exit `0` reached, `1` timeout, `2` error (no session, app not on the bus or crashed, bad arguments). `--click` skips matches that are hidden, empty or outside the screen; `--gone` needs a completely read tree. Prefer `--label`: spinners keep `--screen-*` from settling. Confirm each action's effect before the next step. Run long waits in the background, not as a long foreground sleep.

## Screenshots, secrets, evidence

- `session.py run -- scrot -o file.png`, then view with `Read`. Re-capture or `--grep` before every click on a screen that may have changed; layout shifts (banners, validation text, scroll offset, late dialogs, modals blocking input) cause most mis-clicks.
- Screens showing a recovery phrase, password, key or token: capture into a `mkdir -m 700` directory, crop the secret out (`scrot -a`) or skip the shot; never copy such files into evidence, logs or PRs.
- Before reporting a broken control: reproduce 3-5 times, find a working sibling control, check the app log at that time, read the source gating. Keep screenshots plus a short index (step, expectation, result) outside the source tree; use `visual-diff` for annotated galleries.

## Graceful shutdown

An app with a database can need up to a minute to exit. Close it the way a user would (its quit control, or `xdotool windowactivate --sync WIN key alt+F4`), wait for its pid to exit, then `stop`. `stop` terminates apps first and waits `--grace`, but never rely on SIGKILL for apps that persist state.

## Limitations

Protects against accidents and collisions with the user's desktop or other sessions, not against hostile processes of the same user.
- `stop` ends only processes `session.py` recorded (pid and start time): a daemon that leaves its process group, an app that outlives the launcher it was started through, or a process started from `env` exports is not stopped.
- A state directory path with characters outside `A-Za-z0-9/._-` (`HEADLESS_GUI_HOME`) works for the session bus but at-spi does not escape its own address: apps may not reach the accessibility bus.
- `--env` cannot set display, bus or other desktop variables; `start` refuses a state directory it did not create.
- The X display has no authorization cookie; it is not network-reachable (`-nolisten tcp`) but any local process of the user can connect.
- `a11y_dump` and `wait_for` reads can block past `--timeout` while the app hangs.

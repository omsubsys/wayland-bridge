# wayland-bridge

A Hyprland agent that streams one native Wayland window over stdin/stdout,
written in [Blood](https://github.com/anomalyco/blood). No xpra dependency or
wire compatibility. Native rendering and SSH profile management belong to the
consumer.

The v1 framing and message set are wire-compatible with `x11-bridge` protocol
v1 (see [protocol.md](docs/protocol.md)). The protocol library, with catalogue
reading, capability negotiation, validated events and separate read and control
handles, is the Blood package `src/protocol` in
[x11-bridge](https://github.com/omsubsys/x11-bridge). Consumers use that package;
this repository depends on it too.

`wayland-bridge-agent` targets **Hyprland** (the Wayland compositor used by
Omarchy). It is the native-Wayland counterpart to `x11-bridge`:

- Catalogue and window metadata come from Hyprland's IPC socket
  (`$XDG_RUNTIME_DIR/hypr/<HYPRLAND_INSTANCE_SIGNATURE>/.socket.sock`).
- Selected-window capture uses `hyprland_toplevel_export_v1` with `wl_shm`
  buffers, converting XRGB8888/ARGB8888 pixels to opaque RGBA8 instead of the
  X11 Composite path. Window identities are the low 32 bits of the Hyprland
  window address, the same `handle` taken by `capture_toplevel`.
- With `--allow-input`, input uses Hyprland's virtual keyboard and virtual
  pointer protocols, with an embedded US `pc105` XKB keymap, and Hyprland IPC for
  focus, cursor warp and resize. Both Lua and older `name arguments` dispatchers
  are spoken.
- Titles follow Hyprland's event socket while running; initial metadata comes
  from the client list.

This is a raw-pixel, per-window correctness milestone: full frames are requested
at roughly 30 Hz and stale queued frames are replaced when the consumer is slow.
It is not a compressed remote-desktop implementation and does not use portals,
PipeWire, screen capture of the whole output, or a generic Wayland compositor
backend.

## Build and run

Blood 0.0.23 and clang are required. The agent is one static Linux binary for
x86-64 or ARM64; CI builds both and keeps them as workflow artifacts, and a `v*`
tag publishes them as a release.

```sh
cd src
blood pkg fetch
blood test --release && blood check && blood lint
BLOOD_CPU=generic blood build agent.main -o ../wayland-bridge-agent
```

That links against the host's C library. For the static binary that CI builds,
and the mock tests against it, run `sh scripts/test-blood-e2e.sh` (Docker).

The CLI requires the Wayland display socket and the Hyprland instance signature
explicitly. `WAYLAND_DISPLAY` may be a socket name resolved under an absolute
`XDG_RUNTIME_DIR`, or an absolute socket path. `HYPRLAND_INSTANCE_SIGNATURE`
selects `$XDG_RUNTIME_DIR/hypr/<signature>/.{socket,socket2}.sock`.

```sh
# One-shot binary catalogue. Window ids are low 32-bit Hyprland addresses.
./wayland-bridge-agent \
  --wayland-display "$WAYLAND_DISPLAY" \
  --instance "$HYPRLAND_INSTANCE_SIGNATURE" > catalogue.bin

# Streaming consumer ... the consumer selects the window id (decimal or 0x hex).
./wayland-bridge-agent \
  --wayland-display "$WAYLAND_DISPLAY" \
  --instance "$HYPRLAND_INSTANCE_SIGNATURE" \
  --window "$WAYLAND_BRIDGE_WINDOW"
```

Add `--allow-input` to offer `CAP_INPUT` and `CAP_RESIZE`; capture is read-only
by default. Diagnostics go to stderr, protocol data to stdout. The catalogue
lists only mapped, non-hidden clients with valid dimensions and nonzero unique
low-32-bit identities.

Hyprland must expose `hyprland_toplevel_export_manager_v1` (protocol versions
1-2) for capture; `--allow-input` additionally requires `zwp_virtual_keyboard_manager_v1`
and `zwlr_virtual_pointer_manager_v1`. If `ecosystem:enforce_permissions` is
enabled in a Hyprland build that gates screenshare protocols, allow the agent
binary for screencopy. The README cannot replace checking your compositor's
protocol/permission configuration; real Omarchy desktop acceptance remains
separate from the mock fixture.

## Transport contract

See [protocol.md](docs/protocol.md) for framing and session rules. In streaming
mode the agent sends `Hello` with a fresh random generation and window identity
0. The consumer replies with `Hello` using that generation and a supported
capability subset that includes capture. The selected window then has identity
1 for that transport.

Each update is `Window` metadata followed by a complete `Frame`. Consumer
`Pause` stops capture, releases held input and discards locally queued frames;
`Resume` requests fresh frames. When the window is unmapped or hidden the agent
releases held input and emits `Pause`; a later visible capture resumes with a
new `Window`/`Frame` pair. Destroy terminates the subscription. EOF ends the
transport. Applications survive disconnect.

Malformed messages, stale identities, unsupported directions and rejected
input terminate the transport and release held input. Text is limited to 4096
bytes; packets are limited to 32 MiB, consumer payloads to 1 MiB.

## Clipboard

With `--allow-input`, the agent offers plain-text clipboard sharing when
Hyprland has `ext_data_control_manager_v1` or `zwlr_data_control_manager_v1`,
which need no focused window. A view-only stream gets none. The behaviour and
the wire messages are `x11-bridge`'s:

- Text from the consumer becomes the Wayland clipboard before any input that
  follows it, so a paste key sent after it finds it.
- Text an app copies is sent to the consumer, as is what was on the clipboard
  when the consumer connected.
- Only UTF-8 of up to 1 MiB is carried: no images or rich text, and the primary
  selection is left alone. Larger text is not sent on, and larger consumer text
  ends the stream. An app has 3 seconds to hand over what it copied.
- Unlike `x11-bridge`, an app's empty text is not sent on, since a source that
  died gives the same.

The clipboard belongs to the whole desktop. Every stream on it is told of each
copy, a consumer's included, and X11 apps see it through Hyprland's XWayland
sync. A copy marked as a password manager's secret is sent on like any other, as
`x11-bridge` does.

The consumer's text is offered for as long as the agent runs. Hyprland empties
the clipboard when the agent exits, however it exits. Omarchy's shell then puts
back the last text it recorded, and its clipboard history keeps what consumers
send.

## Input

Pointer coordinates are pixels of the frame. The agent converts them to
Hyprland's logical pixels by the ratio of the window's size to the frame's, so
monitor scaling, fractional too, maps exactly. Pointer motion is warped to the
desktop position through Hyprland only while the selected window is focused or
a button is held; an unfocused click focuses the selected window first. Core
buttons 1 through 5 are accepted (1 left, 2 middle, 3 right; 4/5 emit wheel
axis events). Coordinates outside the frame are rejected.

A scroll moves the pointer to its last position in the window without focusing
it. A scroll or button press is dropped if something else would receive it
there: another window, its group bar or its resize border, a panel, a workspace
that is not shown, or the screen's edge for a window partly off it. With
`input:follow_mouse = 0` a scroll also needs the window focused. When a pointer
lock holds the cursor, input goes where the cursor is, if that is on the window
and nothing covers it, and a scroll also needs the window focused. A press is
dropped if something else moved the pointer while it was being placed. Wheel
steps that queue up are checked once and sent together. A dropped input is
reported on standard error, at most once a second.

If the agent is killed or crashes with a key held, Hyprland keeps the key down
and swallows the next press of it, once. To have Hyprland release such keys, set
this, which applies to every virtual keyboard:

```lua
hl.config({input = {virtualkeyboard = {release_pressed_on_close = true}}})
```

The agent does not send a release ahead of each press to clear a stuck key:
applications would not see it, but Hyprland runs release bindings for it, so a
binding such as push-to-talk would fire twice.

Hyprland has no query for what is under the pointer, so the agent works it out
from the window, monitor and layer lists. Those do not say which layer surfaces
let the pointer through, and shells such as Omarchy's keep large invisible ones
mapped. So a layer surface counts as cover only inside the strips its monitor
reserves for panels. **A click on a notification, dock icon, launcher or other
popup outside those strips reaches it, not the window underneath**, as does one
on a panel that reserves no space. Under a fullscreen window a panel that
Hyprland hides takes nothing, but another surface that reaches into a reserved
strip still counts there. Another window's menu that reaches over this one is
not seen.

Keyboard input accepts level-zero keysyms with explicit modifier key presses,
matching `x11-bridge`. Keys are translated through the embedded US `pc105`
keymap to evdev codes; modifier keys update the virtual keyboard modifier mask,
and lock keys toggle their locked bit. A keysym with no level-zero keycode is
dropped with a line on standard error, and nothing is held for it.
Keyboard events are injected only while the selected window has Hyprland
keyboard focus: pressing a key while unfocused releases held input. A consumer
that switches between its windows, with Alt+Tab say, only starts typing into
another stream, so a new key press first moves the focus to this window when it
is on another streamed window (see [Streamed window
marks](#streamed-window-marks)). Focus on any other window stays there. No key
is pressed while the session is locked, so a lock screen cannot be unlocked
through a stream. Focus loss,
pause, hide/unmap, transport errors, transport EOF and `SIGHUP`, `SIGINT`,
`SIGQUIT` or `SIGTERM` release keys and buttons held by this transport.
`Input::ReleaseAll` releases them explicitly.

Input is global desktop input from virtual devices. Physical input, compositor
shortcuts, grabs by other applications, keyboard layout changes made after
startup and compositor policies still affect delivery; the agent cannot detect
or adopt physical keys already held outside the transport. `SIGKILL` or
compositor failure cannot guarantee input cleanup.

`Resize { width, height }` is available when `CAP_RESIZE` is negotiated and the
consumer is not paused. The size is in frame pixels. A tiled window is sized by
Hyprland's layout, so the agent floats it first, tags it
`wayland-bridge-floated` and leaves it floating. It resizes nothing while a
window on the workspace is fullscreen or maximized, nor a tiled window in a
group; the stream then goes on at the window's own size.

Hyprland resizes a floating window about its centre, which can put part of it
off the screen, where presses are dropped. Once a resize has settled (a quarter
of a second after the last one, and again a little later for a slow
application), the agent moves a window it floated back inside what panels leave
of its monitor, never to another one. A window too large for that area starts at
its top left. A window that floats by itself is not moved.

Floating windows can cover one another, so a button press on a covered part of a
window the consumer has sized raises it first, but only if it has the focus and
every window above it that overlaps it anywhere, not only at the point, is a
floating, unpinned window with that tag. Dialogs and other windows that float by
themselves never have it. A tiled window covered only by such windows is
floated where it is first. Otherwise the press is dropped, as is a press while
Hyprland refuses the window focus. The tag is a hint: any program of the same
user can set it. It stays on the window after the stream ends, so a window later
tiled and floated again by hand still counts.

`--pid PID`, with `--window`, refuses a window that process does not own.
Hyprland reuses the addresses of closed windows, so a caller that chose a
window by its process should pass it.

## Streamed window marks

Under Hyprland, [`x11-bridge-agent`](https://github.com/omsubsys/x11-bridge) and `wayland-bridge-agent` share one record of
which windows are being streamed, so that typing follows a consumer from either
kind of window to the other. Each repository carries the same
`src/agent/streamed.c`; a change to the contract belongs in both.

- A window's mark is the file
  `$XDG_RUNTIME_DIR/omsubsys-streamed/<HYPRLAND_INSTANCE_SIGNATURE>_<address>`,
  the Hyprland window address in lower-case hex without `0x`.
- The directory is this user's, mode 0700. Neither it nor a mark may be a
  symbolic link. Otherwise nothing is marked and nothing counts as marked.
- A transport that takes input holds a read lock on the file that belongs to its
  open file description (`fcntl` `F_OFD_SETLK`), so several can hold it and the
  kernel drops it when the process goes, however it goes. A mark is live only
  while such a lock is held, which `F_OFD_GETLK` tells without taking one. The
  file is left behind and means nothing without the lock.
- `wayland-bridge-agent` writes in the file which windows were opened from the
  marked one by its consumer: their Hyprland addresses, 8 bytes each,
  little-endian, at most 64. `x11-bridge-agent` streams those of a browser it is
  already showing. A transport that starts empties the file.
- A `wayland-bridge-agent` that takes input records what of its own the
  compositor has handled in `<mark>.input-<consumer>`, beside the mark: 256
  pairs of times, 8 bytes each, little-endian, `CLOCK_MONOTONIC` nanoseconds,
  when a batch was queued and when word of it was read. Unused pairs are zero.
  `<consumer>` is the name in `WAYLAND_BRIDGE_CONSUMER`, up to 64 letters,
  digits, `-` and `_`, which whatever starts a consumer's agents gives to all of
  them and to no other consumer's; without one nothing is written or read. The
  file is written aside and renamed, so it is never read half written.
- A new key press, not a repeat or a key held since before, moves the focus to
  the transport's window only while Hyprland's active window has a live mark,
  and never under a session lock. A dialog or launcher that holds the keyboard
  keeps it: Hyprland refuses the request and the key is dropped.
- An agent from before this neither marks nor looks, so a switch to or from its
  windows needs a click, as it did.

### Windows the consumer opened

Hyprland lists a browser's sign-in popup just like a window that somebody at the
desktop opens in the same browser. So the agent goes by what led to it. A window
is put down to the consumer when all of these hold:

- The consumer pressed a key or button in the streamed window, and the press was
  delivered, no more than 6 seconds before. Chromium lets a page open a window
  for 5 seconds after one.
- The focus has not gone to another window since.
- Nobody else has used the keyboard or pointer since 6 seconds before the press,
  as a window that they asked for may take as long to open.
  `ext_idle_notifier_v1` version 2 tells of all input to the seat. The agent
  asks the compositor to answer just before and just after each batch of its
  own, and what is heard between the two answers is its own. The compositor
  takes a client's requests in one go, so nothing else falls between them.
  Input in the last 50 ms before the window does not count, as a window that
  appears under the pointer is itself taken for some.

Some input that is not this transport's is still the consumer's, and is not held
against it:

- What the agents of the popups it opened sent, such as the keys that close one
  or the release as its stream ends. Each of the consumer's agents
  [records](#streamed-window-marks) when its own input was queued and when it
  heard of it; this agent knows when it had nothing left to read and when it
  read each input. One record accounts for one input heard in between, however
  late either of them runs, and for no more: a person's input beside it is
  still one too many. Only the popups on record here, of the same consumer, are
  looked at. Moving the pointer is not input to the seat, and records nothing.
- What the input method does in answer. Fcitx, which Omarchy runs, uses its
  virtual keyboard when a window opens or closes or the focus moves. Hyprland
  names that keyboard on its event socket, and the first input heard within
  20 ms of that is left out, if one of the consumer's popups came or went, or
  one of its agents sent input, in the second before. Not input read more than
  20 ms after the agent last had nothing to read.

What can still go wrong:

- A person's input within 5 ms of the consumer's is heard as one with it, and so
  is missed.
- A person's input can be taken for fcitx's where fcitx answers without causing
  input of its own, if it comes within those 20 ms.
- On a busy machine fcitx's input may be heard too late, and the popup is then
  left out.
- The records, like the marks, can be written by any process of the same user.

Anything else is left out, so a popup can be missed while somebody uses the
desktop or another viewer, and for 6 seconds after. Streams of the consumer's
other applications count as another viewer, and so do the agents of the popup a
popup was opened from. Input methods other than fcitx5 are not allowed for.
Without that protocol nothing is recorded. What was done at the desktop before
the stream began is not known, and a program that opens a window by itself
within those 6 seconds cannot be told from the consumer.

## Verification

Both run in CI.

`sh scripts/test-blood-e2e.sh` (x86-64 and ARM64) runs the unit tests, the shared
protocol package's tests at the locked commit, and `scripts/e2e.py`: the built
agent against a mock compositor and mock Hyprland sockets. It covers the
catalogue, pixel conversion, the handshake, input and every path that releases
it, pause, hide, close, limits, errors and exit statuses, and a compositor that
stops reading.

`sh scripts/test-hyprland.sh` (x86-64, needs `sudo modprobe vkms`) runs
`scripts/hyprland/guest.py` against Hyprland 0.57.2 in a container with software
rendering and real client windows: captured pixels, typed text, keysyms,
clicks, scrolling, windows covered by another window or a panel, on a hidden
workspace or holding a pointer lock, Omarchy-shaped shell layers, release on EOF
and `SIGTERM`,
resize, title and close, and whole and fractional monitor scales. It does not
cover the clipboard, which the mock tests do.

Not yet covered: a physical Omarchy desktop, with GPU capture formats, its
configuration and its latency. To check one, in an Omarchy terminal:

1. Download the artifact for your machine from the latest CI run on `main` and
   unpack it.
2. List windows, then stream one with a v1 consumer:
   `./wayland-bridge-agent --wayland-display "$WAYLAND_DISPLAY" --instance "$HYPRLAND_INSTANCE_SIGNATURE"`
3. Add `--window ID --allow-input`, then type, click, scroll, resize a floating
   window and disconnect while holding a key. Nothing should stay pressed.

## Private session configuration

Keep connection settings in your shell or a file outside the repository. `.env`,
`.env.*`, `*.local` and `private/` are ignored as an additional guard; the repo
does not read them automatically. The agent only takes explicit CLI arguments
and `XDG_RUNTIME_DIR` from the environment.

Audio and codecs are outside the bridge protocol. The consumer handles native
macOS rendering.

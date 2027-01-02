#!/usr/bin/env python3
"""End-to-end checks of the agent against the mock compositor and Hyprland.

Usage: e2e.py AGENT [NAME-SUBSTRING...]
"""

import faulthandler
import fcntl
import itertools
import json
import socket
import os
import queue
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from mock import *

# Keysyms.
A, B, SHIFT, CAPS = 0x61, 0x62, 0xFFE1, 0xFFE5
LEFT_BUTTON, RIGHT_BUTTON, MIDDLE_BUTTON = 0x110, 0x111, 0x112
SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "agent")
KEY_A, KEY_B, KEY_SHIFT, KEY_CAPS = 30, 48, 42, 58  # evdev codes
USAGE = "usage: wayland-bridge-agent --wayland-display DISPLAY --instance SIGNATURE [--window ID [--pid PID] [--allow-input]]"
TESTS = []
MARKERS = itertools.count(200)


def alone(function):
    """Run after the others, by itself: it times the agent, and the stand-ins of
    tests beside it take the same interpreter lock."""
    function.alone = True
    return function


def test(function):
    TESTS.append(function)
    return function


def window_payload(width, height, title):
    return struct.pack("<II", width, height) + title.encode()


def holding(fixture, stream):
    """Hold a key, a modifier and a button on the focused window."""
    stream.expect(FRAME)
    stream.motion(5, 6)
    stream.button(1, True)
    stream.key(SHIFT, True)
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "held key")


def released(fixture):
    until(lambda: (KEY_A, 0) in fixture.wayland.keys(), "key release")
    until(lambda: (KEY_SHIFT, 0) in fixture.wayland.keys(), "modifier release")
    until(lambda: (LEFT_BUTTON, 0) in fixture.wayland.buttons(), "button release")
    until(lambda: fixture.wayland.modifiers()[-1] == (0, 0, 0, 0), "cleared modifier mask")


@test
def catalogue_lists_mapped_hyprland_windows(fixture):
    hello, window = fixture.catalogue()
    assert hello[0] == HELLO and hello[2] == 0 and hello[1] != 0 and hello[3] == bytes(4)
    assert window == (WINDOW, hello[1], 0x12345678, window_payload(96, 64, "Fixture Window"))
    assert fixture.hypr.log == ["j/clients"]


@test
def catalogue_filters_orders_and_bounds_clients(fixture):
    long = "窓" * 2000
    fixture.hypr.clients = [
        client(address="0x900000002", title="second", size=[16384, 1]),
        client(address="0x3", hidden=True),
        client(address="0x4", mapped=False),
        client(address="0x5", size=[0, 10]),
        client(address="0x6", size=[10, 16385]),
        client(address="0x7", size=[-1, 10]),
        client(address="0x800000000", title="zero identity"),
        client(address="nonsense", title="unparsable"),
        client(address="0x800000002", title=long),
        client(address="1", title="first", extra={"nested": [1, 2]}),
    ]
    got = fixture.catalogue()[1:]
    assert [(p[2], p[3][8:].decode()) for p in got] == [(1, "first"), (2, "窓" * 1365)], got
    fixture.hypr.clients = []
    assert len(fixture.catalogue()) == 1


@test
def catalogue_rejects_malformed_client_lists(fixture):
    for reply in (b"{}", b"nonsense", b'[{"mapped":true}]', b'[{"address":1}]', b'[{"address":"1","size":[1]}]',
                  b'[{"address":"1","mapped":null}]', b'[{"address":"1","at":[1.5,2]}]', b'[{"address":"1","address":"2"}]'):
        fixture.hypr.replies["j/clients"] = reply
        status, out, err = fixture.run("--wayland-display", "wayland-test", "--instance", "test")
        assert (status, out, err) == (1, b"", "wayland-bridge-agent: malformed Hyprland client list\n"), (reply, err)


@test
def rejects_bad_options_and_environment(fixture):
    base = ["--wayland-display", "wayland-test", "--instance", "test"]
    cases = [
        (["--nonsense"], USAGE),
        (base + ["--window"], USAGE),
        (base + ["--instance", "test"], USAGE),
        (base + ["--window", "1", "--window", "2"], USAGE),
        (base + ["--window", "1", "--allow-input", "--allow-input"], USAGE),
        ([], "explicit --wayland-display required"),
        (["--instance", "test"], "explicit --wayland-display required"),
        (["--wayland-display", "wayland-test"], "explicit --instance (HYPRLAND_INSTANCE_SIGNATURE) required"),
        (["--wayland-display", "", "--instance", "test"], "invalid agent options"),
        (base + ["--allow-input"], "invalid agent options"),
        (base + ["--window", "0"], "invalid window id"),
        (base + ["--window", "0x0"], "invalid window id"),
        (base + ["--window", ""], "cannot parse integer from empty string"),
        (base + ["--window", "0x"], "cannot parse integer from empty string"),
        (base + ["--window", "12x"], "invalid digit found in string"),
        (base + ["--window", "-1"], "invalid digit found in string"),
        (base + ["--window", "+"], "invalid digit found in string"),
        (base + ["--window", "4294967296"], "number too large to fit in target type"),
        (base + ["--window", "0x100000000"], "number too large to fit in target type"),
        (["--wayland-display", "wayland-test", "--instance", "a/b"], "invalid Hyprland instance signature"),
        (["--wayland-display", "wayland-test", "--instance", ".."], "invalid Hyprland instance signature"),
        (["--wayland-display", "wayland-test", "--instance", "absent"], "No such file or directory (os error 2)"),
        (base + ["--window", "+305419896", "--instance"], USAGE),
        (base + ["--window", "7"], "selected Hyprland window was not found"),
        (base + ["--window", "7", "--pid"], USAGE),
        (base + ["--window", "7", "--pid", "1", "--pid", "1"], USAGE),
        (base + ["--pid", "4242"], "invalid agent options"),
        (base + ["--window", "7", "--pid", "0"], "invalid process id"),
        (base + ["--window", "7", "--pid", "-1"], "invalid process id"),
        (base + ["--window", "7", "--pid", "12x"], "invalid process id"),
        (base + ["--window", "7", "--pid", "2147483648"], "invalid process id"),
        (base + ["--window", "305419896", "--pid", "4243"], "selected Hyprland window belongs to another process"),
    ]
    for args, reason in cases:
        status, out, err = fixture.run(*args)
        assert (status, out, err) == (1, b"", f"wayland-bridge-agent: {reason}\n"), (args, status, err)
    for env in ({}, {"XDG_RUNTIME_DIR": "relative"}):
        status, out, err = fixture.run(*base, env=env)
        assert (status, err) == (1, "wayland-bridge-agent: absolute XDG_RUNTIME_DIR required\n"), err


@test
def reports_unusable_selected_windows_and_compositors(fixture):
    def fails(reason, window=ADDRESS, display="wayland-test", allow_input=False):
        stream = fixture.stream(window=window, display=display, allow_input=allow_input, read=False)
        status, err = stream.wait()
        assert (status, err) == (1, f"wayland-bridge-agent: {reason}\n"), (reason, status, err)
        assert stream.process.stdout.read() == b""

    fixture.hypr.clients = [client(hidden=True)]
    fails("selected Hyprland window is not mapped")
    fixture.hypr.clients = [client(), client(address="0x112345678")]
    fails("ambiguous Hyprland window id")
    fixture.hypr.clients = [client()]
    fails("No such file or directory (os error 2)", display="absent")
    for missing, allow_input in (("wl_shm", False), ("hyprland_toplevel_export_manager_v1", False),
                                 ("wl_seat", True), ("zwp_virtual_keyboard_manager_v1", True),
                                 ("zwlr_virtual_pointer_manager_v1", True)):
        with Fixture(fixture.agent) as other:
            other.wayland.globals = [g for g in other.wayland.globals if g[0] != missing]
            stream = other.stream(allow_input=allow_input, read=False)
            status, err = stream.wait()
            assert (status, err) == (1, f"wayland-bridge-agent: Wayland compositor does not offer {missing}\n"), err


@test
def capture_only_stream_sends_pixels(fixture):
    stream = fixture.stream()
    assert stream.capabilities == CAPTURE
    window = stream.expect(WINDOW)
    assert window == (WINDOW, stream.generation, 1, window_payload(96, 64, "Fixture Window"))
    frame = stream.next()
    assert frame == (FRAME, stream.generation, 1, struct.pack("<II", 96, 64) + expected_rgba(96, 64))
    assert not fixture.wayland.requests("zwp_virtual_keyboard_manager_v1")
    assert fixture.wayland.requests(name="capture_toplevel")[0][2][1:] == [0, 0x12345678]
    assert all(a[1] == 1 for _, _, a in fixture.wayland.requests(name="copy"))
    stream.eof()
    assert stream.wait() == (0, "")


@test
def converts_inverted_argb_and_padded_frames(fixture):
    fixture.wayland.auto = False
    fixture.wayland.y_invert = True
    fixture.wayland.format = 0
    stream = fixture.stream(window="305419896")
    fixture.wayland.allow()
    assert stream.expect(FRAME)[3][8:] == expected_rgba(96, 64, y_invert=True)
    fixture.wayland.y_invert = False
    fixture.wayland.stride_padding = 16
    fixture.wayland.allow()
    assert stream.expect(FRAME)[3][8:] == expected_rgba(96, 64)


@test
def rejects_unusable_frame_layouts(fixture):
    for change, reason in (({"format": 2}, "unsupported wl_shm pixel format"),
                           ({"width": 0}, "invalid frame dimensions"),
                           ({"height": 16385}, "invalid frame dimensions"),
                           ({"width": 4096, "height": 4096}, "frame exceeds payload limit"),
                           ({"stride_padding": -4}, "frame stride is too small")):
        with Fixture(fixture.agent) as other:
            for name, value in change.items():
                setattr(other.wayland, name, value)
            stream = other.stream()
            assert stream.wait() == (1, f"wayland-bridge-agent: {reason}\n"), reason
            assert [p[0] for p in stream.seen] == [HELLO]


@test
def streams_input_and_lifecycle(fixture):
    stream = fixture.stream(allow_input=True)
    assert stream.capabilities == CAPTURE | CAN_INPUT | CAN_RESIZE
    stream.expect(FRAME)
    until(lambda: fixture.wayland.keymaps, "keymap")
    keymap = fixture.wayland.keymaps[0]
    # A C string holding xkbcommon's own compilation of the layout.
    assert keymap == open(os.path.join(SOURCE, "us-pc105.xkb"), "rb").read() + b"\0"

    # Hyprland loads it with xkbcommon, so xkbcommon must accept it.
    if xkbcli := shutil.which("xkbcli"):
        done = subprocess.run([xkbcli, "compile-keymap", "--from-xkb"], input=keymap.rstrip(b"\0"), capture_output=True)
        # Version 1.5 exits 1 here even on success, so judge by what it printed.
        assert b"modifier_map Shift" in done.stdout and b"ERROR" not in done.stderr, done.stderr.decode()

    # Motion on an unfocused window does not move the desktop pointer.
    stream.motion(5, 6)
    settled(fixture, stream)
    assert not acted(fixture)

    # A button press focuses the window, warps the pointer and clicks.
    stream.button(1, True)
    until(lambda: (LEFT_BUTTON, 1) in fixture.wayland.buttons(), "press")
    assert acted(fixture) == ["focuswindow address:0x12345678", "movecursor 105 206"]
    stream.motion(7, 8)
    until(lambda: "movecursor 107 208" in fixture.hypr.dispatches(), "drag")
    stream.button(1, False)
    until(lambda: (LEFT_BUTTON, 0) in fixture.wayland.buttons(), "release")
    for button, code in ((2, MIDDLE_BUTTON), (3, RIGHT_BUTTON)):
        stream.button(button, True)
        stream.button(button, False)
        until(lambda: (code, 0) in fixture.wayland.buttons(), "button")
    stream.button(4, True)
    stream.button(4, False)
    stream.button(5, True)
    until(lambda: len(fixture.wayland.requests(name="axis")) == 2, "scroll")
    assert [a[1:] for _, _, a in fixture.wayland.requests(name="axis")] == [[0, -15.0], [0, 15.0]]

    # Level-zero keysyms with explicit modifiers.
    stream.key(A, True)
    stream.key(SHIFT, True)
    until(lambda: fixture.wayland.modifiers()[-1:] == [(1, 0, 0, 0)], "shift mask")
    stream.key(A, False)
    stream.key(SHIFT, False)
    stream.key(B, False)  # not held, so ignored
    until(lambda: fixture.wayland.modifiers()[-1:] == [(0, 0, 0, 0)], "no modifiers")
    until(lambda: (KEY_SHIFT, 0) in fixture.wayland.keys(), "shift release")
    assert fixture.wayland.keys() == [(KEY_A, 1), (KEY_SHIFT, 1), (KEY_A, 0), (KEY_SHIFT, 0)]

    # Lock keys toggle their locked bit.
    for expected in (2, 0):
        stream.key(CAPS, True)
        stream.key(CAPS, False)
        until(lambda: fixture.wayland.keys().count((KEY_CAPS, 0)) == (1 if expected else 2), "caps")
        until(lambda: fixture.wayland.modifiers()[-1] == (0, 0, expected, 0), "locked mask")

    # Explicit release.
    stream.key(B, True)
    until(lambda: (KEY_B, 1) in fixture.wayland.keys(), "b")
    stream.release_all()
    until(lambda: (KEY_B, 0) in fixture.wayland.keys(), "release all")

    # Pausing releases held input and stops capture; resuming restarts it.
    stream.key(B, True)
    until(lambda: fixture.wayland.keys().count((KEY_B, 1)) == 2, "b again")
    stream.pause()
    until(lambda: fixture.wayland.keys().count((KEY_B, 0)) == 2, "pause release")
    time.sleep(0.1)
    captures = len(fixture.wayland.requests(name="capture_toplevel"))
    time.sleep(0.15)
    assert len(fixture.wayland.requests(name="capture_toplevel")) == captures
    while not stream.events.empty():
        stream.next()
    stream.release_all()  # allowed while paused
    stream.resume()
    assert stream.expect(WINDOW)
    assert stream.next()[0] == FRAME

    stream.resize(120, 80)
    until(lambda: "resizewindowpixel exact 120 80,address:0x12345678" in fixture.hypr.dispatches(), "resize")

    fixture.wayland.fail_capture = True
    fixture.hypr.clients = []
    assert stream.expect(DESTROY) == (DESTROY, stream.generation, 1, b"")
    assert stream.next() is None
    assert stream.wait() == (0, "")


@test
def keycodes_agree_with_the_keymap(fixture):
    """The agent sends evdev codes; the compositor adds 8 to reach the XKB keycode."""
    keymap = open(os.path.join(SOURCE, "us-pc105.xkb")).read()
    data = open(os.path.join(SOURCE, "keymap_data.blood")).read()
    keysyms, codes = ([int(v) for v in re.search(name + r".*?= \[([\d, ]+)\]", data).group(1).split(",")]
                      for name in ("KEYSYMS", "CODES"))
    keycodes = {name: int(code) for name, code in re.findall(r"<(\w+)>\s*= (\d+);", keymap)}
    first = {keycodes[name]: symbol for name, symbol in
             re.findall(r"key <(\w+)>\s*\{[^}]*?\[\s*(\w+)", keymap)}
    names = {"BackSpace": 0xFF08, "Tab": 0xFF09, "Return": 0xFF0D, "Escape": 0xFF1B, "space": 32,
             "a": 0x61, "1": 0x31, "minus": 0x2D, "Shift_L": 0xFFE1, "Control_L": 0xFFE3}
    for name, keysym in names.items():
        code = codes[keysyms.index(keysym)]
        assert first[code + 8] == name, (name, code, first.get(code + 8))
    assert all(code + 8 in first for code in codes)


@test
def lua_configured_hyprland_gets_lua_dispatchers(fixture):
    fixture.hypr.lua = True
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.motion(5, 6)
    stream.button(1, True)
    until(lambda: (LEFT_BUTTON, 1) in fixture.wayland.buttons(), "press")
    stream.resize(120, 80)
    until(lambda: fixture.hypr.clients[0]["size"] == [120, 80], "resize")
    # The plain form is tried once; after its refusal only Lua is sent.
    assert fixture.hypr.dispatches() == [
        "focuswindow address:0x12345678",
        "hl.dsp.focus({window = 'address:0x12345678'})",
        "hl.dsp.cursor.move({x = 105, y = 206})",
        "hl.dsp.window.float({window = 'address:0x12345678', action = 'on'})",
        "hl.dsp.window.tag({window = 'address:0x12345678', tag = '+wayland-bridge-floated'})",
        "hl.dsp.window.resize({x = 120, y = 80, relative = false, window = 'address:0x12345678'})",
    ]


@test
def scaled_monitor_maps_frame_pixels(fixture):
    fixture.hypr.scale = 2.0
    fixture.hypr.clients = [client(size=[48, 32])]
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)  # 96x64: twice the logical size
    stream.motion(91, 61)
    stream.button(1, True)
    until(lambda: (LEFT_BUTTON, 1) in fixture.wayland.buttons(), "press")
    assert fixture.hypr.dispatches()[-1] == "movecursor 145 230"
    stream.resize(120, 80)
    until(lambda: "resizewindowpixel exact 60 40,address:0x12345678" in fixture.hypr.dispatches(), "resize")


@test
def title_events_update_window_metadata(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    fixture.hypr.emit(b"windowtitle>>999,other\nworkspace>>1\n\xff\xfe\n")
    fixture.hypr.emit("windowtitle>>12345678,renamed, with a comma")
    wanted = window_payload(96, 64, "renamed, with a comma")
    until(lambda: stream.expect(WINDOW)[3] == wanted, "new title")
    # What Hyprland itself sends: a bare `windowtitle`, then the title in `v2`.
    fixture.hypr.emit("windowtitle>>12345678\nwindowtitlev2>>12345678,again, renamed")
    wanted = window_payload(96, 64, "again, renamed")
    until(lambda: stream.expect(WINDOW)[3] == wanted, "v2 title")


def retitled_while_starting(fixture, **options):
    """The title changes once the agent has looked, before it can hear of it."""
    def change():
        fixture.hypr.clients = [dict(fixture.hypr.clients[0], title="Sign in")]

    fixture.hypr.after["clients"] = change
    payload = fixture.stream(**options).expect(WINDOW)[3]
    assert payload == window_payload(96, 64, "Sign in"), payload


@test
def a_title_changed_while_the_stream_starts_is_not_missed(fixture):
    retitled_while_starting(fixture)


@test
def nor_is_it_when_the_process_is_checked(fixture):
    retitled_while_starting(fixture, pid=fixture.hypr.clients[0]["pid"])


@test
def close_event_delivers_destroy_and_releases(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.hypr.emit("closewindow>>12345678")
    stream.expect(DESTROY)
    released(fixture)
    assert stream.wait() == (0, "")


@test
def hidden_windows_pause_and_return(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.hypr.clients = [client(hidden=True)]
    fixture.wayland.fail_capture = True
    assert stream.expect(PAUSE) == (PAUSE, stream.generation, 1, b"")
    released(fixture)
    time.sleep(0.1)
    assert stream.events.empty()
    fixture.wayland.fail_capture = False
    fixture.hypr.clients = [client()]
    stream.expect(WINDOW)
    assert stream.next()[0] == FRAME
    stream.eof()
    assert stream.wait() == (0, "")


@test
def hidden_window_that_closes_is_destroyed(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    fixture.hypr.clients = [client(mapped=False)]
    fixture.wayland.fail_capture = True
    stream.expect(PAUSE)
    fixture.hypr.clients = []
    stream.expect(DESTROY)
    assert stream.wait() == (0, "")


@test
def repeated_capture_failure_is_fatal(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    before = len(fixture.wayland.requests(name="capture_toplevel"))
    fixture.wayland.fail_capture = True
    assert stream.wait() == (1, "wayland-bridge-agent: Hyprland failed to capture selected window\n")
    assert len(fixture.wayland.requests(name="capture_toplevel")) - before in (3, 4)
    released(fixture)


@test
def focus_loss_releases_held_input(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.hypr.active = "0x999"
    released(fixture)
    # Keys are dropped while unfocused, and motion no longer moves the pointer.
    keys, moves = len(fixture.wayland.keys()), acted(fixture)
    stream.key(B, True)
    stream.motion(1, 1)
    settled(fixture, stream)
    assert len(fixture.wayland.keys()) == keys and acted(fixture) == moves


@test
def consumer_eof_releases_held_input(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    stream.eof()
    released(fixture)
    assert stream.wait() == (0, "")


@test
def rejected_consumer_packets_end_the_stream_and_release_input(fixture):
    generation_error = "stale transport generation"
    unavailable = "invalid consumer message or unavailable capability"
    header = packet(PAUSE, 1, 1)
    cases = [
        (lambda s: s.send(PAUSE, generation=s.generation ^ 1), generation_error),
        (lambda s: s.send(PAUSE, window=2), "stale window identity"),
        (lambda s: s.send(HELLO, struct.pack("<I", 1), window=0), "stale window identity"),
        (lambda s: s.send(HELLO, struct.pack("<I", 1)), unavailable),
        (lambda s: s.send(DESTROY), unavailable),
        (lambda s: (s.pause(), s.key(A, True)), unavailable),
        (lambda s: (s.pause(), s.resize(10, 10)), unavailable),
        (lambda s: s.resize(0, 10), "invalid message payload"),
        (lambda s: s.send(INPUT, b"\x09"), "invalid message payload"),
        (lambda s: s.write(b"X" + header[1:]), "unsupported protocol header"),
        (lambda s: s.write(header[:6] + b"\x0b\x00" + header[8:]), "unknown message kind"),
        (lambda s: s.write(header[:8] + struct.pack("<I", 1048577) + header[12:]), "oversized payload"),
        (lambda s: s.write(packet(PAUSE, 0, 1)), "invalid generation or oversized payload"),
        (lambda s: s.write(packet(PAUSE, 1, 0)), "window identity must be nonzero"),
        (lambda s: s.write(packet(PAUSE, 1, 1, b"x")), "control packet must be empty"),
        (lambda s: (s.write(header[:20]), s.eof()), "failed to fill whole buffer"),
        (lambda s: s.key(0, True), "invalid keysym"),
        (lambda s: s.button(6, True), "invalid message payload"),
        (lambda s: s.motion(96, 0), "pointer outside window"),
        (lambda s: s.motion(0, 64), "pointer outside window"),
    ]
    for send, reason in cases:
        with Fixture(fixture.agent) as other:
            stream = other.stream(allow_input=True)
            holding(other, stream)
            send(stream)
            assert stream.wait() == (1, f"wayland-bridge-agent: {reason}\n"), reason
            released(other)


@test
def rejects_bad_handshakes(fixture):
    reason = "wayland-bridge-agent: expected compatible consumer handshake\n"
    for payload, window in ((struct.pack("<I", 0), 0), (struct.pack("<I", 3), 0), (struct.pack("<I", 9), 0),
                            (struct.pack("<I", 1), 1)):
        stream = fixture.stream(handshake=False)
        stream.send(HELLO, payload, window=window)
        assert stream.wait() == (1, reason), (payload, window)
        assert [p[0] for p in stream.seen] == [HELLO]
    stream = fixture.stream(handshake=False)
    stream.resume()
    assert stream.wait() == (1, reason)


@test
def nothing_is_captured_before_the_handshake(fixture):
    stream = fixture.stream(handshake=False)
    time.sleep(0.15)
    assert not fixture.wayland.requests(name="capture_toplevel") and stream.events.empty()
    stream.eof()
    assert stream.wait() == (0, "")


@test
def narrower_handshake_refuses_input(fixture):
    stream = fixture.stream(allow_input=True, handshake=False)
    stream.handshake(CAPTURE)
    stream.expect(FRAME)
    stream.release_all()
    assert stream.wait() == (1, "wayland-bridge-agent: invalid consumer message or unavailable capability\n")


@test
def input_is_refused_without_the_option(fixture):
    stream = fixture.stream(handshake=False)
    stream.handshake(CAPTURE | CAN_INPUT)
    assert stream.wait() == (1, "wayland-bridge-agent: expected compatible consumer handshake\n")


@test
def button_needs_a_position_and_focus(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.button(1, True)
    assert stream.wait() == (1, "wayland-bridge-agent: pointer position unknown before button press\n")
    fixture.hypr.dispatch_reply = "nope"
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.motion(1, 1)
    fixture.hypr.active = None
    stream.button(1, True)
    assert stream.wait() == (1, "wayland-bridge-agent: Hyprland dispatch failed: nope\n")
    assert not fixture.wayland.buttons()


@test
def compositor_errors_release_input(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.wayland.protocol_error(3, "fixture failure")
    status, err = stream.wait()
    assert status == 1 and err.startswith("wayland-bridge-agent: ") and "fixture failure" in err, err


@test
def compositor_disconnect_ends_the_stream(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    fixture.wayland.disconnect()
    status, err = stream.wait()
    assert status == 1 and err.startswith("wayland-bridge-agent: "), (status, err)


@test
def termination_signals_release_input(fixture):
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        with Fixture(fixture.agent) as other:
            stream = other.stream(allow_input=True)
            holding(other, stream)
            stream.signal(number)
            # Release first, then die by the same signal, as before.
            assert stream.wait() == (-number, ""), number
            released(other)


@test
def vanished_consumer_releases_input(fixture):
    stream = fixture.stream(allow_input=True, read=False)
    hello = stream.process.stdout.read(36)
    stream.generation = struct.unpack_from("<Q", hello, 16)[0]
    stream.handshake(CAPTURE | CAN_INPUT)
    stream.motion(5, 6)
    stream.button(1, True)
    stream.key(SHIFT, True)
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "held key")
    stream.process.stdout.close()
    assert stream.wait() == (1, "wayland-bridge-agent: output transport closed\n")
    released(fixture)


@test
def slow_consumers_get_the_newest_frame(fixture):
    # Frames far larger than a pipe buffer.
    fixture.wayland.width, fixture.wayland.height = 512, 384
    fixture.hypr.clients = [client(size=[512, 384])]
    stream = fixture.stream(read=False)
    hello = stream.process.stdout.read(36)
    stream.generation = struct.unpack_from("<Q", hello, 16)[0]
    stream.handshake(CAPTURE)
    copies = lambda: len(fixture.wayland.requests(name="copy"))
    until(lambda: copies() >= 3, "queued frames")
    fixture.hypr.emit("windowtitle>>12345678,newest")
    # Captures go on, and the newer ones carry the title.
    seen = copies()
    until(lambda: copies() >= seen + 3, "captures while the consumer is stalled")
    stream.start_reading()
    titles = []
    deadline = time.monotonic() + 5
    while "newest" not in titles:
        assert time.monotonic() < deadline, "the new title never arrived"
        titles.append(stream.expect(WINDOW)[3][8:].decode())
        assert stream.next()[0] == FRAME
    # One update was being written and one was queued behind it.
    assert len(titles) <= 2, titles


@test
def destroy_to_a_stalled_consumer_times_out(fixture):
    fixture.wayland.width, fixture.wayland.height = 512, 384
    stream = fixture.stream(read=False)
    hello = stream.process.stdout.read(36)
    stream.generation = struct.unpack_from("<Q", hello, 16)[0]
    stream.handshake(CAPTURE)
    until(lambda: len(fixture.wayland.requests(name="copy")) >= 3, "queued frames")
    fixture.hypr.emit("closewindow>>12345678")
    started = time.monotonic()
    status, err = stream.wait(timeout=8)
    assert (status, err) == (1, "wayland-bridge-agent: output transport stalled during shutdown\n"), err
    assert 1.8 < time.monotonic() - started < 5


@test
def hyprland_that_never_answers_times_out(fixture):
    import socket, tempfile
    base = os.path.join(fixture.runtime, "hypr", "mute")
    os.makedirs(base)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(os.path.join(base, ".socket.sock"))
    server.listen(1)
    started = time.monotonic()
    status, out, err = fixture.run("--wayland-display", "wayland-test", "--instance", "mute")
    server.close()
    assert status == 1 and out == b"" and err.startswith("wayland-bridge-agent: "), err
    assert 1.8 < time.monotonic() - started < 5



def settled(fixture, stream):
    """Wait until the agent has acted on every packet sent so far, and the
    compositor has what it sent."""
    fixture.hypr.resizes = False  # these resizes are only a marker
    # The agent writes to the compositor at the end of a turn, so the second
    # marker is read after what came before the first has been written.
    for _ in range(2):
        size = next(MARKERS)
        stream.resize(size, size)
        until(lambda: any(f"exact {size} {size}," in d for d in fixture.hypr.dispatches()), "the agent to catch up")
    until(fixture.wayland.drained, "the compositor to catch up")


def acted(fixture):
    """The dispatches, without the markers `settled` leaves."""
    return [d for d in fixture.hypr.dispatches()
            if not re.search(r"exact (\d+) \1,", d) and not d.startswith(("setfloating ", "tagwindow "))]


def axes(fixture):
    return [a[2] for _, _, a in fixture.wayland.requests(name="axis")]


def pointed(fixture, x=5, y=6, **options):
    """A stream with the pointer position known and the window not focused."""
    stream = fixture.stream(allow_input=True, **options)
    stream.expect(FRAME)
    stream.motion(x, y)
    return stream


def looked():
    """Wait out the agent's two looks at a window after resizing it, `settled`'s
    markers included, so that they are not counted as input's requests."""
    time.sleep(1.2)


def scroll(stream):
    stream.button(4, True)
    stream.button(4, False)


def click(stream):
    stream.button(1, True)
    stream.button(1, False)


@test
def scroll_warps_to_the_window_without_focusing_it(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.hypr.active = "0x999"
    scroll(stream)  # no position yet, so there is nowhere to scroll
    settled(fixture, stream)
    assert not axes(fixture)
    stream.motion(5, 6)
    scroll(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0]
    moves = acted(fixture)
    assert moves == ["movecursor 105 206"] and fixture.hypr.active == "0x999", moves


def over(**changes):
    """A floating window over the top left quarter of the fixture window."""
    return client(address="0x999", at=[90, 190], size=[50, 40], floating=True, **changes)


@test
def scroll_and_click_never_reach_what_covers_the_window(fixture):
    monitors = [{"id": 0, "name": "A", "width": 1280, "height": 720, "scale": 1,
                 "activeWorkspace": {"name": "1"}, "specialWorkspace": {"name": ""}}]
    bar = {"A": {"levels": {"2": [{"x": 0, "y": 0, "w": 1280, "h": 220}]}}}
    covers = {
        "a floating window": lambda: fixture.hypr.clients.append(over()),
        "a bar": lambda: fixture.hypr.replies.update({"j/layers": json.dumps(bar).encode()}),
        "another workspace": lambda: fixture.hypr.clients[0].update(workspace={"name": "2"}),
        "a special workspace": lambda: monitors[0].update(specialWorkspace={"name": "special:x"}),
    }
    stream = pointed(fixture)
    for name, cover in covers.items():
        fixture.hypr.clients = [client()]
        fixture.hypr.replies.clear()
        monitors[0]["specialWorkspace"] = {"name": ""}
        cover()
        fixture.hypr.replies["j/monitors"] = json.dumps(monitors).encode()
        for active in (ADDRESS, "0x999"):
            settled(fixture, stream)
            fixture.hypr.active = active
            moves = len([d for d in fixture.hypr.dispatches() if d.startswith("movecursor")])
            scroll(stream)
            settled(fixture, stream)
            assert not axes(fixture), (name, "scrolled")
            assert len([d for d in fixture.hypr.dispatches() if d.startswith("movecursor")]) == moves, name
        moves = len([d for d in fixture.hypr.dispatches() if d.startswith("movecursor")])
        click(stream)
        settled(fixture, stream)
        assert not fixture.wayland.buttons(), (name, "clicked")
        assert len([d for d in fixture.hypr.dispatches() if d.startswith("movecursor")]) == moves, name
    # Uncovered, both arrive.
    fixture.hypr.clients = [client(), over()]
    fixture.hypr.replies.clear()
    stream.motion(80, 50)
    scroll(stream)
    click(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0] and fixture.wayland.buttons() == [(LEFT_BUTTON, 1), (LEFT_BUTTON, 0)]


@test
def a_window_that_appears_during_the_warp_gets_nothing(fixture):
    stream = pointed(fixture)
    for send in (scroll, click):
        settled(fixture, stream)
        fixture.hypr.clients = [client()]
        fixture.hypr.active = ADDRESS
        fixture.hypr.pointer = (0, 0)
        fixture.hypr.after["dispatch movecursor"] = lambda: fixture.hypr.clients.append(over())
        send(stream)
        settled(fixture, stream)
        assert not axes(fixture) and not fixture.wayland.buttons(), send.__name__


def shell_layers(fixture, *surfaces):
    """An Omarchy shell's layers over the fixture's monitor, and a stand-in for
    `qs` that answers with what `probe` holds and notes what it was asked."""
    monitors = [{"id": 0, "name": "A", "width": 1280, "height": 720, "scale": 1,
                 "activeWorkspace": {"name": "1"}, "specialWorkspace": {"name": ""},
                 "reserved": [0, 0, 0, 0]}]
    fixture.hypr.replies["j/monitors"] = json.dumps(monitors).encode()
    layers = [dict(namespace=name, x=x, y=y, w=w, h=h, pid=1393) for name, x, y, w, h in surfaces]
    fixture.hypr.replies["j/layers"] = json.dumps({"A": {"levels": {"3": layers}}}).encode()
    bin = os.path.join(fixture.runtime, "bin")
    os.makedirs(bin, exist_ok=True)
    with open(os.path.join(bin, "qs"), "w") as script:
        script.write('#!/bin/sh\necho "$*" >> "$XDG_RUNTIME_DIR/asked"\n. "$XDG_RUNTIME_DIR/probe"\n')
    os.chmod(os.path.join(bin, "qs"), 0o755)


def probe(fixture, reply=None, script=None):
    """What the stand-in does from now on, and forget what it was asked."""
    with open(os.path.join(fixture.runtime, "probe"), "w") as out:
        out.write(script if script is not None else f"echo '{json.dumps(reply)}'\n")
    with open(os.path.join(fixture.runtime, "asked"), "w"):
        pass


def asked(fixture):
    with open(os.path.join(fixture.runtime, "asked")) as lines:
        return lines.read().splitlines()


@test
def a_press_and_a_scroll_on_a_notification_are_dropped(fixture):
    shell_layers(fixture, ("omarchy-notifications", 0, 0, 579, 700))
    # Qt puts its warnings on standard output, ahead of the reply.
    probe(fixture, script='echo "  WARN: Detected locale C"\necho \'{"toasts":2,"expanded":true,"keyboardMode":false}\'\n')
    stream = pointed(fixture)
    click(stream)
    settled(fixture, stream)
    assert not fixture.wayland.buttons()
    assert asked(fixture) == ["ipc --pid 1393 call notifications probe"], asked(fixture)
    time.sleep(1.1)  # the next drop is said too
    scroll(stream)
    settled(fixture, stream)
    assert not axes(fixture)
    stream.eof()
    status, errors = stream.wait()
    assert status == 0, errors
    for what in ("a button press", "a scroll"):
        assert f"dropped {what}: a notification is at the position" in errors, errors


@test
def a_press_near_notifications_arrives_unless_the_shell_says_it_is_on_one(fixture):
    shell_layers(fixture, ("omarchy-notifications", 0, 0, 579, 700))
    replies = {
        # What to answer, and how often it is asked.
        "shown elsewhere": (dict(reply={"toasts": 2, "expanded": False, "keyboardMode": False}), 2),
        "none shown": (dict(reply={"toasts": 0, "expanded": False, "keyboardMode": False}), 1),
        "held open by the keyboard": (dict(reply={"toasts": 2, "expanded": True, "keyboardMode": True}), 1),
        "no such method": (dict(script="echo 'Function not found.'\n"), 1),
        "a failure": (dict(script="exit 1\n"), 1),
        "no answer": (dict(script="exec sleep 30\n"), 1),
    }
    probe(fixture, script="exit 1\n")
    stream = pointed(fixture)
    for name, (answer, times) in replies.items():
        probe(fixture, **answer)
        before = fixture.wayland.buttons().count((LEFT_BUTTON, 1))
        click(stream)
        settled(fixture, stream)
        assert fixture.wayland.buttons().count((LEFT_BUTTON, 1)) == before + 1, name
        assert len(asked(fixture)) == times, (name, asked(fixture))
    # Away from the surface the shell is not asked at all.
    fixture.hypr.clients = [client(at=[700, 200])]
    probe(fixture, {"toasts": 2, "expanded": True, "keyboardMode": False})
    before = fixture.wayland.buttons().count((LEFT_BUTTON, 1))
    click(stream)
    settled(fixture, stream)
    assert fixture.wayland.buttons().count((LEFT_BUTTON, 1)) == before + 1
    assert not asked(fixture)


@test
def a_press_under_a_shell_overlay_is_dropped(fixture):
    shell_layers(fixture, ("omarchy-menu", 0, 0, 1280, 720))
    stream = pointed(fixture)
    click(stream)
    scroll(stream)
    settled(fixture, stream)
    assert not fixture.wayland.buttons() and not axes(fixture)


@test
def scroll_to_an_unfocused_window_needs_the_pointer_to_follow(fixture):
    fixture.hypr.replies["j/getoption input:follow_mouse"] = b'{"option": "input:follow_mouse", "int": 0, "set": true}'
    stream = pointed(fixture)
    scroll(stream)
    settled(fixture, stream)
    assert not axes(fixture)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0]


@test
def a_press_is_dropped_unless_focus_took_effect(fixture):
    fixture.hypr.focus_moves = False
    stream = pointed(fixture)
    click(stream)
    settled(fixture, stream)
    assert not fixture.wayland.buttons()
    # Nothing is held, and the stream carries on once focus is allowed again.
    fixture.hypr.focus_moves = True
    click(stream)
    settled(fixture, stream)
    assert fixture.wayland.buttons() == [(LEFT_BUTTON, 1), (LEFT_BUTTON, 0)], fixture.wayland.buttons()
    stream.eof()
    assert stream.wait() == (0, "wayland-bridge-agent: dropped a button press: the window could not be focused\n")


@test
def a_drag_moves_the_pointer_without_focus(fixture):
    stream = pointed(fixture)
    stream.button(1, True)
    settled(fixture, stream)
    # Focus goes elsewhere while the agent is handling the next motion.
    fixture.hypr.after["j/clients"] = lambda: setattr(fixture.hypr, "active", "0x999")
    stream.motion(7, 8)
    until(lambda: "movecursor 107 208" in fixture.hypr.dispatches(), "the drag")
    until(lambda: (LEFT_BUTTON, 0) in fixture.wayland.buttons(), "release")


@test
def released_buttons_are_followed_by_a_pointer_frame(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    stream.eof()
    assert stream.wait() == (0, "")
    pointer = [name for _, name, _ in fixture.wayland.requests("zwlr_virtual_pointer_v1")]
    assert pointer[-2:] == ["button", "frame"], pointer


@test
def exit_waits_for_the_compositor_to_take_the_releases(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.wayland.hold_sync = True
    stream.eof()
    until(lambda: fixture.wayland.held_syncs, "the sync")
    try:
        stream.process.wait(0.2)
        raise AssertionError("closed before the compositor answered")
    except subprocess.TimeoutExpired:
        pass
    fixture.wayland.answer_syncs()
    assert stream.wait() == (0, "")


@test
def capture_resources_are_freed(fixture):
    def descriptors():
        return len(os.listdir(f"/proc/{stream.process.pid}/fd"))

    stream = fixture.stream()
    stream.expect(FRAME)
    before = descriptors()
    for _ in range(20):
        stream.expect(FRAME)
    # One capture may be under way, holding one of each.
    assert descriptors() <= before + 1, (before, descriptors())
    assert fixture.wayland.alive("wl_shm_pool") <= 1 and fixture.wayland.alive("wl_buffer") <= 1
    assert len(fixture.wayland.requests("wl_buffer", "destroy")) >= 20
    assert len(fixture.wayland.requests("wl_shm_pool", "destroy")) >= 20


@test
def no_frame_is_sent_while_paused(fixture):
    fixture.wayland.auto = False
    stream = fixture.stream()
    until(lambda: fixture.wayland.requests(name="capture_toplevel"), "a capture")
    stream.pause()
    time.sleep(0.1)
    fixture.wayland.allow()  # the capture under way finishes
    until(lambda: fixture.wayland.requests(name="copy"), "the copy")
    try:
        raise AssertionError(f"sent {stream.next(0.3)[0]} while paused")
    except queue.Empty:
        pass
    assert len(fixture.wayland.requests(name="capture_toplevel")) == 1


@test
def pause_discards_queued_frames(fixture):
    # Frames far larger than a pipe buffer.
    fixture.wayland.width, fixture.wayland.height = 512, 384
    fixture.hypr.clients = [client(size=[512, 384])]
    stream = fixture.stream(allow_input=True, read=False)
    hello = stream.process.stdout.read(36)
    stream.generation = struct.unpack_from("<Q", hello, 16)[0]
    stream.handshake(CAPTURE | CAN_INPUT)
    # One frame is part written and another waits behind it.
    until(lambda: len(fixture.wayland.requests(name="copy")) >= 3, "queued frames")
    released = len(fixture.wayland.modifiers())
    stream.pause()
    stream.release_all()  # the second release shows that Pause has been handled
    until(lambda: len(fixture.wayland.modifiers()) >= released + 2, "the pause")
    stream.start_reading()
    assert stream.expect(WINDOW) and stream.next()[0] == FRAME
    try:
        raise AssertionError(f"message {stream.next(0.3)[0]} was queued through Pause")
    except queue.Empty:
        pass
    stream.resume()
    stream.expect(WINDOW)
    assert stream.next()[0] == FRAME


@test
def a_successful_capture_resets_the_failure_count(fixture):
    fixture.wayland.auto = False
    stream = fixture.stream()
    for _ in range(3):
        fixture.wayland.fail_next = 2
        fixture.wayland.allow()
        stream.expect(FRAME)
    assert stream.process.poll() is None


@test
def signals_ignored_at_startup_stay_ignored(fixture):
    ignored = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)
    for number in ignored:
        with Fixture(fixture.agent) as other:
            # The child inherits the disposition, as under nohup.
            stream = other.stream(ignoring=number)
            stream.expect(FRAME)
            stream.signal(number)
            for _ in range(5):
                stream.expect(FRAME)
            assert stream.process.poll() is None, number
            stream.eof()
            assert stream.wait() == (0, "")


def stalled_compositor(fixture, end):
    """Hold Shift, stop reading Wayland and send far more scrolls than fit."""
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.hypr.active = ADDRESS
    stream.motion(5, 6)
    stream.key(SHIFT, True)
    until(lambda: (KEY_SHIFT, 1) in fixture.wayland.keys(), "shift")
    fixture.wayland.stall = True
    blob = packet(INPUT, stream.generation, 1, struct.pack("<BBB", 1, 4, 1)) * 30000

    def flood():
        try:
            stream.write(blob)
            if end == "eof":
                stream.eof()
        except (OSError, ValueError):
            pass  # the agent has gone

    writer = threading.Thread(target=flood, daemon=True)
    writer.start()
    # Wait for the agent to stop asking Hyprland anything: it is stuck sending.
    seen = [0, time.monotonic()]

    def stuck():
        if len(fixture.hypr.log) != seen[0]:
            seen[:] = len(fixture.hypr.log), time.monotonic()
        return time.monotonic() - seen[1] > 0.5

    until(stuck, "the send to block", 60)
    started = time.monotonic()
    if end == "sigterm":
        stream.signal(signal.SIGTERM)
    status, err = stream.wait(timeout=6)
    assert time.monotonic() - started < 5
    stopped = (1, "wayland-bridge-agent: Wayland compositor stopped reading\n")
    assert (status, err) == stopped or (end == "sigterm" and status == -signal.SIGTERM), (status, err)
    writer.join(5)


@test
def a_stalled_compositor_does_not_hold_off_sigterm(fixture):
    stalled_compositor(fixture, "sigterm")


@test
def a_stalled_compositor_does_not_hold_off_end_of_input(fixture):
    stalled_compositor(fixture, "eof")


@test
def a_compositor_that_never_answers_times_out(fixture):
    fixture.wayland.hold_sync = True
    started = time.monotonic()
    stream = fixture.stream(read=False)
    assert stream.wait(timeout=10) == (1, "wayland-bridge-agent: Wayland compositor did not answer in time\n")
    assert 4.8 < time.monotonic() - started < 8


@test
def fractional_scale_maps_by_frame_and_window_size(fixture):
    # 1920 logical pixels at 5/3, which Hyprland reports as 1.67.
    fixture.wayland.width, fixture.wayland.height = 3200, 64
    fixture.hypr.scale = 1.67
    fixture.hypr.clients = [client(size=[1920, 38])]
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.hypr.active = ADDRESS
    stream.motion(3000, 63)
    stream.motion(3199, 0)
    until(lambda: "movecursor 2019 200" in fixture.hypr.dispatches(), "the last column")
    assert "movecursor 1900 237" in fixture.hypr.dispatches(), fixture.hypr.dispatches()
    stream.resize(3200, 100)
    until(lambda: any("exact 1920 60," in d for d in fixture.hypr.dispatches()), "resize")
    stream.motion(3200, 0)
    assert stream.wait() == (1, "wayland-bridge-agent: pointer outside window\n")


def wheel_stream(fixture, count, button=4):
    return packet(INPUT, fixture.generation, 1, struct.pack("<BBB", 1, button, 1)) * count


def input_log(fixture):
    """What reached the compositor's virtual devices, in order."""
    names = []
    for _, name, args in fixture.wayland.requests():
        if name == "axis":
            names.append("up" if args[2] < 0 else "down")
        elif name in ("button", "key"):
            names.append(f"{name} {args[1]} {args[2]}")
    return names


def looks(fixture):
    return [r for r in fixture.hypr.log if r.startswith("[[BATCH]]")]


def focused(fixture, x=5, y=6):
    """A stream with the window focused and the pointer on it."""
    fixture.hypr.active = ADDRESS
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.motion(x, y)
    until(lambda: fixture.hypr.dispatches(), "the warp")
    return stream


@test
def input_where_the_pointer_is_takes_one_request(fixture):
    stream = focused(fixture)
    for send, done in ((scroll, lambda: axes(fixture)), (click, lambda: len(fixture.wayland.buttons()) == 2)):
        settled(fixture, stream)
        looked()
        start = len(fixture.hypr.log)
        send(stream)
        until(done, send.__name__)
        # A held button adds the loop's own focus check.
        asked = [r for r in fixture.hypr.log[start:] if r != "j/activewindow"]
        assert len(asked) == 1 and asked[0].startswith("[[BATCH]]"), asked
    assert acted(fixture) == ["movecursor 105 206"]


@test
def queued_wheel_steps_share_a_look(fixture):
    stream = focused(fixture)
    settled(fixture, stream)
    fixture.hypr.delay = 0.02
    start = len(fixture.hypr.log)
    stream.write(wheel_stream(stream, 200))
    started = time.monotonic()
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    assert time.monotonic() - started < 1, time.monotonic() - started
    assert axes(fixture) == [-15.0] * 200
    assert len(fixture.hypr.log) - start <= 8, len(fixture.hypr.log) - start


@alone
@test
def a_long_scroll_leaves_frames_and_keys_flowing(fixture):
    stream = focused(fixture)
    settled(fixture, stream)
    looked()
    fixture.hypr.delay = 0.005

    def captured():
        return len(fixture.wayland.requests(name="capture_toplevel"))

    captures, started = captured(), time.monotonic()
    time.sleep(1)
    idle = (captured() - captures) / (time.monotonic() - started)
    captures, started = captured(), time.monotonic()
    asked = len(fixture.hypr.log)
    for i in range(150):
        # The position is repeated with every other step, as some consumers do.
        if i % 2:
            stream.motion(5, 6)
        scroll(stream)
        time.sleep(max(0, started + (i + 1) * 0.007 - time.monotonic()))
    sent = time.monotonic()
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    assert time.monotonic() - sent < 0.3, time.monotonic() - sent
    assert len(axes(fixture)) == 150
    # Frames that wait for the scrolling to stop come to almost none.
    frames = (captured() - captures) / (sent - started)
    assert frames > 0.3 * idle, (frames, idle)
    # The frame rate depends on the machine. What scrolling costs Hyprland does
    # not: each motion acted on asks where the window is and who has the focus,
    # then warps, and each run of wheel steps looks once.
    asked = fixture.hypr.log[asked:]
    warps = sum(r.startswith("dispatch movecursor ") for r in asked)
    scenes = sum(r.startswith("[[BATCH]]") for r in asked)
    where = asked.count("j/clients")
    focus = asked.count("j/activewindow")
    assert 0 < warps <= 75, warps
    assert where <= warps, (where, warps)
    assert focus <= warps + 4, (focus, warps)
    assert scenes <= 2 * warps + 4, (scenes, warps)
    # The one key press asks whether the session is locked.
    assert asked.count("j/locked") == 1, asked.count("j/locked")
    assert len(asked) == warps + scenes + where + focus + 1, sorted(set(asked))


@test
def wheel_steps_keep_their_order_among_other_input(fixture):
    stream = focused(fixture)
    settled(fixture, stream)
    fixture.hypr.delay = 0.02
    stream.write(wheel_stream(stream, 2))
    stream.button(1, True)
    stream.write(wheel_stream(stream, 1, 5))
    stream.button(1, False)
    stream.key(A, True)
    scroll(stream)
    stream.key(A, False)
    stream.motion(7, 8)
    stream.write(wheel_stream(stream, 1, 5))
    until(lambda: len(input_log(fixture)) == 9, "the input")
    assert input_log(fixture) == [
        "up", "up", f"button {LEFT_BUTTON} 1", "down", f"button {LEFT_BUTTON} 0",
        f"key {KEY_A} 1", "up", f"key {KEY_A} 0", "down",
    ], input_log(fixture)


@test
def a_pointer_that_did_not_land_gets_nothing(fixture):
    # A window partly off the screen: Hyprland stops the pointer at the edge.
    fixture.hypr.replies["j/cursorpos"] = b'{"x": 105, "y": 0}'
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    click(stream)
    settled(fixture, stream)
    assert not axes(fixture) and not fixture.wayland.buttons()


def screen(fixture, layers, fullscreen):
    """A monitor the window is on, with these layer surfaces by level."""
    monitors = [{"id": 0, "name": "A", "x": 0, "y": 0, "width": 1280, "height": 720, "scale": 1,
                 "reserved": [0, 220, 0, 0],
                 "activeWorkspace": {"name": "1"}, "specialWorkspace": {"name": ""}}]
    fixture.hypr.replies["j/monitors"] = json.dumps(monitors).encode()
    fixture.hypr.replies["j/layers"] = json.dumps({"A": {"levels": layers}}).encode()
    fixture.hypr.clients = [client(fullscreen=fullscreen)]


@test
def a_bar_hidden_under_fullscreen_takes_nothing(fixture):
    bar = {"x": 0, "y": 0, "w": 1280, "h": 220}
    stream = focused(fixture)
    for level, alpha, fullscreen, reached in (
        ("2", 0, 2, True),  # there when the window went fullscreen
        ("2", 1, 2, False),  # mapped since
        ("2", 0, 0, False),
        ("2", 0, 1, False),  # maximized leaves the bar showing
        ("3", 0, 2, False),
    ):
        typed(fixture, stream)
        screen(fixture, {level: [dict(bar, alpha=alpha)]}, fullscreen)
        before = len(axes(fixture)), len(fixture.wayland.buttons())
        scroll(stream)
        click(stream)
        typed(fixture, stream)
        after = len(axes(fixture)), len(fixture.wayland.buttons())
        assert (after != before) == reached, (level, alpha, fullscreen, before, after)


def typed(fixture, stream):
    """`settled` for a focused window that may be fullscreen, which a resize
    leaves alone: a key marks the place instead."""
    for _ in range(2):
        seen = len(fixture.wayland.keys())
        stream.key(0x61, True)
        stream.key(0x61, False)
        until(lambda: len(fixture.wayland.keys()) >= seen + 2, "the agent to catch up")
    until(fixture.wayland.drained, "the compositor to catch up")


def omarchy(fixture):
    """Omarchy's shell as it sits idle on a 1920x1080 screen: a 26 px bar, the
    notification surface along the right with an empty input region and the dock
    surface along the bottom, which only its icons take input on."""
    monitors = [{"id": 0, "name": "A", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1,
                 "reserved": [0, 26, 0, 0], "transform": 0,
                 "activeWorkspace": {"name": "1"}, "specialWorkspace": {"name": ""}}]
    surfaces = {"2": [{"x": 0, "y": 0, "w": 1920, "h": 26, "alpha": 1},
                      {"x": 0, "y": 873, "w": 1920, "h": 207, "alpha": 1}],
                "3": [{"x": 1340, "y": 0, "w": 580, "h": 1080, "alpha": 1}]}
    fixture.hypr.replies["j/monitors"] = json.dumps(monitors).encode()
    fixture.hypr.replies["j/layers"] = json.dumps({"A": {"levels": surfaces}}).encode()
    fixture.wayland.width, fixture.wayland.height = 960, 540


@test
def idle_shell_layers_take_nothing_outside_the_reserved_strips(fixture):
    omarchy(fixture)
    fixture.hypr.clients = [client(at=[0, 0], size=[1920, 1080], floating=True)]
    stream = focused(fixture, 300, 200)
    # Frame pixels are two desktop pixels each.
    for x, y, reached in (
        (750, 200, True),  # under the notification surface
        (300, 450, True),  # under the dock surface
        (950, 500, True),  # under both
        (300, 5, False),  # on the bar
        (750, 12, False),
        (300, 13, True),
    ):
        settled(fixture, stream)
        before = len(axes(fixture)), len(fixture.wayland.buttons())
        stream.motion(x, y)
        scroll(stream)
        click(stream)
        settled(fixture, stream)
        after = len(axes(fixture)), len(fixture.wayland.buttons())
        assert (after == (before[0] + 1, before[1] + 2)) if reached else (after == before), (x, y, before, after)


@test
def a_locked_pointer_still_clicks_and_scrolls_its_window(fixture):
    fixture.hypr.lock = (150, 230)  # inside the window, away from where input is sent
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    click(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0] and len(fixture.wayland.buttons()) == 2, (
        axes(fixture), fixture.wayland.buttons(), fixture.hypr.dispatches())


@test
def a_pointer_held_on_another_window_gets_nothing(fixture):
    fixture.hypr.clients = [client(), over()]
    fixture.hypr.lock = (110, 210)  # inside the window, under the one over it
    stream = pointed(fixture, 80, 50)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    click(stream)
    settled(fixture, stream)
    assert not axes(fixture) and not fixture.wayland.buttons()


@test
def a_press_that_would_resize_a_neighbour_is_dropped(fixture):
    # A floating window ending 12 px left of the point.
    beside = client(address="0x999", at=[43, 190], size=[50, 40], floating=True)
    fixture.hypr.clients = [client(), beside]
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    click(stream)
    settled(fixture, stream)
    assert len(fixture.wayland.buttons()) == 2, "without resize_on_border it is clear of the border"
    fixture.hypr.options.update({"general:resize_on_border": 1, "general:border_size": 2,
                                 "general:extend_border_grab_area": 15})
    click(stream)
    settled(fixture, stream)
    assert len(fixture.wayland.buttons()) == 2
    fixture.hypr.options["general:extend_border_grab_area"] = 8
    click(stream)
    settled(fixture, stream)
    assert len(fixture.wayland.buttons()) == 4


@test
def a_locked_pointer_keeps_a_scroll_from_an_unfocused_window(fixture):
    # The window floats over another that is focused and holds the pointer, and
    # Hyprland would give the scroll to that one.
    under = client(address="0x999", at=[0, 0], size=[500, 500])
    fixture.hypr.clients = [client(floating=True), under]
    fixture.hypr.lock = (150, 230)
    fixture.hypr.active = "0x999"
    stream = pointed(fixture)
    scroll(stream)
    settled(fixture, stream)
    assert not axes(fixture)


@test
def a_click_is_dropped_when_something_else_moved_the_pointer(fixture):
    stream = pointed(fixture)
    settled(fixture, stream)  # or the motion itself might move the pointer
    fixture.hypr.active = ADDRESS
    # Still on the window, but neither where it was sent nor where it was.
    fixture.hypr.after["dispatch movecursor"] = lambda: setattr(fixture.hypr, "pointer", (106, 206))
    click(stream)
    settled(fixture, stream)
    assert not fixture.wayland.buttons()


@test
def a_wide_border_is_part_of_the_grab_area(fixture):
    # The point is 12 px right of the floating window: past the 8 px the grab
    # area adds, and within it and the border together.
    beside = client(address="0x999", at=[43, 190], size=[50, 40], floating=True)
    fixture.hypr.clients = [client(), beside]
    fixture.hypr.options.update({"general:resize_on_border": 1, "general:border_size": 10,
                                 "general:extend_border_grab_area": 8})
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    click(stream)
    settled(fixture, stream)
    assert not fixture.wayland.buttons()


def lock(kind):
    """A struct flock over the whole file, as Linux lays it out."""
    return struct.pack("hhqqi", kind, os.SEEK_SET, 0, 0, 0)


def mark_path(fixture, address):
    directory = os.path.join(fixture.runtime, "omsubsys-streamed")
    os.makedirs(directory, 0o700, exist_ok=True)
    return os.path.join(directory, f"test_{int(address, 16):x}")


def mark(fixture, address):
    """Stream a window as another agent would; closing the result ends that."""
    fd = os.open(mark_path(fixture, address), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.fcntl(fd, fcntl.F_OFD_SETLK, lock(fcntl.F_RDLCK))
    return fd


def is_marked(fixture, address):
    fd = os.open(mark_path(fixture, address), os.O_RDONLY | os.O_CREAT, 0o600)
    try:
        found = fcntl.fcntl(fd, fcntl.F_OFD_GETLK, lock(fcntl.F_WRLCK))
    finally:
        os.close(fd)
    return struct.unpack("hhqqi", found)[0] != fcntl.F_UNLCK


OTHER = "0x999"


@test
def a_view_only_transport_marks_nothing(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    assert not is_marked(fixture, ADDRESS)


@test
def a_transport_that_takes_input_marks_its_window(fixture):
    typist = fixture.stream(allow_input=True)
    typist.expect(FRAME)
    assert is_marked(fixture, ADDRESS)
    # However it dies.
    typist.process.kill()
    typist.process.wait()
    assert not is_marked(fixture, ADDRESS)


POPUP = "0x77"


def opened(fixture, address=ADDRESS):
    """The windows the agent says were opened from the one it streams."""
    with open(mark_path(fixture, address), "rb") as file:
        data = file.read()
    return [f"0x{at:x}" for (at,) in struct.iter_unpack("<Q", data)]


def clicked(fixture, **options):
    stream = fixture.stream(allow_input=True, **options)
    stream.expect(FRAME)
    stream.motion(5, 6)
    stream.button(1, True)
    stream.button(1, False)
    until(lambda: (LEFT_BUTTON, 0) in fixture.wayland.buttons(), "the click")
    time.sleep(0.1)
    return stream


def opens(fixture, address=POPUP):
    fixture.hypr.emit(f"openwindow>>{address[2:]},1,google-chrome,Sign in")


@test
def a_window_opened_by_a_press_is_recorded_until_it_closes(fixture):
    clicked(fixture)
    opens(fixture)
    until(lambda: opened(fixture) == [POPUP], "the popup")
    fixture.hypr.emit(f"closewindow>>{POPUP[2:]}")
    until(lambda: opened(fixture) == [], "the popup to be forgotten")


@test
def a_window_opened_by_a_key_is_recorded(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.hypr.active = ADDRESS
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    time.sleep(0.1)
    opens(fixture)
    until(lambda: opened(fixture) == [POPUP], "the popup")


def never_recorded(fixture):
    opens(fixture)
    time.sleep(0.4)
    assert opened(fixture) == [], opened(fixture)


@test
def a_window_opened_without_a_press_is_not_recorded(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.motion(5, 6)
    never_recorded(fixture)


@test
def a_window_is_not_recorded_once_somebody_at_the_desktop_acts(fixture):
    clicked(fixture)
    fixture.wayland.touch()
    time.sleep(0.2)
    never_recorded(fixture)


@test
def a_window_is_not_recorded_just_after_somebody_at_the_desktop_acted(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.wayland.touch()
    time.sleep(0.2)
    fixture.hypr.active = ADDRESS
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    time.sleep(0.1)
    never_recorded(fixture)


@test
def a_slow_window_of_somebody_at_the_desktop_is_not_recorded(fixture):
    """They clicked, and the consumer typed before what they asked for opened."""
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.wayland.touch()
    time.sleep(3)
    fixture.hypr.active = ADDRESS
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    time.sleep(0.1)
    never_recorded(fixture)


@test
def a_window_is_not_recorded_once_the_focus_has_moved(fixture):
    clicked(fixture)
    fixture.hypr.emit(f"activewindowv2>>{OTHER[2:]}")
    never_recorded(fixture)


@test
def nothing_is_recorded_without_word_of_other_input(fixture):
    fixture.wayland.globals = [g for g in fixture.wayland.globals if g[0] != "ext_idle_notifier_v1"]
    clicked(fixture)
    never_recorded(fixture)


IME = "activelayout>>hl-virtual-keyboard-fcitx5,English (US)"
NEXT = "0x88"


def click_again(fixture, stream):
    fixture.hypr.active = ADDRESS
    sent = len(fixture.wayland.buttons())
    stream.button(1, True)
    stream.button(1, False)
    until(lambda: len(fixture.wayland.buttons()) >= sent + 2, "the next click")
    time.sleep(0.1)


def a_popup_came_and_went(fixture):
    stream = clicked(fixture)
    opens(fixture)
    until(lambda: opened(fixture) == [POPUP], "the popup")
    return stream


@test
def the_input_method_answering_a_popup_closing_does_not_rule_out_the_next(fixture):
    stream = a_popup_came_and_went(fixture)
    fixture.hypr.emit(f"closewindow>>{POPUP[2:]}")
    until(lambda: opened(fixture) == [], "the popup to be forgotten")
    fixture.hypr.emit(IME)
    time.sleep(0.005)
    fixture.wayland.touch()
    time.sleep(0.2)
    click_again(fixture, stream)
    opens(fixture, NEXT)
    until(lambda: opened(fixture) == [NEXT], "the next popup")


@test
def somebody_acting_as_a_popup_closes_still_rules_out_the_next(fixture):
    stream = a_popup_came_and_went(fixture)
    fixture.wayland.touch()
    time.sleep(0.005)
    fixture.hypr.emit(f"closewindow>>{POPUP[2:]}")
    until(lambda: opened(fixture) == [], "the popup to be forgotten")
    time.sleep(0.2)
    click_again(fixture, stream)
    opens(fixture, NEXT)
    time.sleep(0.4)
    assert opened(fixture) == [], opened(fixture)


POPUP_ID = int(POPUP, 16)


def input_record(fixture, address, consumer):
    return f"{mark_path(fixture, address)}.input-{consumer}"


def recorded_input(fixture, address, consumer):
    """When the consumer's agent of a window says it sent and heard input of
    its own."""
    try:
        with open(input_record(fixture, address, consumer), "rb") as file:
            data = file.read()
    except FileNotFoundError:
        return []
    assert len(data) == 4096, len(data)
    return [(sent, heard) for sent, heard in struct.iter_unpack("<QQ", data) if heard]


class Beside:
    """An opener's agent of consumer "one", its popup open, and an agent of
    `consumer` streaming the popup, on the same seat."""

    def __init__(self, fixture, consumer="one"):
        self.fixture = fixture
        fixture.consumer = "one"
        self.opener = a_popup_came_and_went(fixture)
        self.compositor = Compositor(os.path.join(fixture.runtime, "wayland-popup"), beside=fixture.wayland)
        fixture.hypr.clients = [client(), client(address=POPUP, at=[700, 700])]
        fixture.consumer = consumer
        self.popup = fixture.stream(allow_input=True, window=str(POPUP_ID), display="wayland-popup")
        self.popup.expect(FRAME)
        time.sleep(0.2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.popup.stop()
        self.compositor.close()

    def click(self):
        self.fixture.hypr.active = POPUP
        sent = len(self.compositor.buttons())
        self.popup.motion(5, 6)
        self.popup.button(1, True)
        until(lambda: len(self.compositor.buttons()) > sent, "the press in the popup")
        time.sleep(0.03)
        self.popup.button(1, False)
        until(lambda: len(self.compositor.buttons()) > sent + 1, "the release in the popup")

    def next(self):
        """Whether the window the opener's consumer opens now is put down to it."""
        time.sleep(0.2)
        click_again(self.fixture, self.opener)
        opens(self.fixture, NEXT)
        time.sleep(0.4)
        return NEXT in opened(self.fixture)


@test
def input_of_the_popups_own_agent_does_not_rule_out_the_next(fixture):
    with Beside(fixture) as beside:
        beside.click()
        until(lambda: recorded_input(fixture, POPUP, "one"), "the record")
        assert beside.next(), opened(fixture)


@test
def another_viewers_input_in_the_popup_rules_out_the_next(fixture):
    with Beside(fixture, consumer="two") as beside:
        beside.click()
        assert not beside.next(), opened(fixture)


@test
def motion_over_the_popup_does_not_excuse_a_persons_input(fixture):
    with Beside(fixture) as beside:
        fixture.hypr.active = POPUP
        for i in range(20):
            beside.popup.motion(5 + i % 5, 6)
            if i == 10:
                fixture.wayland.touch()
            time.sleep(0.01)
        assert not beside.next(), opened(fixture)


@test
def input_the_popups_agent_dropped_excuses_nothing(fixture):
    with Beside(fixture) as beside:
        # Dropped: the pointer has no position yet, so nothing is sent.
        beside.popup.button(4, True)
        beside.popup.button(4, False)
        time.sleep(0.01)
        fixture.wayland.touch()
        assert recorded_input(fixture, POPUP, "one") == []
        assert not beside.next(), opened(fixture)


@test
def a_persons_input_beside_the_popups_agents_is_not_excused(fixture):
    with Beside(fixture) as beside:
        beside.click()
        time.sleep(0.02)
        fixture.wayland.touch()
        assert not beside.next(), opened(fixture)


@test
def the_popups_input_read_late_by_the_opener_does_not_rule_out_the_next(fixture):
    with Beside(fixture) as beside:
        stalled(fixture, beside.opener, beside.click)
        assert beside.next(), opened(fixture)


@test
def the_popups_input_handled_late_does_not_rule_out_the_next(fixture):
    """As on a loaded machine: the compositor gets to it well after it is sent."""
    with Beside(fixture) as beside:
        beside.compositor.stall = True
        fixture.hypr.active = POPUP
        beside.popup.motion(5, 6)
        beside.popup.button(1, True)
        beside.popup.button(1, False)
        time.sleep(0.3)
        beside.compositor.stall = False
        until(lambda: len(beside.compositor.buttons()) > 1, "the click in the popup")
        assert beside.next(), opened(fixture)


@test
def a_persons_input_ahead_of_the_popups_in_the_compositor_is_not_its_own(fixture):
    with Beside(fixture) as beside:
        beside.compositor.stall = True
        fixture.hypr.active = POPUP
        beside.popup.motion(5, 6)
        beside.popup.button(1, True)
        time.sleep(0.02)
        fixture.wayland.touch()
        time.sleep(0.02)
        beside.compositor.stall = False
        until(lambda: beside.compositor.buttons(), "the press in the popup")
        assert not beside.next(), opened(fixture)


def stalled(fixture, stream, meanwhile):
    """Hold the agent up while `meanwhile` happens, then let it read it all."""
    os.kill(stream.process.pid, signal.SIGSTOP)
    try:
        meanwhile()
        time.sleep(0.1)
    finally:
        os.kill(stream.process.pid, signal.SIGCONT)
    time.sleep(0.2)


@test
def input_read_late_is_not_excused_as_the_input_methods(fixture):
    stream = a_popup_came_and_went(fixture)
    fixture.hypr.emit(f"closewindow>>{POPUP[2:]}")
    until(lambda: opened(fixture) == [], "the popup to be forgotten")

    def somebody_then_the_input_method():
        fixture.wayland.touch()
        time.sleep(0.1)
        fixture.hypr.emit(IME)

    stalled(fixture, stream, somebody_then_the_input_method)
    click_again(fixture, stream)
    opens(fixture, NEXT)
    time.sleep(0.4)
    assert opened(fixture) == [], opened(fixture)


@test
def the_input_method_answers_for_one_input_only(fixture):
    stream = a_popup_came_and_went(fixture)
    fixture.hypr.emit(f"closewindow>>{POPUP[2:]}")
    until(lambda: opened(fixture) == [], "the popup to be forgotten")
    fixture.hypr.emit(IME)
    time.sleep(0.002)
    fixture.wayland.touch()
    time.sleep(0.008)
    fixture.wayland.touch()
    time.sleep(0.2)
    click_again(fixture, stream)
    opens(fixture, NEXT)
    time.sleep(0.4)
    assert opened(fixture) == [], opened(fixture)


@test
def an_agent_says_when_its_input_was_heard(fixture):
    fixture.consumer = "one"
    before = time.monotonic_ns()
    clicked(fixture)
    heard = until(lambda: recorded_input(fixture, ADDRESS, "one"), "the record")
    assert all(before <= sent <= at <= time.monotonic_ns() for sent, at in heard), heard
    assert not [name for name in os.listdir(os.path.dirname(mark_path(fixture, ADDRESS))) if name.count(".") > 1]


@test
def what_an_earlier_transport_recorded_is_cleared(fixture):
    with open(mark_path(fixture, ADDRESS), "wb") as file:
        file.write(struct.pack("<Q", 0x77))
    fixture.stream(allow_input=True).expect(FRAME)
    assert opened(fixture) == []


@test
def a_new_press_takes_the_keyboard_from_another_streamed_window(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    held = mark(fixture, OTHER)
    fixture.hypr.active = OTHER
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key")
    assert fixture.hypr.active == ADDRESS
    os.close(held)


@test
def focus_on_any_other_window_stays(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)

    def dropped(why):
        stream.key(A, True)
        stream.key(A, False)
        settled(fixture, stream)
        assert fixture.hypr.active == OTHER and not fixture.wayland.keys(), why

    fixture.hypr.active = OTHER
    dropped("no agent ever marked it")
    os.close(mark(fixture, OTHER))
    dropped("the agent that marked it has gone")
    held = mark(fixture, OTHER)
    fixture.hypr.replies["j/locked"] = json.dumps({"locked": True}).encode()
    dropped("the session is locked")
    assert not any("focus" in request for request in fixture.hypr.log), fixture.hypr.log
    del fixture.hypr.replies["j/locked"]
    fixture.hypr.focus_moves = False
    dropped("Hyprland kept the focus, as under a modal dialog")
    os.close(held)


@test
def no_key_is_typed_under_a_session_lock(fixture):
    stream = fixture.stream(allow_input=True)
    holding(fixture, stream)
    fixture.hypr.replies["j/locked"] = json.dumps({"locked": True}).encode()
    keys = len(fixture.wayland.keys())
    stream.key(B, True)
    released(fixture)
    settled(fixture, stream)
    assert (KEY_B, 1) not in fixture.wayland.keys()[keys:]


@test
def a_key_held_since_before_takes_no_keyboard(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    fixture.hypr.active = OTHER
    stream.key(A, True)
    settled(fixture, stream)
    held = mark(fixture, OTHER)
    stream.key(A, True)
    settled(fixture, stream)
    assert fixture.hypr.active == OTHER and not fixture.wayland.keys()
    stream.key(A, False)
    stream.key(A, True)
    until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "a new press")
    os.close(held)


@test
def a_dropped_key_is_reported(fixture):
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.key(A, True)
    settled(fixture, stream)
    stream.eof()
    status, err = stream.wait()
    assert (status, err) == (0, "wayland-bridge-agent: dropped a key press: the window is not focused\n"), err
    assert not fixture.wayland.keys()


@test
def a_dropped_input_is_reported_at_a_limited_rate(fixture):
    fixture.hypr.clients = [client(), over()]
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    for _ in range(5):
        click(stream)
    settled(fixture, stream)
    time.sleep(1.1)
    scroll(stream)
    settled(fixture, stream)
    stream.eof()
    status, err = stream.wait()
    assert status == 0, err
    assert err.splitlines() == [
        "wayland-bridge-agent: dropped a button press: something else is at the position",
        "wayland-bridge-agent: dropped a scroll: something else is at the position (and 4 more before it)",
    ], err


@test
def a_full_standard_error_does_not_stop_the_stream(fixture):
    theirs, ours = os.pipe()
    os.set_blocking(ours, False)
    try:
        while True:
            os.write(ours, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(ours, True)
    fixture.hypr.clients = [client(), over()]
    stream = pointed(fixture, errors=ours)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    stream.key(A, True)
    try:
        until(lambda: (KEY_A, 1) in fixture.wayland.keys(), "the key after a dropped scroll")
    finally:
        os.close(theirs)
        os.close(ours)


@test
def a_backlog_is_worked_through_without_waiting(fixture):
    fixture.wayland.auto = False  # nothing else wakes the agent
    stream = fixture.stream(allow_input=True)
    release = packet(INPUT, stream.generation, 1, struct.pack("<BBB", 1, 4, 0))
    stream.write(release * 100000)

    def scheduled():
        """Seconds the agent has run or waited for a CPU."""
        with open(f"/proc/{stream.process.pid}/schedstat") as stat:
            running, waiting = stat.read().split()[:2]
        return (int(running) + int(waiting)) / 1e9

    started = time.monotonic(), scheduled()
    stream.resize(77, 77)
    until(lambda: any("exact 77 77," in d for d in fixture.hypr.dispatches()), "the agent to catch up", 30)
    # Most of what is left is time it slept with packets still to read.
    asleep = (time.monotonic() - started[0]) - (scheduled() - started[1])
    assert asleep < BACKLOG_LIMIT, asleep


@test
def a_tall_group_bar_covers(fixture):
    # A floating group under the point, its bar reaching up over it.
    group = client(address="0x999", at=[90, 240], size=[50, 40], floating=True, grouped=["0x999", "0x998"])
    fixture.hypr.clients = [client(), group]
    stream = pointed(fixture)
    fixture.hypr.active = ADDRESS
    scroll(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0], "21 px of bar stops short of the point"
    fixture.hypr.options["group:groupbar:height"] = 40
    scroll(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0]
    fixture.hypr.options["group:groupbar:height"] = 14
    fixture.hypr.options["group:groupbar:stacked"] = 1
    scroll(stream)
    settled(fixture, stream)
    assert axes(fixture) == [-15.0]


@test
def a_layout_announced_after_the_buffer_is_ignored(fixture):
    fixture.wayland.relayout = (0xFFFFFFFF, 0xFFFFFFFF, 65536)
    stream = fixture.stream()
    payload = stream.expect(FRAME)[3]
    assert struct.unpack_from("<II", payload) == (96, 64) and len(payload) == 8 + 96 * 64 * 4
    stream.eof()
    assert stream.wait() == (0, "")


@test
def a_refused_copy_closes_its_buffer(fixture):
    def descriptors():
        return len(os.listdir(f"/proc/{stream.process.pid}/fd"))

    stream = fixture.stream()
    stream.expect(FRAME)
    before = descriptors()
    for _ in range(5):
        copies = len(fixture.wayland.requests(name="copy"))
        fixture.wayland.fail_copy = 2  # three in a row would end the stream
        until(lambda: len(fixture.wayland.requests(name="copy")) >= copies + 4, "captures to recover")
    # One capture may be under way, holding one of each.
    assert descriptors() <= before + 1, (before, descriptors())


@test
def a_hidden_window_releases_held_input(fixture):
    stream = fixture.stream(allow_input=True)
    fixture.hypr.active = ADDRESS
    holding(fixture, stream)
    fixture.hypr.clients[0]["hidden"] = True
    fixture.wayland.fail_capture = True
    released(fixture)
    stream.expect(PAUSE)


@test
def queued_motions_leave_frames_flowing(fixture):
    stream = focused(fixture)
    settled(fixture, stream)
    fixture.hypr.delay = 0.01
    stream.write(b"".join(packet(INPUT, stream.generation, 1, struct.pack("<BII", 0, i % 90, 6)) for i in range(200)))
    time.sleep(0.2)
    captures = len(fixture.wayland.requests(name="capture_toplevel"))
    time.sleep(1)
    taken = len(fixture.wayland.requests(name="capture_toplevel")) - captures
    assert taken >= 6, taken


@test
def captures_are_no_faster_than_thirty_a_second(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    before = len(fixture.wayland.requests(name="capture_toplevel"))
    time.sleep(1)
    taken = len(fixture.wayland.requests(name="capture_toplevel")) - before
    assert 15 <= taken <= 32, taken


@test
def the_rest_of_an_overlong_event_is_not_read_as_one(fixture):
    stream = fixture.stream()
    stream.expect(FRAME)
    fixture.hypr.emit(b"x" * (1048576 + 1))
    time.sleep(0.5)
    fixture.hypr.emit("closewindow>>12345678")
    fixture.hypr.emit("windowtitlev2>>12345678,After")
    while True:
        event = stream.next()
        assert event is not None and event[0] != DESTROY, "the tail of a line was obeyed"
        if event[0] == WINDOW and b"After" in event[3]:
            break


@test
def the_position_is_forgotten_with_the_held_input(fixture):
    stream = focused(fixture)
    stream.release_all()
    scroll(stream)
    settled(fixture, stream)
    assert not axes(fixture)
    stream.button(1, True)
    assert stream.wait() == (1, "wayland-bridge-agent: dropped a scroll: the pointer has no position yet\n"
                                "wayland-bridge-agent: pointer position unknown before button press\n")


@test
def an_unknown_keysym_is_dropped_and_holds_nothing(fixture):
    fixture.hypr.active = ADDRESS
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.key(SHIFT, True)
    stream.key(0x41, True)  # a shifted symbol is not level zero
    stream.key(0x41, False)
    stream.key(SHIFT, False)
    stream.key(A, True)
    stream.key(A, False)
    until(lambda: (KEY_A, 0) in fixture.wayland.keys(), "the key after the dropped one")
    assert fixture.wayland.keys() == [(KEY_SHIFT, 1), (KEY_SHIFT, 0), (KEY_A, 1), (KEY_A, 0)]
    assert fixture.wayland.modifiers()[-1] == (0, 0, 0, 0)
    stream.eof()
    assert stream.wait() == (0, "wayland-bridge-agent: dropped a key press: the keysym has no level-zero keycode\n")


FLOATED = "wayland-bridge-floated"
FLOAT = ["setfloating address:0x12345678", f"tagwindow +{FLOATED} address:0x12345678"]
RAISE = "alterzorder top,address:0x12345678"
SIZE = "resizewindowpixel exact 120 80,address:0x12345678"


def resized(agent, clients, lua=False):
    """What a resize dispatches for these clients, once a later key is through."""
    with Fixture(agent) as fixture:
        fixture.hypr.clients, fixture.hypr.lua, fixture.hypr.active = clients, lua, ADDRESS
        stream = fixture.stream(allow_input=True)
        stream.expect(FRAME)
        stream.resize(120, 80)
        stream.key(0x61, True)
        until(lambda: fixture.wayland.keys(), "the key after the resize")
        stream.expect(FRAME)
        return [d for d in fixture.hypr.dispatches() if not d.startswith("hl.")]


@test
def a_tiled_window_is_floated_and_tagged_before_it_is_resized(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    assert resized(fixture.agent, [client()]) == FLOAT + [SIZE]
    # One that already floated, as a dialog does, is not tagged.
    assert resized(fixture.agent, [client(floating=True)]) == [SIZE]


@test
def fullscreen_windows_and_tiled_groups_are_not_resized(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    other = dict(address="0x999", at=[0, 0], size=[500, 500])
    for clients in (
        [client(fullscreen=2)],
        [client(floating=True, fullscreen=1)],
        [client(), client(fullscreen=2, **other)],
        [client(), client(fullscreen=1, **other)],
        [client(grouped=["0x12345678", "0x999"])],
    ):
        assert resized(fixture.agent, clients) == [], clients
    # Fullscreen on another workspace changes nothing.
    assert resized(fixture.agent, [client(), client(fullscreen=2, workspace={"name": "2"}, **other)]) == FLOAT + [SIZE]


# A 500 by 400 monitor. The mock leaves a resized window where it was, so one at
# 100,200 sticks out once it is 450 wide or 250 high.
SMALL = json.dumps([{"id": 0, "x": 0, "y": 0, "width": 500, "height": 400, "scale": 1,
                     "reserved": [0, 26, 0, 0]}]).encode()


def moves(fixture):
    return [d for d in fixture.hypr.dispatches() if d.startswith("movewindowpixel")]


def sized(fixture, window=None, lua=False):
    """A focused stream of a window on a small monitor."""
    fixture.hypr.replies["j/monitors"] = SMALL
    fixture.hypr.clients, fixture.hypr.lua = [window or client()], lua
    fixture.hypr.active = ADDRESS
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    return stream


@test
def a_window_resized_off_its_monitor_is_moved_back_once_the_size_settles(fixture):
    stream = sized(fixture)
    for width in range(410, 480, 10):
        stream.resize(width, 80)
        time.sleep(0.03)
    assert moves(fixture) == [], "moved during the drag"
    until(lambda: moves(fixture), "the move")
    time.sleep(1.2)
    assert moves(fixture) == ["movewindowpixel exact 30 200,address:0x12345678"], moves(fixture)


@test
def a_window_that_takes_another_size_late_is_still_brought_back(fixture):
    stream = sized(fixture)
    stream.resize(120, 80)
    time.sleep(0.5)
    assert moves(fixture) == [], "it fitted"
    fixture.hypr.clients[0]["size"] = [480, 80]
    until(lambda: moves(fixture) == ["movewindowpixel exact 20 200,address:0x12345678"], "the second look")


@test
def a_stream_that_ends_right_after_a_resize_leaves_the_window_on_screen(fixture):
    stream = sized(fixture)
    stream.resize(450, 80)
    stream.eof()
    assert stream.wait() == (0, "")
    assert moves(fixture) == ["movewindowpixel exact 50 200,address:0x12345678"], moves(fixture)


@test
def a_window_is_moved_with_a_lua_dispatch_too(fixture):
    stream = sized(fixture, lua=True)
    stream.resize(450, 80)
    until(lambda: any("window.move({x = 50, y = 200" in d for d in fixture.hypr.dispatches()), "the move")


@test
def only_a_window_the_agent_floated_is_moved(fixture):
    for window in (client(floating=True), client(fullscreen=2, floating=True, tags=[FLOATED])):
        with Fixture(fixture.agent) as other:
            stream = sized(other, window)
            stream.resize(450, 80)
            time.sleep(1.3)
            assert moves(other) == [], (window, moves(other))
    stream = sized(fixture, client(floating=True, tags=[FLOATED]))
    stream.resize(450, 80)
    until(lambda: moves(fixture), "one tagged before")

def pressed_over(agent, above, focus_moves=True, layers=None, beside=()):
    """Press where `above` covers a sized window; returns (dispatches, buttons)."""
    with Fixture(agent) as fixture:
        fixture.hypr.clients = [client(floating=True)] + above
        fixture.hypr.active = "0x999"
        fixture.hypr.focus_moves = focus_moves
        if layers:
            fixture.hypr.replies["j/layers"] = json.dumps(layers).encode()
        stream = fixture.stream(allow_input=True)
        stream.expect(FRAME)
        stream.resize(96, 64)
        # Sized before anything is fullscreen, which would leave it unsized.
        until(lambda: any(d.startswith("resizewindowpixel") for d in fixture.hypr.dispatches()), "the size")
        fixture.hypr.clients += beside
        stream.motion(5, 6)
        stream.button(1, True)
        if focus_moves:
            typed(fixture, stream)
        else:
            settled(fixture, stream)
        stream.eof()
        status, errors = stream.wait()
        assert status == 0, errors
        return fixture.hypr.dispatches(), fixture.wayland.buttons()


@test
def a_press_raises_a_sized_window_over_bridge_windows_only(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    dispatches, buttons = pressed_over(fixture.agent, [over(tags=[FLOATED])])
    assert RAISE in dispatches and (LEFT_BUTTON, 1) in buttons, (dispatches, buttons)
    bar = {"A": {"levels": {"2": [{"x": 0, "y": 0, "w": 1280, "h": 300}]}}}
    elsewhere = client(address="0x888", at=[700, 700], size=[10, 10], fullscreen=2)
    refused = {
        "an untagged window": dict(above=[over()]),
        "one untagged among tagged": dict(above=[over(tags=[FLOATED]), dict(over(), address="0x998")]),
        "a pinned window": dict(above=[over(tags=[FLOATED], pinned=True)]),
        "a fullscreen window beside": dict(above=[over(tags=[FLOATED])], beside=[elsewhere]),
        "an untagged window over another part": dict(
            above=[over(tags=[FLOATED]), client(address="0x998", at=[180, 230], size=[40, 40], floating=True)]),
        "a layer as well": dict(above=[over(tags=[FLOATED])], layers=bar),
        "focus refused": dict(above=[over(tags=[FLOATED])], focus_moves=False),
    }
    for name, case in refused.items():
        dispatches, buttons = pressed_over(fixture.agent, **case)
        assert RAISE not in dispatches and buttons == [], (name, dispatches, buttons)


BRING_UP = [
    *FLOAT, "resizewindowpixel exact 96 64,address:0x12345678", "movewindowpixel exact 100 200,address:0x12345678",
    RAISE,
]
TILE = ["settiled address:0x12345678", f"tagwindow -{FLOATED} address:0x12345678"]


def covered_tiled(fixture, above=None, own=None):
    """A stream of a tiled window that `above` covers at the pointer."""
    fixture.hypr.clients = [client(**(own or {}))] + (above if above is not None else [over(tags=[FLOATED])])
    fixture.hypr.active = "0x999"
    stream = fixture.stream(allow_input=True)
    stream.expect(FRAME)
    stream.motion(5, 6)
    return stream


@test
def a_press_floats_a_covered_tiled_window_where_it_is(fixture):
    stream = covered_tiled(fixture)
    scroll(stream)
    stream.motion(6, 6)
    stream.motion(5, 6)
    settled_key = lambda: typed(fixture, stream)
    fixture.hypr.active = ADDRESS
    settled_key()
    assert not [d for d in fixture.hypr.dispatches() if d.startswith("setfloating")], "floated without a press"
    click(stream)
    settled_key()
    assert fixture.wayland.buttons() == [(LEFT_BUTTON, 1), (LEFT_BUTTON, 0)], fixture.wayland.buttons()
    acted_on = [d for d in fixture.hypr.dispatches() if not d.startswith(("focuswindow", "movecursor"))]
    assert acted_on == BRING_UP, acted_on


@test
def a_covered_tiled_window_stays_tiled_unless_it_may_be_raised(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    bar = {"A": {"levels": {"2": [{"x": 0, "y": 0, "w": 1280, "h": 300}]}}}
    elsewhere = client(address="0x888", at=[700, 700], size=[10, 10], fullscreen=2)
    refused = {
        "an untagged window": dict(above=[over()]),
        "an untagged window over another part": dict(
            above=[over(tags=[FLOATED]), client(address="0x998", at=[180, 230], size=[40, 40], floating=True)]),
        "a pinned window": dict(above=[over(tags=[FLOATED], pinned=True)]),
        "a fullscreen window beside": dict(above=[over(tags=[FLOATED], allowedOverFullscreen=True), elsewhere]),
        "a group": dict(own=dict(grouped=["0x12345678", "0x777"])),
        "a layer": dict(layers=bar),
        "focus refused": dict(focus=False),
    }
    for name, case in refused.items():
        with Fixture(fixture.agent) as other:
            other.hypr.focus_moves = case.get("focus", True)
            if "layers" in case:
                other.hypr.replies["j/layers"] = json.dumps(case["layers"]).encode()
            stream = covered_tiled(other, case.get("above"), case.get("own"))
            click(stream)
            stream.eof()  # read after the press; a resize marker would float the window
            status, errors = stream.wait()
            assert status == 0 and "dropped a button press" in errors, (name, errors)
            dispatches = other.hypr.dispatches()
            assert not other.wayland.buttons(), name
            assert not [d for d in dispatches if d.startswith(("setfloating", "alterzorder"))], (name, dispatches)


@test
def a_window_that_cannot_be_brought_up_as_it_was_gets_no_press(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    cases = [(("alterzorder",), False), (("setfloating",), False), (("tagwindow +",), False),
             (("resizewindowpixel",), False), (("movewindowpixel",), False), ((), True)]
    for refused, moved in cases:
        with Fixture(fixture.agent) as other:
            other.hypr.refused = refused
            stream = covered_tiled(other)
            if moved:
                other.hypr.after["dispatch alterzorder"] = lambda: [
                    c.update(at=[140, 200]) for c in other.hypr.clients if c["address"] == ADDRESS]
            click(stream)
            stream.key(0x61, True)
            until(lambda: other.hypr.dispatches(), "the press")
            stream.eof()
            status, errors = stream.wait()
            assert status == 0 and "dropped a button press" in errors, (refused, moved, errors)
            assert not other.wayland.buttons(), (refused, moved)
            # Tiled again and no longer marked, not left floating over the rest.
            assert other.hypr.dispatches()[-2:] == TILE, (refused, moved, other.hypr.dispatches())
            own = other.hypr.clients[0] if other.hypr.clients[0]["address"] == ADDRESS else other.hypr.clients[-1]
            assert not own["floating"] and FLOATED not in own.get("tags", []), (refused, moved, own)


@test
def a_window_of_the_expected_process_is_streamed(fixture):
    stream = fixture.stream(pid=4242)
    stream.expect(FRAME)
    stream.eof()
    assert stream.wait() == (0, "")


@test
def an_address_taken_by_another_process_is_refused(fixture):
    # The second look, once events are heard, finds another owner.
    fixture.hypr.after["j/clients"] = lambda: setattr(fixture.hypr, "clients", [client(pid=4243)])
    status, out, err = fixture.run("--wayland-display", "wayland-test", "--instance", "test",
                                   "--window", ADDRESS, "--pid", "4242")
    assert (status, out, err) == (1, b"", "wayland-bridge-agent: selected Hyprland window belongs to another process\n")



@test
def an_address_reused_mid_stream_is_refused(fixture):
    stream = fixture.stream()
    stream.eof()
    assert stream.wait() == (0, "")
    refusal = "wayland-bridge-agent: selected Hyprland window belongs to another process\n"
    for act in (
        lambda s: s.key(0x61, True),
        lambda s: s.resize(120, 80),
        lambda s: s.motion(5, 6),
    ):
        with Fixture(fixture.agent) as other:
            other.hypr.active = ADDRESS
            stream = other.stream(allow_input=True, pid=4242)
            stream.expect(FRAME)
            other.hypr.clients = [client(pid=4243)]
            act(stream)
            assert stream.wait() == (1, refusal)
            assert other.wayland.keys() == []
    # With the event socket gone, no close is heard: the owner is still checked.
    with Fixture(fixture.agent) as other:
        stream = other.stream(pid=4242)
        stream.expect(FRAME)
        for listener in other.hypr._listeners:
            listener.shutdown(socket.SHUT_RDWR)
        other.hypr.clients = [client(pid=4243)]
        assert stream.wait() == (1, refusal)

@test
def standard_streams_are_left_blocking(fixture):
    stdin, ours = os.pipe()
    theirs, stdout = os.pipe()
    process = subprocess.Popen(
        [fixture.agent, "--wayland-display", "wayland-test", "--instance", "test", "--window", ADDRESS],
        env={"XDG_RUNTIME_DIR": fixture.runtime}, stdin=stdin, stdout=stdout,
    )
    try:
        assert select.select([theirs], [], [], 5)[0] and os.read(theirs, 32), "no greeting"
        assert not os.get_blocking(stdin) and not os.get_blocking(stdout)
        process.send_signal(signal.SIGTERM)
        process.wait(5)
        assert os.get_blocking(stdin) and os.get_blocking(stdout)
    finally:
        process.kill()
        for fd in (stdin, ours, theirs, stdout):
            os.close(fd)


@test
def a_closed_window_releases_held_input(fixture):
    stream = fixture.stream(allow_input=True)
    fixture.hypr.active = ADDRESS
    holding(fixture, stream)
    fixture.hypr.emit("closewindow>>12345678")
    released(fixture)
    stream.expect(DESTROY)


# The whole run takes well under this. A test stuck writing to an agent that has
# stopped reading would otherwise never return.


# Clipboard. The mock compositor gains data-control only where a test asks.
LIMIT_TEXT = 1048576


def sharing(fixture, protocol=EXT_CLIPBOARD, **options):
    """An input stream that has accepted the clipboard."""
    if (protocol, 1) not in fixture.wayland.globals:
        fixture.wayland.globals.append((protocol, 1))
    stream = fixture.stream(allow_input=True, handshake=False, **options)
    assert stream.capabilities == CAPTURE | CAN_INPUT | CAN_RESIZE | CAN_CLIPBOARD
    stream.handshake(stream.capabilities)
    stream.expect(FRAME)
    return stream


def take(fixture, stream, text):
    """Send consumer text and wait until it is the clipboard."""
    before = len(fixture.wayland.requests(name="set_selection"))
    stream.send(CLIPBOARD, text)
    until(lambda: len(fixture.wayland.requests(name="set_selection")) > before, "selection")


def read_all(fd, timeout=5):
    out, deadline = bytearray(), time.monotonic() + timeout
    while True:
        assert select.select([fd], [], [], max(0, deadline - time.monotonic()))[0], "paste stalled"
        chunk = os.read(fd, 65536)
        if not chunk:
            os.close(fd)
            return bytes(out)
        out += chunk


def clips_until(fixture, stream, text):
    """Copy `text` last: every clipboard message up to the one carrying it."""
    fixture.wayland.copy(text)
    got = []
    while not got or got[-1] != text:
        got.append(stream.expect(CLIPBOARD)[3])
    return got


@test
def clipboard_is_offered_only_to_input_streams_with_data_control(fixture):
    stream = fixture.stream(allow_input=True, handshake=False)
    assert not stream.capabilities & CAN_CLIPBOARD
    stream.stop()
    fixture.wayland.globals.append((EXT_CLIPBOARD, 1))
    fixture.wayland.copy(b"not for a viewer")
    stream = fixture.stream()
    assert stream.capabilities == CAPTURE
    stream.expect(FRAME)
    assert fixture.wayland.requests(name="get_data_device") == []
    stream.send(CLIPBOARD, b"refused")
    status, err = stream.wait()
    assert status == 1 and "unavailable capability" in err, (status, err)
    assert fixture.wayland.requests(name="set_selection") == []


@test
def clipboard_text_from_a_consumer_that_refused_it_ends_the_stream(fixture):
    fixture.wayland.globals.append((EXT_CLIPBOARD, 1))
    fixture.wayland.copy(b"kept here")
    stream = fixture.stream(allow_input=True)  # accepts input and resize only
    stream.expect(FRAME)
    stream.expect(FRAME)
    assert not [p for p in stream.seen if p[0] == CLIPBOARD]
    assert fixture.wayland.requests(name="receive") == []
    stream.send(CLIPBOARD, b"refused")
    status, _ = stream.wait()
    assert status == 1


@test
def consumer_text_is_the_clipboard_before_the_keys_that_paste_it(fixture):
    fixture.hypr.active = ADDRESS
    stream = sharing(fixture)
    text = "héllo ✓\nsecond\tline".encode()
    stream.write(packet(CLIPBOARD, stream.generation, 1, text)
                 + packet(INPUT, stream.generation, 1, struct.pack("<BBI", 2, 1, A))
                 + packet(INPUT, stream.generation, 1, struct.pack("<BBI", 2, 0, A)))
    until(lambda: (KEY_A, 0) in fixture.wayland.keys(), "paste key")
    order = [name for _, name, _ in fixture.wayland.log if name in ("set_selection", "key")]
    assert order == ["set_selection", "key", "key"], order
    for mime in ("text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "TEXT", "STRING"):
        assert read_all(fixture.wayland.paste(mime)) == text, mime
    # Its own selection is not sent back.
    assert clips_until(fixture, stream, b"from the guest") == [b"from the guest"]


@test
def twenty_values_in_a_row_are_each_pasted_and_an_empty_one_too(fixture):
    stream = sharing(fixture)
    for text in [b"value %d" % n for n in range(20)] + [b""]:
        take(fixture, stream, text)
        assert read_all(fixture.wayland.paste()) == text


@test
def what_an_app_copies_reaches_the_consumer(fixture):
    fixture.wayland.copy("copied before".encode())
    stream = sharing(fixture)
    # It went ahead of the first frame, or follows.
    early = [p[3] for p in stream.seen if p[0] == CLIPBOARD]
    assert (early or [stream.expect(CLIPBOARD)[3]]) == [b"copied before"]
    for n in range(20):
        fixture.wayland.copy(b"guest %d" % n)
        assert stream.expect(CLIPBOARD)[3] == b"guest %d" % n
    # The best of the offered types is asked for, and the primary selection never.
    fixture.wayland.copy(b"selected", primary=True)
    fixture.wayland.copy(b"typed", ("text/html", "TEXT", "text/plain", "UTF8_STRING", "text/plain;charset=UTF-8"))
    assert stream.expect(CLIPBOARD)[3] == b"typed"
    assert fixture.wayland.requests(name="receive")[-1][2][0] == "text/plain;charset=UTF-8"
    until(lambda: fixture.wayland.alive("ext_data_control_offer_v1") == 1, "old offers destroyed")


@test
def only_whole_bounded_utf8_text_is_sent_on(fixture):
    stream = sharing(fixture)
    whole = b"x" * (LIMIT_TEXT - 2) + "é".encode()
    fixture.wayland.copy(whole)
    assert stream.expect(CLIPBOARD)[3] == whole
    for data, mimes in ((whole + b"x", ("UTF8_STRING",)), (b"\xff\xfe", ("text/plain",)), (b"", ("TEXT",)),
                        (b"<p>", ("text/html",))):
        fixture.wayland.copy(data, mimes)
        time.sleep(0.1)
    assert clips_until(fixture, stream, b"after") == [b"after"]


@test
def a_source_that_stalls_or_never_ends_holds_nothing_up(fixture):
    stream = sharing(fixture)
    kept = []
    fixture.wayland.copy(lambda mime, fd: kept.append(fd))
    until(lambda: kept, "request for the text")
    # Frames go on, and a later copy takes its place.
    for _ in range(5):
        stream.expect(FRAME, timeout=1)
    assert clips_until(fixture, stream, b"newer") == [b"newer"]
    os.close(kept[0])

    def endless(mime, fd):
        def run():
            try:
                while True:
                    os.write(fd, b"y" * 65536)
            except OSError:
                os.close(fd)
                kept.append("closed")
        threading.Thread(target=run, daemon=True).start()
    fixture.wayland.copy(endless)
    until(lambda: kept[-1] == "closed", "the endless source cut off")
    assert clips_until(fixture, stream, b"still here") == [b"still here"]


@alone
@test
def a_stalled_source_is_given_up(fixture):
    stream = sharing(fixture)
    kept = []
    fixture.wayland.copy(lambda mime, fd: kept.append(fd))
    until(lambda: kept, "request for the text")
    started = time.monotonic()
    poller = select.poll()
    poller.register(kept[0], 0)
    assert poller.poll(8000), "the pipe stayed open"
    assert 2 < time.monotonic() - started < 6
    os.close(kept[0])
    assert clips_until(fixture, stream, b"later") == [b"later"]


@test
def a_paste_nobody_reads_holds_nothing_up(fixture):
    stream = sharing(fixture)
    text = b"z" * LIMIT_TEXT
    take(fixture, stream, text)
    stuck = [fixture.wayland.paste() for _ in range(20)]
    for _ in range(5):
        stream.expect(FRAME, timeout=1)
    assert read_all(fixture.wayland.paste()) == text
    os.close(fixture.wayland.paste())  # gone before anything is written
    os.close(stuck.pop())
    assert read_all(fixture.wayland.paste()) == text
    stream.eof()
    status, err = stream.wait()
    assert status == 0, (status, err)
    for fd in stuck:
        os.close(fd)


@test
def consumer_text_outlasts_what_was_copied_before_it(fixture):
    stream = sharing(fixture)
    kept = []
    fixture.wayland.copy(lambda mime, fd: kept.append(fd))
    until(lambda: kept, "request for the text")
    fixture.wayland.hold_echo = True
    take(fixture, stream, b"mine")
    # Still being read when the consumer copied.
    try:
        os.write(kept[0], b"older")
    except BrokenPipeError:
        pass
    os.close(kept[0])
    fixture.wayland.echo()
    assert clips_until(fixture, stream, b"newer") == [b"newer"]


@test
def an_announcement_older_than_the_consumer_text_is_ignored(fixture):
    stream = sharing(fixture)
    fixture.wayland.hold_echo = True
    take(fixture, stream, b"mine")
    # What the compositor sent before it handled the selection.
    fixture.wayland.selection, mine = None, fixture.wayland.selection
    fixture.wayland.copy(b"older")
    fixture.wayland.selection = mine
    time.sleep(0.1)
    fixture.wayland.echo()
    assert clips_until(fixture, stream, b"newer") == [b"newer"]


@test
def the_wlroots_data_control_protocol_serves_as_well(fixture):
    stream = sharing(fixture, protocol=WLR_CLIPBOARD)
    take(fixture, stream, b"in")
    assert read_all(fixture.wayland.paste()) == b"in"
    fixture.wayland.copy(b"out")
    assert stream.expect(CLIPBOARD)[3] == b"out"



LIMIT = 180
# Waiting a tick between turns, the backlog test takes several times this.
BACKLOG_LIMIT = 0.12  # seconds asleep; a 5 ms tick every turn comes to over 0.25
RUNNING = {}  # test name -> fixture


def run_one(agent, function):
    started = time.monotonic()
    try:
        with Fixture(agent) as fixture:
            RUNNING[function.__name__] = fixture
            try:
                function(fixture)
            finally:
                RUNNING.pop(function.__name__)
        return function.__name__, None, time.monotonic() - started
    except Exception:
        return function.__name__, traceback.format_exc(), time.monotonic() - started


def give_up():
    """Say what is stuck, kill the agents it is stuck on and fail."""
    print(f"FAIL: still running after {LIMIT}s: {', '.join(RUNNING) or 'no test'}", flush=True)
    faulthandler.dump_traceback(all_threads=True)
    for fixture in list(RUNNING.values()):
        for stream in fixture.processes:
            stream.process.kill()
    os._exit(2)


def main():
    agent = os.path.abspath(sys.argv[1])
    wanted = sys.argv[2:]
    chosen = [t for t in TESTS if not wanted or any(w in t.__name__ for w in wanted)]
    assert chosen, "no test matches"
    failures = 0
    started = time.monotonic()
    watchdog = threading.Timer(LIMIT, give_up)
    watchdog.daemon = True
    watchdog.start()
    together = [t for t in chosen if not getattr(t, "alone", False)]
    by_itself = [t for t in chosen if getattr(t, "alone", False)]
    with ThreadPoolExecutor(3) as pool:
        results = itertools.chain(pool.map(lambda t: run_one(agent, t), together),
                                  (run_one(agent, t) for t in by_itself))
        for name, error, seconds in results:
            print(f"{'FAIL' if error else 'ok  '} {name} ({seconds:.1f}s)", flush=True)
            if error:
                failures += 1
                print(error, flush=True)
    watchdog.cancel()
    print(f"{len(chosen) - failures} passed, {failures} failed in {time.monotonic() - started:.1f}s")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()

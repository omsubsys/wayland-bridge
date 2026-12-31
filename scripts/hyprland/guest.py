#!/usr/bin/env python3
"""Check the agent against a running Hyprland with real client windows.

Usage: guest.py AGENT
"""

import faulthandler
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from mock import CAN_INPUT, CAN_RESIZE, CAPTURE, DESTROY, FRAME, HELLO, INPUT, PAUSE, RESIZE, WINDOW, packet, until

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.abspath(sys.argv[1])
RUNTIME = os.environ["XDG_RUNTIME_DIR"]
INSTANCE = os.environ["HYPRLAND_INSTANCE_SIGNATURE"]
BACKGROUND = (0x33, 0x66, 0x99)
CHECKS = []


def check(function):
    CHECKS.append(function)
    return function


def hyprctl(*args):
    return subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=10).stdout.strip()


def clients():
    return json.loads(hyprctl("-j", "clients"))


def active():
    return json.loads(hyprctl("-j", "activewindow")).get("address")


def focus(window):
    assert hyprctl("dispatch", f"hl.dsp.focus({{window = 'address:{window['address']}'}})") == "ok"
    until(lambda: active() == window["address"], "focus")


def find(address):
    return next(c for c in clients() if c["address"] == address)


def dispatch(command):
    reply = hyprctl("dispatch", command)
    assert reply == "ok", (command, reply)


def contents(path):
    return open(path).read() if os.path.exists(path) else ""


def cursor():
    return [int(v) for v in hyprctl("cursorpos").split(",")]


def steady(address):
    """The window once two looks at it agree on its geometry."""
    last = [None]

    def look():
        previous, last[0] = last[0], find(address)
        time.sleep(0.1)  # between looks
        return previous and (previous["at"], previous["size"]) == (last[0]["at"], last[0]["size"]) and last[0]

    return until(look, "steady geometry")


def set_monitor(scale):
    reply = hyprctl("eval", f"hl.monitor({{output = '', mode = '1280x720@60', position = '0x0', scale = {scale}}})")
    until(lambda: abs(json.loads(hyprctl("-j", "monitors"))[0]["scale"] - scale) < 0.01, f"scale {scale} ({reply})")


def positions(log):
    return [[float(v) for v in p] for p in re.findall(r"motion: time: \d+; x, y: ([\d.]+), ([\d.]+)", log)]


def buttons(log):
    return re.findall(r"button: (\d+) \(\w+\), state: (\d)", log)


def keys(log, state):
    return re.findall(rf"key: (\d+); state: {state} \(\w+\)\s+sym: (\S+)\s+\((\d+)\)", log)


class Windows:
    """Real client windows, closed afterwards."""

    def __init__(self):
        self.processes = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for process in self.processes:
            process.kill()
            process.wait()
        until(lambda: not clients(), "windows to close")

    def open(self, command, ready, **env):
        before = {c["address"] for c in clients()}
        process = subprocess.Popen(command, env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.processes.append(process)
        window = until(lambda: [c for c in clients() if c["address"] not in before and c["mapped"]], "a window", 15)[0]
        until(ready, "the client to be ready", 15)
        return steady(window["address"]), process

    def terminal(self, script="cat > /tmp/typed"):
        if os.path.exists("/tmp/ready"):
            os.remove("/tmp/ready")
        return self.open(["foot", "-o", "colors-dark.background=336699", "sh", "-c", "stty -echo; touch /tmp/ready; " + script],
                         lambda: os.path.exists("/tmp/ready"))

    def viewer(self, path="/tmp/wev.log"):
        if os.path.exists(path):
            os.remove(path)
        window, _ = self.open(["sh", "-c", f"exec stdbuf -oL wev > {path}"], lambda: "configure" in contents(path))
        return window, lambda: contents(path)


class Agent:
    def __init__(self, window, allow_input=True):
        number = str(int(window["address"], 16) & 0xFFFFFFFF)
        args = [AGENT, "--wayland-display", "wayland-1", "--instance", INSTANCE, "--window", number]
        self.process = subprocess.Popen(
            args + (["--allow-input"] if allow_input else []), env={"XDG_RUNTIME_DIR": RUNTIME},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.titles, self.frame, self.kinds, self.generation = [], None, [], None
        self.window, self.marks = window, 0
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        until(lambda: self.generation or self.process.poll() is not None, "hello")
        assert self.generation, self.error()
        self.send(HELLO, struct.pack("<I", CAPTURE | (CAN_INPUT | CAN_RESIZE if allow_input else 0)), window=0)

    def _read(self):
        stream = self.process.stdout
        while len(header := stream.read(32)) == 32:
            _, _, kind, size, _, generation, _ = struct.unpack("<4sHHIIQQ", header)
            payload = stream.read(size)
            self.kinds.append(kind)
            if kind == HELLO:
                self.generation = generation
            elif kind == WINDOW:
                self.titles.append(payload[8:].decode())
            elif kind == FRAME:
                self.frame = (*struct.unpack_from("<II", payload), payload[8:])

    def pixel(self, x, y):
        width, _, rgba = self.frame
        return tuple(rgba[(y * width + x) * 4 :][:3])

    def error(self):
        if self.process.poll() is None:
            return "(still running)"
        return f"exit {self.process.returncode}: {self.process.stderr.read().decode().strip()}"

    def send(self, kind, payload=b"", window=1):
        assert self.process.poll() is None, self.error()
        self.process.stdin.write(packet(kind, self.generation, window, payload))
        self.process.stdin.flush()

    def motion(self, x, y):
        self.send(INPUT, struct.pack("<BII", 0, x, y))

    def button(self, button, pressed):
        self.send(INPUT, struct.pack("<BBB", 1, button, pressed))

    def key(self, keysym, pressed):
        self.send(INPUT, struct.pack("<BBI", 2, pressed, keysym))

    def tap(self, *keysyms):
        for keysym in keysyms:
            self.key(keysym, True)
        for keysym in reversed(keysyms):
            self.key(keysym, False)

    def scroll(self):
        for button in (4, 5):
            self.button(button, True)
            self.button(button, False)

    def click(self):
        self.button(1, True)
        self.button(1, False)

    def settle(self, x, y):
        """Wait until everything sent has been acted on, by watching the pointer
        move. The window must be focused. Two moves, because what one batch of
        packets puts on the Wayland socket leaves after its pointer moves."""
        for _ in range(2):
            self.marks = (self.marks + 1) % 5
            at = [x + self.marks, y]
            self.motion(*at)
            window = find(self.window["address"])
            until(lambda: cursor() == [window["at"][0] + at[0], window["at"][1] + at[1]] or self.process.poll() is not None,
                  f"the pointer to reach {at}")
            assert self.process.poll() is None, self.error()

    def ready(self):
        until(lambda: self.frame or self.process.poll() is not None, "a frame")
        assert self.frame, self.error()
        return self

    def stop(self):
        """End of input, so the agent releases what it holds. Killed, it would
        leave a key down in Hyprland, which then swallows its next press."""
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(5)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.process.kill()
        self.process.wait()


def alive(agent):
    assert agent.process.poll() is None, agent.error()


@check
def catalogue_lists_the_real_window(windows):
    window, _ = windows.terminal()
    done = subprocess.run([AGENT, "--wayland-display", "wayland-1", "--instance", INSTANCE],
                          env={"XDG_RUNTIME_DIR": RUNTIME}, capture_output=True, timeout=10)
    assert done.returncode == 0, done.stderr
    assert window["title"].encode() in done.stdout and struct.pack("<II", *window["size"]) in done.stdout


@check
def captures_the_window_pixels(windows):
    window, _ = windows.terminal()
    agent = Agent(window, allow_input=False).ready()
    width, height = agent.frame[:2]
    assert [width, height] == window["size"], (width, height, window["size"])
    assert agent.pixel(width // 2, height - 20) == BACKGROUND, agent.pixel(width // 2, height - 20)
    agent.stop()


@check
def types_the_requested_characters(windows):
    window, _ = windows.terminal()
    focus(window)
    agent = Agent(window).ready()
    agent.tap(0x61)
    agent.tap(0xFFE1, 0x61)
    agent.tap(0x31)
    agent.tap(0x20)
    agent.tap(0x2D)
    agent.tap(0xFF0D)
    until(lambda: contents("/tmp/typed") == "aA1 -\n" or agent.process.poll() is not None, "the typed line")
    alive(agent)
    agent.stop()


@check
def delivers_standard_keysyms_and_keycodes(windows):
    window, log = windows.viewer()
    focus(window)
    agent = Agent(window).ready()
    agent.tap(0x61)
    agent.tap(0xFFE3, 0x63)
    until(lambda: len(keys(log(), 0)) >= 3, "the releases")
    alive(agent)
    agent.stop()
    pressed = keys(log(), 1)
    assert [(k[0], k[2]) for k in pressed] == [("38", "97"), ("37", "65507"), ("54", "99")], pressed


@check
def clicks_and_scrolls_where_asked(windows):
    window, log = windows.viewer()
    other, _ = windows.terminal()
    focus(other)
    window = steady(window["address"])
    agent = Agent(window).ready()
    agent.motion(40, 70)
    agent.click()
    until(lambda: active() == window["address"] or agent.process.poll() is not None, "the click to focus the window")
    agent.motion(123, 45)
    for button in (3, 4):
        agent.button(button, True)
        agent.button(button, False)
    until(lambda: "value: -15" in log() and len(buttons(log())) >= 4, "the clicks and the scroll")
    alive(agent)
    agent.stop()
    text = log()
    assert positions(text)[-1] == [123, 45], positions(text)[-3:]
    assert buttons(text) == [("272", "1"), ("272", "0"), ("273", "1"), ("273", "0")], text[-2000:]
    assert "axis: time" in text, text[-2000:]


def float_at(window, x, y, width, height):
    address = window["address"]
    dispatch(f"hl.dsp.window.float({{window = 'address:{address}', action = 'set'}})")
    dispatch(f"hl.dsp.window.resize({{x = {width}, y = {height}, relative = false, window = 'address:{address}'}})")
    dispatch(f"hl.dsp.window.move({{x = {x}, y = {y}, relative = false, window = 'address:{address}'}})")
    until(lambda: find(address)["at"] == [x, y] and find(address)["size"] == [width, height], "the floating window")
    return steady(address)


def received(log):
    """Clicks and scrolls a viewer has seen."""
    return len(buttons(log())), log().count("axis: time")


@check
def never_scrolls_or_clicks_what_covers_the_window(windows):
    under, under_log = windows.viewer("/tmp/under.log")
    over, over_log = windows.viewer("/tmp/over.log")
    over = float_at(over, 71, 71, 300, 250)
    under = steady(under["address"])  # tiled, it now has the screen to itself
    left, top = under["at"]
    focus(under)
    agent = Agent(under).ready()
    covered, clear = (150, 150), (600, 400)
    assert left < 71 and left + covered[0] < 371 and top + covered[1] < 321, under["at"]
    # With the streamed window focused, and then with the covering one focused.
    for focused in (under, over):
        focus(under)
        agent.settle(*clear)
        focus(focused)
        before = received(under_log), received(over_log)
        agent.motion(*covered)
        agent.scroll()
        if focused == over:
            # Give the agent the scroll alone first: a click focuses.
            time.sleep(0.5)  # nothing observable happens on success
            assert active() == over["address"], "a scroll moved the focus"
        agent.click()
        focus(under)
        agent.settle(*clear)
        assert (received(under_log), received(over_log)) == before, (
            focused is over, before, received(under_log), received(over_log), find(under["address"]), find(over["address"]))
    # Where nothing covers it, a scroll arrives without moving the focus.
    focus(over)
    scrolled = received(under_log)[1]
    agent.motion(*clear)
    agent.scroll()
    until(lambda: received(under_log)[1] >= scrolled + 2, "the scroll to arrive")
    assert active() == over["address"], "a scroll moved the focus"
    agent.click()
    until(lambda: received(under_log)[0] == 2, "the click to arrive")
    assert received(over_log) == (0, 0), over_log()[-1500:]

    # Without follow_mouse the compositor leaves the pointer on the other window.
    hyprctl("eval", "hl.config({input = {follow_mouse = 0}})")
    try:
        focus(over)  # focusing puts the pointer in the middle of it
        before = received(under_log), received(over_log)
        agent.motion(*clear)
        agent.scroll()
        time.sleep(0.5)  # nothing observable happens on success
        focus(under)
        agent.settle(*clear)
        assert (received(under_log), received(over_log)) == before, over_log()[-1500:]
    finally:
        hyprctl("eval", "hl.config({input = {follow_mouse = 1}})")

    # A floating window raised above the other is reached where they overlap.
    under = float_at(under, left + 200, top + 50, 500, 400)
    agent.window = under
    until(lambda: agent.frame[:2] == tuple(under["size"]), "a frame of the new size")
    focus(under)
    agent.motion(450, 350)
    agent.click()  # raises it
    agent.settle(450, 350)
    before = received(under_log), received(over_log)
    agent.motion(20, 100)  # inside both
    agent.scroll()
    until(lambda: received(under_log)[1] >= before[0][1] + 2, "the scroll on the raised window")
    assert received(over_log) == before[1], over_log()[-1500:]
    alive(agent)
    agent.stop()


@check
def never_scrolls_what_replaced_a_hidden_window(windows):
    hidden, _ = windows.terminal()
    agent = Agent(hidden).ready()
    agent.motion(100, 100)
    dispatch(f"hl.dsp.window.move({{window = 'address:{hidden['address']}', workspace = 3, follow = false}})")
    shown, log = windows.viewer()
    focus(shown)
    agent.scroll()
    time.sleep(0.5)  # nothing observable happens on success
    alive(agent)
    assert received(log) == (0, 0) and active() == shown["address"], log()[-1500:]
    agent.stop()


def every_layer():
    """The top and overlay layer surfaces."""
    return [a for o in json.loads(hyprctl("-j", "layers")).values() for level in ("2", "3") for a in o["levels"][level]]


class Layer:
    """A layer surface from layer.py."""

    def __init__(self, name, *options):
        self.path = f"/tmp/layer-{name}.log"
        self.options = options

    def __enter__(self):
        before = {a["address"] for a in every_layer()}
        with open(self.path, "w") as out:
            self.process = subprocess.Popen(
                [sys.executable, os.path.join(HERE, "layer.py"), *self.options], stdout=out, stderr=subprocess.STDOUT)
        new = until(lambda: [a for a in every_layer() if a["address"] not in before], f"a layer: {contents(self.path)}")
        self.address, self.area = new[0]["address"], new[0]
        return self

    def __exit__(self, *_):
        self.process.kill()
        self.process.wait()
        until(lambda: self.address not in [a["address"] for a in every_layer()], "the layer to close")


def omarchy_bar():
    return Layer("bar", "--layer=top", "--anchor=top,left,right", "--size=0x26", "--exclusive=26")


@check
def reaches_windows_under_idle_shell_layers(windows):
    """Omarchy keeps a notification surface and a dock surface mapped, large and
    letting the pointer through almost everywhere."""
    window, log = windows.viewer()
    notifications = Layer("notifications", "--layer=overlay", "--anchor=top,bottom,right", "--size=580x0",
                          "--exclusive=-1", "--input=none")
    dock = Layer("dock", "--layer=top", "--anchor=bottom,left,right", "--size=0x207", "--input=540,140,200,60")
    with omarchy_bar(), notifications, dock:
        reserved = json.loads(hyprctl("-j", "monitors"))[0]["reserved"]
        assert reserved == [0, 26, 0, 0], reserved
        window = float_at(window, 0, 0, 1280, 720)
        focus(window)
        agent = Agent(window).ready()
        for point in ((900, 300), (300, 650), (1200, 650)):
            delivered(agent, log, point)
        dropped(agent, log, (300, 10), (300, 300))
        agent.stop()


@check
def a_click_on_a_popup_goes_to_the_popup(windows):
    """A notification or launcher outside the reserved strips is not told apart
    from the invisible surfaces, so a click there reaches it."""
    window, log = windows.viewer()
    window = steady(window["address"])
    point = [640 - window["at"][0], 360 - window["at"][1]]
    focus(window)
    agent = Agent(window).ready()
    for options in (("--size=400x300",), ("--anchor=top,bottom,left,right", "--exclusive=-1")):
        with Layer("popup", "--layer=overlay", *options) as popup:
            before = received(log)
            agent.motion(*point)
            agent.click()
            until(lambda: "press" in contents(popup.path) or agent.process.poll() is not None, "the popup's press")
            alive(agent)
            assert received(log) == before, (before, received(log))
    agent.stop()


@check
def never_resizes_the_window_beside(windows):
    under, under_log = windows.viewer("/tmp/under.log")
    over, _ = windows.viewer("/tmp/over.log")
    float_at(over, 71, 71, 300, 250)
    under = steady(under["address"])
    left, top = under["at"]
    near = (71 + 300 + 12 - left, 200 - top)  # 12 px right of the floating window
    clear = (700 - left, 500 - top)
    focus(under)
    agent = Agent(under).ready()
    hyprctl("eval", "hl.config({general = {resize_on_border = true, extend_border_grab_area = 15}})")
    try:
        dropped(agent, under_log, near, clear)
        assert find(over["address"])["size"] == [300, 250], "a press resized the neighbour"
        delivered(agent, under_log, (near[0] + 20, near[1]))
    finally:
        hyprctl("eval", "hl.config({general = {resize_on_border = false}})")
    # Without it the same point is clear of the border.
    delivered(agent, under_log, near)
    agent.stop()


@check
def clicks_and_scrolls_a_window_that_locks_the_pointer(windows):
    path = "/tmp/lock.log"
    if os.path.exists(path):
        os.truncate(path, 0)
    window, _ = windows.open(["sh", "-c", f"exec python3 {HERE}/lock.py > {path}"], lambda: "ready" in contents(path),
                             SDL_VIDEO_DRIVER="wayland")
    focus(window)
    agent = Agent(window).ready()
    left, top = window["at"]
    agent.motion(100, 100)

    def locked():
        dispatch(f"hl.dsp.cursor.move({{x = {left + 60}, y = {top + 60}}})")
        first = cursor()
        dispatch(f"hl.dsp.cursor.move({{x = {left + 90}, y = {top + 90}}})")
        return cursor() == first

    until(locked, "the pointer lock")
    held = cursor()
    agent.motion(300, 200)
    before = contents(path).split()
    agent.click()
    agent.scroll()
    until(lambda: (contents(path).split().count("press") > before.count("press")
                   and contents(path).split().count("scroll") >= before.count("scroll") + 2)
          or agent.process.poll() is not None, f"input to the locked window: {contents(path)}")
    alive(agent)
    assert cursor() == held != [left + 300, top + 200], (held, cursor())
    agent.stop()


# What the agent asks Hyprland before input, as one request.
SCENE = (
    "[[BATCH]]j/activewindow;j/clients;j/monitors;j/layers;j/cursorpos;j/getoption input:follow_mouse;"
    "j/getoption group:groupbar:height;j/getoption group:groupbar:indicator_height;"
    "j/getoption group:groupbar:indicator_gap;j/getoption group:groupbar:gaps_out;j/getoption group:groupbar:stacked;"
    "j/getoption general:resize_on_border;j/getoption general:border_size;"
    "j/getoption general:extend_border_grab_area"
)


def reply_time(request):
    """Seconds Hyprland takes to answer one request on its socket."""
    started = time.monotonic()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(f"{RUNTIME}/hypr/{INSTANCE}/.socket.sock")
        connection.sendall(request.encode())
        connection.shutdown(socket.SHUT_WR)
        while connection.recv(65536):
            pass
    return time.monotonic() - started


def layers():
    """The top layer surfaces."""
    return [a for o in json.loads(hyprctl("-j", "layers")).values() for a in o["levels"]["2"]]


def dropped(agent, log, point, clear):
    """Scroll and click at a point of the window, expecting nothing."""
    agent.settle(*clear)
    before = received(log)
    agent.motion(*point)
    agent.scroll()
    agent.click()
    agent.settle(*clear)
    assert received(log) == before, (point, before, received(log), layers(), clients())


def delivered(agent, log, point):
    """Scroll and click at a point of the window, expecting both."""
    before = received(log)
    agent.motion(*point)
    agent.scroll()
    agent.click()
    until(lambda: received(log)[0] >= before[0] + 2 and received(log)[1] >= before[1] + 2
          or agent.process.poll() is not None, f"input at {point}: {before} to {received(log)}")
    alive(agent)


@check
def reaches_under_a_bar_that_fullscreen_hides(windows):
    window, log = windows.viewer()
    address = window["address"]

    def fullscreen(action):
        dispatch(f"hl.dsp.window.fullscreen({{mode = 'fullscreen', action = '{action}', window = 'address:{address}'}})")

    with omarchy_bar() as bar:
        fullscreen("set")
        until(lambda: find(address)["size"] == [1280, 720], "fullscreen")
        until(lambda: [a["alpha"] for a in layers()] == [0], f"the bar to be hidden: {layers()}")
        window = steady(address)
        focus(window)
        agent = Agent(window).ready()
        point = [bar.area["x"] + bar.area["w"] // 2, bar.area["y"] + bar.area["h"] // 2]
        delivered(agent, log, point)
    # One that appears afterwards is shown over the window, and takes its input.
    with omarchy_bar() as bar:
        until(lambda: [a["alpha"] for a in layers()] == [1], f"the new bar to be shown: {layers()}")
        focus(window)
        dropped(agent, log, [bar.area["x"] + bar.area["w"] // 2, bar.area["y"] + bar.area["h"] // 2], (600, 400))
    agent.stop()
    fullscreen("unset")


@check
def ranks_a_pinned_window_over_a_special_workspace(windows):
    under, under_log = windows.viewer("/tmp/under.log")
    pinned, pinned_log = windows.viewer("/tmp/pinned.log")
    pinned = float_at(pinned, 100, 100, 300, 250)
    dispatch(f"hl.dsp.window.pin({{window = 'address:{pinned['address']}'}})")
    until(lambda: find(pinned["address"])["pinned"], "the pin")
    dispatch(f"hl.dsp.window.move({{window = 'address:{under['address']}', workspace = 'special:s', follow = false}})")
    dispatch("hl.dsp.workspace.toggle_special('s')")
    try:
        under = steady(under["address"])
        assert under["workspace"]["name"] == "special:s", under
        focus(under)
        agent = Agent(under).ready()
        left, top = under["at"]
        covered = [200 - left, 200 - top]
        clear = (600 - left, 400 - top)
        dropped(agent, under_log, covered, clear)
        assert received(pinned_log) == (0, 0), pinned_log()[-1500:]
        delivered(agent, under_log, list(clear))
        agent.stop()
        focus(pinned)
        agent = Agent(steady(pinned["address"])).ready()
        delivered(agent, pinned_log, [100, 100])
        agent.stop()
    finally:
        dispatch("hl.dsp.workspace.toggle_special('s')")


@check
def keeps_up_with_a_trackpad(windows):
    window, log = windows.viewer()
    focus(window)
    agent = Agent(window).ready()
    agent.motion(300, 300)
    agent.settle(300, 300)
    for name, request in (("j/clients", "j/clients"), ("the input check", SCENE)):
        took = sorted(reply_time(request) * 1000 for _ in range(200))
        print(f"  Hyprland answers {name} in {took[100]:.3f} ms (median), {took[190]:.3f} ms (95th), {took[-1]:.3f} ms (most)")

    once = []
    for _ in range(10):
        before, started = received(log)[1], time.monotonic()
        agent.button(4, True)
        until(lambda: received(log)[1] > before, "one scroll")
        once.append((time.monotonic() - started) * 1000)
    print(f"  one scroll reaches the window in {sorted(once)[5]:.1f} ms (median)")

    steps, rate = 450, 150
    before, frames = received(log)[1], agent.kinds.count(FRAME)
    started = time.monotonic()
    for i in range(steps):
        agent.button(4 + (i // 20) % 2, True)
        time.sleep(max(0, started + (i + 1) / rate - time.monotonic()))
    sent = time.monotonic()
    arrived = received(log)[1] - before
    frames = agent.kinds.count(FRAME) - frames
    agent.tap(0x62)
    until(lambda: keys(log(), 1) or agent.process.poll() is not None, "the key", 10)
    key = (time.monotonic() - sent) * 1000
    until(lambda: received(log)[1] >= before + steps or agent.process.poll() is not None, "every scroll", 10)
    last = (time.monotonic() - sent) * 1000
    until(lambda: keys(log(), 0) or agent.process.poll() is not None, "the key's release")
    alive(agent)
    print(f"  {steps} scrolls in {sent - started:.2f} s: {arrived} had arrived by the end, the last {last:.0f} ms after; "
          f"a key press then took {key:.0f} ms; {frames / (sent - started):.0f} frames a second")
    assert last < 500 and key < 500 and frames / (sent - started) > 10, (last, key, frames)
    agent.stop()


@check
def releases_held_input_on_eof_and_sigterm(windows):
    window, log = windows.viewer()
    for end in ("eof", "sigterm"):
        focus(window)
        agent = Agent(window).ready()
        before = len(keys(log(), 0)), buttons(log()).count(("272", "0"))
        agent.motion(100, 100)
        agent.button(1, True)
        agent.key(0x62, True)
        try:
            until(lambda: buttons(log()).count(("272", "1")) > before[1] and len(keys(log(), 1)) > before[0], "held input")
        except AssertionError:
            running = agent.error()
            agent.stop()
            raise AssertionError((end, before, buttons(log()), keys(log(), 1), keys(log(), 0), running,
                                  agent.process.stderr.read(), cursor(), active(), find(window["address"]), layers(),
                                  [line for line in log().splitlines() if "keyboard" in line], log()[-2500:]))
        if end == "eof":
            agent.process.stdin.close()
        else:
            agent.process.send_signal(signal.SIGTERM)
        agent.process.wait(5)
        until(lambda: len(keys(log(), 0)) > before[0], f"key release after {end}", 3)
        until(lambda: buttons(log()).count(("272", "0")) > before[1], f"button release after {end}", 3)
        until(lambda: "wl_pointer] frame" in log()[log().rindex("button: 272") :], f"pointer frame after {end}", 3)


@check
def a_killed_agent_leaves_its_keys_down(windows):
    """What the README says of a killed agent, and the setting it gives."""
    window, log = windows.viewer()

    def hold_and_kill():
        focus(window)
        agent = Agent(window).ready()
        before = len(keys(log(), 1))
        agent.key(0x62, True)
        until(lambda: len(keys(log(), 1)) > before or agent.process.poll() is not None, "the held key")
        agent.process.kill()
        agent.process.wait()

    def tap():
        before = len(keys(log(), 1)), len(keys(log(), 0))
        agent = Agent(window).ready()
        agent.tap(0x62)
        until(lambda: len(keys(log(), 0)) > before[1] or agent.process.poll() is not None, "the release")
        alive(agent)
        agent.stop()
        return len(keys(log(), 1)) - before[0]

    hold_and_kill()
    assert tap() == 0, "Hyprland passed on a press of a key left down"
    assert tap() == 1, "the key stayed down"
    hyprctl("eval", "hl.config({input = {virtualkeyboard = {release_pressed_on_close = true}}})")
    try:
        released = len(keys(log(), 0))
        hold_and_kill()
        until(lambda: len(keys(log(), 0)) > released, "the release on close")
        assert tap() == 1, "the press after a killed agent was lost"
    finally:
        hyprctl("eval", "hl.config({input = {virtualkeyboard = {release_pressed_on_close = false}}})")


@check
def resizes_the_window(windows):
    window, _ = windows.terminal()
    dispatch(f"hl.dsp.window.float({{window = 'address:{window['address']}', action = 'set'}})")
    agent = Agent(window).ready()
    agent.send(RESIZE, struct.pack("<II", 500, 320))
    until(lambda: find(window["address"])["size"] == [500, 320] and agent.frame[:2] == (500, 320)
          or agent.process.poll() is not None, "the new size")
    alive(agent)
    agent.stop()


@check
def floats_a_tiled_window_to_resize_it(windows):
    windows.terminal()
    window, _ = windows.open(["foot", "sh", "-c", "sleep 60"], lambda: True)
    assert not window["floating"], window
    agent = Agent(window).ready()
    agent.send(RESIZE, struct.pack("<II", 500, 320))
    until(lambda: find(window["address"])["size"] == [500, 320] and agent.frame[:2] == (500, 320)
          or agent.process.poll() is not None, "the new size")
    alive(agent)
    assert find(window["address"])["floating"]
    agent.stop()


@check
def keeps_a_window_it_floated_on_the_monitor(windows):
    windows.terminal()
    window, _ = windows.open(["foot", "sh", "-c", "sleep 60"], lambda: True)
    assert not window["floating"], window
    agent = Agent(window).ready()
    # Floating it and then growing it about its centre puts it over an edge.
    for width, height in ((500, 320), (1100, 600), (400, 300), (1200, 650)):
        agent.send(RESIZE, struct.pack("<II", width, height))

        def on_screen():
            found = find(window["address"])
            return found["size"] == [width, height] and all(
                0 <= at and at + size <= room for at, size, room in zip(found["at"], found["size"], (1280, 720)))

        until(lambda: on_screen() or agent.process.poll() is not None, f"{width} by {height} on the monitor")
        alive(agent)
    agent.stop()


@check
def a_click_reaches_a_sized_window_under_another(windows):
    window, log = windows.viewer()
    other, _ = windows.terminal()
    under, over = Agent(window).ready(), Agent(other).ready()
    for agent, target in ((under, window), (over, other)):
        agent.send(RESIZE, struct.pack("<II", 600, 400))
        until(lambda: find(target["address"])["size"] == [600, 400] or agent.process.poll() is not None, "the size")
    for target in (window, other):
        dispatch(f"hl.dsp.window.move({{window = 'address:{target['address']}', x = 100, y = 100, relative = false}})")
    focus(other)
    under.motion(300, 200)
    under.click()
    until(lambda: ("272", "1") in buttons(log()) or under.process.poll() is not None, "the click")
    alive(under)
    # And back again.
    focus(other)
    over.motion(300, 200)
    over.click()
    until(lambda: [c["address"] for c in clients()][-1] == other["address"] or over.process.poll() is not None,
          "the other window back on top")
    alive(over)
    under.stop()
    over.stop()


@check
def a_click_brings_up_a_tiled_window_under_a_sized_one(windows):
    window, log = windows.viewer("/tmp/first.log")
    other, other_log = windows.viewer("/tmp/second.log")
    first, second = Agent(window).ready(), Agent(other).ready()
    before = steady(other["address"])
    assert not before["floating"], before
    first.send(RESIZE, struct.pack("<II", 600, 400))
    until(lambda: find(window["address"])["size"] == [600, 400] or first.process.poll() is not None, "the size")
    before = steady(other["address"])
    # Over the middle of the tiled window.
    x, y = before["at"][0] + before["size"][0] // 2 - 300, before["at"][1] + before["size"][1] // 2 - 200
    dispatch(f"hl.dsp.window.move({{window = 'address:{window['address']}', x = {x}, y = {y}, relative = false}})")
    second.ready()

    def click_and_type(agent, target, path):
        now = find(target["address"])
        agent.motion(now["size"][0] // 2, now["size"][1] // 2)
        agent.click()
        agent.key(0x61, True)
        agent.key(0x61, False)
        until(lambda: (("272", "1") in buttons(path()) and keys(path(), 0)) or agent.process.poll() is not None,
              "the click and the key")
        alive(agent)
        assert [c["address"] for c in clients()][-1] == target["address"], clients()

    focus(window)
    click_and_type(second, other, other_log)
    after = find(other["address"])
    assert after["floating"] and after["at"] == before["at"] and after["size"] == before["size"], (before, after)
    click_and_type(first, window, log)
    first.stop()
    second.stop()


@check
def a_window_can_be_put_back_in_the_tiling(windows):
    """The dispatchers that undo a bring-up which failed part way."""
    window, _ = windows.viewer("/tmp/back.log")
    target = f"window = 'address:{window['address']}'"
    state = lambda: (find(window["address"])["floating"], "wayland-bridge-floated" in find(window["address"])["tags"])
    dispatch(f"hl.dsp.window.float({{{target}, action = 'on'}})")
    dispatch(f"hl.dsp.window.tag({{{target}, tag = '+wayland-bridge-floated'}})")
    until(lambda: state() == (True, True), "floated and tagged")
    for _ in range(2):  # and doing it again changes nothing
        dispatch(f"hl.dsp.window.float({{{target}, action = 'off'}})")
        dispatch(f"hl.dsp.window.tag({{{target}, tag = '-wayland-bridge-floated'}})")
        until(lambda: state() == (False, False), "tiled and untagged")


@check
def never_raises_over_a_window_the_bridge_did_not_float(windows):
    window, log = windows.viewer("/tmp/under.log")
    other, other_log = windows.viewer("/tmp/over.log")
    agent = Agent(window).ready()
    agent.send(RESIZE, struct.pack("<II", 600, 400))
    until(lambda: find(window["address"])["size"] == [600, 400] or agent.process.poll() is not None, "the size")
    assert "wayland-bridge-floated" in find(window["address"])["tags"], find(window["address"])
    dispatch(f"hl.dsp.window.move({{window = 'address:{window['address']}', x = 100, y = 100, relative = false}})")
    float_at(other, 100, 100, 600, 400)
    focus(window)
    before = received(other_log)
    agent.motion(300, 200)
    agent.click()
    agent.key(0x61, True)
    agent.key(0x61, False)
    until(lambda: keys(log(), 0) or agent.process.poll() is not None, "the key after the click")
    alive(agent)
    order = [c["address"] for c in clients()]
    assert order.index(other["address"]) > order.index(window["address"]), order
    assert received(other_log) == before and ("272", "1") not in buttons(log()), (other_log(), log())
    agent.stop()


@check
def never_raises_over_an_untagged_window_that_overlaps_elsewhere(windows):
    window, log = windows.viewer("/tmp/under.log")
    bridge, _ = windows.viewer("/tmp/bridge.log")
    prompt, _ = windows.viewer("/tmp/prompt.log")
    under, over = Agent(window).ready(), Agent(bridge).ready()
    for agent, target, width, height in ((under, window, 600, 400), (over, bridge, 250, 300)):
        agent.send(RESIZE, struct.pack("<II", width, height))
        until(lambda: find(target["address"])["size"] == [width, height] or agent.process.poll() is not None, "the size")
    for target in (window, bridge):
        dispatch(f"hl.dsp.window.move({{window = 'address:{target['address']}', x = 100, y = 100, relative = false}})")
    # Over the right of the streamed window, away from the click.
    float_at(prompt, 500, 100, 300, 250)
    focus(window)
    under.motion(100, 100)
    under.click()
    under.key(0x61, True)
    under.key(0x61, False)
    until(lambda: keys(log(), 0) or under.process.poll() is not None, "the key after the click")
    alive(under)
    order = [c["address"] for c in clients()]
    assert order.index(prompt["address"]) > order.index(window["address"]), order
    assert ("272", "1") not in buttons(log()), log()
    under.stop()
    over.stop()


@check
def resizes_nothing_while_a_window_is_fullscreen(windows):
    window, _ = windows.terminal()
    other, _ = windows.open(["foot", "sh", "-c", "sleep 60"], lambda: True)
    target = f"window = 'address:{other['address']}'"
    dispatch(f"hl.dsp.window.fullscreen({{mode = 'fullscreen', action = 'set', {target}}})")
    until(lambda: find(other["address"])["fullscreen"] != 0, "fullscreen")
    before = find(window["address"])["size"]
    agent = Agent(window).ready()
    agent.send(RESIZE, struct.pack("<II", 500, 320))
    time.sleep(1)
    alive(agent)
    assert find(window["address"])["size"] == before and not find(window["address"])["floating"], find(window["address"])
    agent.stop()
    dispatch(f"hl.dsp.window.fullscreen({{mode = 'fullscreen', action = 'unset', {target}}})")


@check
def drops_an_unknown_keysym_and_keeps_typing(windows):
    window, log = windows.viewer()
    focus(window)
    agent = Agent(window).ready()
    agent.key(0xffe1, True)
    agent.tap(0x1000263a)  # no key has it
    agent.key(0xffe1, False)
    agent.tap(0x62)
    until(lambda: len(keys(log(), 0)) >= 2 or agent.process.poll() is not None, "the keys")
    alive(agent)
    assert {k[1] for k in keys(log(), 1)} == {"Shift_L", "b"}, keys(log(), 1)
    agent.stop()


@check
def refuses_a_window_of_another_process(windows):
    window, _ = windows.terminal()
    number = str(int(window["address"], 16) & 0xFFFFFFFF)
    args = [AGENT, "--wayland-display", "wayland-1", "--instance", INSTANCE, "--window", number]
    env = {"XDG_RUNTIME_DIR": RUNTIME}
    done = subprocess.run(args + ["--pid", str(window["pid"] + 1)], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=10)
    assert done.returncode == 1 and b"belongs to another process" in done.stderr and not done.stdout, done
    done = subprocess.run(args + ["--pid", str(window["pid"])], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=10)
    assert done.returncode == 0 and done.stdout, done


@check
def follows_the_title_and_reports_closing(windows):
    if os.path.exists("/tmp/rename"):
        os.remove("/tmp/rename")
    window, process = windows.terminal(
        "until [ -e /tmp/rename ]; do sleep 0.1; done; printf '\\033]2;renamed, title\\007'; sleep 60")
    agent = Agent(window).ready()
    open("/tmp/rename", "w").close()
    until(lambda: "renamed, title" in agent.titles, "the new title", 8)
    process.terminate()
    assert agent.process.wait(5) == 0, agent.error()
    agent._thread.join(2)
    assert agent.kinds[-1] == DESTROY, agent.kinds[-3:]


@check
def keeps_streaming_a_window_that_is_not_shown(windows):
    window, _ = windows.terminal()
    agent = Agent(window).ready()
    dispatch(f"hl.dsp.window.move({{window = 'address:{window['address']}', workspace = 3, follow = false}})")
    until(lambda: find(window["address"])["workspace"]["name"] == "3", "the move")
    sent = len(agent.kinds)
    until(lambda: PAUSE in agent.kinds[sent:] or agent.kinds[sent:].count(FRAME) >= 3, "frames or a pause")
    alive(agent)
    print("  on a hidden workspace:", "paused" if PAUSE in agent.kinds else "still capturing")
    agent.stop()


@check
def maps_frame_pixels_on_a_scaled_monitor(windows):
    window, log = windows.viewer()
    try:
        for scale in (2.0, 1.666667):
            set_monitor(scale)
            window = steady(window["address"])
            focus(window)
            agent = Agent(window).ready()
            width, height = agent.frame[:2]
            size = window["size"]
            assert all(abs(f - s * scale) <= 1 for f, s in zip((width, height), size)), (scale, width, height, size)
            x, y = width - 2, height - 2
            agent.motion(x, y)
            agent.click()
            want = [x * size[0] // width, y * size[1] // height]
            # A fractional scale can leave the window part of a pixel off.
            slack = 0 if scale == int(scale) else 1
            until(lambda: positions(log()) and all(abs(int(v) - w) <= slack for v, w in zip(positions(log())[-1], want))
                  or agent.process.poll() is not None, f"the pointer at {want} at scale {scale}")
            alive(agent)
            agent.stop()
    finally:
        set_monitor(1)


def main():
    faulthandler.dump_traceback_later(600, exit=True)
    failures = 0
    print(hyprctl("version").splitlines()[0])
    for function in CHECKS:
        try:
            with Windows() as windows:
                function(windows)
            print("ok  ", function.__name__, flush=True)
        except Exception:
            failures += 1
            print("FAIL", function.__name__)
            # Where it failed comes first and the message, which can be long, last.
            text = traceback.format_exc().strip().replace("\n", "\n  ")
            print("  " + (text if len(text) < 3000 else text[:1500] + "\n  ...\n  " + text[-1500:]), flush=True)
    print(f"{len(CHECKS) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()

"""A Wayland compositor and Hyprland IPC fixture for the agent, standard library only.

The compositor speaks the wire protocol directly, so it records exactly what the
agent sends, including passed file descriptors.
"""

import array
import json
import os
import re
import queue
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time

ADDRESS = "0x12345678"
MAGIC = b"SEAM"
(HELLO, WINDOW, DESTROY, FRAME, INPUT, PAUSE, RESUME, ERROR, RESIZE, CLIPBOARD) = range(1, 11)
CAPTURE, CAN_INPUT, CAN_RESIZE, CAN_CLIPBOARD = 1, 2, 4, 8
EXT_CLIPBOARD = "ext_data_control_manager_v1"
WLR_CLIPBOARD = "zwlr_data_control_manager_v1"
SERVER_IDS = 0xFF000000

GLOBALS = [
    ("wl_shm", 1),
    ("wl_seat", 1),
    ("hyprland_toplevel_export_manager_v1", 2),
    ("zwp_virtual_keyboard_manager_v1", 1),
    ("zwlr_virtual_pointer_manager_v1", 2),
    ("ext_idle_notifier_v1", 2),
]

# Request names and argument types: u=uint, i=int, f=fixed, s=string, h=fd.
REQUESTS = {
    "wl_display": [("sync", "u"), ("get_registry", "u")],
    "wl_registry": [("bind", "usuu")],
    "wl_shm": [("create_pool", "uhi")],
    "wl_shm_pool": [("create_buffer", "uiiiiu"), ("destroy", ""), ("resize", "i")],
    "wl_buffer": [("destroy", "")],
    "wl_seat": [],
    "ext_idle_notifier_v1": [
        ("destroy", ""), ("get_idle_notification", "uuu"), ("get_input_idle_notification", "uuu"),
    ],
    "ext_idle_notification_v1": [("destroy", "")],
    "hyprland_toplevel_export_manager_v1": [("capture_toplevel", "uiu"), ("destroy", "")],
    "hyprland_toplevel_export_frame_v1": [("copy", "ui"), ("destroy", "")],
    "zwp_virtual_keyboard_manager_v1": [("create_virtual_keyboard", "uu")],
    "zwp_virtual_keyboard_v1": [("keymap", "uhu"), ("key", "uuu"), ("modifiers", "uuuu"), ("destroy", "")],
    "zwlr_virtual_pointer_manager_v1": [("create_virtual_pointer", "uu"), ("destroy", "")],
    "zwlr_virtual_pointer_v1": [
        ("motion", "uff"), ("motion_absolute", "uuuuu"), ("button", "uuu"), ("axis", "uuf"), ("frame", ""),
        ("axis_source", "u"), ("axis_stop", "uu"), ("axis_discrete", "uufi"), ("destroy", ""),
    ],
}

# The two data-control protocols differ only in their names.
for prefix in ("ext", "zwlr"):
    REQUESTS.update({
        f"{prefix}_data_control_manager_v1": [("create_data_source", "u"), ("get_data_device", "uu"), ("destroy", "")],
        f"{prefix}_data_control_device_v1": [("set_selection", "u"), ("destroy", ""), ("set_primary_selection", "u")],
        f"{prefix}_data_control_source_v1": [("offer", "s"), ("destroy", "")],
        f"{prefix}_data_control_offer_v1": [("receive", "sh"), ("destroy", "")],
    })


def pattern(width, height, stride):
    """XRGB8888 rows with r=x, g=y, b=0x80, a zero unused byte and 0xaa padding."""
    out = bytearray(b"\xaa" * (stride * height))
    for y in range(height):
        row = bytearray()
        for x in range(width):
            row += bytes((0x80, y % 256, x % 256, 0))
        out[y * stride : y * stride + width * 4] = row
    return bytes(out)


def expected_rgba(width, height, y_invert=False):
    out = bytearray()
    for y in range(height):
        source = height - 1 - y if y_invert else y
        for x in range(width):
            out += bytes((x % 256, source % 256, 0x80, 255))
    return bytes(out)


class Compositor:
    def __init__(self, path, width=96, height=64, beside=None):
        """`beside` is a compositor this one shares a seat with, so that a second
        agent can be run: each hears of what the other's does."""
        self.width, self.height, self.stride_padding = width, height, 0
        self.format = 1  # XRGB8888
        self.y_invert = False
        self.fail_capture = False
        self.fail_copy = 0  # captures to refuse once the buffer is made
        self.relayout = None  # width, height and stride announced once more, after the buffer
        self.fail_next = 0  # refuse this many captures, then serve again
        self.stall = False  # stop reading, as a hung compositor does
        self.hold_sync = False  # leave wl_display.sync unanswered
        self.held_syncs = []
        self.auto = True  # serve every capture at once; otherwise one per allow()
        self.globals = list(GLOBALS)
        self.log = []  # (interface, request, args)
        self.keymaps = []
        self.errors = []
        self.device = None  # the agent's data-control device
        self.sources = {}  # source -> offered MIME types
        self.selection = None  # the agent's source, while it is the clipboard
        self.offers = {}  # offer -> what to do with a descriptor asked for
        self.hold_echo = False  # keep back the announcement of the agent's own selection
        self._echo = None
        self._next_offer = SERVER_IDS
        self._app = None  # MIME types and writer of the app's copy
        self.idle = None  # the agent's notification of input to the seat
        self._credits = 0
        self._waiting = []
        self._lock = beside._lock if beside else threading.RLock()
        self.seat = beside.seat if beside else []
        self._out = bytearray()
        self.seat.append(self)
        self._stop = False
        self._client = None
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(path)
        self._server.listen(1)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def allow(self, count=1):
        with self._lock:
            self._credits += count

    def drained(self):
        """Whether everything the agent has written has been handled."""
        with self._lock:
            return not (self._client and select.select([self._client], [], [], 0)[0])

    def requests(self, interface=None, name=None):
        with self._lock:
            return [
                entry for entry in self.log
                if (interface is None or entry[0] == interface) and (name is None or entry[1] == name)
            ]

    def keys(self):
        """(keycode, state) of every virtual keyboard key request."""
        return [(a[1], a[2]) for _, _, a in self.requests("zwp_virtual_keyboard_v1", "key")]

    def modifiers(self):
        return [tuple(a) for _, _, a in self.requests("zwp_virtual_keyboard_v1", "modifiers")]

    def buttons(self):
        return [(a[1], a[2]) for _, _, a in self.requests("zwlr_virtual_pointer_v1", "button")]

    def protocol_error(self, code=3, message="fixture failure"):
        with self._lock:
            text = message.encode() + b"\0"
            body = struct.pack("<III", 1, code, len(text)) + text + b"\0" * (-len(text) % 4)
            self._send(1, 0, body)

    def answer_syncs(self):
        with self._lock:
            self.hold_sync = False
            for callback in self.held_syncs:
                self._send(callback, 0, struct.pack("<I", 0))
                self._delete(callback)
            self.held_syncs.clear()
            self._flush()

    def copy(self, data, mimes=("text/plain;charset=utf-8",), primary=False):
        """An app copies. `data` is bytes, or a function given the MIME type and
        the descriptor, which it must close."""
        def write(mime, fd):
            def run():
                try:
                    with os.fdopen(fd, "wb") as pipe:
                        pipe.write(data)
                except OSError:
                    pass
            threading.Thread(target=run, daemon=True).start()
        with self._lock:
            if not primary:
                self._cancel()
                self._app = (mimes, data if callable(data) else write)
            if self.device:
                self._announce(mimes, data if callable(data) else write, 3 if primary else 1)
                self._flush()

    def echo(self):
        """Announce what `hold_echo` kept back."""
        with self._lock:
            self.hold_echo = False
            if self._echo:
                self._announce(*self._echo, 1)
                self._echo = None
                self._flush()

    def paste(self, mime="text/plain;charset=utf-8"):
        """An app pastes the agent's selection: the end it would read."""
        with self._lock:
            assert self.selection and mime in self.sources[self.selection], "nothing of the agent's to paste"
            reading, writing = os.pipe()
            text = mime.encode() + b"\0"
            body = struct.pack("<I", len(text)) + text + b"\0" * (-len(text) % 4)
            self._flush()
            message = struct.pack("<II", self.selection, (len(body) + 8) << 16) + body
            socket.send_fds(self._client, [message], [writing])
            os.close(writing)
            return reading

    def _announce(self, mimes, write, event):
        offer, self._next_offer = self._next_offer, self._next_offer + 1
        interface = self.objects[self.device].replace("device", "offer")
        self.objects[offer] = interface
        self.offers[offer] = write
        self._send(self.device, 0, struct.pack("<I", offer))
        for mime in mimes:
            text = mime.encode() + b"\0"
            self._send(offer, 0, struct.pack("<I", len(text)) + text + b"\0" * (-len(text) % 4))
        self._send(self.device, event, struct.pack("<I", offer))

    def _cancel(self):
        if self.selection:
            self._send(self.selection, 1)
            self.selection = None

    def disconnect(self):
        with self._lock:
            if self._client:
                self._client.shutdown(socket.SHUT_RDWR)

    def close(self):
        self._stop = True
        self._thread.join(2)
        self._server.close()

    def _send(self, obj, opcode, body=b""):
        self._out += struct.pack("<II", obj, ((len(body) + 8) << 16) | opcode) + body

    def _flush(self):
        if self._out and self._client:
            try:
                self._client.sendall(bytes(self._out))
            except OSError:
                pass
            self._out.clear()

    def _delete(self, obj):
        self.objects.pop(obj, None)
        self._send(1, 1, struct.pack("<I", obj))

    def _run(self):
        buffer, fds = bytearray(), []
        while not self._stop:
            if self.stall and self._client:
                time.sleep(0.005)
                continue
            sockets = [self._client or self._server]
            ready, _, _ = select.select(sockets, [], [], 0.002)
            with self._lock:
                if ready and self._client is None:
                    self._client, _ = self._server.accept()
                    self.objects = {1: "wl_display"}
                    self.pools, self.buffers, self.frames = {}, {}, {}
                elif ready:
                    try:
                        data, received, _, _ = socket.recv_fds(self._client, 65536, 8)
                    except OSError:
                        data, received = b"", []
                    if not data:
                        self._client.close()
                        self._client = None
                        self._waiting.clear()
                        self._out.clear()
                        buffer.clear()
                        fds.clear()
                        continue
                    buffer += data
                    fds += received
                    while len(buffer) >= 8:
                        obj, word = struct.unpack_from("<II", buffer)
                        size = word >> 16
                        if size < 8 or len(buffer) < size:
                            break
                        body = bytes(buffer[8:size])
                        del buffer[:size]
                        try:
                            self._request(obj, word & 0xFFFF, body, fds)
                        except Exception as error:  # surfaced by the test
                            self.errors.append(f"object {obj} opcode {word & 0xFFFF}: {error!r}")
                self._serve()
                self._flush()

    def _request(self, obj, opcode, body, fds):
        interface = self.objects[obj]
        name, signature = REQUESTS[interface][opcode]
        args, at = [], 0
        for kind in signature:
            if kind == "h":
                args.append(fds.pop(0))
                continue
            (value,) = struct.unpack_from("<i" if kind in "if" else "<I", body, at)
            at += 4
            if kind == "s":
                args.append(body[at : at + value - 1].decode())
                at += (value + 3) & ~3
            elif kind == "f":
                args.append(value / 256)
            else:
                args.append(value)
        assert at == len(body), f"{name} has {len(body) - at} unread bytes"
        self.log.append((interface, name, [None if k == "h" else a for k, a in zip(signature, args)]))

        if interface in ("zwp_virtual_keyboard_v1", "zwlr_virtual_pointer_v1") and name in ("key", "modifiers", "button", "axis", "motion_absolute"):
            self._stir()
        if name == "sync" and self.hold_sync:
            self.objects[args[0]] = "wl_callback"
            self.held_syncs.append(args[0])
        elif name == "sync":
            self.objects[args[0]] = "wl_callback"
            self._send(args[0], 0, struct.pack("<I", 0))
            self._delete(args[0])
        elif name == "get_registry":
            self.objects[args[0]] = "wl_registry"
            for number, (advertised, version) in enumerate(self.globals, 1):
                text = advertised.encode() + b"\0"
                body = struct.pack("<II", number, len(text)) + text + b"\0" * (-len(text) % 4)
                self._send(args[0], 0, body + struct.pack("<I", version))
        elif name == "bind":
            number, bound, version, new = args
            advertised, maximum = self.globals[number - 1]
            assert bound == advertised and 1 <= version <= maximum, args
            self._new(new, bound)
        elif name == "create_pool":
            new, fd, size = args
            assert size > 0 and os.fstat(fd).st_size >= size, "pool larger than its file"
            self._new(new, "wl_shm_pool")
            self.pools[new] = (fd, size)
        elif name == "create_buffer":
            new, offset, width, height, stride, format = args
            fd, size = self.pools[obj]
            assert offset + stride * height <= size, "buffer outside its pool"
            self._new(new, "wl_buffer")
            self.buffers[new] = (os.dup(fd), offset, width, height, stride, format)
        elif name == "get_input_idle_notification":
            assert self.objects[args[2]] == "wl_seat"
            self._new(args[0], "ext_idle_notification_v1")
            self.idle = args[0]
            self._send(self.idle, 0)
        elif name == "create_virtual_keyboard":
            assert self.objects[args[0]] == "wl_seat"
            self._new(args[1], "zwp_virtual_keyboard_v1")
        elif name == "create_virtual_pointer":
            self._new(args[1], "zwlr_virtual_pointer_v1")
        elif name == "keymap":
            format, fd, size = args
            assert format == 1
            self.keymaps.append(os.pread(fd, size, 0))
            os.close(fd)
        elif name == "create_data_source":
            self._new(args[0], interface.replace("manager", "source"))
            self.sources[args[0]] = []
        elif name == "get_data_device":
            assert self.objects[args[1]] == "wl_seat"
            self._new(args[0], interface.replace("manager", "device"))
            self.device = args[0]
            if self._app:
                self._announce(*self._app, 1)
            else:
                self._send(self.device, 1, struct.pack("<I", 0))
        elif name == "offer":
            self.sources[obj].append(args[0])
        elif name == "set_selection":
            self._cancel()
            self._app = None
            self.selection = args[0]
            source = (tuple(self.sources[args[0]]), lambda mime, fd: os.close(fd))
            if self.hold_echo:
                self._echo = source
            else:
                self._announce(*source, 1)
        elif name == "receive":
            mime, fd = args
            self.offers[obj](mime, fd)
        elif name == "capture_toplevel":
            new, _, handle = args
            self._new(new, "hyprland_toplevel_export_frame_v1")
            self._waiting.append(new)
        elif name == "copy" and self.relayout:
            fd, offset, width, height, stride, _ = self.buffers[args[0]]
            os.pwrite(fd, pattern(width, height, stride), offset)
            self._send(obj, 0, struct.pack("<IIII", self.format, *self.relayout))
            self._send(obj, 2, struct.pack("<I", 0))
            self._send(obj, 3, struct.pack("<III", 0, 0, 0))
        elif name == "copy" and self.fail_copy:
            self.fail_copy -= 1
            self._send(obj, 4)
        elif name == "copy":
            fd, offset, width, height, stride, _ = self.buffers[args[0]]
            os.pwrite(fd, pattern(width, height, stride), offset)
            self._send(obj, 2, struct.pack("<I", 1 if self.y_invert else 0))
            self._send(obj, 3, struct.pack("<III", 0, 0, 0))
        elif name == "destroy":
            if interface == "wl_shm_pool":
                os.close(self.pools.pop(obj)[0])
            if interface == "wl_buffer":
                os.close(self.buffers.pop(obj)[0])
            if obj >= SERVER_IDS:
                del self.objects[obj], self.offers[obj]
                return
            self._delete(obj)

    def _stir(self):
        """The seat is used, and is idle again at once."""
        for each in self.seat:
            if each.idle:
                each._send(each.idle, 1)
                each._send(each.idle, 0)
                if each is not self:
                    each._flush()

    def touch(self):
        """Somebody at the desktop uses the keyboard or the pointer."""
        with self._lock:
            self._stir()
            self._flush()

    def _new(self, obj, interface):
        assert obj not in self.objects, f"object {obj} is still alive"
        self.objects[obj] = interface

    def alive(self, interface):
        with self._lock:
            return sum(1 for kind in self.objects.values() if kind == interface)

    def _serve(self):
        while self._waiting and (self.auto or self._credits or self.fail_capture or self.fail_next):
            frame = self._waiting.pop(0)
            if frame not in self.objects:
                continue
            fail = self.fail_capture or self.fail_next > 0
            if self.fail_next:
                self.fail_next -= 1
            elif not self.auto and not fail:
                self._credits -= 1
            if fail:
                self._send(frame, 4)
                continue
            stride = self.width * 4 + self.stride_padding
            self._send(frame, 0, struct.pack("<IIII", self.format, self.width, self.height, stride))
            self._send(frame, 6)


class Hyprland:
    def __init__(self, runtime, instance="test"):
        base = os.path.join(runtime, "hypr", instance)
        os.makedirs(base)
        self.clients = [client()]
        self.active = None
        self.log = []  # every request, in order
        self.dispatch_reply = "ok"
        self.lua = False  # answer `dispatch` as Hyprland 0.55 and later do
        self.scale = 1.0
        self.replies = {}  # request -> raw reply
        self.focus_moves = True  # whether a focus dispatch takes effect
        self.resizes = True  # whether a resize dispatch takes effect
        self.refused = ()  # dispatch prefixes answered with an error
        self.pointer = (0, 0)  # the cursor, moved by movecursor
        self.options = {"input:follow_mouse": 1, "general:resize_on_border": 0}
        self.lock = None  # where a pointer lock keeps the cursor
        self.delay = 0  # seconds taken to answer each request
        self.after = {}  # request prefix -> function to run once, after answering it
        self._lock = threading.Lock()
        self._listeners = []
        self._servers = []
        for name, handler in ((".socket.sock", self._serve), (".socket2.sock", self._listen)):
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(os.path.join(base, name))
            server.listen(16)
            self._servers.append(server)
            threading.Thread(target=handler, args=(server,), daemon=True).start()

    def dispatches(self):
        with self._lock:
            return [r[len("dispatch ") :] for r in self.log if r.startswith("dispatch ")]

    def emit(self, line):
        deadline = time.monotonic() + 2
        while not self._listeners and time.monotonic() < deadline:
            time.sleep(0.005)
        for stream in self._listeners:
            stream.sendall(line if isinstance(line, bytes) else (line + "\n").encode())

    def close(self):
        for item in self._servers + self._listeners:
            item.close()

    def _listen(self, server):
        while True:
            try:
                stream, _ = server.accept()
            except OSError:
                return
            stream.settimeout(10)  # an agent that stops reading must not hang a test
            self._listeners.append(stream)

    def _serve(self, server):
        while True:
            try:
                stream, _ = server.accept()
            except OSError:
                return
            with stream:
                request = b""
                while chunk := stream.recv(4096):
                    request += chunk
                text = request.decode()
                time.sleep(self.delay)
                try:
                    stream.sendall(self._reply(text))
                except OSError:
                    pass
                for prefix in [p for p in self.after if p in text]:
                    self.after.pop(prefix)()

    def _reply(self, request):
        with self._lock:
            self.log.append(request)
            if request.startswith("[[BATCH]]"):
                return b"\n\n\n".join(self._answer(part) for part in request[len("[[BATCH]]") :].split(";"))
            return self._answer(request)

    def _answer(self, request):
        if request in self.replies:
            return self.replies[request]
        if request == "j/clients":
            return json.dumps(self.clients, ensure_ascii=False).encode()
        if request == "j/monitors":
            return json.dumps([{"id": 0, "scale": self.scale}]).encode()
        if request == "j/activewindow":
            return json.dumps({"address": self.active} if self.active else {}).encode()
        if request == "j/layers":
            return b"{}"
        if request == "j/cursorpos":
            x, y = self.lock or self.pointer
            return json.dumps({"x": x, "y": y}, indent=4).encode()
        if request.startswith("j/getoption "):
            name = request.split(" ", 1)[1]
            if name not in self.options:
                return b"no such option"
            return json.dumps({"option": name, "int": self.options[name], "set": False}).encode()
        if not request.startswith("dispatch "):
            return f"unknown request: {request}\n".encode()
        command = request[len("dispatch ") :]
        if self.lua:
            if not command.startswith("hl."):
                return b'error: [string "return hl.dispatch(...)"]:1: \')\' expected\n'
            command = from_lua(command)
        if command.startswith(tuple(self.refused)):
            return b"refused\n"
        if self.dispatch_reply == "ok":
            if command.startswith("movecursor "):  # a locked cursor is put back: see cursorpos
                self.pointer = tuple(int(v) for v in command.split()[1:])
            if command.startswith("focuswindow address:"):
                if self.focus_moves:
                    self.active = command.split(":", 1)[1]
            elif command.startswith("alterzorder top,address:"):
                target = command.split(":", 1)[1]
                self.clients.sort(key=lambda c: c["address"] == target)  # later floating windows are on top
            elif command.startswith("tagwindow +"):
                tag, target = command[len("tagwindow +"):].split(" address:")
                for c in self.clients:
                    if c["address"] == target:
                        c.setdefault("tags", []).append(tag)
            elif command.startswith("tagwindow -"):
                tag, target = command[len("tagwindow -"):].split(" address:")
                for c in self.clients:
                    if c["address"] == target and tag in c.get("tags", []):
                        c["tags"].remove(tag)
            elif command.startswith("settiled address:"):
                target = command.split(":", 1)[1]
                for c in self.clients:
                    c["floating"] = c["floating"] and c["address"] != target
            elif command.startswith("setfloating address:") and self.resizes:
                target = command.split(":", 1)[1]
                for c in self.clients:
                    c["floating"] = c["floating"] or c["address"] == target
            elif command.startswith("movewindowpixel exact "):
                x, y = command.split(" ")[2], command.split(" ")[3].split(",")[0]
                for c in self.clients:
                    if c["address"] == command.split(":", 1)[1]:
                        c["at"] = [int(x), int(y)]
            elif command.startswith("resizewindowpixel exact ") and self.resizes:
                width, height = command.split(" ")[2], command.split(" ")[3].split(",")[0]
                for c in self.clients:
                    if c["address"] == command.split(":", 1)[1]:
                        c["size"] = [int(width), int(height)]
        return (self.dispatch_reply + "\n").encode()


def from_lua(command):
    """The plain form of a Lua dispatcher, or the command itself if unknown."""
    for pattern_, plain in (
        (r"hl\.dsp\.focus\(\{window = 'address:(\w+)'\}\)", r"focuswindow address:\1"),
        (r"hl\.dsp\.cursor\.move\(\{x = (-?\d+), y = (-?\d+)\}\)", r"movecursor \1 \2"),
        (r"hl\.dsp\.window\.resize\(\{x = (\d+), y = (\d+), relative = false, window = 'address:(\w+)'\}\)",
         r"resizewindowpixel exact \1 \2,address:\3"),
        (r"hl\.dsp\.window\.move\(\{x = (-?\d+), y = (-?\d+), relative = false, window = 'address:(\w+)'\}\)",
         r"movewindowpixel exact \1 \2,address:\3"),
        (r"hl\.dsp\.window\.alter_zorder\(\{window = 'address:(\w+)', mode = 'top'\}\)", r"alterzorder top,address:\1"),
        (r"hl\.dsp\.window\.tag\(\{window = 'address:(\w+)', tag = '\+([\w-]+)'\}\)", r"tagwindow +\2 address:\1"),
        (r"hl\.dsp\.window\.tag\(\{window = 'address:(\w+)', tag = '-([\w-]+)'\}\)", r"tagwindow -\2 address:\1"),
        (r"hl\.dsp\.window\.float\(\{window = 'address:(\w+)', action = 'off'\}\)", r"settiled address:\1"),
        (r"hl\.dsp\.window\.float\(\{window = 'address:(\w+)', action = 'on'\}\)", r"setfloating address:\1"),
    ):
        if match := re.fullmatch(pattern_, command):
            return match.expand(plain)
    return command


def client(**changes):
    value = {
        "address": ADDRESS, "mapped": True, "hidden": False, "at": [100, 200], "size": [96, 64],
        "title": "Fixture Window", "class": "fixture", "monitor": 0,
        "floating": False, "workspace": {"id": 1, "name": "1"}, "pid": 4242,
    }
    value.update(changes)
    return value


def packet(kind, generation, window, payload=b""):
    return MAGIC + struct.pack("<HHIIQQ", 1, kind, len(payload), 0, generation, window) + payload


def packets(data):
    """Split bytes into (kind, generation, window, payload); the bytes must be whole."""
    out, at = [], 0
    while at < len(data):
        magic, version, kind, size, reserved, generation, window = struct.unpack_from("<4sHHIIQQ", data, at)
        assert magic == MAGIC and version == 1 and reserved == 0, data[at : at + 32]
        payload = data[at + 32 : at + 32 + size]
        assert len(payload) == size, "truncated packet"
        out.append((kind, generation, window, payload))
        at += 32 + size
    return out


def until(check, what="condition", timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.003)
    raise AssertionError(f"timed out waiting for {what}")


class Fixture:
    """One runtime directory with both mocks and the agent processes using them."""

    def __init__(self, agent, width=96, height=64):
        self.agent = agent
        self.runtime = tempfile.mkdtemp(prefix="wb-", dir="/tmp")
        self.hypr = Hyprland(self.runtime)
        self.wayland = Compositor(os.path.join(self.runtime, "wayland-test"), width, height)
        self.processes = []
        self.consumer = None  # what the agents started next are told of theirs

    def __enter__(self):
        return self

    def __exit__(self, kind, value, trace):
        for process in self.processes:
            process.stop()
        self.wayland.close()
        self.hypr.close()
        shutil.rmtree(self.runtime, ignore_errors=True)
        if kind is None:
            assert not self.wayland.errors, self.wayland.errors

    def run(self, *args, env=None, timeout=10):
        """Run to completion; returns (status, stdout, stderr)."""
        environment = {"XDG_RUNTIME_DIR": self.runtime} if env is None else env
        done = subprocess.run(
            [self.agent, *args], env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout
        )
        return done.returncode, done.stdout, done.stderr.decode(errors="replace")

    def catalogue(self):
        status, out, err = self.run("--wayland-display", "wayland-test", "--instance", "test")
        assert status == 0, (status, err)
        return packets(out)

    def stream(self, allow_input=False, window=ADDRESS, display="wayland-test", handshake=True, read=True,
               ignoring=None, errors=subprocess.PIPE, pid=None):
        args = ["--wayland-display", display, "--instance", "test", "--window", window]
        if allow_input:
            args.append("--allow-input")
        if pid is not None:
            args += ["--pid", str(pid)]
        stream = Stream(self, args, read, ignoring, errors)
        self.processes.append(stream)
        if read:
            stream.hello()
            if handshake:
                stream.handshake(CAPTURE | (CAN_INPUT | CAN_RESIZE if allow_input else 0))
        return stream


class Stream:
    def __init__(self, fixture, args, read, ignoring=None, errors=subprocess.PIPE):
        command = [fixture.agent, *args]
        if ignoring is not None:
            # The shell ignores the signal for the agent. A preexec_fn would run
            # in a fork of this threaded process, which can deadlock.
            command = ["/bin/sh", "-c", f'trap "" {int(ignoring)}; exec "$@"', "sh", *command]
        self.process = subprocess.Popen(
            # The first directory is where a test puts a stand-in for a program.
            command, env={"XDG_RUNTIME_DIR": fixture.runtime, "PATH": f"{fixture.runtime}/bin:/usr/bin:/bin",
                          **({"WAYLAND_BRIDGE_CONSUMER": fixture.consumer} if fixture.consumer else {})},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
        )
        self.raw = bytearray()
        self.events = queue.Queue()
        self.seen = []
        self.generation = None
        self._reader = None
        if read:
            self.start_reading()

    def start_reading(self):
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        pending = bytearray()
        while chunk := self.process.stdout.read1(65536):
            self.raw += chunk
            pending += chunk
            while len(pending) >= 32:
                size = struct.unpack_from("<I", pending, 8)[0]
                if len(pending) < 32 + size:
                    break
                self.events.put(packets(bytes(pending[: 32 + size]))[0])
                del pending[: 32 + size]
        self.events.put(None)

    def next(self, timeout=5):
        event = self.events.get(timeout=timeout)
        if event is not None:
            self.seen.append(event)
        return event

    def expect(self, kind, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            event = self.next(max(0.01, deadline - time.monotonic()))
            assert event is not None, f"stream ended before message {kind}: {self.stderr_now()}"
            if event[0] == kind:
                return event

    def hello(self):
        kind, self.generation, window, payload = self.expect(HELLO)
        assert window == 0 and self.generation
        self.capabilities = struct.unpack("<I", payload)[0]

    def handshake(self, capabilities):
        self.send(HELLO, struct.pack("<I", capabilities), window=0)

    def write(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def send(self, kind, payload=b"", window=1, generation=None):
        self.write(packet(kind, self.generation if generation is None else generation, window, payload))

    def motion(self, x, y):
        self.send(INPUT, struct.pack("<BII", 0, x, y))

    def button(self, button, pressed):
        self.send(INPUT, struct.pack("<BBB", 1, button, pressed))

    def key(self, keysym, pressed):
        self.send(INPUT, struct.pack("<BBI", 2, pressed, keysym))

    def release_all(self):
        self.send(INPUT, struct.pack("<B", 3))

    def pause(self):
        self.send(PAUSE)

    def resume(self):
        self.send(RESUME)

    def resize(self, width, height):
        self.send(RESIZE, struct.pack("<II", width, height))

    def eof(self):
        self.process.stdin.close()

    def stderr_now(self):
        if self.process.poll() is None:
            return "(still running)"
        return self.process.stderr.read().decode(errors="replace")

    def wait(self, timeout=5):
        """(status, stderr). Fails if the agent does not exit."""
        status = self.process.wait(timeout)
        if self._reader:
            self._reader.join(timeout)
        return status, self.process.stderr.read().decode(errors="replace")

    def signal(self, number=signal.SIGTERM):
        self.process.send_signal(number)

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        if self._reader:
            self._reader.join(2)
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass

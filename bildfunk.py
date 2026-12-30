"""BildFunk – Windows-Bildschirm auf iPad/Tablet/Handy, mit Touch und Stift.

Start: Doppelklick auf start.bat
"""
import asyncio
import base64
import ctypes
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from ctypes import c_int32, c_uint16, c_uint32, c_uint64, c_void_p
from pathlib import Path
from urllib.parse import quote, urlparse

import mss
import numpy as np
import paho.mqtt.client as mqtt
from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                    RTCSessionDescription, VideoStreamTrack)
from aiortc.codecs import h264, vpx
from av import VideoFrame
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image, ImageDraw

# >>> HIER die Adresse deiner Webseite eintragen <<<
# z. B. "https://DEINNAME.github.io/bildfunk/"
# Leer lassen ("") = Adresse wie bisher im Fenster eingeben.
WEBSITE_URL = ""

WIN = sys.platform == "win32"
CONFIG = Path(__file__).with_name("bildfunk_einstellungen.json")
BROKER = os.environ.get("BILDFUNK_BROKER", "wss://broker.emqx.io:8084/mqtt")
QUALITY = {  # Name: (maximale Breite, Bitrate)
    "Flüssig": (1280, 4_000_000),
    "Scharf": (1920, 8_000_000),
    "Maximal": (3840, 14_000_000),
}

if WIN:
    try:  # echte Pixel statt skalierter Koordinaten
        ctypes.windll.user32.SetProcessDpiAwarenessContext(c_void_p(-4))
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
else:
    user32 = None


# ---------------------------------------------------------------- Einstellungen
def load_config():
    cfg = {"url": "", "monitor": 1, "quality": "Scharf"}
    try:
        cfg.update(json.loads(CONFIG.read_text("utf-8")))
    except (OSError, ValueError):
        pass
    if "room" not in cfg or "key" not in cfg:
        new_code(cfg)
    if WEBSITE_URL:  # die Konstante im Code hat Vorrang
        cfg["url"] = WEBSITE_URL.strip()
    return cfg


def save_config(cfg):
    CONFIG.write_text(json.dumps(cfg, indent=2), "utf-8")


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_code(cfg):
    cfg["room"] = b64(secrets.token_bytes(12))
    cfg["key"] = b64(secrets.token_bytes(32))
    save_config(cfg)


def pairing_link(cfg):
    base = cfg["url"].split("#")[0].strip()
    link = f"{base}#r={cfg['room']}&k={cfg['key']}"
    if "BILDFUNK_BROKER" in os.environ:
        link += "&b=" + quote(BROKER, safe="")
    return link


# ---------------------------------------------------------------- Bildschirme
def list_monitors():
    with mss.mss() as sct:
        monitors = [dict(m) for m in sct.monitors[1:]]
    # Hauptbildschirm zuerst
    return sorted(monitors, key=lambda m: ((m["left"], m["top"]) != (0, 0), m["left"]))


def bounding_box(monitors):
    left = min(m["left"] for m in monitors)
    top = min(m["top"] for m in monitors)
    return {"left": left, "top": top,
            "width": max(m["left"] + m["width"] for m in monitors) - left,
            "height": max(m["top"] + m["height"] for m in monitors) - top}


def set_topology(mode):
    """Wie Win+P: intern / duplizieren / erweitern."""
    flags = {"internal": 1, "clone": 2, "extend": 4}
    if not WIN or mode not in flags:
        return False
    return user32.SetDisplayConfig(0, None, 0, None, flags[mode] | 0x80) == 0


# ---------------------------------------------------------------- Windows-Eingabe
class POINT(ctypes.Structure):
    _fields_ = [("x", c_int32), ("y", c_int32)]


class RECT(ctypes.Structure):
    _fields_ = [("l", c_int32), ("t", c_int32), ("r", c_int32), ("b", c_int32)]


class POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", c_uint32), ("pointerId", c_uint32), ("frameId", c_uint32),
        ("pointerFlags", c_uint32), ("sourceDevice", c_void_p), ("hwndTarget", c_void_p),
        ("ptPixelLocation", POINT), ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT), ("ptHimetricLocationRaw", POINT),
        ("dwTime", c_uint32), ("historyCount", c_uint32), ("InputData", c_int32),
        ("dwKeyStates", c_uint32), ("PerformanceCount", c_uint64),
        ("ButtonChangeType", c_int32)]


class TOUCH_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", c_uint32),
                ("touchMask", c_uint32), ("rcContact", RECT), ("rcContactRaw", RECT),
                ("orientation", c_uint32), ("pressure", c_uint32)]


class PEN_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("penFlags", c_uint32),
                ("penMask", c_uint32), ("pressure", c_uint32), ("rotation", c_uint32),
                ("tiltX", c_int32), ("tiltY", c_int32)]


class _PTR_UNION(ctypes.Union):
    _fields_ = [("touch", TOUCH_INFO), ("pen", PEN_INFO)]


class POINTER_TYPE_INFO(ctypes.Structure):
    _fields_ = [("type", c_uint32), ("u", _PTR_UNION)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", c_int32), ("dy", c_int32), ("mouseData", c_int32),
                ("dwFlags", c_uint32), ("time", c_uint32), ("extra", c_void_p)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", c_uint16), ("wScan", c_uint16), ("dwFlags", c_uint32),
                ("time", c_uint32), ("extra", c_void_p)]


class _IN_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", c_uint32), ("u", _IN_UNION)]


PT_TOUCH, PT_PEN = 2, 3
INRANGE, INCONTACT, BUTTON1, BUTTON2 = 0x2, 0x4, 0x10, 0x20
DOWN, UPDATE, UP, CANCELED = 0x10000, 0x20000, 0x40000, 0x8000

VK = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "tab": 0x09,
      "enter": 0x0D, "esc": 0x1B, "backspace": 0x08, "delete": 0x2E, "space": 0x20,
      "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "home": 0x24,
      "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "plus": 0xBB, "minus": 0xBD,
      "insert": 0x2D, "comma": 0xBC, "period": 0xBE,
      **{f"f{n}": 0x6F + n for n in range(1, 13)}}
EXTENDED = {0x2D, 0x5B, 0x2E, 0x25, 0x26, 0x27, 0x28, 0x24, 0x23, 0x21, 0x22}


def num(value, low=0.0, high=1.0):
    value = float(value)
    return min(high, max(low, value)) if value == value else low


class Injector:
    """Übersetzt Nachrichten vom Tablet in Windows-Eingaben."""

    def __init__(self, get_monitor):
        self.get_monitor = get_monitor
        self.lock = threading.RLock()
        self.touches = {}  # Browser-ID -> (Slot, x, y, Druck)
        self.pen = None    # letzter Stift-Zustand
        self.mouse_down = set()
        self.devices = {}
        if WIN:
            user32.CreateSyntheticPointerDevice.restype = c_void_p
            user32.InjectSyntheticPointerInput.argtypes = [c_void_p, c_void_p, c_uint32]
            for kind, count in ((PT_TOUCH, 10), (PT_PEN, 1)):
                self.devices[kind] = user32.CreateSyntheticPointerDevice(kind, count, 1)
            threading.Thread(target=self._keep_alive, daemon=True).start()

    # --- Hilfen
    def screen_xy(self, msg):
        m = self.get_monitor()
        x = m["left"] + round(num(msg.get("x", 0)) * (m["width"] - 1))
        y = m["top"] + round(num(msg.get("y", 0)) * (m["height"] - 1))
        return x, y

    def _info(self, kind, pid, flags, x, y):
        info = POINTER_INFO()
        info.pointerType, info.pointerId, info.pointerFlags = kind, pid, flags
        # Zeigereingaben zählen ab der linken oberen Ecke aller Bildschirme
        info.ptPixelLocation.x = x - user32.GetSystemMetrics(76)
        info.ptPixelLocation.y = y - user32.GetSystemMetrics(77)
        return info

    def _inject(self, kind, items):
        if not self.devices.get(kind) or not items:
            return
        array = (POINTER_TYPE_INFO * len(items))(*items)
        user32.InjectSyntheticPointerInput(self.devices[kind], array, len(items))

    # --- Finger (echtes Windows-Touch)
    def _touch_frame(self, changed=None, change_flags=0):
        items = []
        for tid, (slot, x, y, pressure) in self.touches.items():
            flags = change_flags if tid == changed else INRANGE | INCONTACT | UPDATE
            item = POINTER_TYPE_INFO(type=PT_TOUCH)
            t = item.u.touch
            t.pointerInfo = self._info(PT_TOUCH, slot, flags, x, y)
            t.touchMask = 0x1 | 0x4
            px, py = t.pointerInfo.ptPixelLocation.x, t.pointerInfo.ptPixelLocation.y
            t.rcContact = RECT(px - 4, py - 4, px + 4, py + 4)
            t.pressure = pressure
            items.append(item)
        if WIN:
            self._inject(PT_TOUCH, items)

    def touch(self, msg):
        tid, action = int(msg["id"]), msg["a"]
        x, y = self.screen_xy(msg)
        if action == "down":
            used = {v[0] for v in self.touches.values()}
            free = next((s for s in range(10) if s not in used), None)
            if free is None:
                return
            self.touches[tid] = (free, x, y, 512)
            self._frame_or_skip(tid, INRANGE | INCONTACT | DOWN)
        elif tid in self.touches:
            self.touches[tid] = (self.touches[tid][0], x, y, 512)
            if action == "move":
                self._frame_or_skip(tid, INRANGE | INCONTACT | UPDATE)
            else:
                self._frame_or_skip(tid, UP | (CANCELED if action == "cancel" else 0))
                del self.touches[tid]

    def _frame_or_skip(self, tid, flags):
        if WIN:
            self._touch_frame(tid, flags)

    # --- Stift (Druck, Neigung, Radierer, Schweben)
    def pen_event(self, msg):
        action = msg["a"]
        x, y = self.screen_xy(msg)
        contact = action == "down" or (action == "move" and bool(msg.get("c")))
        if action == "down":
            flags = INRANGE | INCONTACT | DOWN | BUTTON1
        elif action == "move":
            flags = INRANGE | UPDATE | (INCONTACT | BUTTON1 if contact else 0)
        elif action == "up":
            flags = INRANGE | UP
        else:  # leave / cancel
            if self.pen is None:
                return
            if self.pen["contact"]:
                self._send_pen(dict(self.pen, contact=False), INRANGE | UP)
            self._send_pen(dict(self.pen, contact=False), UPDATE)
            self.pen = None
            return
        state = {
            "x": x, "y": y, "contact": contact,
            "pressure": int(num(msg.get("p", 0)) * 1024) if contact else 0,
            "tx": int(num(msg.get("tx", 0), -90, 90)),
            "ty": int(num(msg.get("ty", 0), -90, 90)),
            "eraser": bool(msg.get("e")), "barrel": bool(msg.get("b")),
        }
        self.pen = state
        self._send_pen(state, flags)

    def _send_pen(self, s, flags):
        if not WIN:
            return
        item = POINTER_TYPE_INFO(type=PT_PEN)
        p = item.u.pen
        p.pointerInfo = self._info(PT_PEN, 0, flags, s["x"], s["y"])
        p.penMask = 0x1 | 0x4 | 0x8
        p.penFlags = (1 if s["barrel"] else 0)
        if s["eraser"]:
            p.penFlags |= 2 | (4 if s["contact"] else 0)
        p.pressure, p.tiltX, p.tiltY = s["pressure"], s["tx"], s["ty"]
        self._inject(PT_PEN, [item])

    def _keep_alive(self):
        # Windows bricht gehaltene Kontakte ab, wenn nichts mehr kommt
        while True:
            time.sleep(0.1)
            with self.lock:
                if self.touches:
                    self._touch_frame()
                if self.pen:
                    extra = INCONTACT | BUTTON1 if self.pen["contact"] else 0
                    self._send_pen(self.pen, INRANGE | UPDATE | extra)

    # --- Maus und Tastatur
    def _send(self, item):
        if WIN:
            user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT))

    def _mouse(self, flags, data=0):
        item = INPUT(type=0)
        item.u.mi.dwFlags, item.u.mi.mouseData = flags, data
        self._send(item)

    def mouse(self, msg):
        action = msg["a"]
        if "x" in msg and WIN:
            user32.SetCursorPos(*self.screen_xy(msg))
        button = "right" if msg.get("button") == "right" else "left"
        down, up = {"left": (0x2, 0x4), "right": (0x8, 0x10)}[button]
        if action == "down":
            self.mouse_down.add(button)
            self._mouse(down)
        elif action == "up":
            self.mouse_down.discard(button)
            self._mouse(up)
        elif action == "click":
            self._mouse(down)
            self._mouse(up)
        elif action == "scroll":
            if msg.get("dy"):
                self._mouse(0x0800, int(num(msg["dy"], -1200, 1200)))
            if msg.get("dx"):
                self._mouse(0x1000, int(num(msg["dx"], -1200, 1200)))

    def _key(self, vk=0, scan=0, flags=0):
        item = INPUT(type=1)
        item.u.ki.wVk, item.u.ki.wScan = vk, scan
        item.u.ki.dwFlags = flags | (0x1 if vk in EXTENDED else 0)
        self._send(item)

    def keys(self, names):
        codes = []
        for name in names[:4]:
            if name in VK:
                codes.append(VK[name])
            elif len(name) == 1 and name.isascii() and name.isalnum():
                codes.append(ord(name.upper()))
            else:
                return
        for code in codes:
            self._key(code)
        for code in reversed(codes):
            self._key(code, flags=0x2)

    def text(self, value):
        raw = value[:2000].encode("utf-16-le", "ignore")
        for i in range(0, len(raw), 2):
            unit = int.from_bytes(raw[i:i + 2], "little")
            if unit == 10:
                self.keys(["enter"])
                continue
            self._key(scan=unit, flags=0x4)
            self._key(scan=unit, flags=0x4 | 0x2)

    def handle(self, msg):
        with self.lock:
            kind = msg.get("t")
            if kind == "touch":
                self.touch(msg)
            elif kind == "pen":
                self.pen_event(msg)
            elif kind == "mouse":
                self.mouse(msg)
            elif kind == "keys":
                self.keys(msg["keys"])
            elif kind == "text":
                self.text(msg["text"])

    def release_all(self):
        with self.lock:
            for tid in list(self.touches):
                self._frame_or_skip(tid, UP | CANCELED)
                del self.touches[tid]
            if self.pen:
                self.pen_event({"a": "leave"})
            for button in list(self.mouse_down):
                self.mouse({"a": "up", "button": button})


# ---------------------------------------------------------------- Bildübertragung
class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", c_uint32), ("flags", c_uint32),
                ("hCursor", c_void_p), ("pos", POINT)]


def draw_cursor(img, monitor, scale):
    if not WIN:
        return
    info = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if not user32.GetCursorInfo(ctypes.byref(info)) or not info.flags & 1:
        return
    x = (info.pos.x - monitor["left"]) * scale
    y = (info.pos.y - monitor["top"]) * scale
    if 0 <= x < img.width and 0 <= y < img.height:
        k = max(1.0, img.width / 1280)
        shape = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
        ImageDraw.Draw(img).polygon(
            [(x + a * k, y + b * k) for a, b in shape], fill="white", outline="black")


class ScreenTrack(VideoStreamTrack):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.local = threading.local()

    def grab(self):
        monitor = self.app.monitor()
        max_width = QUALITY[self.app.cfg["quality"]][0]
        try:
            if not hasattr(self.local, "sct"):
                self.local.sct = mss.mss()
            shot = self.local.sct.grab(monitor)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        except Exception:  # z. B. Sperrbildschirm oder Bildschirm gerade entfernt
            self.local.__dict__.clear()
            img = Image.new("RGB", (1280, 720), (20, 24, 36))
        scale = min(1.0, max_width / img.width)
        size = (int(img.width * scale) // 2 * 2, int(img.height * scale) // 2 * 2)
        if size != img.size:
            img = img.resize(size, Image.BILINEAR)
        draw_cursor(img, monitor, scale)
        return VideoFrame.from_ndarray(np.asarray(img), format="rgb24")

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        frame = await asyncio.get_running_loop().run_in_executor(None, self.grab)
        frame.pts, frame.time_base = pts, time_base
        return frame


def apply_quality(name):
    rate = QUALITY[name][1]
    for codec in (vpx, h264):
        codec.DEFAULT_BITRATE = codec.MAX_BITRATE = rate
        codec.MIN_BITRATE = 1_000_000


# ---------------------------------------------------------------- Verbindung
class Server:
    def __init__(self, cfg, status=print):
        self.cfg, self.status = cfg, status
        self.monitors = list_monitors()
        self.injector = Injector(self.monitor)
        self.pc = self.channel = self.client = None
        self.seen = {}
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        asyncio.run_coroutine_threadsafe(self._watch_monitors(), self.loop)

    def monitor(self):
        monitors = self.monitors
        index = self.cfg["monitor"] - 1
        if index == -1:  # 0 = alle nebeneinander
            return bounding_box(monitors)
        return monitors[index] if 0 <= index < len(monitors) else monitors[0]

    def topic(self, suffix):
        return f"bildfunk/{self.cfg['room']}/{suffix}"

    def connect(self):
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()
        url = urlparse(BROKER)
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, transport="websockets")
        client.ws_set_options(path=url.path or "/mqtt")
        if url.scheme == "wss":
            client.tls_set()
        client.on_connect = self._on_connect
        client.on_disconnect = lambda *a: self.status("Keine Internetverbindung – versuche erneut …")
        client.on_message = self._on_message
        client.connect_async(url.hostname, url.port or 8084, keepalive=30)
        client.loop_start()
        self.client = client

    def _on_connect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            self.status(f"Vermittlung abgelehnt: {reason}")
            return
        client.subscribe(self.topic("host"))
        self.status("Bereit – QR-Code mit dem Tablet scannen")

    def seal(self, data):
        iv = secrets.token_bytes(12)
        box = AESGCM(unb64(self.cfg["key"]))
        return b64(iv + box.encrypt(iv, json.dumps(data).encode(), None))

    def unseal(self, payload):
        raw = unb64(payload.decode())
        box = AESGCM(unb64(self.cfg["key"]))
        return json.loads(box.decrypt(raw[:12], raw[12:], None))

    def _on_message(self, client, userdata, message):
        try:  # nur wer den QR-Code kennt, kann gültig verschlüsseln
            data = self.unseal(message.payload)
            cid, offer = str(data["id"]), data["sdp"]
        except Exception:
            return
        if cid in self.seen:
            return
        self.seen[cid] = True
        asyncio.run_coroutine_threadsafe(self._answer(cid, offer), self.loop)

    async def _answer(self, cid, offer):
        await self._close()
        self.status("Tablet verbindet sich …")
        apply_quality(self.cfg["quality"])
        pc = RTCPeerConnection(RTCConfiguration(
            [RTCIceServer(urls="stun:stun.l.google.com:19302")]))
        self.pc = pc

        @pc.on("datachannel")
        def on_channel(channel):
            self.channel = channel
            self._send_info()

            @channel.on("message")
            def on_message(raw):
                if pc is not self.pc:
                    return
                try:
                    self._command(json.loads(raw))
                except Exception as error:
                    print("Ungültige Nachricht:", error)

        @pc.on("connectionstatechange")
        async def on_state():
            if pc is not self.pc:
                return
            if pc.connectionState == "connected":
                self.status("✅ Tablet verbunden")
            elif pc.connectionState in ("failed", "closed", "disconnected"):
                self.injector.release_all()
                self.status("Getrennt – bereit für neue Verbindung")

        await pc.setRemoteDescription(RTCSessionDescription(offer, "offer"))
        pc.addTrack(ScreenTrack(self))
        await pc.setLocalDescription(await pc.createAnswer())
        self.client.publish(self.topic("c/" + cid),
                            self.seal({"sdp": pc.localDescription.sdp}))

    async def _close(self):
        self.injector.release_all()
        old, self.pc, self.channel = self.pc, None, None
        if old:
            await old.close()

    def _send_info(self):
        if self.channel and self.channel.readyState == "open":
            self.channel.send(json.dumps({
                "t": "info", "active": self.cfg["monitor"],
                "monitors": [f"{m['width']}×{m['height']}" for m in self.monitors]}))

    def _command(self, msg):
        kind = msg.get("t")
        if kind == "monitor":
            index = int(msg["n"])
            if 0 <= index <= len(self.monitors):
                self.injector.release_all()
                self.cfg["monitor"] = index
                self._send_info()
        elif kind == "topology":
            self.injector.release_all()
            set_topology(msg.get("mode"))
        else:
            self.injector.handle(msg)

    async def _watch_monitors(self):
        while True:
            await asyncio.sleep(2)
            try:
                current = list_monitors()
            except Exception:
                continue
            if current and current != self.monitors:
                self.monitors = current
                if self.cfg["monitor"] > len(current):
                    self.cfg["monitor"] = 1
                self._send_info()


# ---------------------------------------------------------------- Oberfläche
def run_gui():
    import queue
    import tkinter as tk
    from tkinter import messagebox, ttk

    import qrcode
    from PIL import ImageTk

    cfg = load_config()
    root = tk.Tk()
    root.title("BildFunk")
    root.resizable(False, False)
    bg, panel, key, line = "#0e1621", "#17222f", "#223142", "#2e4156"
    fg, muted, accent, ink = "#eef3f7", "#93a7ba", "#ffb224", "#1b1200"
    root.configure(bg=bg, padx=22, pady=18)
    k = root.winfo_fpixels("1i") / 96  # Windows-Skalierung
    status = tk.StringVar(value="Starte …")
    news = queue.SimpleQueue()  # Meldungen aus den Netzwerk-Threads
    server = Server(cfg, news.put)

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=key, background=key, foreground=fg,
                    arrowcolor=fg, bordercolor=line, lightcolor=key, darkcolor=key, padding=6)
    style.map("TCombobox", fieldbackground=[("readonly", key)], foreground=[("readonly", fg)],
              selectbackground=[("readonly", key)], selectforeground=[("readonly", fg)])
    for option, value in (("background", key), ("foreground", fg),
                          ("selectBackground", accent), ("selectForeground", ink)):
        root.option_add(f"*TCombobox*Listbox.{option}", value)

    def label(parent, text="", size=10, bold=False, color=fg, **kw):
        font = ("Segoe UI Semibold" if bold else "Segoe UI", size)
        return tk.Label(parent, text=text, font=font, bg=parent["bg"], fg=color, **kw)

    def paint(b, on=False):
        normal, hover = (accent, "#ffc456") if on else (key, line)
        b.configure(bg=normal, fg=ink if on else fg, activebackground=hover,
                    activeforeground=ink if on else fg)
        b.bind("<Enter>", lambda _: b.configure(bg=hover))
        b.bind("<Leave>", lambda _: b.configure(bg=normal))

    def button(parent, text, command, main=False):
        b = tk.Button(parent, text=text, command=command, relief="flat", bd=0,
                      font=("Segoe UI", 10), padx=14, pady=7, cursor="hand2")
        paint(b, main)
        return b

    head = tk.Frame(root, bg=bg)
    head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 16))
    label(head, "BildFunk", 22, True).pack(side="left")
    pill = tk.Frame(head, bg=panel, padx=12, pady=6)
    pill.pack(side="right")
    dot = label(pill, "●", 11, color=accent)
    dot.pack(side="left", padx=(0, 6))
    label(pill, textvariable=status).pack(side="left")

    left = tk.Frame(root, bg=panel, padx=18, pady=16)
    left.grid(row=1, column=0, sticky="ns", padx=(0, 14))
    right = tk.Frame(root, bg=bg)
    right.grid(row=1, column=1, sticky="n")

    label(left, "Mit dem Tablet scannen", 13, True).pack()
    label(left, "PC und Tablet im selben WLAN", color=muted).pack(pady=(0, 10))
    size = int(250 * k)
    box = tk.Frame(left, bg=key, width=size, height=size)
    box.pack()
    box.pack_propagate(False)
    qr_label = label(box, "Trage zuerst die Adresse\ndeiner Webseite ein.", color=muted)
    qr_label.pack(expand=True)

    def show_qr():
        if not cfg["url"].startswith("https://"):
            if WEBSITE_URL:
                qr_label.configure(text="WEBSITE_URL im Code muss\nmit https:// beginnen.")
            return
        image = qrcode.make(pairing_link(cfg), box_size=6, border=2)
        image = image.get_image().convert("RGB").resize((size, size), Image.NEAREST)
        qr_label.photo = ImageTk.PhotoImage(image)
        qr_label.configure(image=qr_label.photo, text="", bd=0)

    def copy_link():
        if cfg["url"]:
            root.clipboard_clear()
            root.clipboard_append(pairing_link(cfg))
            status.set("Link kopiert")

    def reset_code():
        if messagebox.askyesno("BildFunk", "Neuen Code erzeugen? Alte Links gelten dann nicht mehr."):
            asyncio.run_coroutine_threadsafe(server._close(), server.loop)
            new_code(cfg)
            server.connect()
            show_qr()

    actions = tk.Frame(left, bg=panel)
    actions.pack(fill="x", pady=(12, 0))
    button(actions, "Link kopieren", copy_link, True).pack(side="left")
    button(actions, "Neuer Code", reset_code).pack(side="right")

    def section(title, hint):
        frame = tk.Frame(right, bg=panel, padx=16, pady=12)
        frame.pack(fill="x", pady=(0, 10))
        label(frame, title, 12, True).pack(anchor="w")
        label(frame, hint, 9, color=muted).pack(anchor="w", pady=(0, 8))
        return frame

    if not WEBSITE_URL:  # nur nötig, wenn nichts im Code steht
        s = section("Adresse deiner Webseite", "Zum Beispiel deine GitHub-Pages-Adresse")
        url = tk.StringVar(value=cfg["url"])
        row = tk.Frame(s, bg=panel)
        row.pack(fill="x")

        def save_url(*_):
            value = url.get().strip()
            if not value.startswith("https://"):
                messagebox.showinfo("BildFunk", "Die Adresse muss mit https:// beginnen, z. B.\n"
                                    "https://DEINNAME.github.io/bildfunk/")
                return
            cfg["url"] = value
            save_config(cfg)
            show_qr()

        entry = tk.Entry(row, textvariable=url, font=("Segoe UI", 10), width=30, bg=key,
                         fg=fg, insertbackground=fg, relief="flat", highlightthickness=1,
                         highlightbackground=line, highlightcolor=accent)
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        entry.bind("<Return>", save_url)
        button(row, "Speichern", save_url).pack(side="left")

    s = section("Bildschirm", "Was das Tablet zeigt")
    monitor_box = ttk.Combobox(s, state="readonly", width=36, font=("Segoe UI", 10))
    monitor_box.pack(fill="x")

    def choose_monitor(_):
        server.injector.release_all()
        cfg["monitor"] = (monitor_box.current() + 1) % (len(server.monitors) + 1)
        save_config(cfg)
        server.loop.call_soon_threadsafe(server._send_info)

    monitor_box.bind("<<ComboboxSelected>>", choose_monitor)

    s = section("Bildqualität", "Gilt ab der nächsten Verbindung")
    row = tk.Frame(s, bg=panel)
    row.pack(fill="x")
    choices = {}

    def choose_quality(name):
        cfg["quality"] = name
        save_config(cfg)
        for other, b in choices.items():
            paint(b, other == name)

    for name in QUALITY:
        choices[name] = button(row, name, lambda n=name: choose_quality(n), name == cfg["quality"])
        choices[name].pack(side="left", fill="x", expand=True, padx=(0, 4))

    s = section("Zweiter Bildschirm", "Wie Win+P, geht auch vom iPad aus")
    row = tk.Frame(s, bg=panel)
    row.pack(fill="x")
    for text, mode in (("Erweitern", "extend"), ("Duplizieren", "clone"), ("Nur PC", "internal")):
        button(row, text, lambda m=mode: set_topology(m)).pack(
            side="left", fill="x", expand=True, padx=(0, 4))

    def refresh():
        while not news.empty():
            text = news.get()
            color = "#4ade80" if text.startswith("✅") else accent
            if text.startswith(("Keine", "Vermittlung")):
                color = "#ff6b6b"
            dot.configure(fg=color)
            status.set(text.removeprefix("✅ "))
        names = [f"Bildschirm {i}: {m['width']}×{m['height']}"
                 for i, m in enumerate(server.monitors, 1)]
        names.append("Alle nebeneinander")
        monitor_box.configure(values=names)
        index = min(cfg["monitor"], len(names) - 1) - 1
        index %= len(names)  # 0 = "Alle" steht am Ende
        if monitor_box.current() != index or monitor_box.get() != names[index]:
            monitor_box.current(index)
        root.after(500, refresh)

    refresh()
    show_qr()
    server.connect()
    root.protocol("WM_DELETE_WINDOW", lambda: (server.injector.release_all(), root.destroy()))
    root.mainloop()


if __name__ == "__main__":
    try:
        run_gui()
    except Exception:
        import traceback
        Path(__file__).with_name("fehler.log").write_text(traceback.format_exc(), "utf-8")
        raise

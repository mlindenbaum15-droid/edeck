#!/usr/bin/env python3
"""EDeck demo server for the Pi.

The phone app (hosted on GitHub Pages, or served here at /) picks a Magic card
and sends it over Bluetooth LE (main path) or Wi-Fi. The Pi draws the card,
plus counter and tag badges, on the Waveshare 4inch e-Paper HAT+ (E).

BLE service e5de0001-6b1c-4c6a-9d2e-3f1a8c0e7d01
  ...0002 CMD    write        JSON, e.g. {"op":"show","id":"<scryfall id>","face":"front",
                              "counters":{"+1/+1":2},"tags":["Trample"],"pt":"5/6","name":"..."}
                              or {"op":"img","id":..,"face":..,"size":N} before an image upload
  ...0003 STATUS read/notify  short text: ready, queued, loading, need-image, drawing, done, error: ...
  ...0004 IMG    write        raw image bytes (jpeg/png), appended in order
  ...0005 STATE  read         JSON of what is on the screen now
If the Pi has no internet, it answers "need-image" and the phone uploads the card picture.

HTTP: GET / (app), POST /api/show (same JSON as BLE show), GET /api/status, GET /api/preview?id=..
"""
import asyncio, io, json, logging, os, queue, sys, threading, time, uuid
import urllib.parse, urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from PIL import Image, ImageEnhance, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.realpath(__file__))
STATIC = os.path.join(HERE, "docs")
CACHE = os.path.join(HERE, "cache")
LIB = os.path.expanduser("~matt/e-Paper/E-paper_Separate_Program/4inch_e-Paper_E/RaspberryPi_JetsonNano/python/lib")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
W, H = 400, 600
PALETTE = (0,0,0, 255,255,255, 255,255,0, 255,0,0, 0,0,0, 0,0,255, 0,255,0)
HTTP_PORT = int(os.environ.get("EDECK_PORT", "80"))
FAKE = os.environ.get("EDECK_FAKE") == "1"   # no panel: write cache/last.png instead

BASE = "-6b1c-4c6a-9d2e-3f1a8c0e7d01"
SVC, CMD_CHR, STATUS_CHR, IMG_CHR, STATE_CHR = ("e5de000%d" % i + BASE for i in (1, 2, 3, 4, 5))

log = logging.getLogger("edeck")
os.makedirs(CACHE, exist_ok=True)

# ---------- card image ----------
def cache_path(cid, face):
    return os.path.join(CACHE, f"{cid}-{face}.img")

def fetch(cid, face, timeout=6):
    path = cache_path(cid, face)
    if os.path.exists(path):
        return Image.open(path).convert("RGBA")
    if os.environ.get("EDECK_OFFLINE") == "1":
        raise RuntimeError("offline mode")
    q = {"format": "image", "version": "png"}
    if face == "back":
        q["face"] = "back"
    url = f"https://api.scryfall.com/cards/{cid}?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": "EDeckDemo/0.3", "Accept": "image/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return Image.open(io.BytesIO(data)).convert("RGBA")

def fit(card):
    card.thumbnail((W, H), Image.LANCZOS)
    canvas = Image.new("RGB", (W, H), "black")
    canvas.paste(card, ((W - card.width) // 2, (H - card.height) // 2), card)
    canvas = ImageEnhance.Color(canvas).enhance(1.4)
    return ImageEnhance.Contrast(canvas).enhance(1.1)

# ---------- badges (keep in sync with drawBadges() in docs/index.html) ----------
BLACK, WHITE, YELLOW, RED, BLUE, GREEN = (0,0,0), (255,255,255), (255,255,0), (255,0,0), (0,0,255), (0,255,0)
COUNTER_STYLE = {"+1/+1": (GREEN, BLACK), "-1/-1": (RED, WHITE), "Loyalty": (BLACK, WHITE)}
TAG_STYLE = {"Stun": (YELLOW, BLACK), "Tapped": (RED, WHITE)}

def counter_label(name, n):
    if name == "+1/+1": return f"+{n}/+{n}"
    if name == "-1/-1": return f"-{n}/-{n}"
    return f"{name} {n}"

def pill(d, font, text, x, y, fill, color, right=False):
    w = int(d.textlength(text, font=font)) + 24
    x0 = x - w if right else x
    outline = WHITE if fill == BLACK else BLACK
    d.rounded_rectangle((x0, y, x0 + w, y + 34), radius=17, fill=fill, outline=outline, width=2)
    d.text((x0 + w / 2, y + 17), text, font=font, fill=color, anchor="mm")

def draw_badges(img, ov):
    if not ov:
        return img
    d = ImageDraw.Draw(img)
    f20 = ImageFont.truetype(FONT, 20)
    y = 88
    for name, n in (ov.get("counters") or {}).items():
        if not n: continue
        fill, color = COUNTER_STYLE.get(name, (BLUE, WHITE))
        pill(d, f20, counter_label(name, n), 10, y, fill, color); y += 40
    y = 88
    for tag in ov.get("tags") or []:
        fill, color = TAG_STYLE.get(tag, (BLUE, WHITE))
        pill(d, f20, str(tag)[:16], 390, y, fill, color, right=True); y += 40
    if ov.get("pt"):
        d.rounded_rectangle((300, 506, 392, 552), radius=8, fill=YELLOW, outline=BLACK, width=3)
        d.text((346, 529), str(ov["pt"])[:7], font=ImageFont.truetype(FONT, 28), fill=BLACK, anchor="mm")
    return img

def six_color(img):
    pal = Image.new("P", (1, 1)); pal.putpalette(PALETTE + (0,0,0) * 249)
    return img.quantize(palette=pal).convert("RGB")

# ---------- display worker (newest request wins) ----------
state = {"status": "ready", "card": None, "updated": time.time()}
jobs = queue.Queue()
listeners = []          # callables(status_text)
upload = {"key": None, "size": 0, "buf": bytearray(), "chunk_start": 0, "done": threading.Event()}

def set_status(text, card=None):
    state["status"] = text
    if card is not None:
        state["card"] = card
    state["updated"] = time.time()
    log.info("status: %s", text)
    for fn in listeners:
        try: fn(text)
        except Exception: log.exception("listener")

def get_card(cid, face):
    try:
        return fetch(cid, face)
    except Exception as e:
        log.info("no image from internet (%s), asking phone", e)
    upload["done"].clear()
    set_status("need-image")
    if not upload["done"].wait(90) or not os.path.exists(cache_path(cid, face)):
        raise RuntimeError("no image")
    return Image.open(cache_path(cid, face)).convert("RGBA")

def worker():
    epd = None
    while True:
        job = jobs.get()
        while not jobs.empty():
            job = jobs.get()
        try:
            set_status("loading")
            img = draw_badges(fit(get_card(job["id"], job["face"])), job)
            set_status("drawing", job)
            if FAKE:
                six_color(img).save(os.path.join(CACHE, "last.png")); time.sleep(2)
            else:
                if epd is None:
                    sys.path.append(LIB)
                    from waveshare_epd import epd4in0e
                    epd = epd4in0e.EPD()
                epd.init()
                epd.display(epd.getbuffer(img))
                epd.sleep()
            set_status("done")
        except Exception as e:
            log.exception("draw failed")
            set_status("error: " + str(e)[:40])

def clean(msg):
    """Validate a show request from the phone."""
    job = {"id": str(uuid.UUID(str(msg["id"]))),
           "face": "back" if msg.get("face") in ("back", 1) else "front",
           "name": str(msg.get("name", ""))[:80]}
    c = msg.get("counters") or {}
    job["counters"] = {str(k)[:12]: int(v) for k, v in list(c.items())[:6] if int(v)}
    job["tags"] = [str(t)[:16] for t in (msg.get("tags") or [])[:8]]
    if msg.get("pt"): job["pt"] = str(msg["pt"])[:7]
    return job

def submit(msg):
    job = clean(msg)
    jobs.put(job)
    set_status("queued")
    return job

def handle_cmd(msg):
    op = msg.get("op", "show")
    if op == "show":
        submit(msg)
    elif op == "img":
        key = (str(uuid.UUID(msg["id"])), "back" if msg.get("face") == "back" else "front")
        size = int(msg["size"])
        if not 0 < size <= 2_000_000: raise ValueError("bad size")
        upload.update(key=key, size=size, buf=bytearray(), chunk_start=0)
        set_status("receiving")
    else:
        raise ValueError("unknown op")

def handle_img(value, offset):
    if upload["key"] is None: return
    buf = upload["buf"]
    if offset == 0:                       # a new write (or the first part of a long write)
        upload["chunk_start"] = len(buf)
    pos = upload["chunk_start"] + offset
    buf[pos:pos + len(value)] = value
    if len(buf) >= upload["size"]:
        cid, face = upload["key"]
        data = bytes(buf[:upload["size"]])
        Image.open(io.BytesIO(data)).verify()
        with open(cache_path(cid, face), "wb") as f:
            f.write(data)
        upload["key"] = None
        log.info("image uploaded over bluetooth (%d bytes)", len(data))
        upload["done"].set()

# ---------- HTTP ----------
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC, **kw)

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/status":
            return self._json(200, state)
        if u.path == "/api/preview":
            q = urllib.parse.parse_qs(u.query)
            try:
                img = six_color(fit(fetch(str(uuid.UUID(q["id"][0])), q.get("face", ["front"])[0])))
            except Exception as e:
                return self._json(400, {"error": str(e)})
            buf = io.BytesIO(); img.save(buf, "PNG"); body = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        return super().do_GET()

    def do_POST(self):
        if self.path != "/api/show":
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            job = submit(json.loads(self.rfile.read(n) or b"{}"))
        except Exception as e:
            return self._json(400, {"error": str(e)})
        self._json(200, {"ok": True, "id": job["id"]})

def run_http():
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    log.info("http on :%d", HTTP_PORT)
    srv.serve_forever()

# ---------- Bluetooth LE (BlueZ over D-Bus) ----------
async def run_ble():
    from dbus_next.aio import MessageBus
    from dbus_next.service import ServiceInterface, method, dbus_property, PropertyAccess
    from dbus_next import BusType, Variant, DBusError

    APP, SVC_PATH, ADV = "/edeck", "/edeck/service0", "/edeck/adv0"

    class Char(ServiceInterface):
        def __init__(self, idx, uuid_, flags, on_write=None, value=b""):
            super().__init__("org.bluez.GattCharacteristic1")
            self.path = f"{SVC_PATH}/char{idx}"
            self.uuid_, self.flags, self.on_write, self.value = uuid_, flags, on_write, bytes(value)
            self.wbuf = bytearray()

        def props(self):
            return {"UUID": Variant("s", self.uuid_), "Service": Variant("o", SVC_PATH),
                    "Flags": Variant("as", self.flags)}

        @dbus_property(access=PropertyAccess.READ)
        def UUID(self) -> "s": return self.uuid_
        @dbus_property(access=PropertyAccess.READ)
        def Service(self) -> "o": return SVC_PATH
        @dbus_property(access=PropertyAccess.READ)
        def Flags(self) -> "as": return self.flags
        @dbus_property(access=PropertyAccess.READ)
        def Value(self) -> "ay": return self.value

        @method()
        def ReadValue(self, options: "a{sv}") -> "ay":
            off = options["offset"].value if "offset" in options else 0
            return self.value[off:]

        @method()
        def WriteValue(self, value: "ay", options: "a{sv}"):
            off = options["offset"].value if "offset" in options else 0
            try:
                self.on_write(bytes(value), off)
            except Exception as e:
                log.warning("bad write on %s: %s", self.uuid_, e)
                raise DBusError("org.bluez.Error.Failed", str(e)[:60])

        @method()
        def StartNotify(self): pass
        @method()
        def StopNotify(self): pass

        def set_value(self, v):
            self.value = bytes(v)
            if "notify" in self.flags:
                self.emit_properties_changed({"Value": self.value})

    class Service(ServiceInterface):
        def __init__(self):
            super().__init__("org.bluez.GattService1")
        @dbus_property(access=PropertyAccess.READ)
        def UUID(self) -> "s": return SVC
        @dbus_property(access=PropertyAccess.READ)
        def Primary(self) -> "b": return True

    class App(ServiceInterface):
        def __init__(self, chars):
            super().__init__("org.freedesktop.DBus.ObjectManager")
            self.chars = chars
        @method()
        def GetManagedObjects(self) -> "a{oa{sa{sv}}}":
            objs = {SVC_PATH: {"org.bluez.GattService1": {"UUID": Variant("s", SVC), "Primary": Variant("b", True)}}}
            for c in self.chars:
                objs[c.path] = {"org.bluez.GattCharacteristic1": c.props()}
            return objs

    class Adv(ServiceInterface):
        def __init__(self):
            super().__init__("org.bluez.LEAdvertisement1")
        @dbus_property(access=PropertyAccess.READ)
        def Type(self) -> "s": return "peripheral"
        @dbus_property(access=PropertyAccess.READ)
        def ServiceUUIDs(self) -> "as": return [SVC]
        @dbus_property(access=PropertyAccess.READ)
        def LocalName(self) -> "s": return "EDeck"
        @method()
        def Release(self): pass

    def on_cmd(value, off):
        c = cmd_chr
        if off == 0: c.wbuf = bytearray()
        c.wbuf[off:off + len(value)] = value
        try:
            msg = json.loads(c.wbuf.decode())
        except ValueError:
            return                        # rest of a long write still coming
        c.wbuf = bytearray()
        log.info("ble cmd %s", msg.get("op", "show"))
        handle_cmd(msg)

    cmd_chr = Char(0, CMD_CHR, ["write"], on_cmd)
    status_chr = Char(1, STATUS_CHR, ["read", "notify"], value=state["status"].encode())
    img_chr = Char(2, IMG_CHR, ["write", "write-without-response"], handle_img)
    state_chr = Char(3, STATE_CHR, ["read"], value=b"{}")
    chars = [cmd_chr, status_chr, img_chr, state_chr]

    bus = await MessageBus(bus_type=BusType.SYSTEM, negotiate_unix_fd=True).connect()
    loop = asyncio.get_running_loop()
    bus.export(APP, App(chars))
    bus.export(SVC_PATH, Service())
    for c in chars:
        bus.export(c.path, c)
    bus.export(ADV, Adv())

    hci = await bus.introspect("org.bluez", "/org/bluez/hci0")
    obj = bus.get_proxy_object("org.bluez", "/org/bluez/hci0", hci)
    props = obj.get_interface("org.freedesktop.DBus.Properties")
    await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
    await props.call_set("org.bluez.Adapter1", "Alias", Variant("s", "EDeck"))
    await obj.get_interface("org.bluez.GattManager1").call_register_application(APP, {})
    await obj.get_interface("org.bluez.LEAdvertisingManager1").call_register_advertisement(ADV, {})

    def push(text):
        def _do():
            status_chr.set_value(text.encode()[:60])
            state_chr.set_value(json.dumps({"status": state["status"], "card": state["card"]}).encode())
        loop.call_soon_threadsafe(_do)
    listeners.append(push)
    log.info("ble advertising as EDeck")
    await bus.wait_for_disconnect()

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=run_http, daemon=True).start()
    if os.environ.get("EDECK_NO_BLE") == "1":
        threading.Event().wait()
    while True:                      # keep BLE alive; retry if BlueZ is not ready yet
        try:
            listeners.clear()
            asyncio.run(run_ble())
        except Exception:
            log.exception("ble failed, retrying in 10s")
        time.sleep(10)

if __name__ == "__main__":
    main()

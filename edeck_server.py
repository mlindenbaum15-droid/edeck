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
import asyncio, io, json, math, re, logging, os, queue, sys, threading, time, uuid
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
COUNTER_STYLE = {"+1/+1": (GREEN, WHITE), "-1/-1": (RED, WHITE), "Loyalty": (BLACK, WHITE)}
TAG_STYLE = {"Stun": (YELLOW, BLACK), "Tapped": (RED, WHITE)}

def counter_label(name, n):
    if name == "+1/+1": return f"+{n}/+{n}"
    if name == "-1/-1": return f"-{n}/-{n}"
    return f"{name} {n}"

def pill(d, font, text, x, y, fill, color, right=False):
    w = int(d.textlength(text, font=font)) + 24
    x0 = x - w if right else x
    outline = WHITE if fill in (BLACK, GREEN) else BLACK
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

# ---------- dice spots: empty boxes sized for real dice, with a label (keep in sync with drawSpots() in docs/index.html)
# The 4" panel is about 7.1 px per mm.
SPOT = {"d6": 114, "d6s": 86, "d20": 150, "pip": 72}     # 16 mm d6, 12 mm d6, ~21 mm d20, 10 mm token
SPOT_TEXT = {"d6": "D6", "d6s": "d6", "d20": "D20", "pip": ""}

def spot_shape(kind, x, y):
    r = SPOT[kind] / 2
    if kind == "d20":
        return "poly", [(x + r * math.cos(math.pi / 2 + i * math.pi / 3), y + r * math.sin(math.pi / 2 + i * math.pi / 3)) for i in range(6)]
    if kind == "pip":
        return "circle", (x - r, y - r, x + r, y + r)
    return "rect", (x - r, y - r, x + r, y + r)

def label_box(kind, x, y, w):
    r = SPOT[kind] / 2
    ly = y + r + 6
    if ly + 30 > H - 2: ly = y - r - 36
    lx = min(max(x - w / 2, 2), W - 2 - w)
    return lx, ly

def default_fill(label):
    """Matt's defaults: health blue, +1/+1 green, -1/-1 red; anything else white."""
    l = (label or "").lower()
    if "+1/+1" in l: return "green"
    if "-1/-1" in l: return "red"
    if re.search(r"\b(life|health|hp)\b", l): return "blue"
    return "white"

def spot_art(art):
    """Picture for inside a spot: {"card": scryfall id} (art crop) or {"sym": "W"} (Magic symbol). None if unavailable."""
    import subprocess
    try:
        if art.get("card"):
            cid = str(uuid.UUID(str(art["card"])))
            path = os.path.join(CACHE, f"art-{cid}.img")
            if not os.path.exists(path):
                url = f"https://api.scryfall.com/cards/{cid}?format=image&version=art_crop"
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "EDeckDemo/0.5", "Accept": "image/*"}), timeout=8) as r:
                    open(path, "wb").write(r.read())
            return Image.open(path).convert("RGB")
        if art.get("sym"):
            code = re.sub(r"[^A-Z0-9]", "", str(art["sym"]).upper())[:6]
            path = os.path.join(CACHE, f"sym-{code}.png")
            if not os.path.exists(path):
                with urllib.request.urlopen(urllib.request.Request(f"https://svgs.scryfall.io/card-symbols/{code}.svg", headers={"User-Agent": "EDeckDemo/0.5"}), timeout=8) as r:
                    svg = r.read()
                png = subprocess.run(["rsvg-convert", "-w", "160", "-h", "160"], input=svg, capture_output=True, check=True).stdout
                open(path, "wb").write(png)
            return Image.open(path).convert("RGBA")
    except Exception as e:
        log.info("spot art unavailable (%s)", e)
    return None

def spot_fill_image(s, w, h):
    """What goes inside a spot (keep in sync with spotFill() in docs/index.html)."""
    fill = s.get("fill") or default_fill(s.get("label"))
    base = Image.new("RGB", (w, h), COL[fill])
    d = ImageDraw.Draw(base)
    pc, pat = COL[s.get("pc") or "black"], s.get("pat") or "none"
    if pat == "stripes":
        for k in range(-h, w, 20): d.polygon([(k, 0), (k + 10, 0), (k + 10 + h, h), (k + h, h)], fill=pc)
    elif pat == "dots":
        for row, yy in enumerate(range(8, h, 16)):
            for xx in range(8 if row % 2 else 0, w + 8, 16): d.ellipse((xx - 3, yy - 3, xx + 3, yy + 3), fill=pc)
    elif pat == "checker":
        for yy in range(0, h, 14):
            for xx in range(0, w, 14):
                if (xx // 14 + yy // 14) % 2: d.rectangle((xx, yy, xx + 13, yy + 13), fill=pc)
    elif pat == "grid":
        for xx in range(0, w, 12): d.rectangle((xx, 0, xx + 1, h), fill=pc)
        for yy in range(0, h, 12): d.rectangle((0, yy, w, yy + 1), fill=pc)
    art = spot_art(s["art"]) if isinstance(s.get("art"), dict) else None
    if art is not None:
        if art.mode == "RGBA":                     # symbol: centered, on the fill
            a = art.copy(); a.thumbnail((int(w * 0.7), int(h * 0.7)), Image.LANCZOS)
            base.paste(a, ((w - a.width) // 2, (h - a.height) // 2), a)
        else:                                      # card art: fill the spot
            sc = max(w / art.width, h / art.height)
            a = art.resize((int(art.width * sc) + 1, int(art.height * sc) + 1), Image.LANCZOS)
            base.paste(a, (-(a.width - w) // 2, -(a.height - h) // 2))
            base = ImageEnhance.Color(base).enhance(1.4)
    return base, fill, (pat != "none" or art is not None)

def draw_spots(img, spots):
    if not spots: return img
    d = ImageDraw.Draw(img)
    f18, f14 = ImageFont.truetype(FONT, 18), ImageFont.truetype(FONT, 14)
    for s in spots:
        kind, x, y = s["kind"], s["x"], s["y"]
        shape, pts = spot_shape(kind, x, y)
        c = s.get("color", "black")
        r = SPOT[kind] // 2
        box = (int(x - r), int(y - r))
        fill_img, fill, busy = spot_fill_image(s, 2 * r, 2 * r)
        edge = BLACK if c == "white" or (c == fill and not busy) else COL[c]   # keep the edge visible on a same-color fill
        mask = Image.new("L", (2 * r, 2 * r), 0); md = ImageDraw.Draw(mask)
        local = [(px - box[0], py - box[1]) for px, py in pts] if shape == "poly" else (pts[0] - box[0], pts[1] - box[1], pts[2] - box[0], pts[3] - box[1])
        if shape == "poly": md.polygon(local, fill=255)
        elif shape == "circle": md.ellipse(local, fill=255)
        else: md.rounded_rectangle(local, radius=10, fill=255)
        img.paste(fill_img, box, mask)
        if shape == "poly": d.polygon(pts, outline=edge, width=6)
        elif shape == "circle": d.ellipse(pts, outline=edge, width=6)
        else: d.rounded_rectangle(pts, radius=10, outline=edge, width=6)
        if SPOT_TEXT[kind] and not busy:
            d.text((x, y), SPOT_TEXT[kind], font=f14, fill=ink(fill), anchor="mm")
        if s.get("label"):
            w = int(d.textlength(s["label"], font=f18)) + 20
            lx, ly = label_box(kind, x, y, w)
            d.rounded_rectangle((lx, ly, lx + w, ly + 30), radius=15, fill=COL[c], outline=ink(c), width=2)
            d.text((lx + w / 2, ly + 15), s["label"], font=f18, fill=ink(c), anchor="mm")
    return img

COL = {"black": BLACK, "white": WHITE, "yellow": YELLOW, "red": RED, "blue": BLUE, "green": GREEN}
PATTERNS = ("none", "stripes", "dots", "checker", "grid")
def ink(c):            # readable text/outline color on top of color c
    return BLACK if c in ("white", "yellow") else WHITE

def board(b):
    """Label board background (keep in sync with drawBoard() in docs/index.html)."""
    if b.get("bgimg"):
        img = get_bg(b["bgimg"])
        img = ImageEnhance.Contrast(ImageEnhance.Color(img).enhance(1.4)).enhance(1.1)
        if b.get("fade"):
            img = Image.blend(img, Image.new("RGB", (W, H), "white"), 0.45)
        pat = "none"
    else:
        img = Image.new("RGB", (W, H), COL[b["bg"]])
        pat = b["pat"]
    d = ImageDraw.Draw(img)
    fg = COL[b["fg"]]
    if pat == "stripes":
        for k in range(-H, W, 40):
            d.polygon([(k, 0), (k + 20, 0), (k + 20 + H, H), (k + H, H)], fill=fg)
    elif pat == "dots":
        for row, y in enumerate(range(15, H, 30)):
            for x in range(15 if row % 2 else 0, W + 15, 30):
                d.ellipse((x - 5, y - 5, x + 5, y + 5), fill=fg)
    elif pat == "checker":
        for y in range(0, H, 40):
            for x in range(0, W, 40):
                if (x // 40 + y // 40) % 2: d.rectangle((x, y, x + 39, y + 39), fill=fg)
    elif pat == "grid":
        for x in range(0, W, 30): d.rectangle((x, 0, x + 1, H), fill=fg)
        for y in range(0, H, 30): d.rectangle((0, y, W, y + 1), fill=fg)
    if b.get("note"):                     # short message, e.g. after a voice request fails
        f = ImageFont.truetype(FONT, 24); words, lines = b["note"].split(), [""]
        for w in words:
            if d.textlength((lines[-1] + " " + w).strip(), font=f) > W - 40: lines.append(w)
            else: lines[-1] = (lines[-1] + " " + w).strip()
        for i, line in enumerate(lines[:8]):
            d.text((W / 2, 260 + i * 34), line, font=f, fill=ink(b["bg"]), anchor="mm")
    if b["title"]:
        tc = b["tc"]
        d.rectangle((0, 0, W, 64), fill=COL[tc])
        d.rectangle((0, 64, W, 67), fill=WHITE if tc == "black" else BLACK)
        d.text((W / 2, 33), b["title"], font=ImageFont.truetype(FONT, 30), fill=ink(tc), anchor="mm")
    return img

def six_color(img):
    pal = Image.new("P", (1, 1)); pal.putpalette(PALETTE + (0,0,0) * 249)
    return img.quantize(palette=pal).convert("RGB")

# ---------- display worker (newest request wins) ----------
state = {"status": "ready", "card": None, "updated": time.time()}
jobs = queue.Queue()
listeners = []          # callables(status_text)
upload = {"path": None, "size": 0, "buf": bytearray(), "chunk_start": 0, "done": threading.Event()}

def set_status(text, card=None):
    state["status"] = text
    if card is not None:
        state["card"] = card
    state["updated"] = time.time()
    log.info("status: %s", text)
    for fn in listeners:
        try: fn(text)
        except Exception: log.exception("listener")

def wait_for_upload(path):
    upload["done"].clear()
    set_status("need-image")
    if not upload["done"].wait(120) or not os.path.exists(path):
        raise RuntimeError("no image")

def get_card(cid, face):
    try:
        return fetch(cid, face)
    except Exception as e:
        log.info("no image from internet (%s), asking phone", e)
    wait_for_upload(cache_path(cid, face))
    return Image.open(cache_path(cid, face)).convert("RGBA")

def bg_path(h):
    return os.path.join(CACHE, f"bg-{h}.img")

def get_bg(h):
    """Board background art, composed on the phone (400x600) and sent once."""
    if not os.path.exists(bg_path(h)):
        wait_for_upload(bg_path(h))
    img = Image.open(bg_path(h)).convert("RGB")
    if img.size != (W, H):
        img = img.resize((W, H), Image.LANCZOS)
    return img

# ---------- the panel ----------
panel = {"epd": None, "drawing": threading.Event(), "present": True}

def get_epd():
    if panel["epd"] is None:
        sys.path.append(LIB)
        from waveshare_epd import epd4in0e
        epd = epd4in0e.EPD()
        def busy_wait(self=epd, cfg=epd4in0e.epdconfig):   # driver waits forever if the panel never answers
            t = time.time()
            while cfg.digital_read(self.busy_pin) == 0:
                if time.time() - t > 60:
                    raise RuntimeError("screen not responding")
                cfg.delay_ms(5)
            cfg.delay_ms(200)
        epd.ReadBusyH = busy_wait
        panel["epd"], panel["cfg"] = epd, epd4in0e.epdconfig
    return panel["epd"]

def watch_panel():
    """Notice when the screen is unplugged or swapped (tested 2026-12-09).
    While the panel is powered off, its BUSY line reads 1 when a screen is connected and 0
    (the Pi's pull-down) when the ribbon is unplugged. A new screen = forget the card."""
    if FAKE: return
    get_epd()
    streak, last = 0, True
    while True:
        time.sleep(0.5)
        if panel["drawing"].is_set():
            streak = 0; continue
        now = panel["cfg"].digital_read(panel["epd"].busy_pin) == 1
        streak = streak + 1 if now != last else 0
        if streak >= 3:                                      # 1.5 s of the same reading
            last, streak = now, 0
            panel["present"] = now
            if not now:
                log.info("screen unplugged")
                state["card"] = None                         # like ending a chat
                set_status("no screen")
            else:
                log.info("screen plugged in (new card, nothing remembered)")
                state["card"] = None
                set_status("new screen")

def worker():
    while True:
        job = jobs.get()
        while not jobs.empty():
            job = jobs.get()
        try:
            set_status("loading")
            if job.get("board"):
                img = draw_spots(board(job), job["spots"])
            else:
                img = draw_spots(draw_badges(fit(get_card(job["id"], job["face"])), job), job["spots"])
            if not FAKE and not panel["present"]:
                raise RuntimeError("no screen plugged in")
            set_status("drawing", job)
            if FAKE:
                six_color(img).save(os.path.join(CACHE, "last.png")); time.sleep(2)
            else:
                epd = get_epd()
                panel["drawing"].set()
                try:
                    epd.init()
                    epd.display(epd.getbuffer(img))
                    epd.sleep()
                finally:
                    time.sleep(0.5); panel["drawing"].clear()
            set_status("done")
            if voice and job.get("id") and job.get("name"):
                voice.remember(job["name"].split(" // ")[0], job["id"])
        except Exception as e:
            log.exception("draw failed")
            set_status("error: " + str(e)[:40])

def clean(msg):
    """Validate a show/board request from the phone."""
    spots = []
    for sp in (msg.get("spots") or [])[:16]:
        if sp.get("kind") not in SPOT: continue
        spots.append({"kind": sp["kind"], "x": max(0, min(W, int(sp["x"]))), "y": max(0, min(H, int(sp["y"]))),
                      "label": str(sp.get("label", ""))[:20],
                      "color": sp.get("color") if sp.get("color") in COL else "black",
                      **({"fill": sp["fill"]} if sp.get("fill") in COL else {}),
                      **({"pat": sp["pat"]} if sp.get("pat") in PATTERNS else {}),
                      **({"pc": sp["pc"]} if sp.get("pc") in COL else {}),
                      **({"art": {k: str(v)[:40] for k, v in sp["art"].items() if k in ("card", "sym", "name")}} if isinstance(sp.get("art"), dict) else {})})
    if msg.get("op") == "board":
        col = lambda k, dflt: msg.get(k) if msg.get(k) in COL else dflt
        return {"board": True, "title": str(msg.get("title", ""))[:24], "spots": spots, "name": str(msg.get("title", ""))[:24],
                "bg": col("bg", "white"), "fg": col("fg", "blue"), "tc": col("tc", "blue"),
                "pat": msg.get("pat") if msg.get("pat") in PATTERNS else "none",
                "bgimg": msg["bgimg"] if re.fullmatch(r"[0-9a-f]{16}", str(msg.get("bgimg", ""))) else None,
                "fade": bool(msg.get("fade")), "note": str(msg.get("note", ""))[:200]}
    job = {"spots": spots, "id": str(uuid.UUID(str(msg["id"]))),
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

def join_wifi(ssid, psk):
    set_status("joining wifi")
    import subprocess
    try:   # Wi-Fi names are case-sensitive; forgive "Spelled with a k" vs "...K"
        seen = subprocess.run(["nmcli", "-t", "-f", "SSID", "dev", "wifi", "list", "--rescan", "yes"], capture_output=True, text=True, timeout=20).stdout.splitlines()
        ssid = next((x for x in seen if x.strip().lower() == ssid.strip().lower()), ssid)
    except Exception: pass
    # Build a fresh profile (a stale one with the same name makes nmcli fail with "property is missing")
    name = "edeck-" + re.sub(r"[^\w-]", "_", ssid)[:40]
    for line in subprocess.run(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"], capture_output=True, text=True).stdout.splitlines():
        cname, _, ctype = line.rpartition(":")
        if ctype == "802-11-wireless":
            got = subprocess.run(["nmcli", "-g", "802-11-wireless.ssid", "con", "show", cname], capture_output=True, text=True).stdout.strip()
            if cname == name or got == ssid:
                subprocess.run(["nmcli", "con", "delete", cname], capture_output=True)
    add = ["nmcli", "con", "add", "type", "wifi", "ifname", "wlan0", "con-name", name, "ssid", ssid,
           "connection.autoconnect", "yes", "connection.autoconnect-priority", "10"]
    if psk: add += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", psk]
    r = subprocess.run(add, capture_output=True, text=True)
    if r.returncode == 0:
        r = subprocess.run(["nmcli", "--wait", "30", "con", "up", name], capture_output=True, text=True)
        if r.returncode != 0: subprocess.run(["nmcli", "con", "delete", name], capture_output=True)
    os.sync()   # the Pi often loses power by being unplugged; make sure the saved network is on the SD card
    log.info("wifi join %s: %s", ssid, "ok" if r.returncode == 0 else r.stderr.strip()[:120])
    set_status("wifi connected" if r.returncode == 0 else "wifi failed: " + (r.stderr.strip().split(":")[-1].strip()[:40] or "error"))

voice = None

def set_ai_key(key):
    import edeck_ai
    try:
        edeck_ai.save_key(key)
    except Exception as e:
        return set_status("ai key failed: " + str(e)[:40])
    set_status("checking ai key")
    err = edeck_ai.check_key()
    set_status("ai ready" if err is None else "ai key failed: " + err)
wifi_list = []

def scan_wifi():
    import subprocess
    set_status("scanning wifi")
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,IN-USE", "dev", "wifi", "list", "--rescan", "yes"],
                             capture_output=True, text=True, timeout=30).stdout
        nets = {}
        for line in out.splitlines():
            parts = re.split(r"(?<!\\):", line)
            if len(parts) < 4 or not parts[0]: continue
            ssid = parts[0].replace("\\:", ":")
            sig = int(parts[1] or 0)
            if ssid not in nets or nets[ssid]["signal"] < sig:
                nets[ssid] = {"ssid": ssid, "signal": sig, "open": parts[2] in ("", "--"), "now": parts[3] == "*"}
        wifi_list[:] = sorted(nets.values(), key=lambda n: -n["signal"])[:15]
        set_status("wifi list ready")
    except Exception as e:
        set_status("wifi failed: scan " + str(e)[:30])

def handle_cmd(msg):
    op = msg.get("op", "show")
    if op in ("show", "board"):
        submit(msg)
    elif op == "scan":
        threading.Thread(target=scan_wifi, daemon=True).start()
    elif op == "wifi":
        ssid, psk = str(msg.get("ssid", ""))[:64], str(msg.get("psk", ""))[:64]
        if not ssid: raise ValueError("no network name")
        threading.Thread(target=join_wifi, args=(ssid, psk), daemon=True).start()
    elif op == "cache":
        if not voice: raise ValueError("voice not running")
        names = [str(n)[:80] for n in (msg.get("names") or [])][:250]
        threading.Thread(target=voice.cache_deck, args=(names,), daemon=True).start()
    elif op == "aikey":           # Anthropic API key for plain-speech understanding (never logged)
        threading.Thread(target=set_ai_key, args=(str(msg.get("key", "")),), daemon=True).start()
    elif op == "listen":          # same as a tap of the Pi's button: start, or stop if already recording
        if voice: voice.on_button(True, "phone")
    elif op == "img":
        size = int(msg["size"])
        if not 0 < size <= 2_000_000: raise ValueError("bad size")
        upload.update(path=upload_path(msg), size=size, buf=bytearray(), chunk_start=0)
        set_status("receiving")
    else:
        raise ValueError("unknown op")

def upload_path(msg):
    key = str(msg.get("key", ""))
    if key.startswith("bg:"):
        h = key[3:]
        if not re.fullmatch(r"[0-9a-f]{16}", h): raise ValueError("bad key")
        return bg_path(h)
    return cache_path(str(uuid.UUID(msg["id"])), "back" if msg.get("face") == "back" else "front")

def save_upload(path, data):
    Image.open(io.BytesIO(data)).verify()
    with open(path, "wb") as f:
        f.write(data)
    log.info("image uploaded (%d bytes) -> %s", len(data), os.path.basename(path))
    upload["done"].set()

def handle_img(value, offset):
    if upload["path"] is None: return
    buf = upload["buf"]
    if offset == 0:                       # a new write (or the first part of a long write)
        upload["chunk_start"] = len(buf)
    pos = upload["chunk_start"] + offset
    buf[pos:pos + len(value)] = value
    if len(buf) >= upload["size"]:
        path, upload["path"] = upload["path"], None
        save_upload(path, bytes(buf[:upload["size"]]))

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
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/upload":
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 2_000_000: raise ValueError("bad size")
                save_upload(upload_path({"key": urllib.parse.parse_qs(u.query)["key"][0]}), self.rfile.read(n))
            except Exception as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"ok": True})
        if self.path != "/api/show":
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            job = submit(json.loads(self.rfile.read(n) or b"{}"))
        except Exception as e:
            return self._json(400, {"error": str(e)})
        self._json(200, {"ok": True, "id": job.get("id")})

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
            self.wbuf = bytearray(); self.chunk_start = 0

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
        # A message may span several writes; each write may itself be a long write (offsets).
        # The phone starts every message with 0x02.
        c = cmd_chr
        if off == 0 and value[:1] == b"\x02":
            c.wbuf = bytearray()
        if off == 0: c.chunk_start = len(c.wbuf)
        pos = c.chunk_start + off
        c.wbuf[pos:pos + len(value)] = value
        try:
            msg = json.loads(bytes(c.wbuf).lstrip(b"\x02").decode())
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
            nets = [[n["ssid"][:32], n["signal"], int(n["open"]), int(n["now"])] for n in wifi_list]
            card = (state["card"] or {}).get("name", "")[:40]
            while True:      # a BLE read tops out at 512 bytes
                blob = json.dumps({"status": state["status"], "name": card, "nets": nets}).encode()
                if len(blob) <= 510 or not nets: break
                nets.pop()
            state_chr.set_value(blob)
        loop.call_soon_threadsafe(_do)
    push.ble = True
    listeners.append(push)
    log.info("ble advertising as EDeck")
    await bus.wait_for_disconnect()

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watch_panel, daemon=True).start()
    threading.Thread(target=run_http, daemon=True).start()
    global voice
    if os.environ.get("EDECK_NO_VOICE") != "1":
        try:
            import edeck_voice
            voice = edeck_voice.Voice(sys.modules[__name__]); voice.start()
        except Exception:
            log.exception("voice disabled")
    if os.environ.get("EDECK_NO_BLE") == "1":
        threading.Event().wait()
    while True:                      # keep BLE alive; retry if BlueZ is not ready yet
        try:
            listeners[:] = [f for f in listeners if not getattr(f, "ble", False)]   # drop the old BLE hook only
            asyncio.run(run_ble())
        except Exception:
            log.exception("ble failed, retrying in 10s")
        time.sleep(10)

if __name__ == "__main__":
    main()

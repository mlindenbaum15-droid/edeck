"""Talk to the EDeck with no phone: press a button, say the card, it draws.

Button: the Pi 5 power button (short press; logind is told to ignore it) or any
key on a USB keypad/button. Mic: first USB capture device. Speech-to-text runs
on the Pi (faster-whisper). The request is parsed the same way as the phone's
"Make a card" (keep in sync with makeFromText() in docs/index.html).
Feedback without a speaker: the green ACT LED blinks while listening, then the
card (or a short message) draws on the screen. With a USB speaker, it beeps and
reads back what it made (espeak-ng).
"""
import difflib, json, logging, os, re, select, subprocess, threading, time, urllib.parse, urllib.request
import numpy as np

log = logging.getLogger("edeck.voice")
MODEL = os.environ.get("EDECK_STT_MODEL", "base.en")
MODELS_DIR = "/opt/edeck/models"
PROMPT = "Magic: The Gathering card names. With a D6 stun counter. D20 for life. Token. Tapped."
UA = {"User-Agent": "EDeckDemo/0.4", "Accept": "application/json"}

class Voice:
    def __init__(self, server):
        self.s = server               # the edeck_server module (submit, set_status, CACHE, ...)
        self.busy = threading.Lock()
        self.recording, self.stop_rec = threading.Event(), threading.Event()
        self.pressed_at = self.rec_started = 0.0
        self.model = None
        self.index_path = os.path.join(server.CACHE, "index.json")      # card name -> scryfall id we have pictures of
        self.names_path = os.path.join(server.CACHE, "card-names.json")  # every card name, for offline matching
        try: self.index = json.load(open(self.index_path))
        except Exception: self.index = {}
        try: self.names = json.load(open(self.names_path))
        except Exception: self.names = []

    # ---------- startup ----------
    def start(self):
        self.leds("starting")
        self.s.listeners.append(self.on_status)
        threading.Thread(target=self._load_model, daemon=True).start()
        threading.Thread(target=self._buttons, daemon=True).start()
        threading.Thread(target=self._names_refresh, daemon=True).start()

    def _load_model(self):
        import glob
        from faster_whisper import WhisperModel
        logging.getLogger("httpx").setLevel(logging.WARNING)
        threads = int(os.environ.get("EDECK_STT_THREADS", "2"))
        while self.model is None:
            t = time.time()
            try:
                snaps = glob.glob(f"{MODELS_DIR}/models--Systran--faster-whisper-{MODEL}/snapshots/*/model.bin")
                src = os.path.dirname(snaps[0]) if snaps else MODEL     # saved copy works with no internet
                self.model = WhisperModel(src, device="cpu", compute_type="int8", cpu_threads=threads, download_root=MODELS_DIR)
                log.info("speech model %s ready in %.0fs (%s)", MODEL, time.time() - t, "saved copy" if snaps else "downloaded")
            except Exception:
                log.exception("speech model failed to load, retrying in 20s")
                time.sleep(20)
        self.leds("idle")

    def _names_refresh(self):
        if self.names and time.time() - os.path.getmtime(self.names_path) < 7 * 86400:
            return
        try:
            d = self._api("https://api.scryfall.com/catalog/card-names")
            self.names = d["data"]
            json.dump(self.names, open(self.names_path, "w"))
            log.info("card name list saved (%d names)", len(self.names))
        except Exception as e:
            log.info("card name list not refreshed (%s)", e)

    # ---------- buttons ----------
    def _buttons(self):
        import evdev
        from evdev import ecodes
        devs, last_scan, last_press = {}, 0, 0
        while True:
            if time.time() - last_scan > 5:          # pick up USB buttons plugged in later
                last_scan = time.time()
                for path in evdev.list_devices():
                    if path in devs: continue
                    try:
                        d = evdev.InputDevice(path)
                        keys = d.capabilities().get(ecodes.EV_KEY, [])
                        if "hdmi" in d.name.lower() or not keys: d.close(); continue
                        devs[path] = d
                        log.info("listening for button presses on %s", d.name)
                    except Exception: pass
            if not devs:
                time.sleep(2); continue
            r, _, _ = select.select(list(devs.values()), [], [], 2)
            for d in r:
                try:
                    for ev in d.read():
                        if ev.type != ecodes.EV_KEY or ev.value == 2: continue
                        self.on_button(ev.value == 1, d.name)
                except OSError:                      # unplugged
                    devs.pop(d.path, None)

    # Button rules (exact control, no guessing when you're done):
    #   tap = start recording, tap again = stop.
    #   hold = record while held, stop on release (push-to-talk; best on a USB button,
    #          since holding the Pi's own power button for ~5 s forces it off).
    def on_button(self, down, name):
        now = time.time()
        if down:
            if self.recording.is_set():                  # second tap: stop
                if now - self.rec_started > 0.4: self.stop_rec.set()
                return
            if self.busy.locked(): return                # still drawing the last one
            log.info("button down on %s", name)
            self.pressed_at = now
            threading.Thread(target=self.handle_press, daemon=True).start()
        else:
            if self.recording.is_set() and now - self.pressed_at > 0.7:   # held: push-to-talk release
                log.info("button released after %.1fs", now - self.pressed_at)
                self.stop_rec.set()

    # ---------- feedback ----------
    # LEDs (Matt: like a camcorder): red on only while recording. Everything else dark.
    def _w(self, led, name, val):
        try: open(f"/sys/class/leds/{led}/{name}", "w").write(val)
        except Exception: pass

    def _solid(self, led, on):
        self._w(led, "trigger", "none"); self._w(led, "brightness", "1" if on else "0")

    def leds(self, state):
        self._solid("ACT", False)
        self._solid("PWR", state == "listening")

    def on_status(self, text):
        if self.model is None and text in ("ready", "done"): return self.leds("starting")
        if text == "listening": self.leds("listening")
        elif text in ("ready", "done", "wifi connected") or text.startswith("saved "): self.leds("idle")
        elif text.startswith("error") or text.startswith("wifi failed"): self.leds("error")
        else: self.leds("working")

    def _speaker(self):
        try:
            out = subprocess.run(["aplay", "-l"], capture_output=True, text=True).stdout
            m = re.search(r"card (\d+):.*USB", out, re.I) or re.search(r"card (\d+):(?!.*vc4hdmi).*", out)
            return f"plughw:{m.group(1)},0" if m else None
        except Exception: return None

    def beep(self, freq=880, ms=120):
        dev = self._speaker()
        if not dev: return
        t = np.arange(int(16000 * ms / 1000)) / 16000
        pcm = (np.sin(2 * np.pi * freq * t) * 0.3 * 32767).astype(np.int16).tobytes()
        subprocess.run(["aplay", "-q", "-D", dev, "-f", "S16_LE", "-r", "16000", "-c", "1"], input=pcm)

    def say(self, text):
        dev = self._speaker()
        if not dev: return
        wav = subprocess.run(["espeak-ng", "--stdout", text], capture_output=True).stdout
        subprocess.run(["aplay", "-q", "-D", dev], input=wav)

    # ---------- microphone ----------
    def _mic(self):
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True).stdout
        m = re.search(r"card (\d+):", out)
        return f"plughw:{m.group(1)},0" if m else None

    def record(self, max_s=30.0):
        """Record until the button says stop (tap again, or let go after holding), 30 s at most."""
        dev = self._mic()
        if not dev: raise RuntimeError("no microphone plugged in")
        p = subprocess.Popen(["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"], stdout=subprocess.PIPE)
        frames, t0 = [], time.time()
        self.stop_rec.clear(); self.rec_started = t0; self.recording.set()
        try:
            while time.time() - t0 < max_s and not self.stop_rec.is_set():
                data = p.stdout.read(1600 * 2)            # 0.1 s
                if not data: break
                frames.append(np.frombuffer(data, np.int16).astype(np.float32) / 32768)
        finally:
            self.recording.clear(); p.terminate()
        if not frames: return None
        audio = np.concatenate(frames)
        return audio if float(np.sqrt(np.mean(audio * audio))) > 0.003 else None    # silence: nothing said

    def transcribe(self, audio):
        for _ in range(180):
            if self.model: break
            time.sleep(1)
        if not self.model: raise RuntimeError("still starting up, try again in a minute")
        segs, _ = self.model.transcribe(audio, beam_size=3, language="en", initial_prompt=PROMPT, vad_filter=False)
        return " ".join(s.text for s in segs).strip()

    # ---------- the button press ----------
    def handle_press(self):
        if not self.busy.acquire(blocking=False): return
        try:
            if self.model is None:
                self.leds("error"); return          # still starting: LED says so, nothing to draw
            self.beep(880)
            self.s.set_status("listening")
            audio = self.record()
            self.beep(660)
            if audio is None:
                self.s.set_status("ready"); self.leds("error"); return
            self.s.set_status("thinking")
            t = time.time(); text = self.transcribe(audio)
            log.info("heard %r (%.1fs)", text, time.time() - t)
            if not text:
                self.s.set_status("ready"); self.leds("error"); return
            job, spoken = self.make(text)
            self.s.submit(job)
            self.say(spoken)
        except Exception as e:
            log.exception("voice failed")
            self.s.submit({"op": "board", "title": "Try again", "tc": "red", "bg": "white",
                           "spots": [], "note": str(e)[:80]})
            self.leds("error")
            self.say("Sorry. " + str(e))
        finally:
            self.busy.release()

    # ---------- understanding the request (same rules as the phone) ----------
    NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "eight": 8, "ten": 10, "twelve": 12, "twenty": 20}
    TAGS = ["Tapped", "Stun", "Flying", "Trample", "Haste", "Deathtouch", "Lifelink", "Vigilance", "First strike",
            "Hexproof", "Indestructible", "Menace", "Summoning sick"]
    LABEL_COLOR = [(r"\+1/\+1", "green"), (r"-1/-1", "red"), (r"stun", "yellow"), (r"poison", "black"), (r"shield", "blue"),
                   (r"loyal", "black"), (r"life", "red"), (r"energy", "yellow"), (r"experience", "blue"), (r"charge", "blue"),
                   (r"time|age|fade", "white"), (r"oil", "black")]
    COLOR_WORDS = {"red": "red", "blue": "blue", "green": "green", "yellow": "yellow", "black": "black", "white": "white",
                   "purple": "blue", "violet": "blue", "navy": "blue", "teal": "green", "orange": "red", "pink": "red",
                   "gold": "yellow", "golden": "yellow", "gray": "white", "grey": "white", "silver": "white"}
    CARD_SLOTS = [(110, 205), (290, 205), (110, 430), (290, 430), (200, 310), (200, 520)]
    BOARDS = {"counter tray": "Counter tray", "commander damage": "Commander damage", "mana pool": "Mana pool",
              "player mat": "Player mat", "life": "Life (2 dice)"}

    def _normalize(self, t):
        t = " " + t.lower() + " "
        t = re.sub(r"plus one\s*(slash|/)?\s*plus one|\+1\s*(slash|/|\s)\s*\+1|plus 1\s*plus 1", " +1/+1 ", t)
        t = re.sub(r"minus one\s*(slash|/)?\s*minus one|-1\s*(slash|/|\s)\s*-1|minus 1\s*minus 1", " -1/-1 ", t)
        t = re.sub(r"\b(?:d|dee|die|the)[\s.-]*(4|four|6|six|8|eight|10|ten|12|twelve|20|twenty)\b",
                   lambda m: f" d{self.NUM.get(m.group(1), m.group(1))} ", t)
        return re.sub(r"\s+", " ", t)

    def _extra(self, part, out):
        p = self._normalize(part)
        if re.search(r"\bd20\b", p): kind = "d20"
        elif re.search(r"\bd(4|6|8|10|12)\b", p) or re.search(r"\b(die|dice|counters?)\b", p):
            kind = "d6s" if re.search(r"\b(mini|small|little|tiny)\b", p) else "d6"
        elif re.search(r"\b(bead|beads|pip|marker|glass)\b", p): kind = "pip"
        else: kind = None
        # a color for the spot: "purple ... counter" (the screen has 6 colors, so purple -> blue, orange -> red, ...)
        said_color = None
        for word, c in self.COLOR_WORDS.items():
            if re.search(rf"\b{word}\b", p): said_color = c; p = re.sub(rf"\b{word}\b", " ", p); break
        pat = next((v for rx, v in [(r"\bchecker(ed|board)?\b", "checker"), (r"\bstripe[sd]?\b", "stripes"),
                                     (r"\b(dotted|dots|polka dots?)\b", "dots"), (r"\b(plaid|grid)\b", "grid")] if re.search(rx, p)), None)
        p = re.sub(r"\b(checker(ed|board)?|plaid|grid|stripe[sd]?|dotted|dots|polka dots?|patterned)\b", " ", p)
        # "labeled as stun counters" / "called poison" / "that says energy": the label is what follows
        m = re.search(r"\b(?:label(?:l?ed)?|called|named|that says|saying|reading)\s+(?:as\s+|it\s+)?(.+)$", p)
        rest = m.group(1) if m else p
        label = re.sub(r"\b(d\d+|a|an|the|one|two|three|some|with|for|of|to|track|tracking|die|dice|counters?|spot|box|space|"
                       r"mini|small|little|tiny|bead|beads|pip|marker|glass|put|add|on|it|please|labeled|labelled|as)\b", " ", rest)
        label = re.sub(r"[.!?]", "", re.sub(r"\s+", " ", label)).strip()
        if kind:
            L = label if "/" in label else label.title()
            color = said_color or next((c for rx, c in self.LABEL_COLOR if re.search(rx, L, re.I)), "black")
            out["spots"].append({"kind": kind, "label": L[:20], "color": color, **({"pat": pat, "pc": color, "fill": "white"} if pat else {})})
        elif label:
            out["tags"].append(next((t for t in self.TAGS if t.lower() == label), label.title()[:16]))

    CARD_POS = {"top-left": (110, 205), "top-right": (290, 205), "middle-left": (110, 330), "middle-right": (290, 330),
                "center": (200, 310), "bottom-left": (110, 430), "bottom-right": (290, 430), "bottom-center": (200, 520)}
    BOARD_POS = {"top-left": (110, 160), "top-right": (290, 160), "middle-left": (110, 330), "middle-right": (290, 330),
                 "center": (200, 330), "bottom-left": (110, 500), "bottom-right": (290, 500), "bottom-center": (200, 500)}
    BOARD_SLOTS = [(110, 160), (290, 160), (110, 330), (290, 330), (110, 500), (290, 500)]

    def make(self, text):
        """AI understanding when a key is set and it's online; the fixed rules otherwise."""
        try:
            import edeck_ai
            if edeck_ai.has_key():
                current = self.s.state.get("card")           # what's on the screen now, for "move it down" etc.
                return self._make_ai(text, edeck_ai.plan(text, current), current)
        except Exception as e:
            log.warning("AI understanding failed (%s), using the fixed rules", e)
        return self._make_rules(text)

    def _place(self, spots, named, slots):
        used = []
        for sp in spots:
            pos = named.get(sp.pop("position", "auto"))
            if pos is None or pos in used:
                pos = next((p for p in slots if p not in used), slots[len(used) % len(slots)])
            used.append(pos); sp["x"], sp["y"] = pos
        return spots

    def _make_ai(self, text, p, current=None):
        spots = []
        for sp in p["spots"][:8]:
            r = {"d6": 57, "d6s": 43, "d20": 75, "pip": 36}[sp["kind"]]
            spot = {"kind": sp["kind"], "label": sp["label"][:20], "color": sp["color"], "fill": sp["fill"],
                    "pat": sp["pattern"], "pc": sp["pattern_color"],
                    "x": max(r, min(400 - r, int(sp["x"]))), "y": max(r, min(600 - r, int(sp["y"])))}
            if sp["art_kind"] == "symbol" and sp["art"]:
                spot["art"] = {"sym": re.sub(r"[^A-Z0-9]", "", sp["art"].upper())[:6]}
            elif sp["art_kind"] == "card" and sp["art"]:
                old = next((o.get("art") for o in (current or {}).get("spots") or [] if (o.get("art") or {}).get("name", "").lower() == sp["art"].lower()), None)
                try:
                    found = old or (lambda c: {"card": c["id"], "name": c["name"]})(self._find(sp["art"]))
                    spot["art"] = {"card": found["card"], "name": found["name"]}
                except Exception as e:
                    log.info("no art for %r: %s", sp["art"], e)
            spots.append(spot)
        spoken = p.get("spoken") or "Done"
        if p.get("note"): log.info("ai note: %s", p["note"])
        if p["mode"] == "board":
            b = p["board"]
            return ({"op": "board", "title": b["title"][:24], "bg": b["background"], "pat": b["pattern"],
                     "fg": b["pattern_color"], "tc": b["title_color"],
                     "spots": spots}, spoken)
        cur = current or {}
        if p.get("action") == "edit" and cur.get("id") and p["card"].lower() == (cur.get("name") or "").lower():
            card = {"id": cur["id"], "name": cur["name"], "card_faces": [1, 2] if p["back_face"] or cur.get("face") == "back" else None}
        else:
            name = p["card"] + (" token" if p["is_token"] and "token" not in p["card"].lower() else "")
            card = self._find(name)
        face = "back" if p["back_face"] and card.get("card_faces") and not card.get("image_uris") else "front"
        job = {"op": "show", "id": card["id"], "face": face, "name": card["name"], "counters": {},
               "tags": [t[:16] for t in p["tags"][:6]], "spots": spots}
        return job, spoken

    def _make_rules(self, text):
        back = re.compile(r"\b(on )?(the )?(back|flip(ped)?|other) (side|face)( of)?\b|\b(transformed|flipped)\b", re.I)
        is_back = bool(back.search(text)); text = back.sub(" ", text)
        low = text.lower()
        for key, name in self.BOARDS.items():
            if key in low and re.search(r"\b(board|tray|mat)\b", low):
                who = re.search(r"\bfor ([a-z][\w' ]{0,20})$", text.strip(" ."), re.I)
                return ({"op": "board", "board_template": name, "title": who.group(1).title() if who else name,
                         **self._board_template(name)}, f"{name} board")
        parts = [x for x in re.split(r"\s*(?:,|\bwith\b|\band\b|\balso\b|\bplus\b(?! ?(?:one|1)))\s*", text.strip(" ."), flags=re.I) if x and x.strip()]
        out = {"spots": [], "tags": []}
        name = re.sub(r"^\s*(i want|i need|give me|make me|make|show me|show|put up|let me have|can i get|i'?d like)\s+", "", parts.pop(0) if parts else "", flags=re.I)
        name = re.sub(r"^((a|an|the|of)\s+)+", "", name, flags=re.I).strip(" .")
        for p in parts: self._extra(p, out)
        card = self._find(name)
        face = "back" if is_back and card.get("card_faces") and not card.get("image_uris") else "front"
        for i, sp in enumerate(out["spots"]):
            sp["x"], sp["y"] = self.CARD_SLOTS[i % len(self.CARD_SLOTS)]
        job = {"op": "show", "id": card["id"], "face": face, "name": card["name"], "counters": {}, "tags": out["tags"], "spots": out["spots"]}
        spoken = card["name"].split(" // ")[0] + "".join(f", {s['kind'].replace('d6s', 'mini d6')} {s['label']}" for s in out["spots"])
        return job, spoken

    def _board_template(self, name):
        two = lambda kind, items, ys: [{"kind": kind, "x": 290 if i % 2 else 110, "y": ys[i // 2], "label": l, "color": c} for i, (l, c) in enumerate(items)]
        T = {
            "Counter tray": dict(bg="white", pat="dots", fg="blue", tc="blue", spots=two("d6", [("+1/+1", "green"), ("-1/-1", "red"), ("Poison", "black"), ("Energy", "yellow"), ("Experience", "blue"), ("Stun", "white")], [150, 320, 490])),
            "Commander damage": dict(bg="black", pat="stripes", fg="red", tc="red", spots=two("d20", [("Opponent 1", "blue"), ("Opponent 2", "green"), ("Opponent 3", "yellow"), ("Opponent 4", "white")], [175, 420])),
            "Mana pool": dict(bg="white", pat="dots", fg="black", tc="black", spots=two("d6", [("White", "white"), ("Blue", "blue"), ("Black", "black"), ("Red", "red"), ("Green", "green"), ("Colorless", "yellow")], [150, 320, 490])),
            "Player mat": dict(bg="blue", pat="grid", fg="white", tc="yellow", spots=[{"kind": "d20", "x": 200, "y": 175, "label": "Life", "color": "red"}] + two("d6", [("Poison", "green"), ("Energy", "yellow")], [360]) + [{"kind": "pip", "x": 200, "y": 520, "label": "Day / Night", "color": "black"}]),
            "Life (2 dice)": dict(bg="white", pat="checker", fg="red", tc="red", spots=[{"kind": "d6", "x": 110, "y": 200, "label": "Tens", "color": "black"}, {"kind": "d20", "x": 290, "y": 200, "label": "Ones", "color": "black"}]),
        }
        return T[name]

    # ---------- finding the card: online (Scryfall) or offline (cards saved on the Pi) ----------
    def _api(self, url):
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=6) as r:
            return json.loads(r.read())

    def remember(self, name, cid):
        if name and cid:
            self.index[name.lower()] = cid
            try: json.dump(self.index, open(self.index_path, "w"))
            except Exception: pass

    def _find(self, name):
        if not name: raise RuntimeError("didn't hear a card name")
        token = re.search(r"\btokens?\b", name, re.I)
        try:
            if not token:
                try:
                    c = self._api("https://api.scryfall.com/cards/named?" + urllib.parse.urlencode({"fuzzy": name}))
                    self.remember(c["name"], c["id"]); return c
                except urllib.error.HTTPError:
                    pass
            words = re.sub(r"\btokens?\b", " ", name, flags=re.I).split()
            colors = {"white": "w", "blue": "u", "black": "b", "red": "r", "green": "g", "colorless": "c"}
            def term(w):
                pt = re.fullmatch(r"(\d+)/(\d+)", w)
                if pt: return f"pow={pt.group(1)} tou={pt.group(2)}"
                return f"c={colors[w.lower()]}" if w.lower() in colors else f"t:{w}"
            queries = ["t:token " + " ".join(map(term, words)), "t:token " + " ".join(words)] if token else [name]
            for q in queries:
                try:
                    d = self._api("https://api.scryfall.com/cards/search?" + urllib.parse.urlencode({"q": q, "order": "released", "dir": "desc"}))
                except urllib.error.HTTPError as e:
                    if e.code == 404: continue
                    raise
                c = d["data"][0]; self.remember(c["name"], c["id"]); return c
            # speech often mangles names ("Lighting mode"): closest real card name
            lower = {n.lower(): n for n in self.names}
            best = difflib.get_close_matches(name.lower(), list(lower), n=1, cutoff=0.55)
            if best:
                c = self._api("https://api.scryfall.com/cards/named?" + urllib.parse.urlencode({"exact": lower[best[0]]}))
                self.remember(c["name"], c["id"]); return c
            raise RuntimeError(f"no card called {name}")
        except (urllib.error.URLError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                raise RuntimeError(f"no card called {name}")
            log.info("offline, matching %r against saved cards", name)
        # offline: best match among cards whose picture is saved on the Pi
        saved = list(self.index)
        m = difflib.get_close_matches(name.lower(), saved, n=1, cutoff=0.5)
        if m:
            cid = self.index[m[0]]
            return {"id": cid, "name": m[0].title()}
        known = difflib.get_close_matches(name.lower(), [n.lower() for n in self.names], n=1, cutoff=0.6)
        if known:
            raise RuntimeError(f"{known[0].title()} needs internet the first time")
        raise RuntimeError(f"no saved card like {name}")

    # ---------- deck download for offline play ----------
    def cache_deck(self, names):
        names = [re.sub(r"^\s*\d+x?\s+", "", n).split(" (")[0].strip() for n in names if n.strip()]
        names = list(dict.fromkeys(n for n in names if n))[:250]
        done = 0
        for i in range(0, len(names), 75):
            batch = names[i:i + 75]
            req = urllib.request.Request("https://api.scryfall.com/cards/collection", method="POST",
                                         data=json.dumps({"identifiers": [{"name": n} for n in batch]}).encode(),
                                         headers={**UA, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                found = json.loads(r.read())["data"]
            for c in found:
                try:
                    self.s.fetch(c["id"], "front", timeout=20)
                    if c.get("card_faces") and not c.get("image_uris"):
                        self.s.fetch(c["id"], "back", timeout=20)
                    self.remember(c["name"], c["id"])
                    for f in c.get("card_faces") or []: self.remember(f["name"], c["id"])
                except Exception as e:
                    log.info("could not save %s: %s", c.get("name"), e)
                done += 1
                self.s.set_status(f"saving deck {done}/{len(names)}")
                time.sleep(0.1)
        self.s.set_status(f"saved {done} cards")

"""Plain-speech understanding for EDeck with Claude.

The Pi turns speech into text (Whisper), then asks Claude to turn that text into
a drawing plan that fits what the screen can do. The Pi still looks the card up
on Scryfall and draws it. If there's no API key or no internet, the caller falls
back to the fixed rules in edeck_voice.py.

Key: stored in /opt/edeck/anthropic_key (root only), set from the phone app (⚙).
"""
import json, logging, os

log = logging.getLogger("edeck.ai")
KEY_PATH = "/opt/edeck/anthropic_key"
MODEL = os.environ.get("EDECK_AI_MODEL", "claude-opus-5-5")

COLORS = ["black", "white", "yellow", "red", "blue", "green"]
SPOT_KINDS = ["d6", "d6s", "d20", "pip"]
POSITIONS = ["auto", "top-left", "top-right", "middle-left", "middle-right", "center", "bottom-left", "bottom-right", "bottom-center"]
PATTERNS = ["none", "stripes", "dots", "checker", "grid"]

SYSTEM = f"""You turn a spoken request from a Magic: The Gathering player into a drawing plan for EDeck,
a 4-inch 400x600 e-paper card screen. The words came from speech recognition, so card names may be
misheard ("Cranko mob boss" means "Krenko, Mob Boss"); always give the real, exact card name.

What the screen can draw:
- One card (Scryfall image), optionally its back face, with keyword tags (short pills such as Tapped,
  Flying, Stun, Summoning sick) and dice spots.
- Or a label board (no card): a title, a background color and pattern, and dice spots.
- Dice spots are empty boxes where the player sets a physical die or token, with a short label under
  them. Kinds: d6 (16 mm die), d6s (12 mm mini die), d20, pip (a bead or token). A "counter" the player
  tracks with a die is a dice spot (d6 unless they say otherwise); the label says what it counts.
- Inside a spot (where the die sits) can be a solid fill color, a pattern (stripes, dots, checker, grid)
  in a second color, or art: a card's artwork (art_kind "card", art = an exact card name, for example a
  creature's face) or a Magic symbol (art_kind "symbol", art = one of W U B R G C E T Q PW CHAOS P S TK).
  "color" is the border and label pill. Default fills unless the player says otherwise: health or life
  blue, +1/+1 green, -1/-1 red, anything else white. Keep fill, pattern and art unchanged on edits
  unless asked.
- Only 6 colors exist: {", ".join(COLORS)}. Map other colors to the closest one (purple -> blue,
  orange or pink -> red, gold -> yellow, gray or silver -> white). 
- Labels are at most 20 characters, tags at most 16, titles at most 24. Use the player's words, trimmed.

Layout (pixels, screen is 400 wide x 600 tall, origin top-left). A card fills x 0-400, y 21-579:
its name bar is y 30-75, the art box about y 80-330, the type line about y 335-360, the rules text box
about y 365-545, and the power/toughness box is at the bottom right (x 300-390, y 505-550).
A board has its title band at y 0-68; the rest is free. Spot sizes (width and height): d6 114, d6s 86,
d20 150, pip 72. Each spot's label pill sits 6 px under it, 30 px tall (above it if near the bottom).
Give each spot's center as x, y. Keep spots fully on screen and not overlapping each other.
Default placement on a card: over the art box (it hides the art but keeps the rules text readable).

Context: you may be shown what is on the screen right now. If the request changes that ("move the stun
counter down", "make it red", "add a D20 for life", "flip it"), set action "edit" and return the whole
updated plan: keep everything they didn't mention exactly as it is (same card, labels, colors,
positions). If they ask for something new, set action "new".

Choose "card" unless they clearly ask for a board, tray, mat or tracker with no card on it.
For tokens, set is_token and put the token's description (for example "2/2 black Zombie") in card.
If they want something the screen can't do, do the closest thing and explain it in one short sentence
in "note"; otherwise leave note empty. "spoken" is a short confirmation read aloud, under 15 words."""

SPOT = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": SPOT_KINDS},
        "label": {"type": "string"},
        "color": {"type": "string", "enum": COLORS},
        "fill": {"type": "string", "enum": COLORS, "description": "Color inside the spot, under the die"},
        "pattern": {"type": "string", "enum": PATTERNS},
        "pattern_color": {"type": "string", "enum": COLORS},
        "art_kind": {"type": "string", "enum": ["none", "card", "symbol"]},
        "art": {"type": "string", "description": "Card name whose art fills the spot, or a Scryfall symbol code; empty if none"},
        "x": {"type": "integer"},
        "y": {"type": "integer"},
    },
    "required": ["kind", "label", "color", "fill", "pattern", "pattern_color", "art_kind", "art", "x", "y"],
    "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["new", "edit"]},
        "mode": {"type": "string", "enum": ["card", "board"]},
        "card": {"type": "string", "description": "Exact card name, or a token description; empty for a board"},
        "is_token": {"type": "boolean"},
        "back_face": {"type": "boolean"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "spots": {"type": "array", "items": SPOT},
        "board": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "background": {"type": "string", "enum": COLORS},
                "pattern": {"type": "string", "enum": PATTERNS},
                "pattern_color": {"type": "string", "enum": COLORS},
                "title_color": {"type": "string", "enum": COLORS},
            },
            "required": ["title", "background", "pattern", "pattern_color", "title_color"],
            "additionalProperties": False,
        },
        "note": {"type": "string"},
        "spoken": {"type": "string"},
    },
    "required": ["action", "mode", "card", "is_token", "back_face", "tags", "spots", "board", "note", "spoken"],
    "additionalProperties": False,
}


def has_key():
    return os.path.exists(KEY_PATH) and os.path.getsize(KEY_PATH) > 20


def save_key(key):
    key = key.strip()
    if not key.startswith("sk-ant-"):
        raise ValueError("that doesn't look like an Anthropic API key")
    fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    os.sync()


def _client():
    import anthropic
    return anthropic.Anthropic(api_key=open(KEY_PATH).read().strip(), timeout=25.0, max_retries=1)


def check_key():
    """A tiny request to confirm the key works. Returns None, or a short error."""
    import anthropic
    try:
        _client().messages.create(model=MODEL, max_tokens=16, output_config={"effort": "low"},
                                  messages=[{"role": "user", "content": "Say OK."}])
        return None
    except anthropic.AuthenticationError:
        return "key rejected"
    except anthropic.PermissionDeniedError:
        return "key has no access"
    except anthropic.APIConnectionError:
        return "no internet"
    except anthropic.APIStatusError as e:
        return f"error {e.status_code}"


def describe(job):
    """What's on the screen now, in the plan's own terms, for follow-up edits."""
    if not job:
        return "Nothing yet."
    spots = []
    for sp in job.get("spots") or []:
        art = sp.get("art") or {}
        spots.append({"kind": sp.get("kind"), "label": sp.get("label"), "color": sp.get("color"), "fill": sp.get("fill") or "auto",
                      "pattern": sp.get("pat") or "none", "pattern_color": sp.get("pc") or "black",
                      "art_kind": "card" if art.get("card") else "symbol" if art.get("sym") else "none",
                      "art": art.get("name") or art.get("sym") or "", "x": sp.get("x"), "y": sp.get("y")})
    if job.get("board"):
        return json.dumps({"mode": "board", "board": {"title": job.get("title"), "background": job.get("bg"), "pattern": job.get("pat"),
                           "pattern_color": job.get("fg"), "title_color": job.get("tc")}, "spots": spots})
    return json.dumps({"mode": "card", "card": job.get("name"), "back_face": job.get("face") == "back",
                       "tags": job.get("tags") or [], "spots": spots})


def plan(text, current=None):
    """Ask Claude for a drawing plan. Returns a dict matching SCHEMA, or raises."""
    resp = _client().beta.messages.create(
        model=MODEL,
        max_tokens=2000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",                   # if a safety check declines, another model answers
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": f"On the screen now: {describe(current)}\n\nSpoken request: {text}"}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("the AI declined that request")
    out = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(out)
    log.info("ai plan (%s in / %s out tokens): %s", resp.usage.input_tokens, resp.usage.output_tokens, out[:300])
    return data

"""Renders a story dict + per-line audio into a vertical 1080x1920 MP4.

Everything is drawn procedurally with Pillow (original blocky avatars and
scenes, no third-party art), then piped to ffmpeg.
"""
import math
import random
import re
import subprocess
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
FPS = 24
PAN = 220                  # extra background width used for a slow camera pan
GROUND_Y = 1330            # horizon line
FEET_Y = 1650              # where characters stand
LINE_GAP = 0.22            # silence between lines (s)
SCENE_GAP = 0.45           # extra silence between scenes (s)
END_CARD = 1.8             # seconds

ROOT = Path(__file__).resolve().parent.parent
FONT_DIR = ROOT / "assets" / "fonts" / "headline"


@lru_cache(maxsize=None)
def font(size, name="LuckiestGuy-Regular.ttf"):
    try:
        return ImageFont.truetype(str(FONT_DIR / name), size)
    except OSError:
        return ImageFont.truetype(str(ROOT / "assets" / "fonts" / "roboto.ttf"), size)


def hex_rgb(value, default=(200, 200, 200)):
    try:
        v = value.strip().lstrip("#")
        return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return default


def shade(rgb, f):
    return tuple(max(0, min(255, int(c * f))) for c in rgb)


def clean_text(text):
    # The font has no emoji; keep plain printable characters.
    return re.sub(r"[^\x20-\x7E\u2019\u2018\u201C\u201D\u2014\u2026]", "", text).strip()


# --------------------------------------------------------------------------
# Backgrounds
# --------------------------------------------------------------------------

def _gradient(draw, w, top, bottom, y0, y1):
    for y in range(y0, y1):
        t = (y - y0) / max(1, y1 - y0)
        draw.line([(0, y), (w, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)))


def _sky(draw, w, night, rng, space=False):
    if space:
        _gradient(draw, w, (5, 5, 20), (25, 15, 50), 0, GROUND_Y)
    elif night:
        _gradient(draw, w, (10, 14, 45), (45, 50, 110), 0, GROUND_Y)
    else:
        _gradient(draw, w, (80, 170, 255), (190, 230, 255), 0, GROUND_Y)
    if night or space:
        for _ in range(140):
            x, y = rng.randint(0, w), rng.randint(0, GROUND_Y - 200)
            r = rng.choice([1, 2, 2, 3])
            draw.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 230))
        draw.ellipse([w - 360, 140, w - 200, 300], fill=(245, 245, 220))
        draw.ellipse([w - 330, 130, w - 180, 280], fill=(10, 14, 45) if not space else (5, 5, 20))
    else:
        draw.ellipse([120, 140, 300, 320], fill=(255, 230, 90))
        for _ in range(4):
            x, y = rng.randint(0, w - 300), rng.randint(250, 650)
            for dx, dy, s in ((0, 30, 90), (70, 0, 110), (160, 30, 90)):
                draw.rectangle([x + dx, y + dy, x + dx + s * 1.3, y + dy + s * 0.7], fill=(255, 255, 255))


def _baseplate(draw, w, color, studs=True):
    draw.rectangle([0, GROUND_Y, w, H], fill=color)
    if studs:
        dark = shade(color, 0.88)
        for y in range(GROUND_Y + 30, H, 70):
            for x in range(-35 + (y // 70 % 2) * 35, w, 70):
                draw.ellipse([x, y, x + 26, y + 12], fill=dark)


def _block_house(draw, x, base, wall, roof, rng, w=300, h=280):
    draw.rectangle([x, base - h, x + w, base], fill=wall, outline=shade(wall, 0.7), width=5)
    draw.polygon([(x - 30, base - h), (x + w / 2, base - h - 150), (x + w + 30, base - h)], fill=roof)
    draw.rectangle([x + w / 2 - 40, base - 130, x + w / 2 + 40, base], fill=(110, 70, 40))
    for wx in (x + 30, x + w - 100):
        draw.rectangle([wx, base - h + 50, wx + 70, base - h + 120], fill=(170, 220, 255), outline=(255, 255, 255), width=6)


def _tree(draw, x, base, rng, h=None):
    h = h or rng.randint(260, 380)
    draw.rectangle([x - 22, base - h * 0.45, x + 22, base], fill=(120, 80, 45))
    g = rng.choice([(60, 160, 70), (45, 140, 60), (80, 175, 80)])
    draw.rectangle([x - 110, base - h, x + 110, base - h * 0.4], fill=g, outline=shade(g, 0.75), width=5)
    draw.rectangle([x - 70, base - h - 70, x + 70, base - h + 10], fill=shade(g, 1.1))


def _building(draw, x, base, rng, night):
    w, h = rng.randint(180, 280), rng.randint(500, 900)
    col = rng.choice([(90, 100, 120), (130, 110, 100), (70, 80, 110), (150, 150, 160)])
    draw.rectangle([x, base - h, x + w, base], fill=col, outline=shade(col, 0.7), width=5)
    for wy in range(base - h + 40, base - 60, 80):
        for wx in range(x + 25, x + w - 40, 60):
            lit = (255, 220, 120) if (night and rng.random() < 0.55) else (170, 210, 240) if not night else (40, 45, 70)
            draw.rectangle([wx, wy, wx + 34, wy + 44], fill=lit)


def _indoor(draw, w, wall, floor, rng, night):
    draw.rectangle([0, 0, w, GROUND_Y], fill=wall)
    for x in range(0, w, 160):
        draw.line([(x, 0), (x, GROUND_Y)], fill=shade(wall, 0.93), width=4)
    draw.rectangle([0, GROUND_Y - 40, w, GROUND_Y], fill=shade(wall, 0.7))
    draw.rectangle([0, GROUND_Y, w, H], fill=floor)
    for y in range(GROUND_Y, H, 90):
        draw.line([(0, y), (w, y)], fill=shade(floor, 0.85), width=4)
    for x in range(0, w, 180):
        draw.line([(x, GROUND_Y), (x, H)], fill=shade(floor, 0.85), width=4)
    # window
    wx = rng.randint(60, w - 420)
    sky = (30, 40, 90) if night else (150, 210, 255)
    draw.rectangle([wx, 420, wx + 340, 760], fill=sky, outline=(250, 250, 250), width=14)
    draw.line([(wx + 170, 420), (wx + 170, 760)], fill=(250, 250, 250), width=10)
    draw.line([(wx, 590), (wx + 340, 590)], fill=(250, 250, 250), width=10)
    return wx


def build_background(setting, night, seed):
    rng = random.Random(seed)
    bw = W + PAN
    img = Image.new("RGB", (bw, H))
    d = ImageDraw.Draw(img)
    base = GROUND_Y + 40

    if setting in ("town", "forest", "obby", "city", "beach", "castle", "space"):
        _sky(d, bw, night or setting == "space", rng, space=setting == "space")

    if setting == "town":
        _baseplate(d, bw, (75, 170, 75))
        x = -40
        while x < bw:
            _block_house(d, x, base, rng.choice([(235, 200, 150), (200, 120, 100), (240, 240, 230), (150, 190, 230)]),
                         rng.choice([(170, 60, 50), (60, 70, 90), (100, 60, 40)]), rng)
            x += rng.randint(380, 460)
            _tree(d, x - 40, base, rng)
    elif setting == "forest":
        _baseplate(d, bw, (60, 140, 60))
        for _ in range(14):
            _tree(d, rng.randint(0, bw), base + rng.randint(-20, 30), rng, rng.randint(300, 520))
    elif setting == "city":
        _baseplate(d, bw, (70, 70, 78), studs=False)
        x = -20
        while x < bw:
            _building(d, x, base, rng, night)
            x += rng.randint(200, 300)
        for y in (1500, 1700):
            for x in range(0, bw, 160):
                d.rectangle([x, y, x + 90, y + 14], fill=(240, 220, 90))
    elif setting == "obby":
        _baseplate(d, bw, (230, 80, 30), studs=False)
        for y in range(GROUND_Y, H, 40):
            d.line([(0, y), (bw, y)], fill=(255, 140, 40), width=6)
        for i in range(9):
            col = rng.choice([(255, 60, 60), (60, 140, 255), (255, 210, 50), (90, 220, 90), (200, 90, 255)])
            x, y = rng.randint(0, bw - 200), rng.randint(500, GROUND_Y - 150)
            d.rectangle([x, y, x + 180, y + 50], fill=col, outline=shade(col, 0.7), width=5)
        d.rectangle([0, FEET_Y - 30, bw, FEET_Y + 60], fill=(120, 120, 130), outline=(80, 80, 90), width=6)
    elif setting == "beach":
        d.rectangle([0, GROUND_Y - 160, bw, GROUND_Y], fill=(40, 130, 210))
        for y in range(GROUND_Y - 150, GROUND_Y, 40):
            d.line([(0, y), (bw, y)], fill=(120, 190, 240), width=4)
        _baseplate(d, bw, (240, 215, 150), studs=False)
        for x in (150, bw - 250):
            d.rectangle([x, base - 420, x + 36, base], fill=(150, 100, 55))
            for a in range(0, 360, 60):
                ex, ey = x + 18 + 160 * math.cos(math.radians(a)), base - 420 + 70 * math.sin(math.radians(a))
                d.line([(x + 18, base - 420), (ex, ey)], fill=(50, 160, 70), width=34)
    elif setting == "castle":
        _baseplate(d, bw, (110, 150, 80))
        stone = (150, 150, 160)
        d.rectangle([0, GROUND_Y - 520, bw, GROUND_Y + 40], fill=stone)
        for x in range(0, bw, 120):
            d.rectangle([x, GROUND_Y - 590, x + 70, GROUND_Y - 520], fill=stone)
        for y in range(GROUND_Y - 520, GROUND_Y + 40, 60):
            for x in range(-60 + (y // 60 % 2) * 60, bw, 120):
                d.rectangle([x, y, x + 120, y + 60], outline=shade(stone, 0.8), width=4)
        for x in range(150, bw, 420):
            d.rectangle([x, GROUND_Y - 470, x + 90, GROUND_Y - 260], fill=(170, 30, 40))
            d.polygon([(x, GROUND_Y - 260), (x + 45, GROUND_Y - 220), (x + 90, GROUND_Y - 260)], fill=(170, 30, 40))
    elif setting == "space":
        d.ellipse([bw - 600, 300, bw - 200, 700], fill=(220, 120, 70))
        d.ellipse([bw - 680, 470, bw - 120, 530], outline=(240, 200, 150), width=10)
        _baseplate(d, bw, (150, 150, 160), studs=False)
        for _ in range(25):
            x, y, r = rng.randint(0, bw), rng.randint(GROUND_Y + 20, H), rng.randint(20, 70)
            d.ellipse([x - r, y - r / 2, x + r, y + r / 2], fill=(120, 120, 130))
    else:  # indoor settings
        walls = {"school": (235, 225, 190), "house": (240, 210, 200), "lab": (205, 225, 235),
                 "cafe": (200, 150, 110), "hospital": (225, 240, 240)}
        floors = {"school": (170, 130, 90), "house": (150, 105, 70), "lab": (180, 185, 190),
                  "cafe": (110, 75, 50), "hospital": (210, 215, 220)}
        wall, floor = walls.get(setting, (230, 220, 200)), floors.get(setting, (160, 120, 80))
        wx = _indoor(d, bw, wall, floor, rng, night)
        ox = (wx + 520) % (bw - 600) + 40
        if setting == "school":
            d.rectangle([ox, 330, ox + 560, 700], fill=(40, 90, 60), outline=(140, 100, 60), width=18)
            d.text((ox + 50, 420), "2 + 2 = ?", font=font(70), fill=(240, 240, 240))
        elif setting == "house":
            d.rectangle([ox, GROUND_Y - 220, ox + 460, GROUND_Y - 20], fill=(80, 110, 170), outline=(50, 70, 120), width=6)
            d.rectangle([ox + 80, 380, ox + 400, 600], fill=(30, 30, 35), outline=(10, 10, 10), width=10)
        elif setting == "lab":
            for i in range(3):
                d.rectangle([ox + i * 180, 380, ox + i * 180 + 150, 500], fill=(20, 40, 50), outline=(90, 100, 110), width=8)
                d.line([(ox + i * 180 + 20, 440), (ox + i * 180 + 130, 440)], fill=(80, 255, 140), width=6)
            for i in range(4):
                d.rectangle([ox + i * 110, 860, ox + i * 110 + 50, 1000], fill=rng.choice([(90, 255, 140), (255, 90, 200), (90, 200, 255)]), outline=(250, 250, 250), width=5)
        elif setting == "cafe":
            d.rectangle([ox, 340, ox + 500, 640], fill=(40, 35, 30), outline=(150, 110, 70), width=12)
            d.text((ox + 40, 380), "MENU", font=font(70), fill=(255, 230, 160))
            d.text((ox + 40, 480), "Cake ... 5", font=font(50), fill=(240, 240, 240))
            d.rectangle([0, GROUND_Y - 190, bw, GROUND_Y - 60], fill=(140, 90, 55))
        elif setting == "hospital":
            d.rectangle([ox + 160, 380, ox + 260, 600], fill=(230, 50, 50))
            d.rectangle([ox + 100, 440, ox + 320, 540], fill=(230, 50, 50))
            d.rectangle([ox, GROUND_Y - 180, ox + 520, GROUND_Y - 80], fill=(250, 250, 250), outline=(150, 160, 170), width=6)
    if night and setting not in ("space",):
        overlay = Image.new("RGB", img.size, (20, 25, 70))
        img = Image.blend(img, overlay, 0.28)
    return img


# --------------------------------------------------------------------------
# Avatars
# --------------------------------------------------------------------------

def _rect(d, box, fill, outline_f=0.68, width=6):
    d.rectangle(box, fill=fill, outline=shade(fill, outline_f), width=width)


@lru_cache(maxsize=512)
def avatar_sprite(char_key, emotion, mouth_open, blink, unit):
    """Draw one blocky avatar. char_key is a tuple of appearance values."""
    name, shirt, pants, skin, hair, hair_col = char_key
    u = unit
    w, h = int(u * 2.3), int(u * 3.9)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = w // 2
    head_w, head_h = int(u * 0.92), int(u * 0.86)
    head_top = int(u * 0.32)
    torso_top = head_top + head_h + int(u * 0.04)
    torso_h = int(u * 1.05)
    leg_top = torso_top + torso_h
    leg_h = h - leg_top - 2

    # legs
    _rect(d, [cx - u * 0.5, leg_top, cx - 2, leg_top + leg_h], pants)
    _rect(d, [cx + 2, leg_top, cx + u * 0.5, leg_top + leg_h], pants)
    # arms (raised for big emotions)
    arm_w = u * 0.46
    if emotion in ("shocked", "scared", "angry"):
        for side in (-1, 1):
            x0 = cx + side * (u * 0.5) + (0 if side > 0 else -arm_w)
            _rect(d, [x0, torso_top - u * 0.55, x0 + arm_w, torso_top + u * 0.45], skin)
            _rect(d, [x0, torso_top + u * 0.05, x0 + arm_w, torso_top + u * 0.45], shirt)
    else:
        for side in (-1, 1):
            x0 = cx + side * (u * 0.5) + (0 if side > 0 else -arm_w)
            _rect(d, [x0, torso_top, x0 + arm_w, torso_top + torso_h], skin)
            _rect(d, [x0, torso_top, x0 + arm_w, torso_top + u * 0.4], shirt)
    # torso
    _rect(d, [cx - u * 0.5, torso_top, cx + u * 0.5, leg_top], shirt)
    d.line([(cx - u * 0.18, torso_top + 6), (cx, torso_top + u * 0.2), (cx + u * 0.18, torso_top + 6)],
           fill=shade(shirt, 0.6), width=5)
    # head
    hx0, hx1 = cx - head_w // 2, cx + head_w // 2
    d.rounded_rectangle([hx0, head_top, hx1, head_top + head_h], radius=int(u * 0.14),
                        fill=skin, outline=shade(skin, 0.7), width=6)

    # hair / hats
    hc = hair_col
    if hair == "spiky":
        pts = [(hx0 - 8, head_top + u * 0.22)]
        for i in range(6):
            pts += [(hx0 + head_w * (i + 0.5) / 6, head_top - u * 0.28), (hx0 + head_w * (i + 1) / 6, head_top + u * 0.05)]
        pts += [(hx1 + 8, head_top + u * 0.22)]
        d.polygon(pts, fill=hc)
    elif hair == "long":
        _rect(d, [hx0 - 16, head_top - 14, hx1 + 16, head_top + u * 0.2], hc)
        _rect(d, [hx0 - 16, head_top, hx0 + 18, head_top + head_h + u * 0.35], hc)
        _rect(d, [hx1 - 18, head_top, hx1 + 16, head_top + head_h + u * 0.35], hc)
    elif hair == "cap":
        _rect(d, [hx0 - 6, head_top - u * 0.18, hx1 + 6, head_top + u * 0.16], hc)
        _rect(d, [cx, head_top + u * 0.06, hx1 + u * 0.35, head_top + u * 0.18], shade(hc, 0.85))
    elif hair == "bun":
        _rect(d, [hx0 - 8, head_top - 12, hx1 + 8, head_top + u * 0.18], hc)
        d.ellipse([cx - u * 0.2, head_top - u * 0.42, cx + u * 0.2, head_top - 2], fill=hc, outline=shade(hc, 0.7), width=5)
    elif hair == "messy":
        for i in range(8):
            r = u * 0.16
            x = hx0 + head_w * i / 7
            d.ellipse([x - r, head_top - r * 1.1, x + r, head_top + r * 0.9], fill=hc)
    elif hair == "crown":
        gold = (250, 200, 40)
        d.polygon([(hx0 + 4, head_top + 4), (hx0 + 4, head_top - u * 0.3), (hx0 + head_w * 0.25, head_top - u * 0.12),
                   (cx, head_top - u * 0.38), (hx1 - head_w * 0.25, head_top - u * 0.12), (hx1 - 4, head_top - u * 0.3),
                   (hx1 - 4, head_top + 4)], fill=gold, outline=(180, 130, 20))
    elif hair == "hood":
        d.rounded_rectangle([hx0 - 22, head_top - 22, hx1 + 22, head_top + head_h + 10], radius=int(u * 0.22),
                            outline=hc, width=int(u * 0.16))

    # face
    ey = head_top + head_h * 0.42
    ex = head_w * 0.2
    er = u * 0.07
    brow = shade(skin, 0.35)
    for side in (-1, 1):
        x = cx + side * ex
        if blink:
            d.line([(x - er, ey), (x + er, ey)], fill=(25, 25, 25), width=6)
        elif emotion in ("shocked", "scared"):
            d.ellipse([x - er * 1.35, ey - er * 1.6, x + er * 1.35, ey + er * 1.6], fill=(255, 255, 255), outline=(25, 25, 25), width=4)
            d.ellipse([x - er * 0.6, ey - er * 0.6, x + er * 0.6, ey + er * 0.6], fill=(25, 25, 25))
        elif emotion == "laughing":
            d.arc([x - er, ey - er, x + er, ey + er], 200, 340, fill=(25, 25, 25), width=7)
        else:
            d.ellipse([x - er * 0.8, ey - er * 1.2, x + er * 0.8, ey + er * 1.2], fill=(25, 25, 25))
        if emotion == "angry":
            d.line([(x - er * 1.6 * side, ey - er * 2.4), (x + er * 1.4 * side, ey - er * 1.4)], fill=brow, width=8)
        elif emotion in ("sad", "scared"):
            d.line([(x - er * 1.6 * side, ey - er * 1.4), (x + er * 1.4 * side, ey - er * 2.3)], fill=brow, width=7)
        elif emotion == "smug":
            d.line([(x - er * 1.3, ey - er * 1.8), (x + er * 1.3, ey - er * 2.2)], fill=brow, width=7)

    my = head_top + head_h * 0.72
    mw = head_w * 0.22
    dark = (60, 25, 25)
    if mouth_open:
        mh = u * (0.16 if emotion in ("shocked", "laughing", "angry", "scared") else 0.11)
        d.rounded_rectangle([cx - mw * 0.8, my - mh / 2, cx + mw * 0.8, my + mh / 2], radius=8, fill=dark)
        d.rectangle([cx - mw * 0.55, my - mh / 2 + 2, cx + mw * 0.55, my - mh / 2 + 8], fill=(255, 255, 255))
    elif emotion in ("happy", "laughing"):
        d.arc([cx - mw, my - mw * 0.8, cx + mw, my + mw * 0.6], 20, 160, fill=dark, width=7)
    elif emotion in ("sad", "scared"):
        d.arc([cx - mw, my - mw * 0.1, cx + mw, my + mw * 1.2], 200, 340, fill=dark, width=7)
    elif emotion == "shocked":
        d.ellipse([cx - mw * 0.4, my - mw * 0.5, cx + mw * 0.4, my + mw * 0.5], fill=dark)
    elif emotion == "smug":
        d.arc([cx - mw * 0.2, my - mw * 0.6, cx + mw * 1.1, my + mw * 0.5], 20, 140, fill=dark, width=7)
    elif emotion == "angry":
        d.line([(cx - mw, my + 6), (cx + mw, my - 4)], fill=dark, width=8)
    else:
        d.line([(cx - mw * 0.7, my), (cx + mw * 0.7, my)], fill=dark, width=7)
    return img


def char_key(c):
    return (c["name"], hex_rgb(c.get("shirt_color"), (60, 120, 220)), hex_rgb(c.get("pants_color"), (40, 50, 70)),
            hex_rgb(c.get("skin_color"), (245, 205, 150)), c.get("hair", "spiky"),
            hex_rgb(c.get("hair_color"), (60, 40, 25)))


# --------------------------------------------------------------------------
# Text overlays
# --------------------------------------------------------------------------

def wrap(text, fnt, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if fnt.getlength(t) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def draw_bubble(frame, text, progress, anchor_x, head_y, name, name_col, narrator=False):
    """Speech bubble with words revealed as the line is spoken."""
    d = ImageDraw.Draw(frame, "RGBA")
    fnt = font(64)
    max_w = 880
    lines = wrap(text, fnt, max_w)
    line_h = 80
    bw = int(max(fnt.getlength(l) for l in lines)) + 80
    bh = len(lines) * line_h + 60
    if narrator:
        x0, y0 = (W - bw) // 2, 230
        fill, txt, edge = (15, 15, 25, 225), (255, 255, 255), (255, 220, 80)
    else:
        x0 = int(min(max(anchor_x - bw / 2, 30), W - bw - 30))
        y0 = int(max(170, head_y - bh - 70))
        fill, txt, edge = (255, 255, 255, 245), (25, 25, 35), (25, 25, 35)
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=34, fill=fill, outline=edge, width=6)
    if not narrator:
        tx = min(max(anchor_x, x0 + 50), x0 + bw - 50)
        d.polygon([(tx - 28, y0 + bh - 4), (tx + 28, y0 + bh - 4), (tx, y0 + bh + 52)], fill=fill)
        d.line([(tx - 28, y0 + bh), (tx, y0 + bh + 52), (tx + 28, y0 + bh)], fill=edge, width=6)
    # name tag
    tag = "NARRATOR" if narrator else name.upper()
    tf = font(40)
    tw = int(tf.getlength(tag)) + 40
    d.rounded_rectangle([x0 + 24, y0 - 34, x0 + 24 + tw, y0 + 22], radius=16, fill=name_col + (255,),
                        outline=(25, 25, 35), width=4)
    d.text((x0 + 44, y0 - 30), tag, font=tf, fill=(255, 255, 255), stroke_width=3, stroke_fill=(25, 25, 35))
    # words appear as they are spoken
    total = len(text.split())
    shown = max(1, math.ceil(total * min(1.0, progress * 1.12)))
    count = 0
    y = y0 + 32
    for l in lines:
        x = x0 + 40
        for wd in l.split():
            if count >= shown:
                break
            d.text((x, y), wd, font=fnt, fill=txt)
            x += fnt.getlength(wd + " ")
            count += 1
        y += line_h


# --------------------------------------------------------------------------
# Timeline + render
# --------------------------------------------------------------------------

def build_timeline(story, line_audio, sr):
    """Place every line on a timeline. Returns (events, audio array, duration)."""
    t = 0.15
    events = []
    for si, scene in enumerate(story["scenes"]):
        scene_start = t
        for li, line in enumerate(scene["lines"]):
            a = line_audio[(si, li)]
            dur = len(a) / sr
            events.append({"scene": si, "line": li, "start": t, "end": t + dur, "audio": a})
            t += dur + LINE_GAP
        events[-1]["scene_end"] = t
        scene["_start"], scene["_end"] = scene_start, t + SCENE_GAP
        t += SCENE_GAP
    total = t + END_CARD
    audio = np.zeros(int(total * sr) + sr, dtype=np.float32)
    for ev in events:
        i = int(ev["start"] * sr)
        audio[i:i + len(ev["audio"])] += ev["audio"]
    peak = np.max(np.abs(audio)) or 1.0
    audio = audio / peak * 0.89
    return events, audio[: int(total * sr)], total


def _write_wav(path, audio, sr):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())


def _positions(n):
    if n == 1:
        return [W // 2]
    margin = 260 if n <= 2 else 150
    return [int(margin + i * (W - 2 * margin) / (n - 1)) for i in range(n)]


def render_video(story, line_audio, sr, out_path, workdir, ffmpeg="ffmpeg"):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    events, audio, total = build_timeline(story, line_audio, sr)
    wav_path = workdir / "story_audio.wav"
    _write_wav(wav_path, audio, sr)

    chars = {c["name"]: c for c in story["characters"]}
    bgs = [build_background(s["setting"], s["time"] == "night", hash((story["title"], i)) & 0xFFFF)
           for i, s in enumerate(story["scenes"])]
    n_frames = int(total * FPS)
    hop = sr // FPS

    cmd = [ffmpeg, "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
           "-i", str(wav_path),
           "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
           "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
           "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart", str(out_path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    ev_i = 0
    end_title = font(96)
    try:
        for f in range(n_frames):
            t = f / FPS
            while ev_i < len(events) - 1 and t >= events[ev_i + 1]["start"]:
                ev_i += 1
            ev = events[ev_i]
            speaking = ev["start"] <= t < ev["end"]
            si = 0
            for k, s in enumerate(story["scenes"]):
                if t >= s["_start"]:
                    si = k
            scene = story["scenes"][si]
            span = max(0.1, scene["_end"] - scene["_start"])
            p = min(1.0, max(0.0, (t - scene["_start"]) / span))
            off = int(PAN * (p if si % 2 == 0 else 1 - p))
            frame = bgs[si].crop((off, 0, off + W, H))

            names = scene["characters"]
            xs = _positions(len(names))
            unit = 245 if len(names) == 1 else 225 if len(names) == 2 else 175 if len(names) == 3 else 145
            line = scene["lines"][ev["line"]] if ev["scene"] == si else None
            speaker = line["speaker"] if (line and speaking) else None
            head_pos = {}
            for x, nm in zip(xs, names):
                c = chars[nm]
                emo = "neutral"
                if line and line["speaker"] == nm:
                    emo = line["emotion"]
                mouth = False
                dy = 3 * math.sin(t * 2.2 + x)
                dx = 0
                if speaker == nm:
                    k = int((t - ev["start"]) * sr)
                    seg = ev["audio"][k:k + hop]
                    mouth = len(seg) and float(np.sqrt(np.mean(seg ** 2))) > 0.035 and (f % 3 != 0)
                    dy -= abs(math.sin(t * 7)) * 10
                    if emo in ("shocked", "angry", "scared") and t - ev["start"] < 0.45:
                        dx = random.randint(-8, 8)
                blink = (int(t * 10) + len(nm)) % 37 == 0
                spr = avatar_sprite(char_key(c), emo, bool(mouth), blink, unit)
                px, py = int(x - spr.width / 2 + dx), int(FEET_Y - spr.height + dy)
                # soft shadow
                ImageDraw.Draw(frame, "RGBA").ellipse([x - unit * 0.7, FEET_Y - 18, x + unit * 0.7, FEET_Y + 18],
                                                     fill=(0, 0, 0, 70))
                frame.paste(spr, (px, py), spr)
                head_pos[nm] = (x, py + int(unit * 0.25))

            if line and ev["start"] - 0.05 <= t < ev["end"] + LINE_GAP:
                prog = (t - ev["start"]) / max(0.1, ev["end"] - ev["start"])
                if line["speaker"] == "Narrator":
                    draw_bubble(frame, clean_text(line["text"]), prog, W // 2, 0, "", (200, 150, 30), narrator=True)
                else:
                    hx, hy = head_pos.get(line["speaker"], (W // 2, 900))
                    col = hex_rgb(chars[line["speaker"]].get("shirt_color"), (60, 120, 220))
                    draw_bubble(frame, clean_text(line["text"]), prog, hx, hy, line["speaker"], col)

            # fade in at every scene start
            fade = (t - scene["_start"]) * 4
            if fade < 1:
                frame = Image.blend(Image.new("RGB", (W, H)), frame, max(0.0, fade))
            # end card
            if t >= total - END_CARD:
                ov = Image.new("RGBA", (W, H), (0, 0, 0, 170))
                frame = frame.convert("RGBA")
                frame.alpha_composite(ov)
                d = ImageDraw.Draw(frame)
                for i, txt in enumerate(("FOLLOW FOR", "MORE STORIES!")):
                    tw = end_title.getlength(txt)
                    d.text(((W - tw) / 2, 820 + i * 120), txt, font=end_title, fill=(255, 220, 60),
                           stroke_width=8, stroke_fill=(20, 20, 20))
                frame = frame.convert("RGB")
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg exited with code {rc}")
    return out_path, total

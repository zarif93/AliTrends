"""Renders one vertical product reel (1080x1920). Runs on GitHub Actions, never on the bot's small server.

    python reels/render.py payload.json out.mp4
    python reels/render.py payload.json --still 1.0 frame.jpg    # one frame, no ffmpeg

Payload: language, rtl, headline, points (short lines), price, old_price, discount, cta, brand,
images (urls), video (url, optional), music (file name in reels/music, optional; random otherwise).
"""
from __future__ import annotations

import io
import json
import random
import subprocess
import sys
import tempfile
import urllib.request
from array import array
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

W, H, FPS = 1080, 1920, 30
HOOK, SHOW, OFFER = 2.0, 7.0, 3.5  # seconds per scene
TOTAL = HOOK + SHOW + OFFER
ORANGE, RED, WHITE, DARK = (255, 123, 0), (232, 32, 41), (255, 255, 255), (28, 24, 24)
CARD = 940  # side of the product card
FONT = Path(__file__).with_name("Rubik.ttf")
MAX_BYTES = 60_000_000
MUSIC = Path(__file__).with_name("music")  # public-domain tracks only, see LICENSES.md there


def fetch(url: str, timeout: int = 60) -> bytes:
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or not host.endswith((".alicdn.com", ".aliexpress-media.com", ".aliexpress.com")):
        raise SystemExit(f"refusing to download from {host!r}")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SystemExit("file too large")
    return data


def ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


def pop(x: float) -> float:
    """0 -> 1 with a small overshoot."""
    x = min(1.0, max(0.0, x))
    return 1 + 2.7 * (x - 1) ** 3 + 1.7 * (x - 1) ** 2


def font(size: int, weight: int = 900) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT), size)
    f.set_variation_by_axes([weight])
    return f


def gradient() -> Image.Image:
    small = Image.new("RGB", (90, 160))
    for y in range(160):
        for x in range(90):
            t = min(1.0, (x / 90) * .45 + (y / 160) * .55)
            small.putpixel((x, y), tuple(round(a + (b - a) * t) for a, b in zip(ORANGE, RED)))
    return small.resize((W, H), Image.BICUBIC)


class Reel:
    def __init__(self, payload: dict, video_frames: Path | None = None):
        self.p = payload
        self.dir = "rtl" if payload.get("rtl") else "ltr"
        self.background = gradient()
        self.images = [ImageOps.exif_transpose(Image.open(io.BytesIO(fetch(u)))).convert("RGB")
                       for u in payload["images"][:5]]
        self.cards = [ImageOps.pad(i, (CARD + 120, CARD + 120), Image.LANCZOS, color=WHITE) for i in self.images]
        cover = ImageOps.fit(self.images[0], (W // 4, H // 4)).filter(ImageFilter.GaussianBlur(9))
        cover = ImageEnhance.Brightness(cover.resize((W, H), Image.BICUBIC)).enhance(.6)
        self.cover = Image.blend(cover, self.background, .45)
        self.frames = sorted(video_frames.glob("*.jpg")) if video_frames else []
        self.mask = Image.new("L", (CARD, CARD), 0)
        ImageDraw.Draw(self.mask).rounded_rectangle((0, 0, CARD - 1, CARD - 1), 56, fill=255)
        self.text_cache: dict[tuple, Image.Image] = {}

    # -- pieces -----------------------------------------------------------------------------------------------
    def text(self, value: str, size: int, color=WHITE, width: int = 960, weight: int = 900,
             lines: int = 3, plate=None, strike=False) -> Image.Image:
        """A text block on its own transparent layer, wrapped and shrunk until it fits."""
        key = (value, size, color, width, weight, lines, plate, strike)
        if key in self.text_cache:
            return self.text_cache[key]
        # Prices and "-38%" read left to right in every language.
        way = self.dir if any(c.isalpha() for c in value) else "ltr"
        while True:
            f = font(size, weight)
            rows, row = [], ""
            for word in value.split():
                trial = f"{row} {word}".strip()
                if row and f.getlength(trial, direction=way) > width:
                    rows.append(row)
                    row = word
                else:
                    row = trial
            rows.append(row)
            if (len(rows) <= lines and max(f.getlength(r, direction=way) for r in rows) <= width) or size <= 28:
                break
            size -= 4
        step, pad = round(size * 1.16), round(size * .42)
        wide = round(max(f.getlength(r, direction=way) for r in rows)) + 2 * pad
        layer = Image.new("RGBA", (wide, step * len(rows) + 2 * pad), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        if plate:
            draw.rounded_rectangle((0, 0, layer.width - 1, layer.height - 1), round(size * .45), fill=plate)
        for n, r in enumerate(rows):
            y = pad + step * n + step // 2
            if not plate:
                draw.text((wide / 2 + 3, y + 5), r, font=f, fill=(0, 0, 0, 110), anchor="mm", direction=way)
            draw.text((wide / 2, y), r, font=f, fill=color, anchor="mm", direction=way)
        if strike:
            y = layer.height // 2
            draw.line((pad // 2, y + size * .12, wide - pad // 2, y - size * .12), fill=RED, width=max(6, size // 10))
        self.text_cache[key] = layer
        return layer

    @staticmethod
    def put(frame: Image.Image, layer: Image.Image, cx: float, cy: float, scale: float = 1.0) -> None:
        if scale <= .02:
            return
        if abs(scale - 1) > .004:
            layer = layer.resize((max(1, round(layer.width * scale)), max(1, round(layer.height * scale))), Image.BILINEAR)
        frame.paste(layer, (round(cx - layer.width / 2), round(cy - layer.height / 2)), layer)

    def card(self, frame: Image.Image, t: float, cy: float, slot: float) -> None:
        """The product in motion: its video when there is one, otherwise a slow zoom that swaps photos."""
        if self.frames:
            picture = Image.open(self.frames[int(t * FPS) % len(self.frames)]).convert("RGB")
            picture = picture.resize((CARD, CARD))
            cx = W / 2
        else:
            n, part = int(t // slot), (t % slot) / slot
            source = self.cards[n % len(self.cards)]
            zoom = part if n % 2 == 0 else 1 - part
            side = source.width - round(150 * zoom)
            off = (source.width - side) // 2
            picture = source.resize((CARD, CARD), Image.BILINEAR, box=(off, off, off + side, off + side))
            slide = 1 - ease((t % slot) / .28) if n else 0
            cx = W / 2 + slide * W * (1 if n % 2 else -1)
        frame.paste(picture, (round(cx - CARD / 2), round(cy - CARD / 2)), self.mask)

    def logo(self, frame: Image.Image, cy: float, scale: float = 1.0) -> None:
        bag = Image.new("RGBA", (300, 320), (0, 0, 0, 0))
        d = ImageDraw.Draw(bag)
        d.arc((95, 8, 205, 150), 180, 360, fill=WHITE, width=22)
        d.rounded_rectangle((25, 80, 275, 312), 36, fill=WHITE)
        d.line([(68, 258), (128, 190), (168, 226), (206, 176)], fill=RED, width=22, joint="curve")
        d.polygon([(236, 138), (172, 172), (220, 206)], fill=RED)
        self.put(frame, bag, W / 2, cy, scale * .62)
        self.put(frame, self.text(self.p.get("brand", "AliTrends"), 64), W / 2, cy + 150 * scale, scale)

    # -- scenes -----------------------------------------------------------------------------------------------
    def frame(self, t: float) -> Image.Image:
        p = self.p
        if t < HOOK:
            f = self.cover.copy()
            punch = 1.18 - .18 * ease(t / .35)
            self.card(f, t, 1130, HOOK + 1)
            self.put(f, self.text(p["headline"], 128, lines=3), W / 2, 370, punch)
            if p.get("discount"):
                self.put(f, self.text(f"-{p['discount']}%", 150, plate=RED, lines=1), 800, 700, pop((t - .35) / .3))
            return f
        t -= HOOK
        if t < SHOW:
            f = self.background.copy()
            points = p.get("points") or [p["headline"]]
            slot = SHOW / len(points)
            self.card(f, t + (HOOK if self.frames else 0), 1060, SHOW / max(3, len(self.cards)))
            n = min(int(t // slot), len(points) - 1)
            self.put(f, self.text(points[n], 92, color=DARK, plate=WHITE, lines=2, width=860), W / 2, 380,
                     pop((t - n * slot) / .3))
            self.put(f, self.text(p["price"], 96, plate=DARK, lines=1), W / 2, 1610, pop((t - .2) / .3))
            return f
        t -= SHOW
        f = self.background.copy()
        self.logo(f, 270, ease(t / .3))
        small = ImageOps.fit(self.images[0], (560, 560))
        f.paste(small, (W // 2 - 280, 540), self.mask.resize((560, 560)))
        if p.get("old_price"):
            self.put(f, self.text(p["old_price"], 84, weight=600, lines=1, strike=True), W / 2, 1185, ease((t - .15) / .25))
        self.put(f, self.text(p["price"], 190, lines=1), W / 2, 1345, pop((t - .35) / .35))
        if p.get("discount"):
            self.put(f, self.text(f"-{p['discount']}%", 110, plate=RED, lines=1), 850, 590, pop((t - .6) / .3))
        beat = 1 + .035 * abs(((t * 1.6) % 1) * 2 - 1)
        self.put(f, self.text(p["cta"], 66, color=RED, plate=WHITE, lines=2, width=820), W / 2, 1590,
                 pop((t - .8) / .3) * beat)
        return f


def video_frames(url: str, folder: Path) -> Path | None:
    """The product's own video as square frames; None when it can't be read, so the photos are used."""
    source = folder / "source.mp4"
    try:
        source.write_bytes(fetch(url, timeout=20))
    except OSError as exc:  # AliExpress sometimes hands out addresses that only work inside its own network
        print("product video unavailable, using the photos:", exc)
        return None
    out = folder / "frames"
    out.mkdir()
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-t", str(TOTAL), "-vf",
                           f"fps={FPS},scale={CARD}:{CARD}:force_original_aspect_ratio=increase,crop={CARD}:{CARD}",
                           "-q:v", "3", str(out / "%05d.jpg")])
    return out if done.returncode == 0 and len(list(out.glob("*.jpg"))) >= FPS * 2 else None


def loudest_start(track: Path) -> float:
    """Where the liveliest stretch of the track begins, so a reel doesn't open on a quiet intro."""
    rate = 4000
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(track), "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    samples = array("h", raw[: len(raw) // 2 * 2])
    seconds = [sum(abs(s) for s in samples[i:i + rate]) for i in range(0, len(samples) - rate, rate)]
    span = int(TOTAL) + 1
    return float(max(range(max(1, len(seconds) - span)), key=lambda i: sum(seconds[i:i + span])))


def main() -> None:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    if sys.argv[2] == "--still":
        Reel({**payload, "video": ""}).frame(float(sys.argv[3])).save(sys.argv[4], quality=88)
        return
    with tempfile.TemporaryDirectory() as folder:
        frames = video_frames(payload["video"], Path(folder)) if payload.get("video") else None
        reel = Reel(payload, frames)
        tracks = sorted(MUSIC.glob("*.mp3"))
        track = next((m for m in tracks if m.name == payload.get("music")), None) or random.choice(tracks)
        start = loudest_start(track)
        print(f"music: {track.name} from {start:.0f}s")
        encoder = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
             "-i", "-", "-ss", str(start), "-t", str(TOTAL), "-i", str(track), "-map", "0:v", "-map", "1:a",
             "-af", f"loudnorm=I=-20:TP=-2,afade=t=in:d=0.3,afade=t=out:st={TOTAL - 1.5}:d=1.5", "-t", str(TOTAL), "-c:v", "libx264",
             "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-b:a", "128k",
             "-movflags", "+faststart", sys.argv[2]], stdin=subprocess.PIPE)
        for n in range(round(TOTAL * FPS)):
            encoder.stdin.write(reel.frame(n / FPS).tobytes())
        encoder.stdin.close()
        if encoder.wait():
            raise SystemExit("ffmpeg failed")
    print("source:", "product video" if frames else "photos")


if __name__ == "__main__":
    main()

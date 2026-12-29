from collections import OrderedDict
from hashlib import sha256
from io import BytesIO
from math import dist
import re
from threading import Condition, Thread

BRAND = (232, 232, 232)
SILVER = (211, 215, 224)
SECOND = (157, 168, 190)
BG = (16, 17, 22)
WHITE = (255,) * 3


def mix(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def rgb(c):
    return "#%02x%02x%02x" % tuple(round(v) for v in c)


def lum(c):
    return sum(w * (v / 3294.6 if v < 10.315 else ((v / 255 + .055) / 1.055) ** 2.4)
               for w, v in zip((.2126, .7152, .0722), c))


def safe(c):
    if lum(c) > .75:
        c = mix(c, (0, 0, 0), .12)
    for _ in range(30):
        rounded = tuple(map(round, c))
        if lum(rounded) + .05 >= 5 * (lum(mix(BG, rounded, .11)) + .05):
            return rounded
        c = mix(c, WHITE, .08)
    return WHITE


def theme(pixels):
    bins = {}
    count = 0
    for r, g, b, a in pixels:
        if a < 100:
            continue
        v = bins.setdefault((r >> 4, g >> 4, b >> 4), [0, 0, 0, 0])
        v[0] += r
        v[1] += g
        v[2] += b
        v[3] += 1
        count += 1
    groups = []
    for r, g, b, n in sorted(bins.values(), key=lambda v: -v[3]):
        color = r / n, g / n, b / n
        for i, (other, size) in enumerate(groups):
            if dist(color, other) < 46:
                groups[i] = mix(other, color, n / (n + size)), n + size
                break
        else:
            groups.append((color, n))
    scored = []
    for color, n in groups:
        saturation = max(color) - min(color)
        if n >= count * .003 and saturation > 16 and max(color) > 32:
            score = (n / count) ** .33 * (saturation / 255) ** .78 * (.5 + min(1, 3 * lum(color)))
            scored.append((score, color))
    if not scored:
        return (SILVER if count else BRAND), SECOND
    colors = [safe(c) for _, c in sorted(scored, reverse=True)]
    main = colors[0]
    return main, next((c for c in colors if dist(main, c) > 85), safe(mix(main, WHITE, .55)))


def sixel(image, side):
    """Encode an opaque square as six-row bands with a local adaptive palette."""
    indexed = image.resize((side, side)).quantize(colors=256)
    palette = indexed.getpalette()
    chunks = [f'\x1bP7;1q"1;1;{side};{side}']
    for i in range(0, len(palette), 3):
        channels = ";".join(str(round(v * 100 / 255)) for v in palette[i:i+3])
        chunks.append(f"#{i//3};2;{channels}")
    pixels = indexed.tobytes()
    for top in range(0, side, 6):
        if top:
            chunks.append("-")
        planes = {}
        for dy in range(min(6, side-top)):
            offset = (top + dy) * side
            for x, index in enumerate(pixels[offset:offset+side]):
                if index not in planes:
                    planes[index] = bytearray(b"?" * side)
                planes[index][x] += 1 << dy
        for index, plane in planes.items():
            line = plane.rstrip(b"?").decode("ascii")
            line = re.sub(r"(.)\1{3,}", lambda m: f"!{len(m[0])}{m[1]}", line)
            chunks.append(f"#{index}{line}$")
    return "".join(chunks) + "\x1b\\"


def decode(data, *, graphics=False):
    if not isinstance(data, bytes) or not 0 < len(data) <= 16 * 1024 ** 2:
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
            if source.width * source.height > 16_000_000:
                return None
            source.draft("RGB", (384, 384))
            source.thumbnail((512, 512))
            square = ImageOps.fit(ImageOps.exif_transpose(source).convert("RGBA"), (384, 384))
        colors = theme(square.resize((72, 72)).get_flattened_data())
        base = Image.new("RGB", square.size, BG)
        base.paste(square, mask=square.getchannel("A"))
        sizes = {}
        for n in (8, 16, 24, 32):
            grid = base.resize((n, n)).load()
            sizes[n] = tuple(tuple((f"class:artwork fg:{rgb(grid[x, y])} bg:{rgb(grid[x, y+1])}", "▀")
                                   for x in range(n)) for y in range(0, n, 2))
        images = {}
        if graphics:
            try:
                images = {n: sixel(base, n*10) for n in sizes}
            except Exception:
                pass  # Retain the text preview if an image codec is unavailable.
        return colors, sizes, images
    except Exception:
        return None


class Artwork(Thread):
    """One decoder, one replaceable pending request. Cache previews only."""
    def __init__(self, publish):
        super().__init__(daemon=True)
        self.publish = publish
        self.cv = Condition()
        self.pending = None
        self.closed = False
        self.graphics = False

    def offer(self, token, data):
        if not isinstance(data, bytes) or not 0 < len(data) <= 16 * 1024 ** 2:
            return
        with self.cv:
            if self.closed:
                return
            self.pending = token, data
            self.cv.notify()

    def close(self):
        with self.cv:
            self.closed = True
            self.pending = None
            self.cv.notify()

    def run(self):
        cache = OrderedDict()
        selected = None
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
                token, data = self.pending
                self.pending = None
            if selected == token:
                del data
                continue
            key = sha256(data).digest(), self.graphics
            result = cache.pop(key, None) or decode(data, graphics=key[1])
            del data
            if result:
                selected = token
                cache[key] = result
                if len(cache) > 12:
                    cache.popitem(last=False)
                self.publish(token, result)

"""Erzeugt static/icon.svg und die PNG-Icons aus einer gemeinsamen Geometrie.

Einmalig lokal ausführen (Pillow wird nur hier gebraucht, nicht im Workflow):
    uv run --with pillow python tools/make_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

STATIC = Path(__file__).resolve().parent.parent / "static"
GRID = 512
SUPERSAMPLE = 4
COLOR_FROM, COLOR_TO = (79, 70, 229), (147, 51, 234)
CORNER_RADIUS = 112
# Funkel-Sterne (cx, cy, r, Deckkraft) und "Textzeilen" (x0, y0, x1, y1, Deckkraft) auf dem 512er-Raster.
SPARKLES = [(200, 196, 112, 1.0), (356, 124, 40, 0.85)]
BARS = [(88, 342, 424, 370, 0.95), (88, 396, 336, 424, 0.7)]


def _sparkle(cx: float, cy: float, r: float, steps: int = 48) -> list[tuple[float, float]]:
    tips = [(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)]
    points = []
    for i in range(4):
        (x0, y0), (x1, y1) = tips[i], tips[(i + 1) % 4]
        for s in range(steps):
            t = s / steps
            points.append(((1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t**2 * x1,
                           (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t**2 * y1))
    return points


def _gradient(size: int) -> Image.Image:
    n = 64
    mask = Image.new("L", (n, n))
    mask.putdata([round(255 * (x + y) / (2 * (n - 1))) for y in range(n) for x in range(n)])
    mask = mask.resize((size, size), Image.BICUBIC)
    return Image.composite(Image.new("RGB", (size, size), COLOR_TO), Image.new("RGB", (size, size), COLOR_FROM), mask)


def render_png(size: int, *, rounded: bool, scale: float) -> Image.Image:
    s = size * SUPERSAMPLE
    k = s / GRID

    def tr(x: float, y: float) -> tuple[float, float]:
        return ((GRID / 2 + (x - GRID / 2) * scale) * k, (GRID / 2 + (y - GRID / 2) * scale) * k)

    image = _gradient(s).convert("RGBA")
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for cx, cy, r, alpha in SPARKLES:
        draw.polygon([tr(x, y) for x, y in _sparkle(cx, cy, r)], fill=(255, 255, 255, round(255 * alpha)))
    for x0, y0, x1, y1, alpha in BARS:
        (a, b), (c, d) = tr(x0, y0), tr(x1, y1)
        draw.rounded_rectangle((a, b, c, d), radius=(d - b) / 2, fill=(255, 255, 255, round(255 * alpha)))
    image = Image.alpha_composite(image, layer)
    if rounded:
        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, s - 1, s - 1), radius=CORNER_RADIUS * k, fill=255)
        image.putalpha(mask)
    return image.resize((size, size), Image.LANCZOS)


def render_svg() -> str:
    def opacity(alpha: float) -> str:
        return "" if alpha >= 1 else f' fill-opacity="{alpha:g}"'

    shapes = []
    for cx, cy, r, alpha in SPARKLES:
        path = (f"M{cx} {cy - r}Q{cx} {cy} {cx + r} {cy}Q{cx} {cy} {cx} {cy + r}"
                f"Q{cx} {cy} {cx - r} {cy}Q{cx} {cy} {cx} {cy - r}Z")
        shapes.append(f'<path d="{path}" fill="#fff"{opacity(alpha)}/>')
    for x0, y0, x1, y1, alpha in BARS:
        h = y1 - y0
        shapes.append(f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{h}" rx="{h / 2:g}" fill="#fff"{opacity(alpha)}/>')
    start, end = ("#%02x%02x%02x" % c for c in (COLOR_FROM, COLOR_TO))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {GRID} {GRID}">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{start}"/><stop offset="1" stop-color="{end}"/></linearGradient></defs>'
        f'<rect width="{GRID}" height="{GRID}" rx="{CORNER_RADIUS}" fill="url(#g)"/>'
        + "".join(shapes)
        + "</svg>\n"
    )


def main() -> None:
    STATIC.mkdir(parents=True, exist_ok=True)
    (STATIC / "icon.svg").write_text(render_svg(), encoding="utf-8", newline="\n")
    render_png(192, rounded=True, scale=1).save(STATIC / "icon-192.png", optimize=True)
    render_png(512, rounded=True, scale=1).save(STATIC / "icon-512.png", optimize=True)
    # Maskable: vollflächig, Motiv in der sicheren Zone (Kreis mit 80 % Durchmesser).
    render_png(512, rounded=False, scale=0.72).save(STATIC / "icon-maskable-512.png", optimize=True)
    # iOS rundet selbst ab und füllt Transparenz schwarz -> vollflächig und opak.
    render_png(180, rounded=False, scale=1).convert("RGB").save(STATIC / "apple-touch-icon.png", optimize=True)
    for path in sorted(STATIC.iterdir()):
        print(f"{path.name:28} {path.stat().st_size:>7} Bytes")


if __name__ == "__main__":
    main()

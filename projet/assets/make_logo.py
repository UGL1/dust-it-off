"""Generate the "Dust It Off!" logo (wordmark + app icon) with Pillow.

Layout like the Traktor Pro 4 wordmark: a large word, a thin slash, then a smaller,
lighter second part. Flat colours (no gradient inside the letters).
Font: Rubik Dirt (assets/fonts, Rubik Filtered Project, SIL Open Font License 1.1, see OFL-RubikDirt.txt).

Run:  uv run assets/make_logo.py   -> writes the PNG / ICO files next to this script.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT = HERE / "fonts" / "RubikDirt-Regular.ttf"

BACKGROUND = (14, 14, 15)       # Traktor window background
MAIN_TEXT = (236, 236, 236)     # "DUST IT"
LIGHT_TEXT = (178, 178, 183)    # "OFF" (the grey of "Pro 4")
SLASH = (130, 130, 135)
ORANGE = (255, 122, 26)         # Traktor deck orange

SCALE = 4  # draw big, then downscale: smooth edges


def bang_gap(gap: int) -> int:
    """Space between "OFF" and the orange "!" in the wordmark."""
    return int(gap * 0.9)


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT), size * SCALE)


def text_mask(text: str, f: ImageFont.FreeTypeFont, stretch: float = 1.0, tracking: float = 0.0) -> Image.Image:
    """White-on-black mask of the text, cropped to its ink (tracking in em)."""
    ascent, descent = f.getmetrics()
    track = int(tracking * f.size)
    width = int(f.getlength(text)) + track * len(text) + f.size
    mask = Image.new("L", (width, ascent + descent + f.size // 2), 0)
    draw = ImageDraw.Draw(mask)
    x = f.size // 4
    for ch in text:
        draw.text((x, 0), ch, font=f, fill=255)
        x += int(f.getlength(ch)) + track
    if stretch != 1.0:
        mask = mask.resize((int(mask.width * stretch), mask.height), Image.LANCZOS)
    return mask.crop(mask.getbbox())


def solid(mask: Image.Image, color: tuple) -> Image.Image:
    out = Image.new("RGBA", mask.size, color + (255,))
    out.putalpha(mask)
    return out


def wordmark(height: int = 120, background: tuple | None = None) -> Image.Image:
    """'DUST IT' + thin slash + 'OFF' (smaller, grey) + orange '!'."""
    main = text_mask("DUST IT", font(int(height * 1.15)), tracking=0.02)
    cap_h = main.height
    second_font = font(int(height * 1.15 * 0.72))
    off = text_mask("OFF", second_font, tracking=0.02)
    bang = text_mask("!", second_font)

    gap = int(cap_h * 0.14)
    slash_w = int(cap_h * 0.40)
    pad = int(cap_h * 0.32)
    width = main.width + gap + slash_w + gap + off.width + bang_gap(gap) + bang.width + 2 * pad
    canvas_h = cap_h + 2 * pad
    fill = (background + (255,)) if background else (0, 0, 0, 0)
    canvas = Image.new("RGBA", (width, canvas_h), fill)
    baseline = pad + cap_h

    x = pad
    canvas.alpha_composite(solid(main, MAIN_TEXT), (x, pad))
    x += main.width + gap
    # thin slash from the baseline to the cap height, leaning right
    slash = Image.new("L", (slash_w, canvas_h), 0)
    ImageDraw.Draw(slash).line([(0, baseline), (slash_w, pad)], fill=255,
                               width=max(SCALE * 2, int(cap_h * 0.035)))
    canvas.alpha_composite(solid(slash, SLASH), (x, 0))
    x += slash_w + gap
    # second part: smaller, on the same baseline
    canvas.alpha_composite(solid(off, LIGHT_TEXT), (x, baseline - off.height))
    x += off.width + bang_gap(gap)
    canvas.alpha_composite(solid(bang, ORANGE), (x, baseline - bang.height))
    return canvas.resize((canvas.width // SCALE, canvas.height // SCALE), Image.LANCZOS)


def icon(side: int = 512) -> Image.Image:
    """Square app icon: dark rounded tile, 'D' and an orange '!'."""
    s = side * SCALE
    radius = int(s * 0.2)
    rounded = Image.new("L", (s, s), 0)
    ImageDraw.Draw(rounded).rounded_rectangle((0, 0, s - 1, s - 1), radius, fill=255)
    tile = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    tile.paste(Image.new("RGBA", (s, s), (24, 24, 26, 255)), (0, 0), rounded)
    # thin outline, like Traktor's panel borders
    ImageDraw.Draw(tile).rounded_rectangle((SCALE * 2, SCALE * 2, s - SCALE * 2, s - SCALE * 2), radius,
                                           outline=(70, 70, 75, 255), width=SCALE * 3)

    f = ImageFont.truetype(str(FONT), int(s * 0.80))
    d = text_mask("D", f)
    bang = text_mask("!", f)
    gap = int(s * 0.035)  # space between "D" and "!"
    total = d.width + gap + bang.width
    if total > s * 0.86:  # keep a margin inside the tile
        k = s * 0.86 / total
        d = d.resize((int(d.width * k), int(d.height * k)), Image.LANCZOS)
        bang = bang.resize((int(bang.width * k), int(bang.height * k)), Image.LANCZOS)
        total = d.width + gap + bang.width
    x = (s - total) // 2
    y = (s - d.height) // 2
    tile.alpha_composite(solid(d, MAIN_TEXT), (x, y))
    tile.alpha_composite(solid(bang, ORANGE), (x + d.width + gap, y + d.height - bang.height))
    tile.putalpha(ImageChops.multiply(tile.getchannel("A"), rounded))
    return tile.resize((side, side), Image.LANCZOS)


def main() -> None:
    wordmark(120).save(HERE / "logo_wordmark.png")
    wordmark(120, BACKGROUND).save(HERE / "logo_wordmark_dark.png")
    wordmark(40, BACKGROUND).save(HERE / "logo_wordmark_small_dark.png")
    ic = icon(512)
    ic.save(HERE / "icon.png")
    ic.save(HERE / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("written to", HERE)


if __name__ == "__main__":
    main()

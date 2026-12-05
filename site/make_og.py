"""Draw the link preview images (Open Graph, 1200 x 630) shown when the site is shared.

    uv run --no-project --with pillow python site/make_og.py

Writes assets/og-en.png and assets/og-fr.png. Run it on Windows (it uses Segoe UI); the
images are committed, so the website build doesn't need it.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
ASSETS = HERE / "assets"
W, H = 1200, 630
BG = (14, 14, 15)
TEXT = (240, 240, 242)
DIM = (160, 160, 165)
STEMS = [("Drums", (240, 69, 58)), ("Bass", (255, 179, 26)),
         ("Other", (76, 194, 122)), ("Vocals", (61, 139, 255))]
FONT = "C:/Windows/Fonts/segoeuib.ttf"
FONT_REG = "C:/Windows/Fonts/segoeui.ttf"
TEXTS = {
    "en": ("Turn any MP3, FLAC or WAV into Traktor stems", "Free  ·  Windows 10 / 11  ·  AI stem separation on your PC"),
    "fr": ("Transformez vos MP3, FLAC ou WAV en stems Traktor", "Gratuit  ·  Windows 10 / 11  ·  Séparation par IA sur votre PC"),
}


def centered(draw, y, text, font, fill):
    w = draw.textlength(text, font=font)
    draw.text(((W - w) / 2, y), text, font=font, fill=fill)


def make(lang: str):
    img = Image.new("RGB", (W, H), BG)
    glow = Image.new("RGB", (W, H), BG)
    ImageDraw.Draw(glow).ellipse((200, -260, 1000, 380), fill=(28, 60, 120))
    img = Image.blend(img, glow.filter(ImageFilter.GaussianBlur(160)), 0.8)

    logo = Image.open(ASSETS / "logo_wordmark.png").convert("RGBA")
    lw = 820
    logo = logo.resize((lw, round(logo.height * lw / logo.width)), Image.LANCZOS)
    img.paste(logo, ((W - lw) // 2, 95), logo)

    d = ImageDraw.Draw(img)
    title, sub = TEXTS[lang]
    y = 95 + logo.height + 45
    centered(d, y, title, ImageFont.truetype(FONT, 40), TEXT)
    centered(d, y + 70, sub, ImageFont.truetype(FONT_REG, 28), DIM)

    # the four stems, as coloured pills
    f = ImageFont.truetype(FONT, 26)
    pills = [(name, col, d.textlength(name, font=f) + 64) for name, col in STEMS]
    gap = 18
    x = (W - sum(p[2] for p in pills) - gap * (len(pills) - 1)) / 2
    py = H - 150
    for name, col, pw in pills:
        d.rounded_rectangle((x, py, x + pw, py + 52), radius=26, fill=(28, 28, 30), outline=(58, 58, 61), width=2)
        d.ellipse((x + 20, py + 19, x + 34, py + 33), fill=col)
        d.text((x + 44, py + 9), name, font=f, fill=TEXT)
        x += pw + gap

    img.save(ASSETS / f"og-{lang}.png", optimize=True)


for lang in TEXTS:
    make(lang)
print("ok")

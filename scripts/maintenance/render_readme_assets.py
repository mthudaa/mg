#!/usr/bin/env python3
"""Render the original README artwork with Pillow (no circuit data or EDA runs).

Run from any directory with a Python environment containing Pillow and matplotlib. The GIF is
an illustrative workflow, not a generated layout or verification result.
"""

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from matplotlib.font_manager import FontProperties, findfont

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'docs/assets/readme'
W, H = 1200, 420
INK = '#0b1325'
MUTED = '#8fa7bf'
WHITE = '#eef5fc'
CYAN = '#5ce4d8'
GOLD = '#ffc678'
LILAC = '#bbaaff'


def font(size, bold=False, mono=False):
    family = 'DejaVu Sans Mono' if mono else 'DejaVu Sans'
    resource = findfont(FontProperties(family=family, weight='bold' if bold else 'normal'))
    return ImageFont.truetype(resource, size)


def tracking(draw, xy, text, fill, size=12, spacing=3):
    x, y = xy
    face = font(size, mono=True)
    for char in text:
        draw.text((x, y), char, font=face, fill=fill)
        x += draw.textlength(char, font=face) + spacing


def base():
    image = Image.new('RGB', (W, H), INK)
    d = ImageDraw.Draw(image)
    for y in range(H):
        shade = y / H
        d.line((0, y, W, y), fill=(11 + int(3 * shade), 19 + int(6 * shade), 37 + int(8 * shade)))
    for x in range(18, W, 28):
        for y in range(12, H, 28):
            d.point((x, y), fill='#243248')
    d.rounded_rectangle((1, 1, W - 2, H - 2), radius=22, outline='#28394e', width=2)
    d.line((54, 47, 78, 47), fill=CYAN, width=3)
    tracking(d, (91, 37), 'MG  /  TEAM D08', MUTED, size=13)
    tracking(d, (54, 84), 'MICROELECTRONIC', WHITE, size=34, spacing=1)
    d.text((50, 126), 'BLOCK GENERATOR', font=font(48, bold=True), fill=WHITE)
    d.text((54, 198), 'Analog design, one trace at a time.', font=font(23), fill=CYAN)
    d.text((54, 239), 'GF180MCU  /  SPICE TO GDSII  /  OPEN SOURCE', font=font(13, mono=True), fill=MUTED)
    # The chip is original conceptual artwork, never an alleged mask rendering.
    for i in range(8):
        x, y = 857 + i * 29, 85 + i * 21
        d.line((x, 47, x, 58), fill='#53667b', width=3)
        d.line((x, 276, x, 287), fill='#53667b', width=3)
        d.line((813, y, 824, y), fill='#53667b', width=3)
        d.line((1090, y, 1101, y), fill='#53667b', width=3)
    d.rounded_rectangle((825, 58, 1089, 276), radius=19, fill='#101e31', outline='#40566b', width=2)
    d.rounded_rectangle((838, 71, 1076, 263), radius=13, outline=CYAN, width=2)
    d.rounded_rectangle((848, 81, 1066, 253), radius=9, outline=GOLD, width=2)
    d.rounded_rectangle((861, 94, 1053, 240), radius=4, fill='#14263a', outline='#30465c')
    for x in (883, 945, 1007):
        d.rounded_rectangle((x, 113, x + 26, 143), radius=3, fill='#324b64', outline='#6c91aa')
        d.rounded_rectangle((x, 186, x + 26, 216), radius=3, fill='#4c3c35', outline='#b48659')
        d.line((x + 13, 100, x + 13, 228), fill='#385569', width=2)
    d.line((874, 158, 1040, 158), fill=CYAN, width=3)
    d.line((874, 171, 1040, 171), fill=GOLD, width=3)
    d.line((896, 128, 929, 128, 929, 202, 958, 202), fill=LILAC, width=3)
    d.line((1020, 201, 1039, 201, 1039, 128, 1020, 128), fill=CYAN, width=3)
    tracking(d, (887, 294), 'ILLUSTRATION', MUTED, size=9, spacing=2)
    colors = [CYAN, GOLD, LILAC]
    cards = [(54, 314, 376, 377), (439, 314, 761, 377), (824, 314, 1146, 377)]
    for i, box in enumerate(cards):
        x, y, right, bottom = box
        d.rounded_rectangle(box, radius=10, fill='#101e30', outline='#304357')
        d.text((x + 17, y + 18), f'0{i + 1}', font=font(17, mono=True), fill=colors[i])
        d.text((x + 65, y + 10), ['SPICE', 'LAYOUT', 'VERIFY'][i], font=font(16, bold=True), fill=WHITE)
        d.text(
            (x + 65, y + 33),
            ['Describe the circuit', 'Place / connect / export', 'DRC / LVS / PEX'][i],
            font=font(12),
            fill=MUTED,
        )
    for start, stop in [(376, 439), (761, 824)]:
        d.line((start, 345, stop, 345), fill='#41586b', width=2)
        d.polygon([(stop - 7, 340), (stop, 345), (stop - 7, 350)], fill='#607f92')
    d.line((987, 377, 987, 400, 215, 400, 215, 377), fill='#3b5668', width=1)
    d.rectangle((487, 390, 718, 411), fill='#0e192c')
    d.text((504, 391), 'EXTRACTED-SIM FEEDBACK', font=font(10, mono=True), fill=MUTED)
    return image, cards


def build():
    OUT.mkdir(parents=True, exist_ok=True)
    poster, cards = base()
    poster.save(OUT / 'mg-flow.png', optimize=True)
    # A common palette preserves the static art while only the signal moves.
    palette = poster.quantize(colors=128)
    frames = []
    for index in range(60):
        t = index / 60
        frame = poster.copy()
        d = ImageDraw.Draw(frame)
        active = min(int(t * 3), 2)
        color = [CYAN, GOLD, LILAC][active]
        d.rounded_rectangle(cards[active], radius=10, outline=color, width=2)
        # Continuous non-flashing signal on the chip and the forward flow.
        x = 874 + int(166 * ((t * 2) % 1))
        d.ellipse((x - 3, 155, x + 3, 161), fill=WHITE)
        x = 367 + int(466 * t)
        if 376 < x < 439 or 761 < x < 824:
            d.ellipse((x - 4, 341, x + 4, 349), fill=CYAN)
        # Pulse travels back through the extraction/simulation feedback line.
        x = 987 - int(772 * t)
        if x < 487 or x > 718:
            d.ellipse((x - 3, 397, x + 3, 403), fill=CYAN)
        frames.append(frame.quantize(palette=palette, dither=Image.Dither.NONE))
    frames[0].save(
        OUT / 'mg-flow.gif',
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
        optimize=True,
        disposal=1,
    )
    print('Rendered README artwork:', OUT.relative_to(ROOT))
    print('Animated GIF:', (OUT / 'mg-flow.gif').stat().st_size, 'bytes, 60 frames')


if __name__ == '__main__':
    build()

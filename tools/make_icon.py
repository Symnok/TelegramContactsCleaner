"""
Generates the application icon: icon.ico (16-256 px) and icon.png (256 px).

  python tools/make_icon.py

Design: blue rounded square, white contact card with a person silhouette,
red round badge with a white "x" (remove contact) at the bottom right.
Drawn at 1024 px and scaled down for smooth edges.
"""
import os
from PIL import Image, ImageDraw, ImageFilter

OUT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 1024


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def rounded_mask(size, box, radius):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle(box, radius=radius, fill=255)
    return m


def render(small=False):
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- background: vertical gradient in a rounded square ---
    top, bottom = (64, 170, 240, 255), (22, 110, 200, 255)
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        gd.line([(0, y), (S, y)], fill=lerp(top, bottom, y / (S - 1)))
    bg_box = (40, 40, S - 40, S - 40)
    img.paste(grad, (0, 0), rounded_mask((S, S), bg_box, 210))

    # soft top highlight
    hl = Image.new("RGBA", (S, S), (255, 255, 255, 0))
    ImageDraw.Draw(hl).ellipse((-200, -620, S + 200, 430), fill=(255, 255, 255, 38))
    hl.putalpha(Image.composite(hl.getchannel("A"), Image.new("L", (S, S), 0),
                                rounded_mask((S, S), bg_box, 210)))
    img = Image.alpha_composite(img, hl)

    # --- contact card with drop shadow ---
    card = (215, 205, 765, 800)
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (card[0] + 14, card[1] + 26, card[2] + 14, card[3] + 26), radius=70, fill=(0, 30, 80, 110))
    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(22)))

    d = ImageDraw.Draw(img)
    d.rounded_rectangle(card, radius=70, fill=(255, 255, 255, 255))
    # index tabs on the card's left edge (address book look)
    for y in (() if small else (330, 470, 610)):
        d.rounded_rectangle((card[0] - 34, y, card[0] + 30, y + 70), radius=22, fill=(205, 228, 248, 255))

    # person silhouette
    blue = (30, 120, 205, 255)
    cx = (card[0] + card[2]) // 2 + 10
    d.ellipse((cx - 105, 290, cx + 105, 500), fill=blue)            # head
    d.chord((cx - 190, 530, cx + 190, 900), 180, 360, fill=blue)     # shoulders

    # --- red "remove" badge (bigger at small sizes so it stays readable) ---
    bx, by, br = (705, 705, 290) if small else (735, 735, 205)
    badge_sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(badge_sh).ellipse((bx - br + 8, by - br + 18, bx + br + 8, by + br + 18),
                                     fill=(60, 0, 0, 120))
    img = Image.alpha_composite(img, badge_sh.filter(ImageFilter.GaussianBlur(18)))
    d = ImageDraw.Draw(img)
    d.ellipse((bx - br, by - br, bx + br, by + br), fill=(255, 255, 255, 255))      # white ring
    r2 = br - (45 if small else 30)
    d.ellipse((bx - r2, by - r2, bx + r2, by + r2), fill=(229, 57, 53, 255))
    k, w = (110, 80) if small else (78, 50)
    d.line((bx - k, by - k, bx + k, by + k), fill=(255, 255, 255, 255), width=w)
    d.line((bx - k, by + k, bx + k, by - k), fill=(255, 255, 255, 255), width=w)
    for px, py in ((bx - k, by - k), (bx + k, by + k), (bx - k, by + k), (bx + k, by - k)):
        d.ellipse((px - w // 2, py - w // 2, px + w // 2, py + w // 2), fill=(255, 255, 255, 255))
    return img


def main():
    big, small = render(), render(small=True)
    sizes = [256, 128, 64, 48, 40, 32, 24, 20, 16]
    frames = [(small if s <= 24 else big).resize((s, s), Image.LANCZOS) for s in sizes]
    ico = os.path.join(OUT_DIR, "icon.ico")
    frames[0].save(ico, format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[1:])
    frames[0].save(os.path.join(OUT_DIR, "icon.png"))
    print("written", ico, "and icon.png")


if __name__ == "__main__":
    main()

"""Images du bot MT5 : visuels des menus et graphique avec entrée, Stop Loss et Take Profit."""
import io
import random

from PIL import Image, ImageDraw, ImageFilter, ImageFont

GOLD, UP, DN = (245, 184, 61), (47, 208, 137), (255, 138, 77)
BG, GRID, INK, MUTED = (7, 8, 11), (28, 30, 37), (242, 243, 246), (142, 146, 158)
BLUE, VIOLET = (92, 156, 255), (178, 132, 255)
BANNERS = {
    "menu": "B2K X MT5", "signal": "SIGNAUX", "auto": "AUTO",
    "stats": "RESULTATS", "test": "STRATEGIES", "set": "REGLAGES",
}


def _font(size: int):
    return ImageFont.load_default(size=size)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def banner(kind: str) -> bytes:
    w, h = 1000, 400
    glow = Image.new("RGB", (w, h), BG)
    ImageDraw.Draw(glow).ellipse([430, -280, 1150, 230], fill=(92, 62, 12))
    img = glow.filter(ImageFilter.GaussianBlur(110))
    d = ImageDraw.Draw(img)
    rng, y, pts = random.Random("mt5" + kind), 300.0, []
    for i in range(48):
        y = min(340, max(60, y - 4.2 + rng.uniform(-20, 20)))
        pts.append((520 + i * 10.2, y))
    d.line(pts, fill=GOLD, width=5, joint="curve")
    d.ellipse([pts[-1][0] - 9, pts[-1][1] - 9, pts[-1][0] + 9, pts[-1][1] + 9], fill=INK)
    title = BANNERS.get(kind, BANNERS["menu"])
    d.text((56, 200), title, font=_font(68), fill=INK, anchor="lm")
    d.rectangle([58, 258, 178, 264], fill=GOLD)
    return _png(img)


def chart(ind, title: str, digits: int, side: int = 0, entry: float = 0, sl: float = 0, tp: float = 0) -> bytes:
    """ind : Indicators. Dessine les 70 dernières bougies, les EMA 50 et 200, et les niveaux du signal."""
    w, h, left, right, top, bottom = 1000, 640, 24, 850, 92, 604
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    n = min(70, len(ind.bars))
    start = len(ind.bars) - n
    bars = ind.bars[start:]
    lo, hi = min(b.l for b in bars), max(b.h for b in bars)
    levels = [(tp, "TP", UP), (entry, "PRIX", INK), (sl, "SL", DN)] if side else []
    for v, *_ in levels:
        lo, hi = min(lo, v), max(hi, v)
    pad = (hi - lo or 1) * 0.06
    lo, hi = lo - pad, hi + pad
    ypos = lambda v: bottom - (v - lo) / (hi - lo) * (bottom - top)
    step = (right - left) / n
    xpos = lambda i: left + (i + 0.5) * step

    small = _font(20)
    for k in range(6):
        v = lo + (hi - lo) * k / 5
        d.line([left, ypos(v), right, ypos(v)], fill=GRID)
        if not levels:
            d.text((right + 12, ypos(v)), f"{v:.{digits}f}", font=small, fill=MUTED, anchor="lm")
    if side:      # zone de gain et zone de perte
        shade = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        z = ImageDraw.Draw(shade)
        x0 = right - (right - left) * 0.3
        z.rectangle([x0, min(ypos(entry), ypos(tp)), right, max(ypos(entry), ypos(tp))], fill=(*UP, 42))
        z.rectangle([x0, min(ypos(entry), ypos(sl)), right, max(ypos(entry), ypos(sl))], fill=(*DN, 42))
        img.paste(Image.alpha_composite(img.convert("RGBA"), shade).convert("RGB"))
        d = ImageDraw.Draw(img)
    for i, b in enumerate(bars):
        x, col = xpos(i), UP if b.c >= b.o else DN
        d.line([x, ypos(b.h), x, ypos(b.l)], fill=col, width=2)
        y1, y2 = sorted((ypos(b.o), ypos(b.c)))
        d.rectangle([x - step * 0.34, y1, x + step * 0.34, max(y2, y1 + 1)], fill=col)
    for line, col in ((ind.fast, BLUE), (ind.slow, VIOLET)):
        pts = [(xpos(i), ypos(v)) for i, v in enumerate(line[start:]) if v is not None and lo <= v <= hi]
        if len(pts) > 1:
            d.line(pts, fill=col, width=3, joint="curve")
    placed = []
    for v, name, col in levels:
        y = ypos(v)
        for x in range(left, int(right), 18):
            d.line([x, y, x + 10, y], fill=col, width=2)
        ty = y
        while any(abs(ty - p) < 46 for p in placed):
            ty += 4
        placed.append(ty)
        d.rounded_rectangle([right + 6, ty - 22, w - 8, ty + 22], 6, fill=col)
        d.text((right + 14, ty - 10), name, font=_font(15), fill=BG, anchor="lm")
        d.text((right + 14, ty + 9), f"{v:.{digits}f}", font=_font(20), fill=BG, anchor="lm")
    d.text((left, 44), title, font=_font(34), fill=INK, anchor="lm")
    word, col = {1: ("ACHAT", UP), -1: ("VENTE", DN)}.get(side, ("ATTENDRE", MUTED))
    d.text((w - 20, 44), word, font=_font(34), fill=col, anchor="rm")
    x = left + d.textlength(title, font=_font(34)) + 34
    for name, c2 in (("EMA 50", BLUE), ("EMA 200", VIOLET)):
        d.rectangle([x, 41, x + 22, 46], fill=c2)
        d.text((x + 30, 44), name, font=_font(19), fill=MUTED, anchor="lm")
        x += 140
    return _png(img)

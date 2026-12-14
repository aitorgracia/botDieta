from __future__ import annotations

import io
from datetime import datetime


def render_line_chart(series: list[tuple[str, float]], title: str, y_label: str) -> io.BytesIO | None:
    """Render a simple line chart using Pillow (no matplotlib dependency)."""
    if len(series) < 2:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None

    width, height = 900, 520
    margin_l, margin_r, margin_t, margin_b = 80, 40, 70, 80
    bg = (255, 255, 255)
    axis = (80, 80, 80)
    grid = (230, 230, 230)
    line = (30, 90, 160)
    point = (30, 90, 160)
    text = (30, 30, 30)

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    font_small = ImageFont.load_default()

    xs = [datetime.strptime(d, "%Y-%m-%d") for d, _ in series]
    ys = [float(v) for _, v in series]
    min_y = min(ys)
    max_y = max(ys)
    if abs(max_y - min_y) < 1e-9:
        pad = 1.0 if max(abs(max_y), 1.0) > 10 else 0.1
        min_y -= pad
        max_y += pad
    else:
        pad = (max_y - min_y) * 0.12
        min_y -= pad
        max_y += pad

    plot_w = width - margin_l - margin_r
    plot_h = height - margin_t - margin_b
    x0 = margin_l
    y0 = margin_t
    x1 = margin_l + plot_w
    y1 = margin_t + plot_h

    # grid / y ticks
    ticks = 4
    for i in range(ticks + 1):
        frac = i / ticks
        y = y1 - frac * plot_h
        draw.line([(x0, y), (x1, y)], fill=grid, width=1)
        val = min_y + frac * (max_y - min_y)
        label = f"{val:.2f}".rstrip("0").rstrip(".")
        draw.text((8, y - 6), label, fill=text, font=font_small)

    # axes
    draw.line([(x0, y0), (x0, y1)], fill=axis, width=2)
    draw.line([(x0, y1), (x1, y1)], fill=axis, width=2)

    def sx(dt: datetime) -> float:
        total = (xs[-1] - xs[0]).total_seconds() or 1.0
        return x0 + ((dt - xs[0]).total_seconds() / total) * plot_w

    def sy(v: float) -> float:
        return y1 - ((v - min_y) / (max_y - min_y)) * plot_h

    pts = [(sx(dt), sy(v)) for dt, v in zip(xs, ys)]
    # line
    draw.line(pts, fill=line, width=3)
    for px, py in pts:
        r = 3
        draw.ellipse([(px - r, py - r), (px + r, py + r)], fill=point)

    # x labels (first/mid/last)
    label_positions = [0, len(series)//2, len(series)-1]
    seen = set()
    for idx in label_positions:
        if idx in seen or idx < 0 or idx >= len(series):
            continue
        seen.add(idx)
        d = series[idx][0]
        px = pts[idx][0]
        draw.line([(px, y1), (px, y1 + 4)], fill=axis, width=1)
        draw.text((px - 28, y1 + 10), d, fill=text, font=font_small)

    # title and y label
    draw.text((margin_l, 18), title, fill=text, font=font)
    draw.text((margin_l, 40), y_label, fill=(90, 90, 90), font=font_small)

    # last value annotation
    last = f"Último: {ys[-1]:.2f}"
    draw.text((width - margin_r - 120, 18), last, fill=text, font=font_small)

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out

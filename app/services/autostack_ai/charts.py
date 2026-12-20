"""Small server-rendered SVG charts. No JavaScript library and no external requests.

Only numbers and dates go into the SVG; every text label is escaped. Colours come from CSS classes so the
chart follows the dark and light themes.
"""
from datetime import date
from markupsafe import Markup, escape

W, H = 720, 210
PAD_L, PAD_R, PAD_T, PAD_B = 58, 10, 12, 26


def _short_rand(cents):
    rands = cents / 100
    if rands >= 1_000_000:
        return f"R{rands / 1_000_000:.1f}m"
    if rands >= 1000:
        return f"R{rands / 1000:.0f}k"
    return f"R{rands:.0f}"


def _nice_max(value):
    if value <= 0:
        return 100_00
    magnitude = 10 ** (len(str(int(value))) - 1)
    for step in (1, 2, 2.5, 5, 10):
        top = step * magnitude
        if top >= value:
            return int(top)
    return int(10 * magnitude)


def daily_sales_svg(daily, compare=None):
    """Stacked bars (tyres and products / services) per day, with the comparison period as a line."""
    if len(daily) < 2:
        return Markup("")
    compare = compare or []
    top = _nice_max(max([d["total_cents"] for d in daily] + [c["total_cents"] for c in compare] + [0]))
    plot_w, plot_h = W - PAD_L - PAD_R, H - PAD_T - PAD_B
    step = plot_w / len(daily)
    bar_w = max(2.0, step * 0.68)
    parts = [f'<svg class="ai-chart" viewBox="0 0 {W} {H}" role="img" '
             f'aria-label="Daily sales chart" preserveAspectRatio="xMidYMid meet">']
    for i in range(4):
        value = top * i / 3
        y = PAD_T + plot_h - plot_h * i / 3
        parts.append(f'<line class="grid" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        parts.append(f'<text class="axis" x="{PAD_L - 6}" y="{y + 4:.1f}" text-anchor="end">{escape(_short_rand(value))}</text>')
    for i, d in enumerate(daily):
        x = PAD_L + i * step + (step - bar_w) / 2
        product_h = plot_h * d["product_cents"] / top
        service_h = plot_h * d["service_cents"] / top
        other_h = plot_h * max(0, d["total_cents"] - d["product_cents"] - d["service_cents"]) / top
        y = PAD_T + plot_h
        title = escape(f"{d['day']}: R {d['total_cents'] / 100:,.2f}")
        parts.append(f'<g><title>{title}</title>')
        for cls, h in (("bar-product", product_h), ("bar-service", service_h), ("bar-product", other_h)):
            if h > 0:
                y -= h
                parts.append(f'<rect class="{cls}" x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="1.5"/>')
        parts.append('</g>')
    if compare:
        points = []
        for i, c in enumerate(compare[:len(daily)]):
            x = PAD_L + i * step + step / 2
            y = PAD_T + plot_h - plot_h * c["total_cents"] / top
            points.append(f"{x:.1f},{y:.1f}")
        if len(points) >= 2:
            parts.append(f'<polyline class="line-compare" points="{" ".join(points)}"/>')
    ticks = sorted({0, len(daily) // 2, len(daily) - 1})
    for i in ticks:
        d = date.fromisoformat(daily[i]["day"])
        x = PAD_L + i * step + step / 2
        parts.append(f'<text class="axis" x="{x:.1f}" y="{H - 8}" text-anchor="middle">{d.day} {d.strftime("%b")}</text>')
    parts.append("</svg>")
    return Markup("".join(parts))

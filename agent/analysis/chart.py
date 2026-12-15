"""Render PNG charts from submitted numeric values."""

from decimal import Decimal, InvalidOperation, localcontext
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont


def _display_value(value):
    return str(value) if len(str(value)) <= 23 else f"{value:.6g}"


def render_chart(values):
    """Render a bounded horizontal bar chart with a common zero baseline."""
    if isinstance(values, str):
        entries = [("Value", values)]
    elif isinstance(values, list) and 1 <= len(values) <= 200:
        entries = [
            (" / ".join(([item["period"]] if item["period"] else []) + [
                value if value is not None else "(missing)" for value in item["groups"].values()
            ]) or "Value", item["value"])
            for item in values
        ]
    else:
        raise ValueError("chart_unsupported_value")
    try:
        values = [Decimal(value) for _, value in entries]
    except (InvalidOperation, TypeError):
        raise ValueError("chart_unsupported_value") from None
    if any(not value.is_finite() for value in values):
        raise ValueError("chart_unsupported_value")

    width, row_height = 960, 31
    height = 56 + row_height * len(entries)
    image = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=13)
    label_left, plot_left, plot_right = 16, 286, width - 181
    for index, (label, value) in enumerate(zip((row[0] for row in entries), values)):
        center = 24 + row_height * index
        draw.line((plot_left, center + 15, plot_right, center + 15), fill="#eef1f4")
        fitted = label
        while len(fitted) > 1 and draw.textlength(fitted, font=font) > plot_left - 2 * label_left:
            fitted = fitted[:-2] + "…" if fitted.endswith("…") else fitted[:-1] + "…"
        draw.text((label_left, center), fitted, fill="#213040", font=font, anchor="lm")
        draw.text((plot_right + 13, center), _display_value(value), fill="#213040", font=font, anchor="lm")

    with localcontext() as context:
        context.prec = 80
        minimum, maximum = min(Decimal(0), *values), max(Decimal(0), *values)
        extent = maximum - minimum or Decimal(1)
        usable_width = plot_right - plot_left
        baseline = plot_left + int((-minimum / extent) * usable_width)
        draw.line((baseline, 6, baseline, height - 34), fill="#617184")
        for index, value in enumerate(values):
            center = 24 + row_height * index
            endpoint = plot_left + int(((value - minimum) / extent) * usable_width)
            if endpoint != baseline:
                draw.rectangle((min(endpoint, baseline), center - 6, max(endpoint, baseline), center + 6),
                               fill="#247d83" if value > 0 else "#bf623b")
        draw.text((baseline, height - 29), "0", fill="#617184", font=font, anchor="mt")

    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()

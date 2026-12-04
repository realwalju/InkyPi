"""Stamp a displayed image with a small 'not updated since' notice.

Shown when every refresh has failed for a while (Wi-Fi down, API outage), so a
glance at the frame does not mistake yesterday's weather for today's.
"""

from PIL import Image, ImageDraw

from utils.app_utils import get_font


def _format_since(latest, now, time_format):
    if time_format == "24h":
        clock = latest.strftime("%H:%M")
    else:
        clock = latest.strftime("%I:%M %p").lstrip("0")
    if latest.date() == now.date():
        return clock
    if (now.date() - latest.date()).days < 7:
        return f"{latest.strftime('%a')} {clock}"
    return latest.strftime("%b %d").replace(" 0", " ")


def add_stale_badge(image, latest, now, time_format="12h"):
    """Return a copy of image with a black notice in the bottom-right corner."""
    badged = image.convert("RGB")
    draw = ImageDraw.Draw(badged)
    width, height = badged.size
    size = max(12, round(min(width, height) * 0.035))
    font = get_font("Jost", size, "bold")
    text = f"Not updated since {_format_since(latest, now, time_format)}"
    pad = max(4, size // 3)
    text_width = draw.textlength(text, font=font)
    box_width = text_width + pad * 2
    box_height = size + pad * 2
    margin = max(4, size // 2)
    x1 = width - margin
    y1 = height - margin
    x0 = max(0, x1 - box_width)
    y0 = max(0, y1 - box_height)
    draw.rectangle((x0 - 2, y0 - 2, x1 + 2, y1 + 2), fill="white")
    draw.rectangle((x0, y0, x1, y1), fill="black")
    draw.text((x0 + pad, y0 + pad), text, font=font, fill="white", anchor="lt")
    return badged

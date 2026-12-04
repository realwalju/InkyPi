"""Responsive, high-contrast layout; each panel is clipped to its own bounds."""

from datetime import timedelta

from PIL import Image, ImageDraw
from utils.app_utils import get_font

from .data import clock_time


def _line(draw, text, x, y, width, size, bold=False, fill="black"):
    text = " ".join(str(text).split())
    size = max(9, round(size))
    font = get_font("Jost", size, "bold" if bold else "normal")
    while size > 10 and draw.textlength(text, font=font) > width:
        size -= 1
        font = get_font("Jost", size, "bold" if bold else "normal")
    if draw.textlength(text, font=font) > width:
        while text and draw.textlength(text + "…", font=font) > width:
            text = text[:-1]
        text += "…"
    draw.text((x, y), text, font=font, fill=fill, anchor="lt")


def _paragraph(draw, text, x, y, width, size, lines=2, fill="black", bold=False):
    size = max(10, round(size))
    font = get_font("Jost", size, "bold" if bold else "normal")
    words = str(text).split()
    for row in range(lines):
        if not words:
            break
        current = words.pop(0)
        while words and draw.textlength(current + " " + words[0], font=font) <= width:
            current += " " + words.pop(0)
        if row == lines - 1 and words:
            current += "…"
        # Keep the body size consistent; truncate a long word instead of shrinking a paragraph.
        while current and draw.textlength(current, font=font) > width:
            current = current[:-2] + "…" if len(current) > 1 else ""
        draw.text((x, y + row * size * 1.3), current, font=font, fill=fill, anchor="lt")


def _panel(image, box, draw_content, data, scale):
    x, y, width, height = [round(value) for value in box]
    panel = Image.new("RGB", (max(1, width), max(1, height)), "white")
    draw = ImageDraw.Draw(panel)
    draw_content(draw, data, width, height, scale)
    image.paste(panel, (x, y))


def _weather(draw, data, width, height, scale):
    pad = max(8, round(16 * scale))
    inner = width - 2 * pad
    draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=round(8 * scale), outline="black", width=max(1, round(2 * scale)))
    _line(draw, data["label"].upper(), pad, pad, inner, 15 * scale, bold=True)
    if data.get("message"):
        _paragraph(draw, data["message"], pad, height * .4, inner, 22 * scale)
        return
    # Reserve the lower half for conditions and today's range.
    _line(draw, data["temperature"] + data["unit"], pad, height * .20, inner, min(70 * scale, height * .32), bold=True)
    _line(draw, data["description"], pad, height * .57, inner, 21 * scale)
    _line(draw, f"High {data['high']}°  /  Low {data['low']}°", pad, height * .73, inner, 17 * scale)
    detail = data.get("detail") or f"Feels {data['feels_like']}° · Precip. {data['rain']}%"
    _line(draw, detail, pad, height * .87, inner, 14 * scale)


def _agenda(draw, data, width, height, scale):
    heading = max(24, round(29 * scale))
    warning_height = max(14, round(20 * scale)) if data.get("warning") else 0
    events = data["events"]
    capacity = max(1, int((height - heading - warning_height) / max(28, 43 * scale)))
    visible = events[:capacity]
    hidden = len(events) - len(visible)
    heading_text = data.get("heading", "UP NEXT")
    label = f"{heading_text} · {hidden} MORE" if hidden else heading_text
    _line(draw, label, 0, 0, width, 15 * scale, bold=True)
    if not events:
        _paragraph(draw, data["message"], 0, heading + 12 * scale, width, 22 * scale, lines=3)
    else:
        row_height = (height - heading - warning_height) / len(visible)
        for index, event in enumerate(visible):
            y = heading + index * row_height
            _line(draw, event["when"], 0, y, width, min(14 * scale, row_height * .23))
            title_offset = max(13, 18 * scale)
            title_y = y + title_offset
            size = max(10, min(21 * scale, row_height * .42))
            lines = max(1, min(2, int((row_height - title_offset - 5) / (max(10, round(size)) * 1.3))))
            _paragraph(draw, event["title"], 0, title_y, width, size, lines=lines, bold=True)
            if index < len(visible) - 1:
                draw.line((0, y + row_height - 5 * scale, width, y + row_height - 5 * scale), fill="black")
    if warning_height:
        _line(draw, data["warning"], 0, height - warning_height, width, 12 * scale, bold=True)


def _sensor(draw, data, width, height, scale):
    pad = max(6, round(10 * scale))
    inner = width - 2 * pad
    draw.line((0, 0, width, 0), fill="black", width=max(1, round(2 * scale)))
    _line(draw, data["label"].upper(), pad, pad, inner, 12 * scale, bold=True)
    value = data["value"] + (" " + data["unit"] if data["unit"] and data["value"] not in ("—", "Missing field", "Choose a field") else "")
    _line(draw, value, pad, height * .32, inner, 29 * scale, bold=True)
    _line(draw, data["status"], pad, height - max(13, round(18 * scale)), inner, 11 * scale, bold=data["stale"])


def _reminder(draw, items, width, height, scale):
    """Black banner with one row per item: a small label above the text."""
    draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=round(6 * scale), fill="black")
    pad = max(6, round(12 * scale))
    row_height = height / len(items)
    compact = len(items) > 1
    label_width = max(70, round(150 * scale))
    for index, item in enumerate(items):
        y = index * row_height
        if compact:
            # Label and text share one line so two items fit in little space.
            text_size = min(20 * scale, row_height * .55)
            text_y = y + (row_height - text_size) / 2
            _line(draw, item["label"].upper(), pad, text_y + text_size * .3, label_width - pad, 11 * scale, bold=True, fill="white")
            _line(draw, item["text"], label_width + pad, text_y, width - label_width - 2 * pad, text_size, fill="white")
        else:
            _line(draw, item["label"].upper(), pad, y + pad * .8, width - 2 * pad, 11 * scale, bold=True, fill="white")
            _line(draw, item["text"], pad, y + row_height * .46, width - 2 * pad, 22 * scale, fill="white")
        if index < len(items) - 1:
            line_y = y + row_height - 1
            draw.line((pad, line_y, width - pad, line_y), fill="white", width=1)


def _tips(draw, tips, width, height, scale):
    """One line of out-the-door callouts under a bold label."""
    label = "HEADS UP"
    size = 15 * scale
    label_font_size = max(10, round(12 * scale))
    y = (height - size) / 2
    _line(draw, label, 0, y + (size - label_font_size) / 2, width * .2, 12 * scale, bold=True)
    label_width = max(60, round(92 * scale))
    _line(draw, "   ·   ".join(tips), label_width, y, width - label_width, size, bold=False)


def render_dashboard(dimensions, data):
    width, height = dimensions
    portrait = height > width
    scale = min(width / (480 if portrait else 800), height / (800 if portrait else 480))
    margin = max(10, round(min(dimensions) * .045))
    gap = max(8, round(14 * scale))
    inner_width = width - 2 * margin
    image = Image.new("RGB", dimensions, "white")
    draw = ImageDraw.Draw(image)
    now = data["now"]

    _line(draw, data["title"].upper(), margin, margin, inner_width * .49, 34 * scale, bold=True)
    shown = now + timedelta(days=1) if data.get("tomorrow") else now
    date_label = f"{shown:%a}, {shown:%b} {shown.day}, {shown.year}"
    if data.get("tomorrow"):
        date_label = "Tomorrow · " + date_label
    _line(draw, date_label, margin + inner_width * .53, margin + 9 * scale, inner_width * .47, 21 * scale)
    rule_y = margin + max(32, round(50 * scale))
    draw.line((margin, rule_y, width - margin, rule_y), fill="black", width=max(1, round(2 * scale)))
    top = rule_y + gap
    footer_y = height - margin - max(11, round(14 * scale))
    updated = "Updated " + clock_time(now, data["time_format"])
    _line(draw, updated, margin + inner_width * .55, footer_y, inner_width * .45, 11 * scale)
    if data["weather"]:
        _line(draw, "Weather: Open-Meteo", margin, footer_y, inner_width * .5, 11 * scale)
    bottom = footer_y - gap
    weather, agenda = data["weather"], data["agenda"]

    banner = data.get("banner")
    if banner is None and data.get("reminder"):
        banner = [{"label": "Remember", "text": data["reminder"]}]
    banner = (banner or [])[:2]
    tips = list(data.get("tips") or [])
    single_row_height = max(38, round(56 * scale))
    compact_row_height = max(26, round(36 * scale))
    sensor_height = max(60, round((100 if portrait else 84) * scale)) if data["sensors"] else 0
    tips_height = max(22, round(30 * scale))

    # Weather and events are the core of the screen; keep them readable by giving
    # up space in order: heads-up row (folded into the weather panel), then the
    # second banner row.
    min_main = round((300 if portrait else 150) * scale) if (weather or agenda) else 0

    def banner_height():
        if not banner:
            return 0
        return single_row_height if len(banner) == 1 else compact_row_height * len(banner)

    def main_height():
        used = (banner_height() + gap if banner else 0)
        used += (sensor_height + gap if sensor_height else 0)
        used += (tips_height + gap if tips else 0)
        return bottom - top - used

    folded_tips = []
    if tips and main_height() < min_main:
        folded_tips, tips = tips, []
    if len(banner) > 1 and main_height() < min_main:
        banner = banner[:1]

    if banner:
        reminder_height = banner_height()
        _panel(image, (margin, bottom - reminder_height, inner_width, reminder_height), _reminder, banner, scale)
        bottom -= reminder_height + gap
    if data["sensors"]:
        sensor_width = (inner_width - gap * (len(data["sensors"]) - 1)) / len(data["sensors"])
        for index, sensor in enumerate(data["sensors"]):
            _panel(image, (margin + index * (sensor_width + gap), bottom - sensor_height, sensor_width, sensor_height), _sensor, sensor, scale)
        bottom -= sensor_height + gap

    if tips:
        _panel(image, (margin, bottom - tips_height, inner_width, tips_height), _tips, tips, scale)
        bottom -= tips_height + gap

    available_height = max(1, bottom - top)
    if folded_tips and weather and not weather.get("message"):
        # No room for a heads-up row: put the first callouts on the weather panel's detail line.
        weather = {**weather, "detail": " · ".join(folded_tips[:2])}
    if agenda and data.get("tomorrow"):
        agenda = {**agenda, "heading": "TOMORROW"}
    if weather and agenda:
        if portrait:
            weather_height = available_height * .43
            _panel(image, (margin, top, inner_width, weather_height), _weather, weather, scale)
            _panel(image, (margin, top + weather_height + gap, inner_width, available_height - weather_height - gap), _agenda, agenda, scale)
        else:
            weather_width = inner_width * .40
            _panel(image, (margin, top, weather_width, available_height), _weather, weather, scale)
            _panel(image, (margin + weather_width + gap, top, inner_width - weather_width - gap, available_height), _agenda, agenda, scale)
    elif weather or agenda:
        _panel(image, (margin, top, inner_width, available_height), _weather if weather else _agenda, weather or agenda, scale)
    elif not banner and not data["sensors"]:
        _paragraph(draw, "Add weather, a calendar, or a reminder in Today settings.", margin, top + gap, inner_width, 24 * scale)
    return image

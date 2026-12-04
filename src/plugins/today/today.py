"""A daily overview drawn directly with Pillow for e-ink displays."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from plugins.base_plugin.base_plugin import BasePlugin
from plugins.mqtt_dashboard import mqtt_store
from utils.household_note import get_note

from .data import clock_time, get_agenda, get_sensors, get_weather
from .insights import build_tips
from .layout import render_dashboard
from .reminders import active_reminders


def evening_mode(settings, now):
    """True once the configured 'show tomorrow from' time has passed today."""
    value = str(settings.get("tomorrowFrom") or "").strip()
    if not value:
        return False
    try:
        switch = datetime.strptime(value, "%H:%M").time()
    except ValueError:
        return False
    return now.time().replace(tzinfo=None) >= switch


def banner_items(settings, note, now, time_format):
    """Rows for the black banner: household note, active recurring reminders, then the fixed reminder."""
    items = []
    if note:
        set_at = datetime.fromtimestamp(float(note.get("set_at") or now.timestamp()), now.tzinfo)
        items.append({"label": f"Note · {clock_time(set_at, time_format)}", "text": note["text"]})
    for text in active_reminders(settings.get("reminderRules"), now):
        items.append({"label": "Reminder", "text": text})
    reminder = str(settings.get("reminder") or "").strip()
    if reminder:
        items.append({"label": "Remember", "text": reminder})
    return items


def heads_up(settings, weather, now, tomorrow):
    if settings.get("showHeadsUp") == "false" or not weather or weather.get("message"):
        return []
    tz = now.tzinfo
    if tomorrow:
        day = now.date() + timedelta(days=1)
        start = datetime.combine(day, time(6), tzinfo=tz)
        end = datetime.combine(day, time(22), tzinfo=tz)
    else:
        start = now
        end = datetime.combine(now.date(), time(23, 59), tzinfo=tz)
        if end - start < timedelta(hours=3):
            end = start + timedelta(hours=12)  # late evening: look through the night
    return build_tips(
        weather.get("forecast"), tz, start, end, weather.get("fahrenheit", False),
        settings.get("_time_format", "12h"), sunset=weather.get("sunset"),
    )


class Today(BasePlugin):
    def generate_settings_template(self):
        params = super().generate_settings_template()
        params["mqtt_topics"] = mqtt_store.get_topics()
        return params

    def generate_image(self, settings, device_config):
        tz = ZoneInfo(device_config.get_config("timezone", default="UTC") or "UTC")
        now = datetime.now(tz)
        time_format = device_config.get_config("time_format", default="12h")
        tomorrow = evening_mode(settings, now)
        weather = get_weather(settings, tz, tomorrow) if settings.get("showWeather") != "false" else None
        tips = heads_up({**settings, "_time_format": time_format}, weather, now, tomorrow)
        data = {
            "now": now,
            "tomorrow": tomorrow,
            "time_format": time_format,
            "title": str(settings.get("title") or "Today").strip(),
            "banner": banner_items(settings, get_note(device_config), now, time_format),
            "tips": tips,
            "weather": weather,
            "agenda": get_agenda(settings, now, time_format, tomorrow) if settings.get("showCalendar") != "false" else None,
            "sensors": get_sensors(settings, now.timestamp()),
        }
        width, height = device_config.get_resolution()
        if device_config.get_config("orientation") == "vertical":
            width, height = height, width
        return render_dashboard((width, height), data)

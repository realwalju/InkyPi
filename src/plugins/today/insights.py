"""Turn an hourly forecast into short, glanceable callouts.

"Rain 3–6 PM" or "Freezing by 6 AM" answers the question someone has on the
way out the door faster than a precipitation percentage does. Every function
here is pure, so the rules are easy to test.
"""

from datetime import datetime, timedelta

from .data import clock_time

RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
WET_PROBABILITY = 50          # percent
WET_AMOUNT_MM = 0.3           # per hour
MAX_TIPS = 3


def _hour_label(moment, time_format):
    """'3 PM' / '15:00' — whole hours read faster than '3:00 PM'."""
    if time_format == "24h":
        return moment.strftime("%H:00")
    return moment.strftime("%I %p").lstrip("0")


def hourly_rows(payload, tz):
    """[(datetime, {field: value})] from an Open-Meteo hourly block in timezone tz."""
    hourly = (payload or {}).get("hourly") or {}
    times = hourly.get("time") or []
    rows = []
    for index, stamp in enumerate(times):
        try:
            moment = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
        moment = moment.replace(tzinfo=tz) if moment.tzinfo is None else moment.astimezone(tz)
        values = {}
        for key, series in hourly.items():
            if key != "time" and isinstance(series, list) and index < len(series):
                values[key] = series[index]
        rows.append((moment, values))
    return rows


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_wet(values):
    probability = _num(values.get("precipitation_probability"))
    amount = _num(values.get("precipitation"))
    code = values.get("weather_code")
    if probability is not None and probability >= WET_PROBABILITY:
        return True
    if amount is not None and amount >= WET_AMOUNT_MM:
        return True
    # A rain or snow weather code counts unless the forecast itself calls it unlikely.
    return code in (RAIN_CODES | SNOW_CODES) and (probability is None or probability >= 30)


def _kind(rows):
    codes = [values.get("weather_code") for _, values in rows]
    return "Snow" if any(code in SNOW_CODES for code in codes) else "Rain"


def precipitation_tip(rows, time_format):
    """'Rain 3–6 PM', 'Rain until 2 PM', 'Rain from 4 PM' or 'Rain most of the day'."""
    if not rows:
        return None
    wet = [_is_wet(values) for _, values in rows]
    if not any(wet):
        return None
    wet_rows = [row for row, is_wet in zip(rows, wet) if is_wet]
    kind = _kind(wet_rows)
    if wet[0]:
        # Wet now: say when it stops.
        for (moment, _), is_wet in zip(rows, wet):
            if not is_wet:
                return f"{kind} until {_hour_label(moment, time_format)}"
        return f"{kind} most of the day"
    first = wet.index(True)
    start = rows[first][0]
    for index in range(first + 1, len(rows)):
        if not wet[index]:
            end = rows[index][0]
            if (end - start) <= timedelta(hours=1):
                return f"{kind} around {_hour_label(start, time_format)}"
            return f"{kind} {_hour_label(start, time_format)}–{_hour_label(end, time_format)}"
    return f"{kind} from {_hour_label(start, time_format)}"


def _extreme(rows, key, pick):
    candidates = [(_num(values.get(key)), moment) for moment, values in rows]
    candidates = [(value, moment) for value, moment in candidates if value is not None]
    if not candidates:
        return None, None
    return pick(candidates, key=lambda item: item[0])


def build_tips(payload, tz, window_start, window_end, fahrenheit, time_format,
               sunset=None, freeze_horizon_hours=18):
    """Up to MAX_TIPS short strings for the forecast between window_start and window_end."""
    rows = hourly_rows(payload, tz)
    # Include the hour already in progress.
    floor = window_start.replace(minute=0, second=0, microsecond=0)
    window = [(m, v) for m, v in rows if floor <= m < window_end]
    if not window:
        return []
    tips = []

    rain = precipitation_tip(window, time_format)
    if rain:
        tips.append(rain)

    freezing = 32 if fahrenheit else 0
    freeze_rows = [(m, v) for m, v in rows if floor <= m < floor + timedelta(hours=freeze_horizon_hours)]
    low, low_at = _extreme(freeze_rows, "temperature_2m", min)
    if low is not None and low <= freezing:
        tips.append(f"Freezing by {_hour_label(low_at, time_format)} ({low:.0f}°)")

    high, high_at = _extreme(window, "temperature_2m", max)
    hot = 90 if fahrenheit else 32
    if high is not None and high >= hot:
        tips.append(f"Hot: {high:.0f}° at {_hour_label(high_at, time_format)}")

    gust, gust_at = _extreme(window, "wind_gusts_10m", max)
    gusty = 31 if fahrenheit else 50   # mph / km/h
    if gust is not None and gust >= gusty:
        tips.append(f"Gusts {gust:.0f} {'mph' if fahrenheit else 'km/h'} at {_hour_label(gust_at, time_format)}")

    uv, uv_at = _extreme(window, "uv_index", max)
    if uv is not None and uv >= 6:
        tips.append(f"UV {uv:.0f} around {_hour_label(uv_at, time_format)}")

    low_window, _ = _extreme(window, "temperature_2m", min)
    swing = 22 if fahrenheit else 12
    if high is not None and low_window is not None and high - low_window >= swing:
        tips.append(f"Dress in layers: {low_window:.0f}° to {high:.0f}°")

    if sunset and window_start <= sunset < window_end:
        tips.append(f"Sunset {clock_time(sunset, time_format)}")

    return tips[:MAX_TIPS]

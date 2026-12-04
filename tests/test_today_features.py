"""Daily-life additions to Today: reminders, heads-up callouts, evening view, leave-by, notes."""

import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import icalendar
import pytest
from flask import Flask

from model import PlaylistManager

from plugins.today import data
from plugins.today.insights import build_tips, precipitation_tip
from plugins.today.layout import render_dashboard
from plugins.today.reminders import active_reminders, parse_rules
from plugins.today.today import banner_items, evening_mode, heads_up
from utils import household_note

TZ = ZoneInfo("America/Los_Angeles")


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)   # Dec 2026: the 2nd is a Wednesday


# ---------------------------------------------------------------- reminders

RULES = """
# comments and blank lines are ignored
Wed 18:00-23:59: Bins out tonight
Wed 18:00-23:59 every 2 weeks from 2026-12-02: Recycling too
weekdays 07:00-08:30: Pack lunches
Sun 20:00-09:00: Water the plants
1st, 15th: Pay the sitter
last: Change the filter
Mon-Fri: Workday
not a rule
Funday: nope
"""


def test_reminder_rules_parse_and_report_bad_lines():
    rules, errors = parse_rules(RULES)
    assert len(rules) == 7
    assert len(errors) == 2
    assert errors[0].startswith("Line 10") and "funday" in errors[1].lower()


@pytest.mark.parametrize("moment,expected", [
    (at(2, 19), ["Bins out tonight", "Recycling too", "Workday"]),
    (at(9, 19), ["Bins out tonight", "Workday"]),                    # alternate week: no recycling
    (at(16, 19), ["Bins out tonight", "Recycling too", "Workday"]),
    (at(2, 17, 59), ["Workday"]),
    (at(3, 7, 30), ["Pack lunches", "Workday"]),
    (at(6, 21), ["Water the plants"]),                                 # Sunday evening
    (at(7, 8, 0), ["Pack lunches", "Water the plants", "Workday"]),    # Monday morning, carried over
    (at(7, 8, 59), ["Water the plants", "Workday"]),
    (at(7, 9, 0), ["Workday"]),
    (at(1, 12), ["Pay the sitter", "Workday"]),
    (at(31, 12), ["Change the filter", "Workday"]),
    (at(5, 12), []),                                                   # Saturday
])
def test_active_reminders(moment, expected):
    assert active_reminders(RULES, moment) == expected


def test_banner_puts_note_first_then_rules_then_fixed_reminder():
    note = {"text": "Dog fed", "set_at": at(2, 7, 15).timestamp()}
    items = banner_items({"reminderRules": "daily: Take vitamins", "reminder": "Library books"}, note, at(2, 9), "12h")
    assert [i["text"] for i in items] == ["Dog fed", "Take vitamins", "Library books"]
    assert items[0]["label"] == "Note · 7:15 AM"


# ---------------------------------------------------------------- heads-up

def forecast(start, hours, **series):
    times = [(start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(hours)]
    hourly = {"time": times}
    for key, values in series.items():
        hourly[key] = values if isinstance(values, list) else [values] * hours
    return {"hourly": hourly}


def test_rain_window_and_dry_spells():
    start = at(3, 8)
    probabilities = [0, 0, 0, 0, 0, 0, 0, 80, 90, 70, 10, 0, 0, 0]   # wet 15:00-17:59
    payload = forecast(start, 14, precipitation_probability=probabilities, temperature_2m=10)
    tips = build_tips(payload, TZ, start, at(3, 22), False, "12h")
    assert tips[0] == "Rain 3 PM–6 PM"


@pytest.mark.parametrize("wet,expected", [
    ([1, 1, 0, 0], "Rain until 10 AM"),
    ([1, 1, 1, 1], "Rain most of the day"),
    ([0, 0, 1, 1], "Rain from 10 AM"),
    ([0, 1, 0, 0], "Rain around 9 AM"),
    ([0, 0, 0, 0], None),
])
def test_precipitation_phrasing(wet, expected):
    rows = [(at(3, 8 + i), {"precipitation_probability": 90 if w else 0}) for i, w in enumerate(wet)]
    assert precipitation_tip(rows, "12h") == expected


def test_snow_frost_heat_uv_and_sunset_callouts():
    start = at(3, 12)
    temps = [33, 30, 20, 10, 5, 1, -2, -4, -5, -3, 0, 2]
    payload = forecast(start, 12, temperature_2m=temps, weather_code=[73] * 2 + [0] * 10,
                       precipitation_probability=[60, 60] + [0] * 10, uv_index=[7] + [0] * 11)
    tips = build_tips(payload, TZ, start, at(3, 23, 59), False, "12h", sunset=at(3, 16, 50))
    assert tips[0] == "Snow until 2 PM"
    assert tips[1] == "Freezing by 8 PM (-5°)"
    assert tips[2] == "Hot: 33° at 12 PM"            # MAX_TIPS keeps the three most important
    tips = build_tips(payload, TZ, start, at(3, 23, 59), True, "24h")
    assert "Freezing" in tips[1] and "PM" not in " ".join(tips)


def test_heads_up_uses_tomorrow_window_in_evening_mode():
    start = at(3, 0)
    probability = [0] * 24 + [0] * 8 + [90] * 4 + [0] * 12   # tomorrow 08:00-11:59
    payload = forecast(start, 48, precipitation_probability=probability, temperature_2m=10)
    weather = {"forecast": payload, "fahrenheit": False, "sunset": at(4, 16, 50)}
    assert heads_up({}, weather, at(3, 20), tomorrow=True)[0] == "Rain 8 AM–12 PM"
    assert heads_up({"showHeadsUp": "false"}, weather, at(3, 20), tomorrow=True) == []


@pytest.mark.parametrize("setting,moment,expected", [
    ("19:00", at(3, 18, 59), False), ("19:00", at(3, 19, 0), True), ("", at(3, 23), False), ("bad", at(3, 23), False),
])
def test_evening_mode(setting, moment, expected):
    assert evening_mode({"tomorrowFrom": setting}, moment) is expected


def test_weather_tomorrow_panel(monkeypatch):
    payload = {
        "current": {"temperature_2m": 5, "apparent_temperature": 3, "weather_code": 0},
        "daily": {"weather_code": [0, 61], "temperature_2m_max": [8, 11.4], "temperature_2m_min": [1, 2],
                  "precipitation_probability_max": [0, 70], "uv_index_max": [1, 2.2],
                  "sunrise": ["2026-12-03T07:10", "2026-12-04T07:11"],
                  "sunset": ["2026-12-03T16:50", "2026-12-04T16:50"]},
        "hourly": {"time": []},
    }
    response = MagicMock()
    response.__enter__.return_value = response
    response.json.return_value = payload
    get = MagicMock(return_value=response)
    monkeypatch.setattr(data.requests, "get", get)
    result = data.get_weather({"latitude": "1", "longitude": "1", "locationName": "Home"}, TZ, tomorrow=True)
    assert result["label"] == "Tomorrow · Home"
    assert (result["temperature"], result["description"], result["detail"]) == ("11", "Light rain", "Precip. 70% · UV 2")
    assert result["sunset"] == at(4, 16, 50)
    assert get.call_args.kwargs["params"]["wind_speed_unit"] == "kmh"


# ---------------------------------------------------------------- agenda

def calendar(*events):
    body = "\r\n".join("BEGIN:VEVENT\r\n" + e + "\r\nEND:VEVENT" for e in events)
    return icalendar.Calendar.from_ical(
        f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\n{body}\r\nEND:VCALENDAR")


def test_leave_by_for_in_person_events_only():
    cal = calendar(
        "UID:1\r\nSUMMARY:Dentist\r\nLOCATION:12 Main St\r\nDTSTART:20261203T140000\r\nDTEND:20261203T150000",
        "UID:2\r\nSUMMARY:Standup\r\nLOCATION:https://zoom.us/j/1\r\nDTSTART:20261203T150000\r\nDTEND:20261203T151500",
        "UID:3\r\nSUMMARY:Lunch\r\nLOCATION:Cafe\r\nDTSTART:20261203T121000\r\nDTEND:20261203T130000",
        "UID:4\r\nSUMMARY:Trip\r\nLOCATION:Airport\r\nDTSTART:20261208T090000\r\nDTEND:20261208T100000",
    )
    events = {e["title"]: e["when"] for e in data.agenda_events(cal, at(3, 12), "12h", travel_minutes=25)}
    assert events["Dentist"] == "Today · 2:00 PM · leave 1:35 PM"
    assert events["Standup"] == "Today · 3:00 PM"
    assert events["Lunch"] == "Today · 12:10 PM · leave now"
    assert "leave" not in events["Trip"]
    assert "leave" not in data.agenda_events(cal, at(3, 12), "12h")[0]["when"]


def test_tomorrow_agenda_keeps_only_tomorrows_events(monkeypatch):
    cal_text = calendar(
        "UID:1\r\nSUMMARY:Tonight\r\nDTSTART:20261203T210000\r\nDTEND:20261203T220000",
        "UID:2\r\nSUMMARY:Dentist\r\nDTSTART:20261204T090000\r\nDTEND:20261204T100000",
        "UID:3\r\nSUMMARY:Holiday\r\nDTSTART;VALUE=DATE:20261204\r\nDTEND;VALUE=DATE:20261205",
        "UID:4\r\nSUMMARY:Later\r\nDTSTART:20261206T090000\r\nDTEND:20261206T100000",
        "UID:5\r\nSUMMARY:Late show\r\nDTSTART:20261203T230000\r\nDTEND:20261204T010000",
    ).to_ical()
    response = MagicMock()
    response.__enter__.return_value = response
    response.content = cal_text
    monkeypatch.setattr(data.requests, "get", MagicMock(return_value=response))
    result = data.get_agenda({"calendarUrls": "https://cal"}, at(3, 20), "12h", tomorrow=True)
    assert [(e["title"], e["when"]) for e in result["events"]] == [
        ("Holiday", "All day"), ("Late show", "Tonight · 11:00 PM"), ("Dentist", "9:00 AM")]
    empty = data.get_agenda({"calendarUrls": "https://cal"}, at(6, 20), "12h", tomorrow=True)
    assert empty["message"] == "Nothing on the calendar tomorrow"


# ---------------------------------------------------------------- layout

@pytest.mark.parametrize("size", [(800, 480), (480, 800), (400, 300), (300, 400)])
def test_dashboard_renders_with_every_section(size):
    image = render_dashboard(size, {
        "now": at(3, 9), "tomorrow": True, "time_format": "12h", "title": "Home",
        "banner": [{"label": "Note · 7:15 AM", "text": "Dog fed"}, {"label": "Reminder", "text": "Bins out"}],
        "tips": ["Rain 3 PM–6 PM", "UV 6 around 1 PM", "Sunset 4:52 PM"],
        "weather": {"label": "Tomorrow · Home", "message": None, "temperature": "11", "unit": "°C",
                    "description": "Rain", "feels_like": None, "high": "11", "low": "2", "rain": "70",
                    "detail": "Precip. 70%"},
        "agenda": {"events": [{"when": "9:00 AM", "title": "Dentist"}], "message": "", "warning": ""},
        "sensors": [{"label": "Room", "value": "21", "unit": "°C", "status": "just now", "stale": False}] * 3,
    })
    assert image.size == size


# ---------------------------------------------------------------- household note

class NoteConfig:
    def __init__(self):
        self.values = {}
        self.playlist_manager = PlaylistManager.from_dict({"playlists": [{
            "name": "Default", "start_time": "00:00", "end_time": "24:00",
            "plugins": [{"plugin_id": "today", "name": "Home", "plugin_settings": {},
                         "refresh": {"interval": 86400}, "latest_refresh_time": "2026-12-03T07:00:00+00:00"}],
        }]})

    def get_config(self, key=None, default=None):
        return self.values.get(key, default)

    def get_playlist_manager(self):
        return self.playlist_manager

    def today_cache_time(self):
        return self.playlist_manager.playlists[0].plugins[0].latest_refresh_time

    def update_value(self, key, value, write=False):
        self.values[key] = value


def test_note_expiry():
    config = NoteConfig()
    household_note.set_note(config, "  Back at 6  ", hours=2, now=1000)
    assert household_note.get_note(config, now=1000 + 7199)["text"] == "Back at 6"
    assert household_note.get_note(config, now=1000 + 7200) is None
    household_note.set_note(config, "Forever", now=1000)
    assert household_note.get_note(config, now=10 ** 10)["text"] == "Forever"
    household_note.clear_note(config)
    assert household_note.get_note(config) is None
    assert household_note.set_note(config, "Odd", hours=float("nan"), now=1000)["expires_at"] is None
    config.values["household_note"]["expires_at"] = "garbage"
    assert household_note.get_note(config) is None


def test_expired_note_is_removed_and_today_renders_afresh():
    config = NoteConfig()
    household_note.set_note(config, "Back at 6", hours=1, now=1000)
    assert household_note.seconds_until_expiry(config, now=1000 + 600) == 3000
    assert not household_note.expire_if_due(config, now=1000 + 600)
    assert config.today_cache_time() is not None
    assert household_note.expire_if_due(config, now=1000 + 3600)
    assert config.values["household_note"] is None and config.today_cache_time() is None
    assert household_note.seconds_until_expiry(config) is None
    assert not household_note.expire_if_due(config)


@pytest.fixture
def note_app(monkeypatch):
    from blueprints import main

    app = Flask(__name__)
    app.config["DEVICE_CONFIG"] = NoteConfig()
    app.config["REFRESH_TASK"] = MagicMock()
    app.register_blueprint(main.main_bp)
    refreshes = []
    monkeypatch.setattr(main, "_refresh_today_in_background", lambda app: refreshes.append(app))
    app.refreshes = refreshes
    return app


def test_note_api_accepts_json_form_and_plain_text(note_app):
    client = note_app.test_client()
    assert client.post("/api/note", json={"text": "Dog fed", "hours": 2}).status_code == 200
    assert note_app.config["DEVICE_CONFIG"].today_cache_time() is None  # cached Today render dropped
    assert client.get("/api/note").get_json()["note"]["text"] == "Dog fed"
    assert client.post("/api/note", data={"text": "From a form"}).status_code == 200
    assert client.post("/api/note", data="Plain body", content_type="text/plain").get_json()["note"]["text"] == "Plain body"
    assert len(note_app.refreshes) == 3
    assert client.delete("/api/note").status_code == 200
    assert client.get("/api/note").get_json()["note"] is None


@pytest.mark.parametrize("payload,error", [
    ({"text": "   "}, "Write a note"), ({"text": "x" * 141}, "under 140"),
    ({"text": "ok", "hours": "soon"}, "number"), ({"text": "ok", "hours": -1}, "between"),
    ({"text": "ok", "hours": "nan"}, "between"), ({"text": "ok", "hours": "inf"}, "between"),
])
def test_note_api_validates(note_app, payload, error):
    response = note_app.test_client().post("/api/note", json=payload)
    assert response.status_code == 400 and error in response.get_json()["error"]


def test_health_endpoint_reports_503_when_loop_is_unhealthy(note_app, tmp_path):
    config = note_app.config["DEVICE_CONFIG"]
    config.BASE_DIR = str(tmp_path)
    task = note_app.config["REFRESH_TASK"]
    task.get_health.return_value = {"healthy": False, "instances": []}
    response = note_app.test_client().get("/api/health")
    assert response.status_code == 503
    body = response.get_json()
    assert body["healthy"] is False and "system" in body and "plugin_load_errors" in body

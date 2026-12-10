"""Schedule page: scenes (playlists) with days and on/off switches, and slides (plugin instances)."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import pytz
from flask import Flask
from jinja2 import ChoiceLoader, FileSystemLoader

import refresh_task as rt
from config import Config
from model import Playlist, PlaylistManager, normalize_days, time_to_minutes

SRC = Path(__file__).resolve().parents[1] / "src"
TZ = pytz.timezone("America/Los_Angeles")


def _slide(plugin_id, name=None, enabled=True, **settings):
    return {"plugin_id": plugin_id, "name": name or plugin_id, "plugin_settings": settings,
            "refresh": {"interval": 3600}, "enabled": enabled}


def _scene(name, start="00:00", end="24:00", slides=(), **extra):
    return Playlist(name, start, end, [_slide(*s) if isinstance(s, tuple) else s for s in slides], **extra)


def _at(day, hhmm):
    """A time in the device zone; day 0 is Monday 2024-01-01."""
    hours, minutes = (int(x) for x in hhmm.split(":"))
    return TZ.localize(datetime(2024, 1, 1 + day, hours, minutes))


# ------------------------------------------------------------------ model

@pytest.mark.parametrize("days,expected", [
    (None, None), ([], None), (list(range(7)), None), ([6, 0, 0], [0, 6]),
    (["1", 3], [1, 3]), ("Mon", None), ([9], None),
])
def test_normalize_days(days, expected):
    assert normalize_days(days) == expected


@pytest.mark.parametrize("value,expected", [
    ("00:00", 0), ("06:30", 390), ("24:00", 1440), ("24:01", None), ("7", None), (None, None), ("ab:cd", None),
])
def test_time_to_minutes(value, expected):
    assert time_to_minutes(value) == expected


def test_overnight_scene_on_chosen_days_runs_past_midnight():
    friday_night = _scene("Late", "22:00", "03:00", [("clock",)], days=[4])
    assert friday_night.is_active_at(_at(4, "23:00"))       # Friday evening
    assert friday_night.is_active_at(_at(5, "02:00"))       # early Saturday is still Friday's night
    assert not friday_night.is_active_at(_at(5, "23:00"))   # Saturday evening
    assert not friday_night.is_active_at(_at(4, "02:00"))   # early Friday belongs to Thursday


def test_active_scene_skips_switched_off_empty_and_fully_paused_scenes():
    default = _scene("Default", slides=[("clock",)])
    manager = PlaylistManager([
        default,
        _scene("Off", "08:00", "09:00", [("weather",)], enabled=False),
        _scene("Empty", "08:00", "10:00"),
        _scene("Paused", "08:00", "11:00", [_slide("comic", enabled=False)]),
    ])
    assert manager.determine_active_playlist(_at(0, "08:30")) is default

    manager.playlists.append(_scene("Morning", "07:00", "12:00", [("today",)]))
    assert manager.determine_active_playlist(_at(0, "08:30")).name == "Morning"  # shortest usable window wins


def test_weekday_scenes_only_win_on_their_days():
    manager = PlaylistManager([_scene("Default", slides=[("clock",)]),
                               _scene("Weekend", "08:00", "12:00", [("apod",)], days=[5, 6])])
    assert manager.determine_active_playlist(_at(5, "09:00")).name == "Weekend"
    assert manager.determine_active_playlist(_at(2, "09:00")).name == "Default"


def test_rotation_skips_paused_slides_and_stops_when_all_are_paused():
    scene = _scene("S", slides=[("a",), _slide("b", enabled=False), ("c",)])
    assert [scene.get_next_plugin().name for _ in range(4)] == ["a", "c", "a", "c"]
    for plugin in scene.plugins:
        plugin.enabled = False
    assert scene.get_next_plugin() is None
    assert _scene("Empty").get_next_plugin() is None


def test_reorder_keeps_the_rotation_on_the_same_slide():
    scene = _scene("S", slides=[("a",), ("b",), ("c",)], current_plugin_index=1)  # "b" shown last
    assert scene.reorder([("c", "c"), ("b", "b"), ("a", "a")])
    assert [p.name for p in scene.plugins] == ["c", "b", "a"]
    assert scene.plugins[scene.current_plugin_index].name == "b"
    assert scene.get_next_plugin().name == "a"
    assert not scene.reorder([("c", "c"), ("b", "b")])                # a slide is missing
    assert not scene.reorder([("c", "c"), ("b", "b"), ("x", "x")])   # a slide is unknown
    assert [p.name for p in scene.plugins] == ["c", "b", "a"]


@pytest.mark.parametrize("current,remove,next_name", [
    (2, 0, "d"),     # removing an earlier slide: the rotation carries on after "c"
    (1, 1, "c"),     # removing the slide shown last: the one after it is next
    (0, 0, "b"),     # ... also at the start of the list
    (1, 3, "c"),     # removing a later slide changes nothing
    (None, 0, "b"),  # nothing shown yet
])
def test_removing_a_slide_keeps_the_rotation_in_place(current, remove, next_name):
    scene = _scene("S", slides=[("a",), ("b",), ("c",), ("d",)], current_plugin_index=current)
    scene.remove_plugin_at(remove)
    assert scene.get_next_plugin().name == next_name


def test_removing_the_last_slide_resets_the_rotation():
    scene = _scene("S", slides=[("a",)], current_plugin_index=0)
    scene.remove_plugin_at(0)
    assert scene.current_plugin_index is None and scene.get_next_plugin() is None


def test_timeline_shows_the_winner_for_each_part_of_the_day():
    manager = PlaylistManager([
        _scene("Default", slides=[("clock",)]),
        _scene("Morning", "06:30", "09:00", [("today",)], days=[0, 1, 2, 3, 4]),
        _scene("Night", "22:00", "06:30", [("lit",)]),
        _scene("Empty", "12:00", "13:00"),
    ])
    assert manager.timeline(0) == [[0, 390, "Night"], [390, 540, "Morning"], [540, 1320, "Default"],
                                   [1320, 1440, "Night"]]
    assert manager.timeline(5) == [[0, 390, "Night"], [390, 1320, "Default"], [1320, 1440, "Night"]]
    assert PlaylistManager([]).timeline(0) == [[0, 1440, None]]


def test_unique_instance_names_are_safe_and_free_across_scenes():
    manager = PlaylistManager([_scene("A", slides=[("weather", "Weather")]),
                               _scene("B", slides=[("weather", "Weather 2")])])
    assert manager.unique_instance_name("weather", "Weather") == "Weather 3"
    assert manager.unique_instance_name("weather", "Weather 2") == "Weather 3"
    assert manager.unique_instance_name("clock", "Weather") == "Weather"   # other plugins don't clash
    assert manager.unique_instance_name("rss", "News/../../etc") == "Newsetc"
    assert manager.unique_instance_name("rss", "  !!  ") == "Slide"
    assert len(manager.unique_instance_name("rss", "x" * 80)) == 40


def test_days_and_switches_survive_a_save_and_old_configs_load():
    scene = _scene("Weekend", "08:00", "12:00", [_slide("apod", enabled=False)], days=[5, 6], enabled=False)
    loaded = Playlist.from_dict(json.loads(json.dumps(scene.to_dict())))
    assert loaded.days == [5, 6] and loaded.enabled is False and loaded.plugins[0].enabled is False

    legacy = Playlist.from_dict({"name": "Old", "start_time": "00:00", "end_time": "24:00",
                                 "plugins": [{"plugin_id": "clock", "name": "Clock", "plugin_settings": {},
                                              "refresh": {"interval": 60}}]})
    assert legacy.days is None and legacy.enabled is True and legacy.plugins[0].enabled is True


def test_slide_errors_report_only_the_latest_outcome():
    task = rt.RefreshTask.__new__(rt.RefreshTask)
    task.instance_status = {
        "A/weather/Weather": {"plugin_id": "weather", "plugin_instance": "Weather",
                              "last_error": 100, "error": "No location"},
        "B/weather/Weather": {"plugin_id": "weather", "plugin_instance": "Weather",
                              "last_success": 200, "error": None},       # later success after a move
        "A/rss/News": {"plugin_id": "rss", "plugin_instance": "News", "last_error": 300, "error": "Feed down"},
        "/clock/": {"plugin_id": "clock", "plugin_instance": None, "last_error": 400, "error": "x"},
    }
    task._status_lock = __import__("threading").Lock()
    assert task.slide_errors() == {("rss", "News"): "Feed down"}


# ------------------------------------------------------------------ web

def _device(**extra):
    data = {
        "name": "test", "timezone": "America/Los_Angeles", "time_format": "12h",
        "plugin_cycle_interval_seconds": 900,
        "playlist_config": {"playlists": [
            {"name": "Default", "start_time": "00:00", "end_time": "24:00", "plugins": [
                _slide("clock", "Clock"), _slide("literature_clock", "Literature Clock"),
                _slide("comic", "Comic", enabled=False)]},
            {"name": "Morning", "start_time": "06:30", "end_time": "09:00", "days": [0, 1, 2, 3, 4],
             "plugins": [_slide("weather", "Weather", latitude="1", longitude="2")]},
        ]},
        "refresh_info": {"refresh_type": "Playlist", "playlist": "Default", "plugin_id": "clock",
                         "plugin_instance": "Clock", "refresh_time": None, "image_hash": None},
    }
    data.update(extra)
    return data


@pytest.fixture
def app(tmp_path, monkeypatch):
    from blueprints.main import main_bp
    from blueprints.playlist import playlist_bp
    from blueprints.plugin import plugin_bp

    config_path = tmp_path / "device.json"
    config_path.write_text(json.dumps(_device()))
    (tmp_path / "plugins").mkdir()
    monkeypatch.setattr(Config, "config_file", str(config_path))
    monkeypatch.setattr(Config, "plugin_image_dir", str(tmp_path / "plugins"))
    monkeypatch.setattr(Config, "current_image_file", str(tmp_path / "current.png"))

    flask_app = Flask("inkypi", root_path=str(SRC))
    flask_app.jinja_loader = ChoiceLoader([FileSystemLoader(str(SRC / "templates")),
                                           FileSystemLoader(str(SRC / "plugins"))])
    flask_app.config["DEVICE_CONFIG"] = Config()
    task = MagicMock()
    task.slide_errors.return_value = {("weather", "Weather"): "Latitude and Longitude are required."}
    flask_app.config["REFRESH_TASK"] = task
    for blueprint in (main_bp, plugin_bp, playlist_bp):
        flask_app.register_blueprint(blueprint)
    flask_app.config_path = config_path
    return flask_app


def _saved(app):
    return json.loads(app.config_path.read_text())


def _scenes(app):
    return {p["name"]: p for p in _saved(app)["playlist_config"]["playlists"]}


def test_schedule_page_renders_scenes_slides_and_problems(app):
    client = app.test_client()
    page = client.get("/schedule").get_data(as_text=True)
    assert client.get("/playlist").status_code == 200   # old link still works
    assert 'data-scene="Default"' in page and 'data-scene="Morning"' in page
    assert "Weekdays · 6:30 AM – 9:00 AM" in page
    assert "Last try failed: Latitude and Longitude are required." in page
    assert "/plugin/pluginmanager" not in page          # settings-only plugin is not offered as a slide


@pytest.mark.parametrize("payload,error", [
    ({"playlist_name": "", "all_day": True}, "name"),
    ({"playlist_name": "Default", "all_day": True}, "already"),
    ({"playlist_name": "X" * 41, "all_day": True}, "under 40"),
    ({"playlist_name": "Evening", "start_time": "18:00", "end_time": "18:00"}, "same"),
    ({"playlist_name": "Evening", "start_time": "", "end_time": "21:00"}, "start and an end"),
    ({"playlist_name": "Evening", "all_day": True, "days": []}, "at least one day"),
    ({"playlist_name": "Evening", "all_day": True, "days": [7]}, "0 (Monday)"),
])
def test_create_scene_validates(app, payload, error):
    response = app.test_client().post("/create_playlist", json=payload)
    assert response.status_code == 400 and error in response.get_json()["error"]


def test_create_scene_with_days_and_all_day(app):
    client = app.test_client()
    assert client.post("/create_playlist", json={"playlist_name": " Evening ", "start_time": "17:00",
                                                 "end_time": "9:05", "days": [4, 0]}).status_code == 200
    assert client.post("/create_playlist", json={"playlist_name": "Always", "all_day": True}).status_code == 200
    scenes = _scenes(app)
    assert (scenes["Evening"]["start_time"], scenes["Evening"]["end_time"], scenes["Evening"]["days"]) == \
        ("17:00", "09:05", [0, 4])
    assert (scenes["Always"]["start_time"], scenes["Always"]["end_time"], scenes["Always"]["days"]) == \
        ("00:00", "24:00", None)
    app.config["REFRESH_TASK"].signal_config_change.assert_called()


def test_renaming_a_scene_keeps_it_on_screen(app):
    client = app.test_client()
    response = client.put("/update_playlist/Default", json={"new_name": "Everyday", "all_day": True})
    assert response.status_code == 200
    assert "Everyday" in _scenes(app) and _saved(app)["refresh_info"]["playlist"] == "Everyday"
    assert client.put("/update_playlist/Everyday", json={"new_name": "Morning", "all_day": True}).status_code == 400
    cleared = client.put("/update_playlist/Everyday", json={"new_name": "  ", "all_day": True})
    assert cleared.status_code == 400 and "name" in cleared.get_json()["error"]
    assert client.put("/update_playlist/Everyday", json={"all_day": True}).status_code == 200  # name omitted


def test_scenes_with_slashes_and_symbols_can_be_edited_and_deleted(app):
    from urllib.parse import quote

    client = app.test_client()
    name = "Kids/Guests? #1"
    assert client.post("/create_playlist", json={"playlist_name": name, "all_day": True}).status_code == 200
    url = quote(name, safe="")
    assert client.put(f"/update_playlist/{url}", json={"new_name": name, "start_time": "08:00",
                                                       "end_time": "10:00"}).status_code == 200
    assert _scenes(app)[name]["start_time"] == "08:00"
    assert client.delete(f"/delete_playlist/{url}").status_code == 200
    assert name not in _scenes(app)


def test_switching_scenes_and_slides_off(app):
    client = app.test_client()
    assert client.post("/playlist/toggle", json={"playlist": "Morning", "enabled": False}).status_code == 200
    assert client.post("/playlist/slide/toggle", json={"playlist": "Default", "plugin_id": "comic",
                                                       "name": "Comic", "enabled": True}).status_code == 200
    scenes = _scenes(app)
    assert scenes["Morning"]["enabled"] is False
    assert scenes["Default"]["plugins"][2]["enabled"] is True
    missing = client.post("/playlist/slide/toggle", json={"playlist": "Default", "plugin_id": "x", "name": "x"})
    assert missing.status_code == 400 and "no longer exists" in missing.get_json()["error"]


def test_reorder_saves_and_refuses_a_stale_list(app):
    client = app.test_client()
    order = [{"plugin_id": "comic", "name": "Comic"}, {"plugin_id": "clock", "name": "Clock"},
             {"plugin_id": "literature_clock", "name": "Literature Clock"}]
    assert client.post("/playlist/reorder", json={"playlist": "Default", "order": order}).status_code == 200
    assert [p["name"] for p in _scenes(app)["Default"]["plugins"]] == ["Comic", "Clock", "Literature Clock"]
    stale = client.post("/playlist/reorder", json={"playlist": "Default", "order": order[:2]})
    assert stale.status_code == 409


def test_renaming_a_slide_keeps_its_picture_and_screen_record(app, tmp_path):
    picture = tmp_path / "plugins" / "clock_Clock.png"
    picture.write_bytes(b"png")
    client = app.test_client()
    body = {"playlist": "Default", "plugin_id": "clock", "name": "Clock"}
    assert client.post("/playlist/slide/rename", json={**body, "new_name": "Desk/../Clock"}).status_code == 400
    assert client.post("/playlist/slide/rename", json={**body, "new_name": "Desk  Clock"}).status_code == 200
    assert not picture.exists() and (tmp_path / "plugins" / "clock_Desk_Clock.png").read_bytes() == b"png"
    assert _saved(app)["refresh_info"]["plugin_instance"] == "Desk Clock"
    assert _scenes(app)["Default"]["plugins"][0]["name"] == "Desk Clock"


def test_copy_and_move_slides_between_scenes(app):
    client = app.test_client()
    body = {"playlist": "Morning", "plugin_id": "weather", "name": "Weather"}
    copied = client.post("/playlist/slide/move", json={**body, "target": "Default", "copy": True})
    assert copied.status_code == 200 and "Weather 2" in copied.get_json()["message"]

    device = app.config["DEVICE_CONFIG"].get_playlist_manager()
    original = device.get_playlist("Morning").find_plugin("weather", "Weather")
    duplicate = device.get_playlist("Default").find_plugin("weather", "Weather 2")
    duplicate.settings["latitude"] = "99"
    assert original.settings["latitude"] == "1"     # settings were copied, not shared

    clock = {"playlist": "Default", "plugin_id": "clock", "name": "Clock"}
    assert client.post("/playlist/slide/move", json={**clock, "target": "Morning"}).status_code == 200
    scenes = _scenes(app)
    assert [p["name"] for p in scenes["Morning"]["plugins"]] == ["Weather", "Clock"]
    assert _saved(app)["refresh_info"]["playlist"] == "Morning"   # the slide on screen moved with it
    gone = client.post("/playlist/slide/move", json={**body, "target": "Nowhere"})
    assert "no longer exists" in gone.get_json()["error"]
    same = client.post("/playlist/slide/move", json={**body, "target": "Morning"})
    assert same.status_code == 400 and "already in" in same.get_json()["error"]


def test_next_slide_shows_the_next_unpaused_slide(app, monkeypatch):
    import blueprints.playlist as playlist_module

    monkeypatch.setattr(playlist_module, "_now", lambda _: _at(5, "12:00"))   # Saturday: Default is on
    client = app.test_client()
    task = app.config["REFRESH_TASK"]
    assert client.post("/playlist/next").get_json()["message"] == "Showing 'Clock'."
    assert client.post("/playlist/next").get_json()["message"] == "Showing 'Literature Clock'."
    assert client.post("/playlist/next").get_json()["message"] == "Showing 'Clock'."   # Comic is paused
    action = task.manual_update.call_args[0][0]
    assert isinstance(action, rt.PlaylistRefresh) and action.playlist.name == "Default"

    task.manual_update.side_effect = RuntimeError("did not produce an image")
    failed = client.post("/playlist/next")
    assert failed.status_code == 500 and "did not produce an image" in failed.get_json()["error"]


def test_changing_how_often_a_slide_updates_keeps_its_settings(app):
    refresh = json.dumps({"refreshType": "interval", "interval": "45", "unit": "minute"})
    response = app.test_client().put("/update_plugin_instance/Weather",
                                     data={"plugin_id": "weather", "refresh_settings": refresh})
    assert response.get_json()["message"] == "Saved 'Weather'."
    weather = _scenes(app)["Morning"]["plugins"][0]
    assert weather["refresh"] == {"interval": 2700}
    assert weather["plugin_settings"] == {"latitude": "1", "longitude": "2"}
    decimal = json.dumps({"refreshType": "interval", "interval": "1.5", "unit": "hour"})
    rejected = app.test_client().put("/update_plugin_instance/Weather",
                                     data={"plugin_id": "weather", "refresh_settings": decimal})
    assert rejected.status_code == 400 and "whole number" in rejected.get_json()["error"]


def test_cycle_interval(app):
    client = app.test_client()
    assert client.post("/playlist/cycle", json={"minutes": 30}).get_json()["message"] == \
        "Slides now change every 30 min."
    assert _saved(app)["plugin_cycle_interval_seconds"] == 1800
    assert client.post("/playlist/cycle", json={"minutes": 0}).status_code == 400
    assert client.post("/playlist/cycle", json={"minutes": "soon"}).status_code == 400


def _add(client, scene, name, plugin_id="clock", **refresh):
    settings = {"playlist": scene, "instance_name": name, "refreshType": "interval",
                "interval": "1", "unit": "hour", **refresh}
    return client.post("/add_plugin", data={"plugin_id": plugin_id, "refresh_settings": json.dumps(settings)})


def test_add_slide_suggests_free_names_and_starts_a_scene_if_needed(app):
    client = app.test_client()
    taken = _add(client, "Default", "Clock")
    assert taken.status_code == 400 and "Try 'Clock 2'" in taken.get_json()["error"]
    assert _add(client, "Default", "Clock 2", interval="").status_code == 400
    assert _add(client, "Default", "Bad/Name").status_code == 400
    assert _add(client, "Default", "Ghost", plugin_id="x');alert(1)//").get_json()["error"] == \
        "That plugin isn't installed"
    assert _add(client, "Default", "Manager", plugin_id="pluginmanager").status_code == 400

    added = _add(client, "Kitchen", "Clock 2")
    assert added.status_code == 200 and added.get_json()["schedule_url"] == "/schedule"
    kitchen = _scenes(app)["Kitchen"]
    assert (kitchen["start_time"], kitchen["end_time"]) == ("00:00", "24:00")
    assert kitchen["plugins"][0]["refresh"] == {"interval": 3600}


def test_deleting_a_scene_removes_its_pictures(app, tmp_path):
    picture = tmp_path / "plugins" / "weather_Weather.png"
    picture.write_bytes(b"png")
    assert app.test_client().delete("/delete_playlist/Morning").status_code == 200
    assert "Morning" not in _scenes(app) and not picture.exists()


def test_cleanup_spares_files_a_copied_slide_still_uses(app):
    from blueprints.plugin import _unshared_settings

    manager = app.config["DEVICE_CONFIG"].get_playlist_manager()
    default = manager.get_playlist("Default")
    default.add_plugin({"plugin_id": "image_upload", "name": "Photos", "refresh": {"interval": 60},
                        "plugin_settings": {"imageFiles[]": ["/up/a.png", "/up/b.png"], "fit": "cover"}})
    default.add_plugin({"plugin_id": "image_upload", "name": "Photos 2", "refresh": {"interval": 60},
                        "plugin_settings": {"imageFiles[]": ["/up/b.png"], "fit": "cover"}})
    photos = default.find_plugin("image_upload", "Photos")
    assert _unshared_settings(app.config["DEVICE_CONFIG"], photos) == {"imageFiles[]": ["/up/a.png"]}


def test_schedule_page_shows_active_takeover_status(app):
    app.config["DEVICE_CONFIG"].refresh_info = rt.RefreshInfo(
        "Takeover", "gaming_companion", _at(0, "12:00").isoformat(), "abc"
    )
    app.config["REFRESH_TASK"].get_health.return_value = {
        "takeover": {"owner": "gaming_companion", "label": "Gaming Desk Companion", "since": 1.0}
    }
    page = app.test_client().get("/schedule").get_data(as_text=True)
    assert "(active takeover)" in page
    assert "Schedule paused by Gaming Desk Companion." in page

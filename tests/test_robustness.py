"""Unattended-operation behaviour: config recovery, the refresh loop, scheduling and plugin fixes."""

import json
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytz
from PIL import Image

import refresh_task as rt
from config import Config
from model import PlaylistManager, PluginInstance, RefreshInfo, seconds_until_next_time
from plugins.plugin_registry import PLUGIN_CLASSES
from utils.image_utils import compute_image_hash
from utils.stale_badge import add_stale_badge

TZ = pytz.timezone("America/Los_Angeles")


# --------------------------------------------------------------------------- config

def _write_config(path, **extra):
    data = {"name": "test", "timezone": "America/Los_Angeles", "plugin_cycle_interval_seconds": 300,
            "playlist_config": {"playlists": []}, "refresh_info": {}}
    data.update(extra)
    path.write_text(json.dumps(data))


def test_config_write_is_atomic_and_keeps_a_backup(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    _write_config(path)
    monkeypatch.setattr(Config, "config_file", str(path))
    config = Config()
    config.update_value("name", "renamed", write=True)
    assert json.loads(path.read_text())["name"] == "renamed"
    assert json.loads((tmp_path / "device.json.bak").read_text())["name"] == "test"
    assert not list(tmp_path.glob(".*.tmp"))


def test_settings_change_waits_for_a_save_in_progress(tmp_path, monkeypatch):
    # A web request adding a key while the refresh thread is inside json.dump would
    # otherwise fail with "dictionary changed size during iteration".
    path = tmp_path / "device.json"
    _write_config(path)
    monkeypatch.setattr(Config, "config_file", str(path))
    config = Config()
    original_write = Config._write_json_atomic
    seen = {}

    def write_with_concurrent_change(target, data):
        changer = threading.Thread(target=config.update_value, args=("household_note", {"text": "hi"}))
        changer.start()
        changer.join(timeout=0.2)
        seen["waited"] = changer.is_alive()
        seen["changer"] = changer
        original_write(target, data)

    monkeypatch.setattr(Config, "_write_json_atomic", staticmethod(write_with_concurrent_change))
    config.write_config()
    seen["changer"].join(timeout=2)
    assert seen["waited"]  # the change was held until the save finished
    assert config.get_config("household_note") == {"text": "hi"}


def test_truncated_config_recovers_from_backup(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    _write_config(path, name="good")
    (tmp_path / "device.json.bak").write_text(path.read_text())
    path.write_text('{"name": "half-writ')  # power cut mid-write
    monkeypatch.setattr(Config, "config_file", str(path))
    config = Config()
    assert config.get_config("name") == "good"
    assert json.loads(path.read_text())["name"] == "good"
    assert (tmp_path / "device.json.corrupt").exists()


def test_truncated_config_without_backup_still_fails_loudly(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    path.write_text("{")
    monkeypatch.setattr(Config, "config_file", str(path))
    with pytest.raises(ValueError):
        Config()


# ----------------------------------------------------------------------- scheduling

def test_clock_moving_backwards_triggers_refresh():
    now = TZ.localize(datetime(2026, 12, 3, 9, 0))
    assert PlaylistManager.should_refresh(now + timedelta(hours=5), 3600, now)
    assert not PlaylistManager.should_refresh(now - timedelta(minutes=5), 3600, now)


def test_plugin_instance_refresh_handles_naive_times_and_clock_jumps():
    now = TZ.localize(datetime(2026, 12, 3, 9, 0))

    def instance(latest, refresh):
        return PluginInstance("weather", "w", {}, refresh, latest)

    naive = lambda dt: dt.replace(tzinfo=None).isoformat()
    assert not instance(naive(now - timedelta(minutes=5)), {"interval": 3600}).should_refresh(now)
    assert instance(naive(now - timedelta(hours=2)), {"interval": 3600}).should_refresh(now)
    assert instance((now + timedelta(hours=5)).isoformat(), {"interval": 3600}).should_refresh(now)
    assert instance((now + timedelta(days=1)).isoformat(), {"scheduled": "08:00"}).should_refresh(now)
    assert instance("not a time", {"interval": 3600}).should_refresh(now)


def test_scheduled_refresh_runs_once_per_day_not_every_cycle():
    instance = PluginInstance("today", "t", {}, {"scheduled": "08:00"})
    instance.latest_refresh_time = TZ.localize(datetime(2026, 12, 3, 6, 0)).isoformat()
    # The old string comparison made 06:05 count as due because "06:00" < "08:00".
    assert not instance.should_refresh(TZ.localize(datetime(2026, 12, 3, 6, 5)))
    assert instance.should_refresh(TZ.localize(datetime(2026, 12, 3, 8, 1)))
    instance.latest_refresh_time = TZ.localize(datetime(2026, 12, 3, 8, 1)).isoformat()
    assert not instance.should_refresh(TZ.localize(datetime(2026, 12, 3, 23, 0)))
    assert instance.should_refresh(TZ.localize(datetime(2026, 12, 4, 8, 0)))


@pytest.mark.parametrize("now,times,expected", [
    ((9, 0, 0), ["10:00"], 3600),
    ((9, 30, 15), ["10:00", "09:45"], 15 * 60 - 15),
    ((23, 0, 0), ["24:00"], 3600),
    ((23, 0, 0), ["06:00"], 7 * 3600),
    ((9, 0, 0), ["09:00"], None),     # the current minute is not "next"
    ((9, 0, 0), ["bad"], None),
])
def test_seconds_until_next_time(now, times, expected):
    current = datetime(2026, 12, 3, *now)
    assert seconds_until_next_time(current, times) == expected


@pytest.mark.parametrize("start,end,clock,expected", [
    ("23:00", "06:00", "23:30", True), ("23:00", "06:00", "05:59", True),
    ("23:00", "06:00", "06:00", False), ("13:00", "14:00", "13:30", True),
])
def test_quiet_hours(start, end, clock, expected):
    config = MagicMock()
    config.get_config.side_effect = lambda key, default=None: {
        "quiet_hours": {"enabled": True, "start": start, "end": end}}.get(key, default)
    hours, minutes = map(int, clock.split(":"))
    assert rt.in_quiet_hours(config, datetime(2026, 12, 3, hours, minutes)) is expected


# ----------------------------------------------------------------------- refresh loop

class FakePlugin:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.config = {"id": "fake", "image_settings": []}
        self.calls = 0

    def generate_image(self, settings, device_config):
        self.calls += 1
        return self.behaviour(settings)


class FakeConfig:
    def __init__(self, tmp_path, playlists=None, **values):
        self.values = {"timezone": "America/Los_Angeles", "plugin_cycle_interval_seconds": 3600,
                       "time_format": "12h", **values}
        self.plugin_image_dir = str(tmp_path / "plugins")
        self.current_image_file = str(tmp_path / "current.png")
        self.refresh_info = RefreshInfo.from_dict({})
        self.playlist_manager = PlaylistManager.from_dict({"playlists": playlists or []})
        self.writes = 0

    def get_config(self, key=None, default=None):
        return self.values.get(key, default)

    def get_plugin(self, plugin_id):
        return {"id": plugin_id}

    def get_playlist_manager(self):
        return self.playlist_manager

    def get_refresh_info(self):
        return self.refresh_info

    def write_config(self):
        self.writes += 1


class FakeDisplay:
    def __init__(self, config, fail=False):
        self.config = config
        self.fail = fail
        self.images = []

    def display_image(self, image, image_settings=None):
        if self.fail:
            raise OSError("SPI bus error")
        self.images.append(image)
        image.save(self.config.current_image_file)


def _playlist(*names):
    return {"name": "Default", "start_time": "00:00", "end_time": "24:00",
            "plugins": [{"plugin_id": name, "name": name, "plugin_settings": {"name": name},
                         "refresh": {"interval": 60}} for name in names]}


@pytest.fixture
def plugins():
    saved = dict(PLUGIN_CLASSES)
    yield PLUGIN_CLASSES
    PLUGIN_CLASSES.clear()
    PLUGIN_CLASSES.update(saved)


def _image(color="white"):
    return Image.new("RGB", (40, 30), color)


def test_failed_plugin_falls_back_to_next_instance_and_records_health(tmp_path, plugins):
    def broken(_):
        raise ConnectionError("network down")

    plugins["broken"] = FakePlugin(broken)
    plugins["good"] = FakePlugin(lambda _: _image("black"))
    config = FakeConfig(tmp_path, [_playlist("broken", "good")])
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)

    task._playlist_cycle()

    assert len(display.images) == 1
    assert config.refresh_info.plugin_id == "good"
    assert task.consecutive_failures == 0
    health = task.get_health()
    failed = [i for i in health["instances"] if i.get("error")]
    assert failed and failed[0]["plugin_id"] == "broken" and "network down" in failed[0]["error"]


def test_all_plugins_failing_backs_off_and_marks_screen_stale(tmp_path, plugins):
    def broken(_):
        raise ConnectionError("network down")

    plugins["broken"] = FakePlugin(broken)
    config = FakeConfig(tmp_path, [_playlist("broken")])
    display = FakeDisplay(config)
    _image().save(config.current_image_file)
    config.refresh_info = RefreshInfo("Playlist", "broken", (datetime.now(TZ) - timedelta(hours=5)).isoformat(), "x")
    task = rt.RefreshTask(config, display)

    with pytest.raises(ConnectionError):
        task._playlist_cycle()

    assert task.consecutive_failures == 1
    assert task._sleep_time() <= rt.RETRY_BACKOFF_SECONDS[0] + 1
    assert task.stale_marked and len(display.images) == 1  # badge pushed once
    with pytest.raises(ConnectionError):
        task._playlist_cycle()
    assert len(display.images) == 1  # not re-pushed every retry


def test_stale_badge_survives_a_restart_and_clears_on_the_next_good_refresh(tmp_path, plugins):
    picture = _image("black")
    plugins["good"] = FakePlugin(lambda _: picture.copy())
    config = FakeConfig(tmp_path, [_playlist("good")])
    display = FakeDisplay(config)
    picture.save(config.current_image_file)
    config.refresh_info = RefreshInfo("Playlist", "good", (datetime.now(TZ) - timedelta(hours=5)).isoformat(),
                                      compute_image_hash(picture), playlist="Default", plugin_instance="good")
    rt.RefreshTask(config, display)._mark_stale_if_needed(datetime.now(TZ))
    assert len(display.images) == 1
    assert RefreshInfo.from_dict(config.refresh_info.to_dict()).screen_marked_stale

    restarted = rt.RefreshTask(config, display)  # e.g. the Pi rebooted during the outage
    assert restarted.stale_marked
    restarted._mark_stale_if_needed(datetime.now(TZ))
    assert len(display.images) == 1  # the badge is not stamped a second time

    restarted._playlist_cycle()  # network back; same picture as before the outage
    assert len(display.images) == 2  # repainted even though the hash matches
    assert compute_image_hash(display.images[-1]) == compute_image_hash(picture)
    assert not restarted.stale_marked
    assert "screen_marked_stale" not in config.refresh_info.to_dict()


def test_hung_plugin_times_out_instead_of_freezing_the_loop(tmp_path, plugins):
    release = threading.Event()
    plugins["slow"] = FakePlugin(lambda _: release.wait(5) and _image())
    config = FakeConfig(tmp_path, [_playlist("slow")], render_timeout_seconds=0.2)
    task = rt.RefreshTask(config, FakeDisplay(config))
    started = time.time()
    with pytest.raises(rt.RenderTimeout):
        task._playlist_cycle()
    release.set()
    assert time.time() - started < 3


def test_plugin_returning_none_is_reported_clearly(tmp_path, plugins):
    plugins["empty"] = FakePlugin(lambda _: None)
    config = FakeConfig(tmp_path, [_playlist("empty")])
    task = rt.RefreshTask(config, FakeDisplay(config))
    with pytest.raises(RuntimeError, match="did not produce an image"):
        task._playlist_cycle()


def test_missing_cached_image_triggers_a_fresh_render(tmp_path, plugins):
    plugin = FakePlugin(lambda _: _image())
    plugins["cached"] = plugin
    config = FakeConfig(tmp_path, [_playlist("cached")])
    instance = config.playlist_manager.playlists[0].plugins[0]
    instance.latest_refresh_time = datetime.now(TZ).isoformat()  # not due by interval
    task = rt.RefreshTask(config, FakeDisplay(config))
    task._playlist_cycle()
    assert plugin.calls == 1


def test_display_error_forces_repaint_of_same_image(tmp_path, plugins):
    plugins["same"] = FakePlugin(lambda _: _image())
    config = FakeConfig(tmp_path, [_playlist("same")])
    display = FakeDisplay(config, fail=True)
    task = rt.RefreshTask(config, display)
    with pytest.raises(OSError):
        task._refresh(rt.ManualRefresh("same", {}))
    assert task.force_next_display
    display.fail = False
    config.refresh_info = RefreshInfo("Manual Update", "same", None, rt.compute_image_hash(_image()))
    task._refresh(rt.ManualRefresh("same", {}))
    assert len(display.images) == 1 and not task.force_next_display


def test_manual_update_runs_on_the_thread_and_reports_errors(tmp_path, plugins):
    def broken(_):
        raise ValueError("bad settings")

    plugins["ok"] = FakePlugin(lambda _: _image())
    plugins["bad"] = FakePlugin(broken)
    config = FakeConfig(tmp_path, [])
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task.start()
    try:
        task.manual_update(rt.ManualRefresh("ok", {}), timeout=5)
        assert len(display.images) == 1
        with pytest.raises(ValueError, match="bad settings"):
            task.manual_update(rt.ManualRefresh("bad", {}), timeout=5)
        assert task.is_healthy()
    finally:
        task.stop()


def test_manual_update_times_out_while_the_loop_is_busy(tmp_path, plugins):
    release = threading.Event()
    plugins["slow"] = FakePlugin(lambda _: release.wait(5) and _image())
    config = FakeConfig(tmp_path, [], render_timeout_seconds=10)
    task = rt.RefreshTask(config, FakeDisplay(config))
    task.start()
    try:
        with pytest.raises(TimeoutError):
            task.manual_update(rt.ManualRefresh("slow", {}), timeout=0.3)
        # The web thread got its answer while the render was still running.
        assert task.busy_since is not None
    finally:
        release.set()
        task.stop()


def test_new_active_playlist_refreshes_immediately(tmp_path):
    config = FakeConfig(tmp_path, [_playlist("a")])
    now = datetime.now(TZ)
    config.refresh_info = RefreshInfo("Playlist", "a", now.isoformat(), "x", playlist="Morning")
    task = rt.RefreshTask(config, FakeDisplay(config))
    playlist, instance = task._determine_next_plugin(config.playlist_manager, config.refresh_info, now)
    assert instance is not None


def test_quiet_hours_skip_scheduled_refresh(tmp_path, plugins):
    plugin = FakePlugin(lambda _: _image())
    plugins["a"] = plugin
    now = datetime.now(TZ)
    start = (now - timedelta(minutes=1)).strftime("%H:%M")
    end = (now + timedelta(minutes=30)).strftime("%H:%M")
    config = FakeConfig(tmp_path, [_playlist("a")], quiet_hours={"enabled": True, "start": start, "end": end})
    rt.RefreshTask(config, FakeDisplay(config))._playlist_cycle()
    assert plugin.calls == 0


def test_stale_badge_keeps_size_and_marks_corner():
    image = Image.new("RGB", (800, 480), "white")
    now = datetime(2026, 12, 3, 18, 0)
    badged = add_stale_badge(image, now - timedelta(hours=26), now)
    assert badged.size == image.size
    corner = badged.crop((500, 400, 800, 480))
    assert (0, 0, 0) in {pixel for _, pixel in corner.getcolors(100_000)}
    assert badged.crop((0, 0, 400, 300)).getcolors() == [(400 * 300, (255, 255, 255))]


# -------------------------------------------------------------------- plugin fixes

def test_open_meteo_times_get_the_location_timezone():
    from plugins.weather.weather import _attach_timezone

    data = _attach_timezone({"timezone": "America/Los_Angeles", "utc_offset_seconds": -28800,
                             "hourly": {"time": ["2026-12-03T14:00"], "temperature_2m": [10]},
                             "daily": {"sunrise": ["2026-12-03T07:05"]}})
    parsed = datetime.fromisoformat(data["hourly"]["time"][0])
    assert parsed.utcoffset() == timedelta(hours=-8)
    assert data["hourly"]["temperature_2m"] == [10]


def test_weather_logs_do_not_leak_api_keys():
    from plugins.weather.weather import _redact

    message = "HTTPSConnectionPool: Max retries exceeded with url: /data/3.0/onecall?lat=1&appid=SECRET123&units=metric"
    assert "SECRET123" not in _redact(message)


@pytest.mark.parametrize("aqi,label", [(42.5, "Moderate"), (21, "Fair"), (0, "Good"), (250, "Ext Poor"), (None, "")])
def test_open_meteo_decimal_or_missing_aqi_does_not_crash(aqi, label):
    from plugins.weather.weather import Weather

    plugin = Weather({"id": "weather"})
    tz = pytz.timezone("America/Los_Angeles")
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    stamp = now.isoformat()
    weather = {"hourly": {"time": [stamp], "relative_humidity_2m": [50], "surface_pressure": [1000],
                          "visibility": [None]},
               "current": {"wind_speed_10m": 1, "wind_direction_10m": 0, "apparent_temperature": 1},
               "daily": {"sunrise": [stamp], "sunset": [stamp]}}
    air = {"hourly": {"time": [stamp], "european_aqi": [aqi], "uv_index": [1]}}
    points = plugin.parse_open_meteo_data_points(weather, air, "metric", tz, "12h")
    quality = next(p for p in points if p["label"] == "Air Quality")
    assert quality["unit"] == label
    visibility = next(p for p in points if p["label"] == "Visibility")
    assert visibility["measurement"] == "N/A"


def test_one_failed_calendar_does_not_hide_the_others(monkeypatch):
    import icalendar
    from plugins.calendar.calendar import Calendar

    plugin = Calendar({"id": "calendar"})
    good = icalendar.Calendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:Dentist\r\n"
        "DTSTART:20261203T090000\r\nDTEND:20261203T100000\r\nEND:VEVENT\r\nEND:VCALENDAR")

    def fetch(url):
        if "bad" in url:
            raise RuntimeError("Failed to fetch a calendar (ConnectionError)")
        return good

    monkeypatch.setattr(plugin, "fetch_calendar", fetch)
    start = TZ.localize(datetime(2026, 12, 3))
    events = plugin.fetch_ics_events(["https://bad/token", "https://good"], ["#000000", "#ffffff"], TZ,
                                     start, start + timedelta(days=1))
    assert [e["title"] for e in events] == ["Dentist"]
    assert events[0]["start"].startswith("2026-12-03T09:00:00-08:00")  # floating time read in device tz
    with pytest.raises(RuntimeError, match="No calendars"):
        plugin.fetch_ics_events(["https://bad/1"], ["#000000"], TZ, start, start + timedelta(days=1))


def test_http_session_applies_a_default_timeout(monkeypatch):
    from utils import http_client

    seen = {}

    def fake_send(self, request, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise RuntimeError("stop")

    monkeypatch.setattr(http_client.requests.adapters.HTTPAdapter, "send", fake_send)
    http_client.close_http_session()
    with pytest.raises(RuntimeError):
        http_client.get_http_session().get("http://example.invalid/")
    assert seen["timeout"] == http_client.DEFAULT_TIMEOUT
    http_client.close_http_session()


def test_bad_mqtt_port_does_not_raise(monkeypatch):
    from plugins.mqtt_dashboard import mqtt_store

    monkeypatch.setenv("MQTT_PORT", "18x3")
    monkeypatch.setattr(mqtt_store, "_started", False)
    monkeypatch.setattr(mqtt_store, "PAHO_AVAILABLE", True)
    monkeypatch.setattr(mqtt_store, "load_dotenv", lambda **_: None)
    monkeypatch.setattr(mqtt_store, "_load_history", lambda: None)
    monkeypatch.setattr(mqtt_store.threading, "Thread", MagicMock())
    client = MagicMock()
    monkeypatch.setattr(mqtt_store, "mqtt", SimpleNamespace(Client=lambda **_: client,
                                                            CallbackAPIVersion=SimpleNamespace(VERSION2=2)))
    mqtt_store.start()
    client.connect_async.assert_called_once()
    assert client.connect_async.call_args.args[1] == 1883


def test_timed_out_render_blocks_a_second_copy_and_counts_against_health(tmp_path, plugins):
    release = threading.Event()
    plugins["slow"] = FakePlugin(lambda _: release.wait(5) and _image())
    config = FakeConfig(tmp_path, [], render_timeout_seconds=0.2)
    task = rt.RefreshTask(config, FakeDisplay(config))
    with pytest.raises(rt.RenderTimeout):
        task._refresh(rt.ManualRefresh("slow", {}))
    with pytest.raises(RuntimeError, match="still finishing"):
        task._refresh(rt.ManualRefresh("slow", {}))
    assert plugins["slow"].calls == 1
    assert task.abandoned_renders() == 1
    release.set()
    time.sleep(0.2)
    assert task.abandoned_renders() == 0
    task._refresh(rt.ManualRefresh("slow", {}))
    assert plugins["slow"].calls == 2


def test_manual_update_restarts_a_dead_refresh_thread(tmp_path, plugins):
    plugins["ok"] = FakePlugin(lambda _: _image())
    config = FakeConfig(tmp_path, [])
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task.running = True  # as if start() ran and the thread later died
    task.thread = threading.Thread(target=lambda: None)
    task.thread.start()
    task.thread.join()
    try:
        task.manual_update(rt.ManualRefresh("ok", {}), timeout=5)
        assert len(display.images) == 1
    finally:
        task.stop()


def test_watchdog_interval_and_heartbeat(monkeypatch):
    from utils import watchdog

    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    assert watchdog.watchdog_interval_seconds() is None
    assert watchdog.start_heartbeat(lambda: True) is None
    monkeypatch.setenv("WATCHDOG_USEC", "300000000")
    monkeypatch.setenv("WATCHDOG_PID", "1")   # a wrapper's PID must not silence the heartbeat
    assert watchdog.watchdog_interval_seconds() == 150

    sent = []
    monkeypatch.setattr(watchdog, "_notify", lambda message: sent.append(message) or True)
    monkeypatch.setattr(watchdog, "watchdog_interval_seconds", lambda: 0.05)
    healthy = {"value": True}
    stop = watchdog.start_heartbeat(lambda: healthy["value"])
    time.sleep(0.2)
    healthy["value"] = False
    count = sent.count("WATCHDOG=1")
    time.sleep(0.2)
    stop.set()
    assert sent[0] == "READY=1" and count >= 2
    assert sent.count("WATCHDOG=1") <= count + 1   # pings stop once unhealthy


def test_cross_site_writes_are_refused_but_shortcuts_and_same_origin_work():
    from flask import Flask
    from utils.web_security import register_cross_site_guard

    app = Flask(__name__)
    register_cross_site_guard(app)

    @app.route("/thing", methods=["GET", "POST"])
    def thing():
        return "ok"

    client = app.test_client()
    assert client.post("/thing", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/thing", headers={"Origin": "null"}).status_code == 403
    assert client.post("/thing", headers={"Origin": "http://localhost"}).status_code == 200
    assert client.post("/thing").status_code == 200                      # curl / phone shortcut
    assert client.get("/thing", headers={"Origin": "https://evil.example"}).status_code == 200


def test_interrupted_display_write_repaints_after_a_restart(tmp_path, plugins):
    plugins["same"] = FakePlugin(lambda _: _image())
    config = FakeConfig(tmp_path, [_playlist("same")])
    display = FakeDisplay(config, fail=True)  # e.g. the driver hangs and systemd restarts us
    with pytest.raises(OSError):
        rt.RefreshTask(config, display)._refresh(rt.ManualRefresh("same", {}))
    assert (tmp_path / ".display_in_progress").exists()

    display.fail = False
    recent = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    config.refresh_info = RefreshInfo("Playlist", "same", recent, compute_image_hash(_image()), playlist="Default",
                                      plugin_instance="same")
    restarted = rt.RefreshTask(config, display)
    assert restarted.force_next_display
    restarted._playlist_cycle()  # not due for an hour, but the panel may be blank
    assert len(display.images) == 1
    assert not (tmp_path / ".display_in_progress").exists() and not restarted.force_next_display


def test_status_page_errors_hide_api_keys_and_feed_tokens(tmp_path, plugins):
    def leaky(_):
        raise ConnectionError("HTTPSConnectionPool(host='api.nasa.gov', port=443): Max retries exceeded "
                              "with url: /planetary/apod?api_key=SECRET1 (Caused by timeout)")

    plugins["leaky"] = FakePlugin(leaky)
    config = FakeConfig(tmp_path, [_playlist("leaky")])
    task = rt.RefreshTask(config, FakeDisplay(config))
    with pytest.raises(ConnectionError):
        task._playlist_cycle()
    health = json.dumps(task.get_health())
    assert "SECRET1" not in health and "api.nasa.gov" in health


def test_redact_secrets_keeps_hosts_only():
    from utils.redact import redact_secrets

    message = redact_secrets("401 for url: https://u:pw@cal.example.com/private-abc/basic.ics?token=t1 and key=k2")
    assert message == "401 for url: https://cal.example.com/... and key=REDACTED"
    assert redact_secrets("Timed out after 180s") == "Timed out after 180s"


def test_early_wake_sleeps_only_until_the_refresh_is_due(tmp_path):
    config = FakeConfig(tmp_path, [_playlist("a")])
    config.refresh_info = RefreshInfo("Playlist", "a", (datetime.now(TZ) - timedelta(minutes=59)).isoformat(), "x")
    task = rt.RefreshTask(config, FakeDisplay(config))
    assert 55 <= task._sleep_time() <= 65  # not another full hour


def test_boundary_across_spring_forward_uses_real_elapsed_time():
    before_change = TZ.localize(datetime(2026, 3, 8, 1, 55))
    assert seconds_until_next_time(before_change, ["03:05"]) == 600


def test_failed_mqtt_save_is_retried(tmp_path, monkeypatch):
    from plugins.mqtt_dashboard import mqtt_store

    monkeypatch.setattr(mqtt_store, "HISTORY_FILE", str(tmp_path / "missing-dir" / "history.json"))
    monkeypatch.setattr(mqtt_store, "_dirty", True)
    mqtt_store.save_history()  # the directory does not exist: OSError
    assert mqtt_store._dirty
    (tmp_path / "missing-dir").mkdir()
    mqtt_store.save_history()
    assert not mqtt_store._dirty and (tmp_path / "missing-dir" / "history.json").exists()


# ------------------------------------------------------------- schedule edits during a render

def _two_scenes(*names):
    other = {"name": "Other", "start_time": "00:00", "end_time": "24:00", "plugins": []}
    return [_playlist(*names), other]


def test_slide_renamed_while_drawing_is_saved_under_its_new_name(tmp_path, plugins):
    config = FakeConfig(tmp_path, _two_scenes("a"))
    instance = config.playlist_manager.get_playlist("Default").plugins[0]

    def render(_):
        instance.name = "Renamed"          # the web UI renames it mid-render
        return _image()

    plugins["a"] = FakePlugin(render)
    rt.RefreshTask(config, FakeDisplay(config))._playlist_cycle()
    assert (tmp_path / "plugins" / "a_Renamed.png").exists()
    assert not (tmp_path / "plugins" / "a_a.png").exists()
    assert config.refresh_info.plugin_instance == "Renamed"


def test_slide_moved_while_drawing_is_recorded_in_its_new_scene(tmp_path, plugins):
    config = FakeConfig(tmp_path, _two_scenes("a"))
    manager = config.playlist_manager

    def render(_):
        default, other = manager.get_playlist("Default"), manager.get_playlist("Other")
        other.plugins.append(default.remove_plugin_at(0))
        return _image()

    plugins["a"] = FakePlugin(render)
    rt.RefreshTask(config, FakeDisplay(config))._playlist_cycle()
    assert config.refresh_info.playlist == "Other"


def test_slide_deleted_while_drawing_is_not_shown_or_counted_as_a_failure(tmp_path, plugins):
    config = FakeConfig(tmp_path, _two_scenes("a"))
    manager = config.playlist_manager

    def render(_):
        manager.delete_playlist("Default")
        return _image()

    plugins["a"] = FakePlugin(render)
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task._playlist_cycle()
    assert display.images == [] and config.refresh_info.plugin_id is None
    assert not (tmp_path / "plugins" / "a_a.png").exists()
    assert task.consecutive_failures == 0 and task.last_error is None


def test_settings_saved_during_a_render_trigger_a_prompt_recheck(tmp_path):
    config = FakeConfig(tmp_path, [_playlist("a")])
    config.refresh_info = RefreshInfo("Playlist", "a", datetime.now(TZ).isoformat(), "x")
    task = rt.RefreshTask(config, FakeDisplay(config))
    task.running = True
    assert task._sleep_time() > 60
    task.signal_config_change()            # nobody is waiting: the loop is busy rendering
    assert task._sleep_time() == 1
    task._playlist_cycle()
    assert task._sleep_time() > 60


# ------------------------------------------------------------- display takeover

def test_takeover_supersedes_scheduled_render_then_restores_scene(tmp_path, plugins):
    rendering, release = threading.Event(), threading.Event()
    companion_shown, scene_shown = threading.Event(), threading.Event()

    def render_slide(_):
        rendering.set()
        assert release.wait(5)
        return _image("blue")

    config = FakeConfig(tmp_path, [_playlist("slide")])
    config.write_config = lambda: (companion_shown if config.refresh_info.refresh_type == "Takeover"
                                   else scene_shown).set()
    plugins["slide"] = FakePlugin(render_slide)
    plugins["game"] = FakePlugin(lambda settings: _image(settings["color"]))
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task.start()
    try:
        assert rendering.wait(5)
        assert task.begin_takeover("game", "Gaming")
        assert not task.begin_takeover("other", "Other")
        assert not task.end_takeover("other")
        assert task.request_takeover_update("game", rt.ManualRefresh("game", {"color": "black"}))
        assert task.request_takeover_update("game", rt.ManualRefresh("game", {"color": "red"}))
        release.set()
        assert companion_shown.wait(5)
        assert plugins["game"].calls == 1
        assert task.get_health()["takeover"]["label"] == "Gaming"
        assert task.end_takeover("game")
        assert scene_shown.wait(5)  # the previous render was just written, with a 1h interval
        assert [image.getpixel((0, 0)) for image in display.images] == [(255, 0, 0), (0, 0, 255)]
        assert task.get_health()["takeover"] is None and task.last_error is None
        assert config.refresh_info.refresh_type == "Playlist"
    finally:
        release.set()
        task.stop()


def test_same_owner_cannot_show_frame_from_an_earlier_takeover(tmp_path, plugins):
    rendering, release, written = threading.Event(), threading.Event(), threading.Event()
    config = FakeConfig(tmp_path)
    config.write_config = written.set

    def render(settings):
        if settings["color"] == "red":
            rendering.set()
            assert release.wait(5)
        return _image(settings["color"])

    plugins["game"] = FakePlugin(render)
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task.begin_takeover("game", "Gaming")
    task.request_takeover_update("game", rt.ManualRefresh("game", {"color": "red"}))
    task.start()
    try:
        assert rendering.wait(5)
        assert task.end_takeover("game")
        assert not task.request_takeover_update("game", rt.ManualRefresh("game", {}))
        assert task.begin_takeover("game", "Gaming")
        task.request_takeover_update("game", rt.ManualRefresh("game", {"color": "blue"}))
        release.set()
        assert written.wait(5)
        assert [image.getpixel((0, 0)) for image in display.images] == [(0, 0, 255)]
        assert task.last_error is None
    finally:
        release.set()
        task.stop()


def test_manual_display_has_priority_over_queued_takeover_during_startup(tmp_path, plugins):
    startup, release = threading.Event(), threading.Event()
    plugins["game"] = FakePlugin(lambda _: _image("blue"))
    plugins["chosen"] = FakePlugin(lambda _: _image("red"))
    config = FakeConfig(tmp_path, [_playlist("game")])
    task = rt.RefreshTask(config, FakeDisplay(config))
    task.begin_takeover("game", "Gaming")

    def startup_image():
        startup.set()
        assert release.wait(5)

    task.start(before_first_check=startup_image)
    try:
        assert startup.wait(5)
        action = rt.ManualRefresh("game", {})
        assert task.request_takeover_update("game", action)
        caller = threading.Thread(target=task.manual_update, args=(rt.ManualRefresh("chosen", {}), 5))
        caller.start()
        with task.condition:
            assert task.condition.wait_for(lambda: task._pending_request is not None, timeout=5)
        assert not task.request_takeover_update("game", action)
        release.set()
        caller.join(5)
        assert not caller.is_alive() and config.refresh_info.plugin_id == "chosen"
        assert plugins["game"].calls == 0
    finally:
        release.set()
        task.stop()


def test_abandoned_takeover_expires_and_restores_the_schedule(tmp_path, plugins, monkeypatch):
    monkeypatch.setattr(rt, "TAKEOVER_LEASE_SECONDS", 0.5)
    restored = threading.Event()
    config = FakeConfig(tmp_path, [_playlist("slide")])
    config.write_config = lambda: restored.set() if config.refresh_info.refresh_type == "Playlist" else None
    plugins["slide"] = FakePlugin(lambda _: _image("white"))
    plugins["game"] = FakePlugin(lambda _: _image("black"))
    display = FakeDisplay(config)
    task = rt.RefreshTask(config, display)
    task.begin_takeover("game", "Gaming")
    task.request_takeover_update("game", rt.ManualRefresh("game", {}))
    task.start()
    try:
        assert restored.wait(5)
        assert [image.getpixel((0, 0)) for image in display.images] == [(0, 0, 0), (255, 255, 255)]
        assert task.get_health()["takeover"] is None
    finally:
        task.stop()


def test_preview_only_frame_repaints_on_restart_with_panel(tmp_path, plugins):
    plugins["slide"] = FakePlugin(lambda _: _image())
    config = FakeConfig(tmp_path, [_playlist("slide")])
    display = FakeDisplay(config)
    display.preview_only = True
    rt.RefreshTask(config, display)._playlist_cycle()
    assert (tmp_path / ".display_in_progress").exists()
    display.preview_only = False
    rt.RefreshTask(config, display)._playlist_cycle()
    assert len(display.images) == 2
    assert not (tmp_path / ".display_in_progress").exists()

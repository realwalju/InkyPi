"""Service lifecycle, MQTT integration, takeover, and web blueprint tests for Gaming Desk Companion."""

import io
import json
import threading
import time
from types import SimpleNamespace

from flask import Flask
from jinja2 import ChoiceLoader, FileSystemLoader
from PIL import Image
import pytest

from blueprints.main import main_bp
from blueprints.plugin import plugin_bp
from config import Config
from display import display_manager
from plugins import plugin_registry
from plugins.gaming_companion import gaming_companion as gc_mod
from plugins.gaming_companion import renderer, service as svc_mod
from plugins.gaming_companion.gaming_companion import GamingCompanion
from refresh_task import RefreshTask
from utils.web_security import register_cross_site_guard


class FakeReason:
    def __init__(self, failure=False, text="Success"):
        self.is_failure = failure
        self._text = text

    def __str__(self):
        return self._text


class FakeMqttClient:
    def __init__(self, callback_api_version=None, client_id=None, userdata=None):
        self.client_id = client_id
        self.auth = None
        self.connected_to = None
        self.subscriptions = []
        self.published = []
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.on_connect = None
        self.on_connect_fail = None
        self.on_subscribe = None
        self.on_disconnect = None
        self.on_message = None

    def username_pw_set(self, username, password=None):
        self.auth = (username, password)

    def reconnect_delay_set(self, min_delay=1, max_delay=60):
        pass

    def connect_async(self, host, port, keepalive=60):
        self.connected_to = (host, port, keepalive)

    def subscribe(self, topics):
        self.subscriptions.extend(topics)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_stopped = True

    def disconnect(self):
        self.disconnected = True

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, json.loads(payload), qos, retain))

    def emit_connected(self, failure=False):
        self.on_connect(self, None, None, FakeReason(failure, "Refused" if failure else "OK"), None)
        if not failure:
            self.on_subscribe(self, None, 1, [FakeReason(False)], None)

    def emit_message(self, topic, payload, retain=False):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.on_message(self, None, SimpleNamespace(topic=topic, payload=raw, retain=retain))


@pytest.fixture
def fake_mqtt(monkeypatch):
    import paho.mqtt.client as real_mqtt

    created = []

    def make_client(*args, **kwargs):
        client = FakeMqttClient(*args, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(real_mqtt, "Client", make_client)
    return created


@pytest.fixture
def companion_env(tmp_path, monkeypatch, fake_mqtt):
    cfg_path = tmp_path / "device.json"
    cfg_path.write_text(json.dumps({
        "name": "Test Pi",
        "orientation": "horizontal",
        "timezone": "America/Los_Angeles",
        "time_format": "24h",
        "playlist_config": {"playlists": [{
            "name": "Default",
            "start_time": "00:00",
            "end_time": "24:00",
            "plugins": [{
                "plugin_id": "test_slide",
                "name": "Test slide",
                "plugin_settings": {},
                "refresh": {"interval": 3600},
            }],
        }]},
    }))
    env_path = tmp_path / ".env"
    env_path.write_text("MQTT_HOST= 192.168.1.50 \nMQTT_PORT=1883\nMQTT_USERNAME=pi\nMQTT_PASSWORD=secret\n")

    monkeypatch.setattr(Config, "config_file", str(cfg_path))
    monkeypatch.setattr(Config, "current_image_file", str(tmp_path / "current.png"))
    monkeypatch.setattr(Config, "plugin_image_dir", str(tmp_path / "plugins"))
    monkeypatch.setattr(svc_mod, "get_env_path", lambda: str(env_path))

    device = Config()
    plugin_info = {
        "id": "gaming_companion",
        "display_name": "Gaming Desk Companion",
        "class": "GamingCompanion",
    }
    slide_info = {"id": "test_slide", "display_name": "Test slide", "image_settings": []}
    device.plugins_list = [plugin_info, slide_info]

    saved_plugins = dict(plugin_registry.PLUGIN_CLASSES)
    companion = GamingCompanion(plugin_info)
    slide_plugin = SimpleNamespace(
        config=slide_info,
        generate_image=lambda settings, cfg: Image.new("RGB", cfg.get_resolution(), "blue"),
    )
    plugin_registry.PLUGIN_CLASSES["gaming_companion"] = companion
    plugin_registry.PLUGIN_CLASSES["test_slide"] = slide_plugin

    manager = display_manager.DisplayManager(device)
    monkeypatch.setattr(manager, "_open_panel", lambda: (_ for _ in ()).throw(RuntimeError("No panel")))
    task = RefreshTask(device, manager)

    app = Flask(
        "inkypi",
        root_path=str(gc_mod.Path(__file__).resolve().parents[1] / "src"),
    )
    app.jinja_loader = ChoiceLoader([
        FileSystemLoader(str(gc_mod.Path(__file__).resolve().parents[1] / "src" / "templates")),
        FileSystemLoader(str(gc_mod.Path(__file__).resolve().parents[1] / "src" / "plugins")),
    ])
    app.config["DEVICE_CONFIG"] = device
    app.config["DISPLAY_MANAGER"] = manager
    app.config["REFRESH_TASK"] = task
    app.register_blueprint(main_bp)
    app.register_blueprint(plugin_bp)
    app.register_blueprint(companion.get_blueprint())
    register_cross_site_guard(app)

    try:
        yield SimpleNamespace(
            app=app,
            client=app.test_client(),
            companion=companion,
            device=device,
            manager=manager,
            task=task,
            env_path=env_path,
            cfg_path=cfg_path,
            mqtt_clients=fake_mqtt,
        )
    finally:
        companion.close()
        task.stop()
        plugin_registry.PLUGIN_CLASSES.clear()
        plugin_registry.PLUGIN_CLASSES.update(saved_plugins)


def test_dashboard_endpoints_configure_reset_and_faces(companion_env):
    c = companion_env.client
    page = c.get("/gaming-companion/")
    assert page.status_code == 200
    assert "inkypi-theme" in page.get_data(as_text=True)

    assert c.get("/gaming-companion/state").get_json()["mode"] == "off"
    assert c.post("/gaming-companion/configure", json={"mode": "bogus"}).status_code == 400
    assert c.post(
        "/gaming-companion/configure",
        json={"mode": "listen"},
        headers={"Origin": "https://evil.example"},
    ).status_code == 403

    res = c.post("/gaming-companion/configure", json={"mode": "listen"})
    assert res.status_code == 200 and res.get_json() == {"ok": True}
    assert json.loads(companion_env.cfg_path.read_text())["gaming_companion_mode"] == "listen"

    mqtt_client = companion_env.mqtt_clients[-1]
    assert mqtt_client.connected_to == ("192.168.1.50", 1883, 60)
    assert mqtt_client.auth == ("pi", "secret")
    mqtt_client.emit_connected()
    assert mqtt_client.subscriptions == svc_mod.SUBSCRIPTIONS

    mqtt_client.emit_message("desk/game/event", {"type": "match_start"})
    mqtt_client.emit_message("desk/game/event", {"type": "victory"})
    companion_env.companion._service._step(time.monotonic())
    assert companion_env.task.get_health()["takeover"] is None  # listen mode never takes over frame
    state = c.get("/gaming-companion/state").get_json()
    assert state["connected"] is True
    assert state["broker"] == "192.168.1.50:1883"
    assert len(state["matches"]) == 1

    assert c.post("/gaming-companion/reset").get_json() == {"ok": True}
    assert c.get("/gaming-companion/state").get_json()["matches"] == []

    face = c.get("/gaming-companion/face/playful.png")
    assert face.status_code == 200 and face.mimetype == "image/png"
    with Image.open(io.BytesIO(face.data)) as img:
        assert img.size == (240, 240)
    assert c.get("/gaming-companion/face/not-a-mood.png").status_code == 404


def test_configure_rolls_back_mode_when_service_fails_to_start(companion_env):
    c = companion_env.client
    assert c.post("/gaming-companion/configure", json={"mode": "listen"}).status_code == 200

    companion_env.env_path.write_text("MQTT_PORT=not-a-port\n")
    # Force a fresh CompanionService on mode change by cycling off -> auto.
    assert c.post("/gaming-companion/configure", json={"mode": "off"}).status_code == 200
    bad = c.post("/gaming-companion/configure", json={"mode": "auto"})
    assert bad.status_code == 503
    assert "MQTT_PORT" in bad.get_json()["error"]
    assert companion_env.device.get_config("gaming_companion_mode") == "off"
    assert c.get("/gaming-companion/state").get_json()["mode"] == "off"


def test_startup_error_is_surfaced_on_state_and_cleared_when_turned_off(tmp_path, monkeypatch, fake_mqtt):
    cfg_path = tmp_path / "device.json"
    cfg_path.write_text(json.dumps({"name": "Test Pi", "gaming_companion_mode": "auto"}))
    env_path = tmp_path / ".env"
    env_path.write_text("MQTT_PORT=99999\n")

    monkeypatch.setattr(Config, "config_file", str(cfg_path))
    monkeypatch.setattr(Config, "current_image_file", str(tmp_path / "current.png"))
    monkeypatch.setattr(Config, "plugin_image_dir", str(tmp_path / "plugins"))
    monkeypatch.setattr(svc_mod, "get_env_path", lambda: str(env_path))

    device = Config()
    companion = GamingCompanion({"id": "gaming_companion", "display_name": "Gaming Desk Companion"})
    app = Flask("inkypi")
    app.config["DEVICE_CONFIG"] = device
    app.config["REFRESH_TASK"] = RefreshTask(device, display_manager.DisplayManager(device))
    app.register_blueprint(companion.get_blueprint())

    try:
        client = app.test_client()
        state = client.get("/gaming-companion/state").get_json()
        assert state["mode"] == "auto" and "MQTT_PORT" in state["error"]
        assert client.post("/gaming-companion/configure", json={"mode": "off"}).status_code == 200
        cleared = client.get("/gaming-companion/state").get_json()
        assert cleared["mode"] == "off" and cleared["error"] is None
    finally:
        companion.close()


def test_service_filters_retained_bad_payloads_and_handles_disconnect(companion_env):
    c = companion_env.client
    assert c.post("/gaming-companion/configure", json={"mode": "auto"}).status_code == 200
    mqtt_client = companion_env.mqtt_clients[-1]
    mqtt_client.emit_connected()

    # Retained game/button messages from an older session are ignored; status topics are kept.
    mqtt_client.emit_message("desk/game/event", {"type": "match_start"}, retain=True)
    mqtt_client.emit_message("desk/status/sensor", {"online": True}, retain=True)
    mqtt_client.emit_message("desk/game/event", b"not-json")
    mqtt_client.emit_message("desk/game/event", [1, 2, 3])
    mqtt_client.emit_message("desk/game/event", b"{" + b"x" * 20000 + b"}")
    state = c.get("/gaming-companion/state").get_json()
    assert state["in_match"] is False
    assert state["devices"]["sensor"]["online"] is True

    mqtt_client.on_connect_fail(mqtt_client, None)
    assert "Cannot reach" in c.get("/gaming-companion/state").get_json()["error"]

    mqtt_client.emit_connected()
    assert c.get("/gaming-companion/state").get_json()["error"] is None

    mqtt_client.on_disconnect(mqtt_client, None, None, FakeReason(True, "Network down"), None)
    disconnected = c.get("/gaming-companion/state").get_json()
    assert disconnected["connected"] is False and "Network down" in disconnected["error"]


def test_auto_mode_rate_limits_takeover_suppresses_late_night_and_restores_schedule(
    companion_env, monkeypatch,
):
    companion_env.task.start()
    # Wait for initial scheduled slide ("test_slide") to finish in preview mode.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if companion_env.device.get_refresh_info().plugin_id == "test_slide":
            break
        time.sleep(0.05)
    assert companion_env.device.get_refresh_info().plugin_id == "test_slide"

    assert companion_env.client.post("/gaming-companion/configure", json={"mode": "auto"}).status_code == 200
    service = companion_env.companion._service
    mqtt_client = companion_env.mqtt_clients[-1]
    mqtt_client.emit_connected()

    # Deterministic monotonic clock + late-night window so we verify both rate limiting
    # and that check_late_night does not overwrite a post-match recap during RECAP_SECONDS.
    now = [1000.0]
    monkeypatch.setattr(svc_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(service.hub, "_clock", lambda: now[0])
    late_checks = []
    monkeypatch.setattr(
        service.hub.companion,
        "check_late_night",
        lambda: late_checks.append(now[0]) or False,
    )

    mqtt_client.emit_message("desk/game/event", {"type": "match_start"})
    service._step(now[0])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        info = companion_env.device.get_refresh_info()
        if info.refresh_type == "Takeover" and info.plugin_id == "gaming_companion":
            break
        time.sleep(0.05)
    assert companion_env.device.get_refresh_info().refresh_type == "Takeover"
    assert companion_env.task.get_health()["takeover"]["label"] == "Gaming Desk Companion"

    # An elimination 20s later is rate-limited (< MIN_REFRESH_SECONDS), not queued yet.
    now[0] += 20
    mqtt_client.emit_message("desk/game/event", {"type": "elim"})
    service._step(now[0])
    assert service._last_sent == 1000.0

    # Match ends -> 90s recap window starts; late-night check must wait until after recap.
    now[0] += 45
    first_recap_hash = companion_env.device.get_refresh_info().image_hash
    mqtt_client.emit_message("desk/game/event", {"type": "victory"})
    service._step(now[0])
    assert late_checks == []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        info = companion_env.device.get_refresh_info()
        if info.image_hash != first_recap_hash:
            break
        time.sleep(0.05)
    assert companion_env.device.get_refresh_info().image_hash != first_recap_hash

    # After the 90s recap window ends, takeover releases, late-night check resumes,
    # and RefreshTask restores the scheduled slide.
    now[0] += svc_mod.RECAP_SECONDS + 1
    service._step(now[0])
    assert len(late_checks) == 1
    assert companion_env.task.get_health()["takeover"] is None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        info = companion_env.device.get_refresh_info()
        if info.refresh_type == "Playlist" and info.plugin_id == "test_slide":
            break
        time.sleep(0.05)
    assert companion_env.device.get_refresh_info().plugin_id == "test_slide"

    # Study mode button releases an active match takeover immediately.
    mqtt_client.emit_message("desk/game/event", {"type": "match_start"})
    service._step(now[0])
    assert companion_env.task.get_health()["takeover"] is not None
    mqtt_client.emit_message("desk/input/button", {"id": "mode"})
    service._step(now[0])
    assert companion_env.task.get_health()["takeover"] is None


def test_generate_image_vertical_and_timezone_clock(companion_env):
    companion_env.device.update_value("orientation", "vertical")
    img = companion_env.companion.generate_image({}, companion_env.device)
    assert img.size == (480, 800) and img.mode == "RGB"
    # Direct render_image supports explicit 24h formatting without needing system tz changes.
    from datetime import datetime
    rendered = renderer.render_image(
        {"mood": "happy", "message": "GG"},
        (800, 480),
        now=datetime(2026, 12, 10, 21, 5),
        time_format="24h",
    )
    assert rendered.size == (800, 480)

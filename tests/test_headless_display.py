import io
import json
import logging.config
import runpy
import sys
import threading
from types import SimpleNamespace

from PIL import Image
import pytest
import waitress

from config import Config
from display import display_manager
from plugins import plugin_registry


@pytest.fixture
def device(tmp_path, monkeypatch):
    path = tmp_path / "device.json"
    path.write_text(json.dumps({"name": "Test Pi", "orientation": "horizontal", "startup": True}))
    monkeypatch.setattr(Config, "config_file", str(path))
    monkeypatch.setattr(Config, "current_image_file", str(tmp_path / "current.png"))
    monkeypatch.setattr(Config, "plugin_image_dir", str(tmp_path / "plugins"))
    plugin = {"id": "test_slide", "display_name": "Test slide", "image_settings": []}
    monkeypatch.setattr(Config, "read_plugins_list", lambda self: [plugin])
    return Config()


@pytest.mark.parametrize("stage", ["probe", "startup_paint"])
def test_production_web_controller_serves_during_detection_and_first_paint(device, monkeypatch, stage):
    blocked, release = threading.Event(), threading.Event()

    def stuck_write(image, settings):
        blocked.set()
        release.wait(5)
        raise SystemExit("Panel driver stopped")

    def open_panel(self):
        if stage == "probe":
            blocked.set()
            release.wait(5)
            raise RuntimeError("No EEPROM detected")
        return SimpleNamespace(display_image=stuck_write)

    def render(settings, config):
        return Image.new("RGB", config.get_resolution(), "blue")

    plugin = SimpleNamespace(config=device.get_plugin("test_slide"), generate_image=render)
    monkeypatch.setitem(plugin_registry.PLUGIN_CLASSES, "test_slide", plugin)
    monkeypatch.setattr(plugin_registry, "load_plugins", lambda configs: None)
    monkeypatch.setattr(display_manager.DisplayManager, "_open_panel", open_panel)
    monkeypatch.setattr(logging.config, "fileConfig", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["inkypi.py"])

    def serve(app, **kwargs):
        client = app.test_client()
        try:
            assert blocked.wait(2)
            assert client.get("/").status_code == 200
            assert client.get("/settings").status_code == 200
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.get_json()["display_mode"] == ("detecting" if stage == "probe" else "online")
            assert app.config["REFRESH_TASK"].is_healthy()
        finally:
            release.set()
        response = client.post("/update_now", data={"plugin_id": "test_slide"})
        assert response.status_code == 200
        assert response.get_json()["message"] == "Browser preview updated"
        health = client.get("/api/health")
        assert health.status_code == 200 and health.get_json()["display_mode"] == "preview"
        response = client.get("/api/current_image")
        assert response.status_code == 200
        with Image.open(io.BytesIO(response.data)) as preview:
            assert preview.size == (800, 480) and preview.getpixel((0, 0)) == (0, 0, 255)
        # On first boot with hardware the driver must still discover the real
        # dimensions, and the welcome image must still be eligible to run.
        assert app.config["DEVICE_CONFIG"].get_config("startup") is True
        assert "resolution" not in app.config["DEVICE_CONFIG"].get_config()

    monkeypatch.setattr(waitress, "serve", serve)
    runpy.run_module("inkypi", run_name="__main__", alter_sys=True)


@pytest.mark.parametrize("stage", ["probe", "write"])
def test_wedged_panel_enters_preview_and_never_starts_a_second_driver_call(device, monkeypatch, stage):
    release = threading.Event()
    calls = []

    def write(image, settings):
        calls.append("write")
        release.wait(5)

    def open_panel():
        calls.append("probe")
        if stage == "probe":
            release.wait(5)
        return SimpleNamespace(display_image=write)

    manager = display_manager.DisplayManager(device)
    monkeypatch.setattr(manager, "_open_panel", open_panel)
    monkeypatch.setattr(display_manager, "PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(display_manager, "PAINT_TIMEOUT_SECONDS", 0.05)
    try:
        manager.display_image(Image.new("RGB", (40, 30), "red"))
        assert manager.preview_only
        manager.display_image(Image.new("RGB", (40, 30), "green"))
        assert calls == (["probe"] if stage == "probe" else ["probe", "write"])
        with Image.open(device.current_image_file) as preview:
            assert preview.getpixel((0, 0)) == (0, 128, 0)
    finally:
        release.set()


def test_hardware_receives_configured_frame_after_transient_error(device, monkeypatch):
    device.update_value("resolution", [40, 30])
    calls = []

    def write(image, settings):
        calls.append(image.size)
        if len(calls) == 1:
            raise OSError("SPI write failed")

    manager = display_manager.DisplayManager(device)
    monkeypatch.setattr(manager, "_open_panel", lambda: SimpleNamespace(display_image=write))
    image = Image.new("RGB", (32, 30), "red")
    with pytest.raises(OSError, match="SPI write failed"):
        manager.display_image(image)
    assert manager.mode == "detecting"
    manager.display_image(image)
    assert manager.mode == "online"
    assert calls == [(40, 30), (40, 30)]


def test_waveshare_failed_initialization_enters_preview(device, monkeypatch):
    device.update_value("display_type", "epd7in3e")
    epd = SimpleNamespace(init=lambda: -1, width=40, height=30, display=lambda frame: None)
    monkeypatch.setitem(sys.modules, "display.waveshare_epd.epd7in3e", SimpleNamespace(EPD=lambda: epd))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    manager = display_manager.DisplayManager(device)
    manager.display_image(Image.new("RGB", (40, 30), "yellow"))
    assert manager.preview_only
    with Image.open(device.current_image_file) as preview:
        assert preview.getpixel((0, 0)) == (255, 255, 0)


def test_panel_that_passes_detection_but_fails_every_write_enters_preview(device, monkeypatch):
    paints = []

    def write(image, settings):
        paints.append(image)
        raise OSError("SPI write failed")

    manager = display_manager.DisplayManager(device)
    monkeypatch.setattr(manager, "_open_panel", lambda: SimpleNamespace(display_image=write))
    image = Image.new("RGB", (40, 30), "blue")
    with pytest.raises(OSError):
        manager.display_image(image)
    manager.display_image(image)
    manager.display_image(image)
    assert len(paints) == 2 and manager.preview_only
    with Image.open(device.current_image_file) as preview:
        assert preview.getpixel((0, 0)) == (0, 0, 255)


@pytest.mark.parametrize("display_type", ["unknown_panel", "epd99in9"])
def test_unsupported_or_missing_display_driver_enters_preview(device, display_type):
    device.update_value("display_type", display_type)
    manager = display_manager.DisplayManager(device)
    manager.display_image(Image.new("RGB", (40, 30), "green"))
    assert manager.preview_only
    with Image.open(device.current_image_file) as preview:
        assert preview.getpixel((0, 0)) == (0, 128, 0)


def test_display_plugin_instance_and_dev_update_now_report_browser_preview(device, monkeypatch):
    from flask import Flask
    from blueprints.main import main_bp
    from blueprints.plugin import plugin_bp
    from refresh_task import RefreshTask

    device.update_value("display_type", "unknown_panel")
    device.playlist_manager.get_playlist("Default").add_plugin({
        "plugin_id": "test_slide",
        "name": "Slide One",
        "plugin_settings": {},
        "refresh": {"interval": 3600},
    })
    plugin = SimpleNamespace(
        config=device.get_plugin("test_slide"),
        generate_image=lambda settings, cfg: Image.new("RGB", cfg.get_resolution(), "purple"),
    )
    monkeypatch.setitem(plugin_registry.PLUGIN_CLASSES, "test_slide", plugin)

    manager = display_manager.DisplayManager(device)
    task = RefreshTask(device, manager)

    app = Flask("inkypi")
    app.config["DEVICE_CONFIG"] = device
    app.config["DISPLAY_MANAGER"] = manager
    app.config["REFRESH_TASK"] = task
    app.register_blueprint(main_bp)
    app.register_blueprint(plugin_bp)

    client = app.test_client()
    # Direct path when refresh_task.running is False (development mode fallback).
    res = client.post("/update_now", data={"plugin_id": "test_slide"})
    assert res.status_code == 200 and res.get_json()["message"] == "Browser preview updated"
    assert client.get("/api/health").get_json()["display_mode"] == "preview"

    # Scheduled slide "Display" button when refresh_task is running in preview mode.
    task.start()
    try:
        res = client.post("/display_plugin_instance", json={
            "playlist_name": "Default",
            "plugin_id": "test_slide",
            "plugin_instance": "Slide One",
        })
        assert res.status_code == 200 and res.get_json()["message"] == "Browser preview updated"
    finally:
        task.stop()

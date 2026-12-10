import atexit
import logging
import threading
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import pytz
from flask import Blueprint, Response, abort, jsonify, render_template, request

from plugins.base_plugin.base_plugin import BasePlugin
from .renderer import MOODS, face_png, render_image
from .service import CompanionService

logger = logging.getLogger(__name__)
MODES = ("off", "listen", "auto")
MODE_KEY = "gaming_companion_mode"


class GamingCompanion(BasePlugin):
    def __init__(self, config, **dependencies):
        super().__init__(config, **dependencies)
        self._lock = threading.RLock()
        self._service = None
        self._device = None
        self._task = None
        self._startup_error = None

    def _mode(self):
        value = self._device.get_config(MODE_KEY, default="off")
        return value if value in MODES else "off"

    def _get_service(self):
        if self._service is None:
            path = Path(self._device.config_file).with_name("gaming_companion.db")
            self._service = CompanionService(str(path), self._task)
        return self._service

    def close(self):
        with self._lock:
            if self._service:
                self._service.close()
                self._service = None

    def _apply_mode(self, mode):
        if mode == "off":
            self.close()
        elif self._service and self._service.client:
            self._service.set_mode(mode)
        else:
            # A dashboard can have been opened before the broker keys were filled in.
            self.close()
            try:
                self._get_service().start(mode)
            except Exception:
                self.close()
                raise
        self._startup_error = None

    def generate_image(self, settings, device_config):
        width, height = device_config.get_resolution()
        if device_config.get_config("orientation") == "vertical":
            width, height = height, width
        with self._lock:
            state = self._service.hub.eink_state() if self._service else {
                "message": "Hey. Let's play.", "mood": "neutral"}
        tz_name = device_config.get_config("timezone", default=None)
        now = None
        if isinstance(tz_name, str) and tz_name:
            try:
                now = datetime.now(pytz.timezone(tz_name))
            except pytz.UnknownTimeZoneError:
                now = None
        time_format = device_config.get_config("time_format", default="12h")
        return render_image(state, (width, height), now=now, time_format=time_format)

    def get_blueprint(self):
        bp = Blueprint("gaming_companion", __name__, url_prefix="/gaming-companion",
                       template_folder="templates", static_folder="assets")

        @bp.record_once
        def bind(setup):
            self._device = setup.app.config["DEVICE_CONFIG"]
            self._task = setup.app.config["REFRESH_TASK"]
            atexit.register(self.close)
            with self._lock:
                try:
                    self._apply_mode(self._mode())
                except Exception as exc:
                    self._startup_error = str(exc)
                    logger.exception("Could not start Gaming Desk Companion")

        @bp.get("/")
        def dashboard():
            return render_template("gaming_companion/dashboard.html", mode=self._mode())

        @bp.get("/state")
        def state():
            with self._lock:
                data = self._get_service().state()
                if self._startup_error:
                    data.update(mode=self._mode(), error=self._startup_error)
                return jsonify(data)

        @bp.post("/configure")
        def configure():
            data = request.get_json(silent=True)
            mode = data.get("mode") if isinstance(data, dict) else None
            if mode not in MODES:
                return jsonify(error="Select a companion mode."), 400
            with self._lock:
                previous = self._mode()
                try:
                    self._apply_mode(mode)
                    if mode != previous:
                        self._device.update_value(MODE_KEY, mode, write=True)
                except Exception as exc:
                    logger.exception("Could not configure Gaming Desk Companion")
                    # Config.update_value mutates memory before writing the file.
                    self._device.update_value(MODE_KEY, previous)
                    try:
                        self._apply_mode(previous)
                    except Exception as restore_error:
                        self._startup_error = str(restore_error)
                    return jsonify(error=str(exc)), 503
            return jsonify(ok=True)

        @bp.post("/reset")
        def reset():
            with self._lock:
                self._get_service().hub.reset_stats()
            return jsonify(ok=True)

        @lru_cache(maxsize=len(MOODS))
        def cached_face(mood):
            return face_png(mood)

        @bp.get("/face/<mood>.png")
        def face(mood):
            if mood not in MOODS:
                abort(404)
            return Response(cached_face(mood), mimetype="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})

        return bp

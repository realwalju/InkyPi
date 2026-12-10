"""Run the EE250 MQTT hub and submit companion images to InkyPi's refresh worker."""

import json
import logging
import os
import threading
import time

from dotenv import dotenv_values

from blueprints.apikeys import get_env_path
from refresh_task import ManualRefresh, TAKEOVER_LEASE_SECONDS
from .hub import GAME_EVENTS, Hub, T_ACTIVITY, T_BUTTON, T_GAME, T_SENSORS, T_STATUS_PREFIX

logger = logging.getLogger(__name__)
PLUGIN_ID = "gaming_companion"
MIN_REFRESH_SECONDS = 60
RECAP_SECONDS = 90
SUBSCRIPTIONS = [(T_GAME, 1), (T_ACTIVITY, 0), (T_BUTTON, 1), (T_SENSORS, 0),
                 (T_STATUS_PREFIX + "#", 1)]


class CompanionService:
    def __init__(self, db_path, refresh_task):
        self.task = refresh_task
        self.mode = "off"
        self.client = None
        self.connected = False
        self.error = None
        self.broker = None
        self._stop = threading.Event()
        self._worker = None
        self._last_input = float("-inf")
        self._recap_until = float("-inf")
        self._last_frame = None
        self._last_sent = float("-inf")
        file_settings = dotenv_values(get_env_path())
        keys = ("MQTT_HOST", "MQTT_PORT", "MQTT_USERNAME", "MQTT_PASSWORD",
                "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL")
        settings = {key: file_settings.get(key, os.getenv(key)) for key in keys}
        self._settings = settings
        self.hub = Hub(self._publish, db_path, get_ai_config=lambda: (
            settings.get("ANTHROPIC_API_KEY"), settings.get("ANTHROPIC_MODEL")))

    def start(self, mode):
        from paho.mqtt import client as mqtt

        host = (self._settings.get("MQTT_HOST") or "localhost").strip() or "localhost"
        try:
            port = int(self._settings.get("MQTT_PORT") or 1883)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("MQTT_PORT must be a number between 1 and 65535.") from None
        self.broker = f"{host}:{port}"
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"inkypi-companion-{os.getpid()}")
        if self._settings.get("MQTT_USERNAME"):
            client.username_pw_set(self._settings["MQTT_USERNAME"], self._settings.get("MQTT_PASSWORD"))
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_subscribe = self._on_subscribe
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client = client
        self.mode = mode
        client.connect_async(host, port, keepalive=60)
        client.loop_start()
        self._worker = threading.Thread(target=self._run, name="desk-companion", daemon=True)
        self._worker.start()

    def set_mode(self, mode):
        with self.hub.lock:
            self.mode = mode
            if mode != "auto":
                self._release()

    def close(self):
        self._stop.set()
        with self.hub.lock:
            self.mode = "off"
            self._release()
        if self.client:
            try:
                self.client.disconnect()
            except Exception:
                pass
            self.client.loop_stop()
        if self._worker:
            self._worker.join()
        self.hub.close()

    def _publish(self, topic, payload, retain=False):
        if self.client and self.connected:
            self.client.publish(topic, json.dumps(payload), qos=1, retain=retain)

    def _on_connect(self, client, userdata, flags, reason, properties):
        with self.hub.lock:
            self.connected = False
            self.error = str(reason) if reason.is_failure else None
            if not reason.is_failure:
                client.subscribe(SUBSCRIPTIONS)

    def _on_subscribe(self, client, userdata, mid, reasons, properties):
        with self.hub.lock:
            if any(reason.is_failure for reason in reasons):
                self.error = "Broker refused the companion subscriptions. Check its topic permissions."
            elif self.mode != "off":
                self.error = None
                self.connected = True
                self.hub.sync_lights()

    def _on_connect_fail(self, client, userdata):
        with self.hub.lock:
            self.error = "Cannot reach the MQTT broker. Retrying."

    def _on_disconnect(self, client, userdata, flags, reason, properties):
        with self.hub.lock:
            self.connected = False
            self._last_input = float("-inf")
            self._recap_until = float("-inf")
            self._release()
            if reason.is_failure and not self.error:
                self.error = f"Broker disconnected ({reason}). Retrying."

    def _on_message(self, client, userdata, message):
        # Retained game events and button presses are old actions replayed on subscribe.
        if message.retain and not message.topic.startswith(T_STATUS_PREFIX):
            return
        try:
            if len(message.payload) > 16384:
                return
            data = json.loads(message.payload)
            if not isinstance(data, dict):
                return
            now = time.monotonic()
            with self.hub.lock:
                if self.mode == "off" or not self.connected:
                    return
                was_playing = self.hub.match.in_match
                self.hub.handle(message.topic, data, now)
                if message.topic == T_GAME and data.get("type") in GAME_EVENTS and not self.hub.match.ignored:
                    self._last_input = now
                    if not self.hub.match.in_match:
                        self._recap_until = now + RECAP_SECONDS
                if message.topic == T_ACTIVITY and data.get("gaming") is True:
                    self._last_input = now
                if was_playing and not self.hub.match.in_match:
                    self._recap_until = now + RECAP_SECONDS
        except (ValueError, TypeError, RecursionError):
            logger.warning("Ignored invalid companion payload on %s", message.topic)
        except Exception:
            logger.exception("Could not process companion message on %s", message.topic)

    def _release(self):
        self.task.end_takeover(PLUGIN_ID)
        self._last_sent = float("-inf")
        self._last_frame = None

    def _step(self, now):
        with self.hub.lock:
            if self.mode == "off":
                return
            was_playing = self.hub.match.in_match
            self.hub.tick(now, allow_late_night=(now >= self._recap_until))
            if was_playing and not self.hub.match.in_match:
                self._recap_until = now + RECAP_SECONDS
            active_match = self.hub.match.in_match and now - self._last_input < TAKEOVER_LEASE_SECONDS
            if (self.mode != "auto" or not self.connected or self.hub.study_mode
                    or not (active_match or now < self._recap_until)):
                self._release()
                return
            if not self.task.begin_takeover(PLUGIN_ID, "Gaming Desk Companion"):
                return
            if now - self._last_sent < MIN_REFRESH_SECONDS:
                return
            state = self.hub.eink_state()
            # The screen shows room temperature, not the high-frequency vibration signal.
            state["sensors"] = {"temp_c": state["sensors"].get("temp_c")}
            if state != self._last_frame:
                action = ManualRefresh(PLUGIN_ID, {})
                if self.task.request_takeover_update(PLUGIN_ID, action):
                    self._last_frame = state
                    self._last_sent = now

    def _run(self):
        while not self._stop.wait(1):
            try:
                self._step(time.monotonic())
            except Exception:
                logger.exception("Companion housekeeping failed")

    def state(self):
        with self.hub.lock:
            state = self.hub.web_state()
            state.update(mode=self.mode, connected=self.connected, broker=self.broker,
                         error=self.error, recent_events=self.hub.feed_since(0)["events"])
            return state

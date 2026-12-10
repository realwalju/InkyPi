from flask import Blueprint, request, jsonify, current_app, render_template, send_file
import logging
import math
import os
import shutil
import threading
from datetime import datetime, timedelta

import psutil
import pytz

from utils.household_note import MAX_NOTE_CHARS, clear_note, get_note, invalidate_note_views, set_note

logger = logging.getLogger(__name__)
main_bp = Blueprint("main", __name__)


def _cpu_temperature():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000, 1)
    except (OSError, ValueError):
        return None


@main_bp.route('/api/health')
def health():
    """Refresh-loop and device status. Returns 503 when the loop is dead or stuck."""
    refresh_task = current_app.config['REFRESH_TASK']
    device_config = current_app.config['DEVICE_CONFIG']
    data = refresh_task.get_health()
    display_manager = current_app.config.get('DISPLAY_MANAGER')
    if display_manager is not None:
        data["display_mode"] = display_manager.mode

    try:
        from plugins.plugin_registry import PLUGIN_LOAD_ERRORS
        data["plugin_load_errors"] = dict(PLUGIN_LOAD_ERRORS)
    except ImportError:
        data["plugin_load_errors"] = {}
    try:
        from plugins.mqtt_dashboard import mqtt_store
        data["mqtt"] = mqtt_store.get_status()
    except Exception:
        data["mqtt"] = None

    system = {"cpu_temperature_c": _cpu_temperature()}
    try:
        disk = shutil.disk_usage(device_config.BASE_DIR)
        system["disk_free_mb"] = round(disk.free / 1_048_576)
        system["disk_percent"] = round(disk.used / disk.total * 100, 1)
        system["memory_percent"] = psutil.virtual_memory().percent
    except Exception:
        pass
    data["system"] = system

    tz_name = device_config.get_config("timezone", default="UTC") or "UTC"
    try:
        data["timezone"] = str(pytz.timezone(tz_name))
    except pytz.UnknownTimeZoneError:
        data["timezone"] = "UTC"
    return jsonify(data), (200 if data["healthy"] else 503)


def _refresh_today_in_background(app):
    """Show a changed note right away if a Today instance is in the active playlist."""
    from refresh_task import PlaylistRefresh

    def run():
        with app.app_context():
            device_config = app.config['DEVICE_CONFIG']
            refresh_task = app.config['REFRESH_TASK']
            playlist_manager = device_config.get_playlist_manager()
            tz_name = device_config.get_config("timezone", default="UTC") or "UTC"
            try:
                now = datetime.now(pytz.timezone(tz_name))
            except pytz.UnknownTimeZoneError:
                now = datetime.now(pytz.utc)
            playlist = playlist_manager.determine_active_playlist(now)
            candidates = [playlist] if playlist else []
            candidates += [p for p in playlist_manager.playlists if p is not playlist]
            for candidate in candidates:
                instance = next((p for p in candidate.plugins if p.plugin_id == "today"), None)
                if instance:
                    try:
                        refresh_task.manual_update(PlaylistRefresh(candidate, instance, force=True))
                    except Exception as e:
                        logger.warning(f"Note saved, but the display did not update: {e}")
                    return
            logger.info("Note saved; add Today to a playlist to show it")

    threading.Thread(target=run, name="inkypi-note-refresh", daemon=True).start()


@main_bp.route('/api/note', methods=['GET'])
def read_note():
    device_config = current_app.config['DEVICE_CONFIG']
    return jsonify({"note": get_note(device_config)})


@main_bp.route('/api/note', methods=['POST', 'PUT'])
def write_note():
    """Set the household note shown on Today.

    Accepts JSON or form data: text (required), hours (optional, 0 = until cleared).
    A plain-text body is also accepted, which keeps phone shortcuts simple.
    """
    device_config = current_app.config['DEVICE_CONFIG']
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form.to_dict() if request.form else {"text": request.get_data(as_text=True)}
    if not isinstance(payload, dict):
        payload = {"text": str(payload)}
    text = " ".join(str(payload.get("text") or "").split())
    if not text:
        return jsonify({"error": "Write a note first"}), 400
    if len(text) > MAX_NOTE_CHARS:
        return jsonify({"error": f"Keep notes under {MAX_NOTE_CHARS} characters"}), 400
    try:
        hours = float(payload.get("hours") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Hours must be a number"}), 400
    if not math.isfinite(hours) or hours < 0 or hours > 24 * 30:
        return jsonify({"error": "Hours must be between 0 and 720"}), 400

    invalidate_note_views(device_config)  # no Today cache may keep the old note
    note = set_note(device_config, text, hours)
    if payload.get("refresh", True) not in (False, "false", "0", 0):
        _refresh_today_in_background(current_app._get_current_object())
    return jsonify({"success": True, "note": note, "message": "Note saved. The display will update shortly."})


@main_bp.route('/api/note', methods=['DELETE'])
def delete_note():
    device_config = current_app.config['DEVICE_CONFIG']
    invalidate_note_views(device_config)
    clear_note(device_config)
    if request.args.get("refresh", "true") != "false":
        _refresh_today_in_background(current_app._get_current_object())
    return jsonify({"success": True, "message": "Note cleared."})

@main_bp.route('/')
def main_page():
    device_config = current_app.config['DEVICE_CONFIG']
    return render_template('inky.html', config=device_config.get_config(), plugins=device_config.get_plugins())

@main_bp.route('/api/current_image')
def get_current_image():
    """Serve current_image.png with conditional request support (If-Modified-Since)."""
    image_path = current_app.config['DEVICE_CONFIG'].current_image_file
    
    if not os.path.exists(image_path):
        return jsonify({"error": "Image not found"}), 404
    
    # Get the file's last modified time (truncate to seconds to match HTTP header precision)
    file_mtime = int(os.path.getmtime(image_path))
    last_modified = datetime.fromtimestamp(file_mtime)
    
    # Check If-Modified-Since header
    if_modified_since = request.headers.get('If-Modified-Since')
    if if_modified_since:
        try:
            # Parse the If-Modified-Since header
            client_mtime = datetime.strptime(if_modified_since, '%a, %d %b %Y %H:%M:%S %Z')
            client_mtime_seconds = int(client_mtime.timestamp())
            
            # Compare (both now in seconds, no sub-second precision)
            if file_mtime <= client_mtime_seconds:
                return '', 304
        except (ValueError, AttributeError):
            pass
    
    # Send the file with Last-Modified header
    response = send_file(image_path, mimetype='image/png')
    response.headers['Last-Modified'] = last_modified.strftime('%a, %d %b %Y %H:%M:%S GMT')
    response.headers['Cache-Control'] = 'no-cache'
    return response


@main_bp.route('/api/plugin_order', methods=['POST'])
def save_plugin_order():
    """Save the custom plugin order."""
    device_config = current_app.config['DEVICE_CONFIG']

    data = request.get_json() or {}
    order = data.get('order', [])

    if not isinstance(order, list):
        return jsonify({"error": "Order must be a list"}), 400

    device_config.set_plugin_order(order)

    return jsonify({"success": True})

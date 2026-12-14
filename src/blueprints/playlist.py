"""Schedule page: scenes (stored as playlists) and the slides (plugin instances) in them."""

import copy
import json
import logging
import os
from datetime import datetime, timedelta

import pytz
from flask import Blueprint, current_app, jsonify, render_template, request, url_for

from model import WEEKDAY_NAMES, normalize_days, time_to_minutes
from refresh_task import PlaylistRefresh, in_quiet_hours
from utils.app_utils import handle_request_files, parse_form
from utils.redact import redact_secrets
from utils.time_utils import calculate_seconds

logger = logging.getLogger(__name__)
playlist_bp = Blueprint("playlist", __name__)

MAX_NAME_LENGTH = 40
SCENE_COLORS = 8  # colour slots in main.css (--scene-0 ... --scene-7)
CYCLE_CHOICES_MINUTES = (5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)
# Plugins that only provide a settings page and draw nothing worth showing.
NOT_SLIDES = {"pluginmanager"}


# ----------------------------------------------------------------- helpers

def _error(message, status=400):
    return jsonify({"error": message}), status


def _payload():
    return request.get_json(silent=True) or {}


def _truthy(value):
    return value in (True, "true", "on", "1", 1, "yes")


def _now(device_config):
    tz_name = device_config.get_config("timezone", default="UTC") or "UTC"
    try:
        return datetime.now(pytz.timezone(tz_name))
    except pytz.UnknownTimeZoneError:
        return datetime.now(pytz.utc)


def _clean_name(value):
    return " ".join(str(value or "").split())


def _scene_name_error(name, playlist_manager, current=None):
    if not name:
        return "Give the scene a name"
    if len(name) > MAX_NAME_LENGTH:
        return f"Keep scene names under {MAX_NAME_LENGTH} characters"
    if name != current and playlist_manager.get_playlist(name):
        return f"There is already a scene called '{name}'"
    return None


def _slide_name_error(name):
    if not name:
        return "Give the slide a name"
    if len(name) > MAX_NAME_LENGTH:
        return f"Keep slide names under {MAX_NAME_LENGTH} characters"
    if not all(c.isalnum() or c.isspace() for c in name):
        return "Slide names can use letters, numbers and spaces"
    return None


def _read_schedule(data):
    """(start, end, days) from a create/update request. Raises ValueError with a message for the user."""
    if _truthy(data.get("all_day")):
        start, end = "00:00", "24:00"
    else:
        start_minutes = time_to_minutes(data.get("start_time"))
        end_minutes = time_to_minutes(data.get("end_time"))
        if start_minutes is None or end_minutes is None or start_minutes == 1440:
            raise ValueError("Choose a start and an end time")
        if start_minutes == end_minutes % 1440 and end_minutes != 1440:
            raise ValueError("Start and end are the same. Choose All day to show it all day.")
        # Times are compared as strings, so always store them zero-padded.
        start = f"{start_minutes // 60:02d}:{start_minutes % 60:02d}"
        end = "24:00" if end_minutes == 1440 else f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
    days = data.get("days")
    if days is not None:
        if not isinstance(days, list) or not days:
            raise ValueError("Pick at least one day")
        try:
            if any(not 0 <= int(d) <= 6 for d in days):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("Days must be numbers from 0 (Monday) to 6 (Sunday)") from None
    return start, end, normalize_days(days)


def _clock(minutes, time_format):
    minutes %= 1440
    hours, mins = divmod(minutes, 60)
    if time_format == "24h":
        return f"{hours:02d}:{mins:02d}"
    suffix = "AM" if hours < 12 else "PM"
    return f"{hours % 12 or 12}:{mins:02d} {suffix}"


def _days_text(days):
    if days is None:
        return "Every day"
    if days == [0, 1, 2, 3, 4]:
        return "Weekdays"
    if days == [5, 6]:
        return "Weekends"
    if len(days) >= 3 and days == list(range(days[0], days[-1] + 1)):
        return f"{WEEKDAY_NAMES[days[0]]}–{WEEKDAY_NAMES[days[-1]]}"
    return ", ".join(WEEKDAY_NAMES[d] for d in days)


def _window_text(playlist, time_format):
    start, end = time_to_minutes(playlist.start_time), time_to_minutes(playlist.end_time)
    if start is None or end is None:
        return f"{playlist.start_time} – {playlist.end_time}"
    if start == 0 and end == 1440:
        return "All day"
    return f"{_clock(start, time_format)} – {_clock(end, time_format)}"


def _refresh_text(refresh, time_format):
    refresh = refresh or {}
    if refresh.get("scheduled"):
        minutes = time_to_minutes(refresh["scheduled"])
        return f"New content daily at {_clock(minutes, time_format) if minutes is not None else refresh['scheduled']}"
    seconds = refresh.get("interval")
    if not seconds:
        return "New content each time it shows"
    for unit_seconds, singular, plural in ((86400, "day", "days"), (3600, "hour", "hours"), (60, "min", "min")):
        if seconds % unit_seconds == 0:
            count = seconds // unit_seconds
            return f"New content every {singular}" if count == 1 and unit_seconds >= 3600 \
                else f"New content every {count} {singular if count == 1 else plural}"
    return f"New content every {round(seconds / 60)} min"


def _relative_time(iso_value):
    try:
        return format_relative_time(iso_value)
    except (TypeError, ValueError):
        return None


def _duration_text(seconds):
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    return f"{hours} h {mins} min" if mins else f"{hours} h"


def _cycle_label(minutes):
    if minutes % 60 == 0:
        hours = minutes // 60
        return "1 hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} min"


def _quiet_segments(device_config):
    quiet = device_config.get_config("quiet_hours", default={}) or {}
    if not quiet.get("enabled"):
        return []
    start, end = time_to_minutes(quiet.get("start")), time_to_minutes(quiet.get("end"))
    if start is None or end is None or start == end:
        return []
    return [[start, end]] if start < end else [[start, 1440], [0, end]]


def _same_instance(info, instance):
    return (info.refresh_type == "Playlist" and info.plugin_id == instance.plugin_id
            and info.plugin_instance == instance.name)


def _save(device_config, wake=False):
    device_config.write_config()
    if wake:
        # Let the refresh loop re-check now; a scene switched off may be on screen.
        current_app.config['REFRESH_TASK'].signal_config_change()


def _find_slide(playlist_manager, data):
    playlist = playlist_manager.get_playlist(data.get("playlist"))
    if not playlist:
        raise LookupError("That scene no longer exists. Reload the page.")
    instance = playlist.find_plugin(data.get("plugin_id"), data.get("name"))
    if not instance:
        raise LookupError("That slide no longer exists. Reload the page.")
    return playlist, instance


def _default_refresh_target(device_config, now=None):
    """Return (playlist, instance) for the current frame slide, or active scene's current/first enabled slide."""
    playlist_manager = device_config.get_playlist_manager()
    refresh_info = device_config.get_refresh_info()
    if refresh_info.refresh_type == "Playlist":
        playlist = playlist_manager.get_playlist(refresh_info.playlist)
        instance = playlist.find_plugin(refresh_info.plugin_id, refresh_info.plugin_instance) if playlist else None
        if instance:
            return playlist, instance

    active = playlist_manager.determine_active_playlist(now or _now(device_config))
    if not active:
        return None, None
    if active.current_plugin_index is not None and 0 <= active.current_plugin_index < len(active.plugins):
        current = active.plugins[active.current_plugin_index]
        if current.enabled:
            return active, current
    enabled = active.enabled_plugins()
    return (active, enabled[0]) if enabled else (None, None)


def _find_slide_by_plugin(playlist_manager, plugin_id, active):
    """Find the first enabled slide matching plugin_id (active scene first), falling back to paused."""
    if not plugin_id:
        return None, None
    scenes = ([active] if active else []) + [p for p in playlist_manager.playlists if p is not active]
    for enabled_only in (True, False):
        for playlist in scenes:
            for instance in playlist.plugins:
                if instance.plugin_id == plugin_id and (instance.enabled or not enabled_only):
                    return playlist, instance
    return None, None


def _resolve_refresh_target(device_config, data, now=None):
    """Resolve an /api/refresh request payload into (playlist, instance)."""
    playlist_manager = device_config.get_playlist_manager()
    has_explicit = any(k in data for k in ("playlist", "playlist_name", "name", "plugin_instance"))
    playlist_name = data.get("playlist") if "playlist" in data else data.get("playlist_name")
    plugin_id = data.get("plugin_id")
    instance_name = data.get("name") if "name" in data else data.get("plugin_instance")

    if has_explicit:
        return _find_slide(playlist_manager, {
            "playlist": playlist_name,
            "plugin_id": plugin_id,
            "name": instance_name,
        })

    now = now or _now(device_config)
    if "plugin_id" in data:
        active = playlist_manager.determine_active_playlist(now)
        playlist, instance = _find_slide_by_plugin(playlist_manager, plugin_id, active)
        if not instance:
            raise LookupError(f"No slide uses '{plugin_id}'" if plugin_id else "Choose a slide to refresh")
        return playlist, instance

    playlist, instance = _default_refresh_target(device_config, now)
    if not instance:
        raise LookupError("No scheduled slide is available to refresh")
    return playlist, instance


# ----------------------------------------------------------------- page

@playlist_bp.route('/playlist')
@playlist_bp.route('/schedule')
def playlists():
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    refresh_info = device_config.get_refresh_info()
    plugins = {p["id"]: p for p in device_config.get_plugins()}
    time_format = device_config.get_config("time_format", default="12h")
    now = _now(device_config)
    active = playlist_manager.determine_active_playlist(now)

    timelines = {weekday: playlist_manager.timeline(weekday) for weekday in range(7)}
    shown = {name for blocks in timelines.values() for _, _, name in blocks if name}
    colors = {p.name: index % SCENE_COLORS for index, p in enumerate(playlist_manager.playlists)}
    try:
        errors = current_app.config['REFRESH_TASK'].slide_errors()
    except Exception:
        errors = {}

    scenes = []
    for playlist in playlist_manager.playlists:
        slides = []
        for instance in playlist.plugins:
            plugin = plugins.get(instance.plugin_id, {})
            slides.append({
                "plugin_id": instance.plugin_id,
                "name": instance.name,
                "plugin_name": plugin.get("display_name") or instance.plugin_id,
                "installed": bool(plugin),
                "enabled": instance.enabled,
                "refresh": instance.refresh,
                "refresh_text": _refresh_text(instance.refresh, time_format),
                "updated": _relative_time(instance.latest_refresh_time) if instance.latest_refresh_time else None,
                "has_image": bool(instance.latest_refresh_time),
                "on_screen": playlist.name == refresh_info.playlist and _same_instance(refresh_info, instance),
                "error": errors.get((instance.plugin_id, instance.name)),
            })
        if not playlist.enabled:
            note = "Switched off. It won't show until you switch it back on."
        elif not playlist.plugins:
            note = "No slides yet. Add one to start showing this scene."
        elif not playlist.enabled_plugins():
            note = "Every slide is paused, so this scene is skipped."
        elif playlist.name not in shown:
            note = "Never shows: a shorter scene covers all of its hours."
        else:
            note = None
        scenes.append({
            "name": playlist.name,
            "start_time": playlist.start_time,
            "end_time": playlist.end_time,
            "all_day": playlist.start_time == "00:00" and playlist.end_time == "24:00",
            "days": playlist.days,
            "enabled": playlist.enabled,
            "summary": f"{_days_text(playlist.days)} · {_window_text(playlist, time_format)}",
            "active": active is not None and active.name == playlist.name,
            "color": colors[playlist.name],
            "note": note,
            "slides": slides,
        })

    cycle_seconds = int(device_config.get_config("plugin_cycle_interval_seconds", default=3600) or 3600)
    cycle_minutes = max(1, round(cycle_seconds / 60))
    cycle_choices = sorted(set(CYCLE_CHOICES_MINUTES) | {cycle_minutes})

    try:
        health = current_app.config['REFRESH_TASK'].get_health()
    except Exception:
        health = None
    takeover = health.get("takeover") if isinstance(health, dict) else None

    quiet = in_quiet_hours(device_config, now)
    if takeover:
        status = f"Schedule paused by {takeover.get('label') or 'a plugin'}."
    elif quiet:
        quiet_end = time_to_minutes((device_config.get_config("quiet_hours", default={}) or {}).get("end"))
        status = f"Quiet hours until {_clock(quiet_end, time_format)}" if quiet_end is not None else "Quiet hours"
    elif active is None:
        status = "No scene is scheduled right now, so the screen stays as it is."
    else:
        status = None
        latest = refresh_info.get_refresh_datetime()
        if latest is not None:
            try:
                remaining = cycle_seconds - (now - latest).total_seconds()
            except TypeError:
                remaining = None
            if remaining is not None:
                status = "Next slide any moment" if remaining <= 60 else f"Next slide in about {_duration_text(remaining)}"

    if refresh_info.refresh_type == "Playlist" and refresh_info.plugin_instance:
        showing = f"{refresh_info.plugin_instance} · {refresh_info.playlist}"
    elif refresh_info.refresh_type == "Takeover" and refresh_info.plugin_id:
        showing = f"{plugins.get(refresh_info.plugin_id, {}).get('display_name') or refresh_info.plugin_id} (active takeover)"
    elif refresh_info.plugin_id:
        showing = f"{plugins.get(refresh_info.plugin_id, {}).get('display_name') or refresh_info.plugin_id} (shown by hand)"
    else:
        showing = "Nothing yet"

    image_path = getattr(device_config, "current_image_file", None)
    try:
        image_version = int(os.path.getmtime(image_path)) if image_path and os.path.isfile(image_path) else None
    except OSError:
        image_version = None

    timeline_view = {
        weekday: [{"start": start, "end": end, "scene": name,
                   "color": colors.get(name) if name else None,
                   "label": f"{name or 'Nothing scheduled'}: {_clock(start, time_format)} – {_clock(end, time_format)}"}
                  for start, end, name in blocks]
        for weekday, blocks in timelines.items()
    }

    return render_template(
        'playlist.html',
        scenes=scenes,
        plugins=sorted(
            (p for p in plugins.values() if p["id"] not in NOT_SLIDES),
            key=lambda p: p.get("display_name", p["id"]).lower(),
        ),
        timelines=timeline_view,
        quiet_segments=_quiet_segments(device_config),
        today=now.weekday(),
        now_minute=now.hour * 60 + now.minute,
        weekday_names=WEEKDAY_NAMES,
        time_format=time_format,
        showing=showing,
        status=status,
        active_scene=active.name if active else None,
        can_refresh=_default_refresh_target(device_config, now)[1] is not None,
        image_version=image_version,
        cycle_minutes=cycle_minutes,
        cycle_choices=[(m, _cycle_label(m)) for m in cycle_choices],
        # kept for templates and scripts written against the old page
        playlist_config=playlist_manager.to_dict(),
        refresh_info=refresh_info.to_dict(),
    )


# ----------------------------------------------------------------- scenes

@playlist_bp.route('/create_playlist', methods=['POST'])
def create_playlist():
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    data = _payload()
    name = _clean_name(data.get("playlist_name"))
    problem = _scene_name_error(name, playlist_manager)
    if problem:
        return _error(problem)
    try:
        start, end, days = _read_schedule(data)
    except ValueError as e:
        return _error(str(e))
    playlist_manager.add_playlist(name, start, end, days)
    _save(device_config, wake=True)
    return jsonify({"success": True, "message": f"Created the scene '{name}'."})


@playlist_bp.route('/update_playlist/<path:playlist_name>', methods=['PUT'])
def update_playlist(playlist_name):
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    data = _payload()
    playlist = playlist_manager.get_playlist(playlist_name)
    if not playlist:
        return _error(f"Scene '{playlist_name}' does not exist")
    new_name = _clean_name(data["new_name"]) if "new_name" in data else playlist_name
    problem = _scene_name_error(new_name, playlist_manager, current=playlist_name)
    if problem:
        return _error(problem)
    try:
        start, end, days = _read_schedule(data)
    except ValueError as e:
        return _error(str(e))
    playlist_manager.update_playlist(playlist_name, new_name, start, end, days)
    refresh_info = device_config.get_refresh_info()
    if refresh_info.playlist == playlist_name:
        refresh_info.playlist = new_name  # keep "on screen" pointing at it
    _save(device_config, wake=True)
    return jsonify({"success": True, "message": f"Saved '{new_name}'."})


@playlist_bp.route('/delete_playlist/<path:playlist_name>', methods=['DELETE'])
def delete_playlist(playlist_name):
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    playlist = playlist_manager.get_playlist(playlist_name)
    if not playlist:
        return _error(f"Scene '{playlist_name}' does not exist")

    from blueprints.plugin import _delete_plugin_instance_images
    playlist_manager.delete_playlist(playlist_name)
    for plugin_instance in playlist.plugins:
        _delete_plugin_instance_images(device_config, plugin_instance)
    _save(device_config, wake=True)
    return jsonify({"success": True, "message": f"Deleted the scene '{playlist_name}'."})


@playlist_bp.route('/playlist/toggle', methods=['POST'])
def toggle_playlist():
    device_config = current_app.config['DEVICE_CONFIG']
    data = _payload()
    playlist = device_config.get_playlist_manager().get_playlist(data.get("playlist"))
    if not playlist:
        return _error("That scene no longer exists. Reload the page.")
    playlist.enabled = _truthy(data.get("enabled"))
    _save(device_config, wake=True)
    state = "on" if playlist.enabled else "off"
    return jsonify({"success": True, "message": f"Switched '{playlist.name}' {state}."})


@playlist_bp.route('/playlist/reorder', methods=['POST'])
def reorder_playlist():
    device_config = current_app.config['DEVICE_CONFIG']
    data = _payload()
    playlist = device_config.get_playlist_manager().get_playlist(data.get("playlist"))
    if not playlist:
        return _error("That scene no longer exists. Reload the page.")
    order = data.get("order")
    if not isinstance(order, list):
        return _error("Missing slide order")
    keys = [(item.get("plugin_id"), item.get("name")) for item in order if isinstance(item, dict)]
    if not playlist.reorder(keys):
        return _error("The slides changed since the page loaded. Reload the page.", 409)
    _save(device_config)
    return jsonify({"success": True, "message": "Order saved."})


# ----------------------------------------------------------------- slides

@playlist_bp.route('/playlist/slide/toggle', methods=['POST'])
def toggle_slide():
    device_config = current_app.config['DEVICE_CONFIG']
    data = _payload()
    try:
        _, instance = _find_slide(device_config.get_playlist_manager(), data)
    except LookupError as e:
        return _error(str(e))
    instance.enabled = _truthy(data.get("enabled"))
    _save(device_config, wake=True)
    state = "back on" if instance.enabled else "paused"
    return jsonify({"success": True, "message": f"'{instance.name}' is {state}."})


@playlist_bp.route('/playlist/slide/rename', methods=['POST'])
def rename_slide():
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    data = _payload()
    try:
        _, instance = _find_slide(playlist_manager, data)
    except LookupError as e:
        return _error(str(e))
    new_name = _clean_name(data.get("new_name"))
    problem = _slide_name_error(new_name)
    if problem:
        return _error(problem)
    if new_name == instance.name:
        return jsonify({"success": True, "message": "Name unchanged."})
    if playlist_manager.find_plugin(instance.plugin_id, new_name):
        return _error(f"Another slide of this kind is already called '{new_name}'")

    old_name = instance.name
    old_path = os.path.join(device_config.plugin_image_dir, instance.get_image_path())
    instance.name = new_name
    new_path = os.path.join(device_config.plugin_image_dir, instance.get_image_path())
    if os.path.isfile(old_path):
        try:
            os.replace(old_path, new_path)  # keep the cached picture
        except OSError:
            instance.latest_refresh_time = None
    refresh_info = device_config.get_refresh_info()
    if refresh_info.refresh_type == "Playlist" and refresh_info.plugin_id == instance.plugin_id \
            and refresh_info.plugin_instance == old_name:
        refresh_info.plugin_instance = new_name
    _save(device_config)
    return jsonify({"success": True, "message": f"Renamed to '{new_name}'."})


@playlist_bp.route('/playlist/slide/move', methods=['POST'])
def move_slide():
    """Move a slide to another scene, or copy it there with copy=true."""
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()
    data = _payload()
    try:
        playlist, instance = _find_slide(playlist_manager, data)
    except LookupError as e:
        return _error(str(e))
    target = playlist_manager.get_playlist(data.get("target"))
    if not target:
        return _error("That scene no longer exists. Reload the page." if data.get("target") else "Choose a scene")

    if _truthy(data.get("copy")):
        new_name = playlist_manager.unique_instance_name(instance.plugin_id, instance.name)
        target.add_plugin({
            "plugin_id": instance.plugin_id,
            "name": new_name,
            "plugin_settings": copy.deepcopy(instance.settings),
            "refresh": copy.deepcopy(instance.refresh),
        })
        _save(device_config, wake=True)
        return jsonify({"success": True, "message": f"Copied to '{target.name}' as '{new_name}'."})

    if target is playlist:
        return _error(f"'{instance.name}' is already in '{target.name}'")
    playlist.remove_plugin_at(playlist.index_of(instance.plugin_id, instance.name))
    target.plugins.append(instance)
    refresh_info = device_config.get_refresh_info()
    if refresh_info.playlist == playlist.name and _same_instance(refresh_info, instance):
        refresh_info.playlist = target.name
    _save(device_config, wake=True)
    return jsonify({"success": True, "message": f"Moved '{instance.name}' to '{target.name}'."})


@playlist_bp.route('/playlist/next', methods=['POST'])
def show_next_slide():
    """Skip to the next slide of the scene that is on now."""
    device_config = current_app.config['DEVICE_CONFIG']
    refresh_task = current_app.config['REFRESH_TASK']
    playlist_manager = device_config.get_playlist_manager()
    playlist = playlist_manager.determine_active_playlist(_now(device_config))
    if not playlist:
        return _error("No scene is scheduled right now")
    instance = playlist.get_next_plugin()
    if instance is None:
        return _error(f"Every slide in '{playlist.name}' is paused")
    try:
        refresh_task.manual_update(PlaylistRefresh(playlist, instance))
    except Exception as e:
        return _error(f"Couldn't show '{instance.name}': {e}", 500)
    return jsonify({"success": True, "message": f"Showing '{instance.name}'."})


@playlist_bp.route('/api/refresh', methods=['POST'])
def refresh_slide():
    """Force-refresh a scheduled slide on the frame, or update its cached data in the background."""
    device_config = current_app.config['DEVICE_CONFIG']
    refresh_task = current_app.config['REFRESH_TASK']
    raw = request.get_json(silent=True)
    if raw is None:
        data = {}
    elif isinstance(raw, dict):
        data = raw
    else:
        return _error("Expected a JSON object")

    raw_display = data.get("display")
    if raw_display is None:
        display = True
    elif isinstance(raw_display, bool):
        display = raw_display
    elif raw_display in ("true", "on", "1", 1, "yes"):
        display = True
    elif raw_display in ("false", "off", "0", 0, "no"):
        display = False
    else:
        return _error("'display' must be true or false")

    try:
        playlist, instance = _resolve_refresh_target(device_config, data)
    except LookupError as e:
        return _error(str(e))

    action = PlaylistRefresh(playlist, instance, force=True, display=display)
    try:
        refresh_task.manual_update(action)
    except Exception as e:
        return _error(f"Couldn't refresh '{instance.name}': {redact_secrets(e)}", 500)

    message = f"Refreshed '{instance.name}'." if display else f"Updated cached data for '{instance.name}'."
    return jsonify({
        "success": True,
        "message": message,
        "playlist": action.playlist.name,
        "plugin_id": action.plugin_instance.plugin_id,
        "plugin_instance": action.plugin_instance.name,
        "display": display,
    })


@playlist_bp.route('/playlist/cycle', methods=['POST'])
def set_cycle_interval():
    device_config = current_app.config['DEVICE_CONFIG']
    try:
        minutes = int(_payload().get("minutes"))
    except (TypeError, ValueError):
        return _error("Choose how often the slides change")
    if not 1 <= minutes <= 1440:
        return _error("Choose between 1 minute and 24 hours")
    device_config.update_value("plugin_cycle_interval_seconds", minutes * 60)
    _save(device_config, wake=True)
    return jsonify({"success": True, "message": f"Slides now change every {_cycle_label(minutes)}."})


@playlist_bp.route('/add_plugin', methods=['POST'])
def add_plugin():
    device_config = current_app.config['DEVICE_CONFIG']
    playlist_manager = device_config.get_playlist_manager()

    try:
        plugin_settings = parse_form(request.form)
        refresh_settings = json.loads(plugin_settings.pop("refresh_settings"))
        plugin_id = plugin_settings.pop("plugin_id")
        if not device_config.get_plugin(plugin_id) or plugin_id in NOT_SLIDES:
            return _error("That plugin isn't installed")

        scene = _clean_name(refresh_settings.get('playlist'))
        instance_name = _clean_name(refresh_settings.get('instance_name'))
        if not scene:
            return _error("Choose a scene")
        problem = _slide_name_error(instance_name)
        if problem:
            return _error(problem)
        if playlist_manager.find_plugin(plugin_id, instance_name):
            suggestion = playlist_manager.unique_instance_name(plugin_id, instance_name)
            return _error(f"A slide called '{instance_name}' already exists. Try '{suggestion}'.")

        refresh_type = refresh_settings.get('refreshType')
        if refresh_type == "interval":
            unit, interval = refresh_settings.get('unit'), refresh_settings.get("interval")
            if unit not in ["minute", "hour", "day"]:
                return _error("Choose minutes, hours or days")
            try:
                interval = int(interval)
            except (TypeError, ValueError):
                return _error("Enter how often to get new content")
            if interval < 1:
                return _error("Enter how often to get new content")
            refresh_config = {"interval": calculate_seconds(interval, unit)}
        elif refresh_type == "scheduled":
            refresh_time = refresh_settings.get('refreshTime')
            if time_to_minutes(refresh_time) is None:
                return _error("Choose a time for new content")
            refresh_config = {"scheduled": refresh_time}
        else:
            return _error("Choose when to get new content")

        if not playlist_manager.get_playlist(scene):
            problem = _scene_name_error(scene, playlist_manager)
            if problem:
                return _error(problem)
            playlist_manager.add_playlist(scene)  # e.g. every scene was deleted: start an all-day one

        plugin_settings.update(handle_request_files(request.files))
        playlist_manager.add_plugin_to_playlist(scene, {
            "plugin_id": plugin_id,
            "refresh": refresh_config,
            "plugin_settings": plugin_settings,
            "name": instance_name,
        })
        _save(device_config, wake=True)
    except Exception as e:
        logger.exception("Could not add slide")
        return _error(f"An error occurred: {str(e)}", 500)
    return jsonify({"success": True, "message": f"Added '{instance_name}' to '{scene}'.",
                    "schedule_url": url_for('playlist.playlists')})


@playlist_bp.app_template_filter('format_relative_time')
def format_relative_time(iso_date_string):
    # Parse the input ISO date string
    dt = datetime.fromisoformat(iso_date_string)

    # Get the timezone from the parsed datetime
    if dt.tzinfo is None:
        raise ValueError("Input datetime doesn't have a timezone.")

    # Get the current time in the same timezone as the input datetime
    now = datetime.now(dt.tzinfo)
    delta = now - dt

    # Compute time difference
    diff_seconds = delta.total_seconds()
    diff_minutes = diff_seconds / 60

    # Define formatting
    time_format = "%I:%M %p"  # Example: 04:30 PM
    month_day_format = "%b %d at " + time_format  # Example: Feb 12 at 04:30 PM

    # Determine relative time string
    if diff_seconds < 120:
        return "just now"
    elif diff_minutes < 60:
        return f"{int(diff_minutes)} minutes ago"
    elif dt.date() == now.date():
        return "today at " + dt.strftime(time_format).lstrip("0")
    elif dt.date() == (now.date() - timedelta(days=1)):
        return "yesterday at " + dt.strftime(time_format).lstrip("0")
    else:
        return dt.strftime(month_day_format).replace(" 0", " ")  # Removes leading zero in day

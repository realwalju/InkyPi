"""A short household note, set from the web UI or a phone shortcut and shown on Today."""

import math
import time

MAX_NOTE_CHARS = 140
CONFIG_KEY = "household_note"


def get_note(device_config, now=None):
    """Return {"text", "set_at", "expires_at"} for the current note, or None if unset or expired."""
    note = device_config.get_config(CONFIG_KEY, default=None)
    if not isinstance(note, dict) or not str(note.get("text") or "").strip():
        return None
    expires_at = note.get("expires_at")
    now = time.time() if now is None else now
    if expires_at:
        try:
            expires_at = float(expires_at)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(expires_at) or now >= expires_at:
            return None
    return note


def set_note(device_config, text, hours=0, now=None):
    now = time.time() if now is None else now
    if not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours < 0:
        hours = 0
    note = {
        "text": str(text).strip()[:MAX_NOTE_CHARS],
        "set_at": now,
        "expires_at": now + hours * 3600 if hours else None,
    }
    device_config.update_value(CONFIG_KEY, note, write=True)
    return note


def clear_note(device_config):
    device_config.update_value(CONFIG_KEY, None, write=True)


def invalidate_note_views(device_config):
    """Make every Today instance render afresh, so no cached image keeps an old note."""
    for playlist in device_config.get_playlist_manager().playlists:
        for instance in playlist.plugins:
            if instance.plugin_id == "today":
                instance.latest_refresh_time = None


def seconds_until_expiry(device_config, now=None):
    """Seconds until the current note expires, or None if there is none or it never expires."""
    now = time.time() if now is None else now
    note = get_note(device_config, now)
    if not note or not note.get("expires_at"):
        return None
    return max(0.0, float(note["expires_at"]) - now)


def expire_if_due(device_config, now=None):
    """Remove a note whose time is up. Returns True when one was removed."""
    note = device_config.get_config(CONFIG_KEY, default=None)
    if not isinstance(note, dict) or not str(note.get("text") or "").strip():
        return False
    if get_note(device_config, now) is not None:
        return False
    invalidate_note_views(device_config)
    clear_note(device_config)
    return True

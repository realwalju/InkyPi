import os
import json
import logging
from datetime import datetime, timedelta, time as dt_time

import pytz

logger = logging.getLogger(__name__)

class RefreshInfo:
    """Keeps track of refresh metadata.

    Attributes:
        refresh_time (str): ISO-formatted time string of the refresh.
        image_hash (int): SHA-256 hash of the image.
        refresh_type (str): Refresh type ['Manual Update', 'Playlist'].
        plugin_id (str): Plugin id of the refresh.
        playlist (str): Playlist name if refresh_type is 'Playlist'.
        plugin_instance (str): Plugin instance name if refresh_type is 'Playlist'.
    """

    def __init__(self, refresh_type, plugin_id, refresh_time, image_hash, playlist=None, plugin_instance=None,
                 screen_marked_stale=False):
        """Initialize RefreshInfo instance."""
        self.refresh_time = refresh_time
        self.image_hash = image_hash
        self.refresh_type = refresh_type
        self.plugin_id = plugin_id
        self.playlist = playlist
        self.plugin_instance = plugin_instance
        # True once the panel shows the "not updated since" badge over this image,
        # so the next good refresh repaints even if it renders the same image.
        self.screen_marked_stale = bool(screen_marked_stale)

    def get_refresh_datetime(self):
        """Returns the refresh time as a datetime object or None if not set."""
        latest_refresh = None
        if self.refresh_time:
            latest_refresh = datetime.fromisoformat(self.refresh_time)
        return latest_refresh

    def to_dict(self):
        refresh_dict = {
            "refresh_time": self.refresh_time,
            "image_hash": self.image_hash,
            "refresh_type": self.refresh_type,
            "plugin_id": self.plugin_id,
        }
        if self.playlist:
            refresh_dict["playlist"] = self.playlist
        if self.plugin_instance:
            refresh_dict["plugin_instance"] = self.plugin_instance
        if self.screen_marked_stale:
            refresh_dict["screen_marked_stale"] = True
        return refresh_dict

    @classmethod
    def from_dict(cls, data):
        return cls(
            refresh_time=data.get("refresh_time"),
            image_hash=data.get("image_hash"),
            refresh_type=data.get("refresh_type"),
            plugin_id=data.get("plugin_id"),
            playlist=data.get("playlist"),
            plugin_instance=data.get("plugin_instance"),
            screen_marked_stale=data.get("screen_marked_stale") is True,
        )

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# A Monday, used to evaluate a weekly schedule for the timeline without DST surprises.
_REFERENCE_MONDAY = datetime(2024, 1, 1)


def normalize_days(days):
    """Sorted unique weekdays (0 = Monday), or None for every day."""
    if days is None:
        return None
    try:
        cleaned = sorted({int(d) for d in days if 0 <= int(d) <= 6})
    except (TypeError, ValueError):
        return None
    return None if len(cleaned) in (0, 7) else cleaned


def time_to_minutes(value):
    """'HH:MM' (or '24:00') as minutes after midnight, or None if malformed."""
    try:
        hours, minutes = (int(part) for part in str(value).split(":"))
    except (TypeError, ValueError):
        return None
    if (hours, minutes) == (24, 0):
        return 1440
    if 0 <= hours < 24 and 0 <= minutes < 60:
        return hours * 60 + minutes
    return None


def _at_wall_time(current_datetime, day, hours, minutes):
    """The instant `day` HH:MM happens in current_datetime's time zone."""
    naive = datetime.combine(day, dt_time(hours, minutes))
    tz = current_datetime.tzinfo
    if tz is None:
        return naive
    if hasattr(tz, "localize"):  # pytz
        zone = pytz.timezone(tz.zone) if getattr(tz, "zone", None) else tz
        return zone.normalize(zone.localize(naive))
    return naive.replace(tzinfo=tz)


def seconds_until_next_time(current_datetime, hhmm_times):
    """Seconds from current_datetime to the soonest upcoming HH:MM in hhmm_times (24:00 = midnight).

    Measured between real instants, so a daylight-saving change between now and
    the target does not shift the wake-up by an hour.
    """
    best = None
    for value in hhmm_times:
        try:
            hours, minutes = (int(part) for part in str(value).split(":"))
        except (TypeError, ValueError):
            continue
        if (hours, minutes) == (24, 0):
            hours = 0
        if not (0 <= hours < 24 and 0 <= minutes < 60):
            continue
        if (hours, minutes) == (current_datetime.hour, current_datetime.minute):
            continue  # the current minute is not "next"
        for offset in (0, 1, 2):
            day = current_datetime.date() + timedelta(days=offset)
            target = _at_wall_time(current_datetime, day, hours, minutes)
            if current_datetime.tzinfo is not None:
                seconds = (target.astimezone(pytz.utc) - current_datetime.astimezone(pytz.utc)).total_seconds()
            else:
                seconds = (target - current_datetime).total_seconds()
            if seconds > 0:
                if best is None or seconds < best:
                    best = seconds
                break
    return best


class PlaylistManager:
    """A class managing multiple time-based playlists.

    Attributes:
        playlists (list): A list of Playlist instances managed by the manager.
        active_playlist (str): Name of the currently active playlist.
    """
    DEFAULT_PLAYLIST_START = "00:00"
    DEFAULT_PLAYLIST_END = "24:00"

    def __init__(self, playlists=[], active_playlist=None):
        """Initialize PlaylistManager with a list of playlists."""
        self.playlists = playlists
        self.active_playlist = active_playlist

    def get_playlist_names(self):
        """Returns a list of all playlist names."""
        return [p.name for p in self.playlists]

    def add_default_playlist(self):
        """Add a default playlist to the manager, called when no playlists exist."""
        return self.playlists.append(
            Playlist("Default", PlaylistManager.DEFAULT_PLAYLIST_START, PlaylistManager.DEFAULT_PLAYLIST_END, []))

    def find_plugin(self, plugin_id, instance):
        """Searches playlists to find a plugin with the given ID and instance."""
        for playlist in self.playlists:
            plugin = playlist.find_plugin(plugin_id, instance)
            if plugin:
                return plugin
        return None

    def determine_active_playlist(self, current_datetime):
        """The scene showing at current_datetime: switched on, scheduled now, with at least one
        slide that isn't paused. When several qualify, the one with the shortest window wins."""
        active_playlists = [p for p in self.playlists
                            if p.is_active_at(current_datetime) and p.enabled_plugins()]
        if not active_playlists:
            return None

        # Sort playlists by priority
        active_playlists.sort(key=lambda p: p.get_priority())
        playlist = active_playlists[0]

        return playlist

    def get_playlist(self, playlist_name):
        """Returns the playlist with the specified name."""
        return next((p for p in self.playlists if p.name == playlist_name), None)

    def playlist_of(self, plugin_id, name):
        """The playlist holding the given instance, or None."""
        return next((p for p in self.playlists if p.find_plugin(plugin_id, name)), None)

    def unique_instance_name(self, plugin_id, base):
        """A free instance name based on `base` ("Weather", "Weather 2", ...).

        Names are part of the cached image's file name, so only letters, digits and
        spaces are kept, and they must be unique for the plugin across all playlists.
        """
        cleaned = " ".join("".join(c for c in str(base or "") if c.isalnum() or c.isspace()).split())
        cleaned = cleaned[:40].strip() or "Slide"
        if not self.find_plugin(plugin_id, cleaned):
            return cleaned
        stem = cleaned
        parts = cleaned.rsplit(" ", 1)
        if len(parts) == 2 and parts[1].isdigit():
            stem = parts[0]
        number = 2
        while self.find_plugin(plugin_id, f"{stem} {number}"):
            number += 1
        return f"{stem} {number}"

    def timeline(self, weekday):
        """Which scene shows when on a weekday (0 = Monday), as [start_minute, end_minute, name or None]."""
        points = {0, 1440}
        for playlist in self.playlists:
            for value in (playlist.start_time, playlist.end_time):
                minutes = time_to_minutes(value)
                if minutes is not None:
                    points.add(minutes)
        day = _REFERENCE_MONDAY + timedelta(days=weekday)
        blocks = []
        ordered = sorted(points)
        for start, end in zip(ordered, ordered[1:]):
            winner = self.determine_active_playlist(day + timedelta(minutes=start))
            name = winner.name if winner else None
            if blocks and blocks[-1][2] == name:
                blocks[-1][1] = end
            else:
                blocks.append([start, end, name])
        return blocks

    def add_plugin_to_playlist(self, playlist_name, plugin_data):
        """Adds a plugin to a playlist by the specified name. Returns true if successfully added,
        False if playlist doesn't exist"""
        playlist = self.get_playlist(playlist_name)
        if playlist:
            if playlist.add_plugin(plugin_data):
                return True
        else:
            logger.warning(f"Playlist '{playlist_name}' not found.")
        return False

    def add_playlist(self, name, start_time=None, end_time=None, days=None):
        """Creates and adds a new playlist with the given start and end times."""
        if not start_time:
            start_time = PlaylistManager.DEFAULT_PLAYLIST_START
        if not end_time:
            end_time = PlaylistManager.DEFAULT_PLAYLIST_END
        self.playlists.append(Playlist(name, start_time, end_time, days=days))
        return True

    def update_playlist(self, old_name, new_name, start_time, end_time, days=None):
        """Updates an existing playlist's name, times and weekdays."""
        playlist = self.get_playlist(old_name)
        if playlist:
            playlist.name = new_name
            playlist.start_time = start_time
            playlist.end_time = end_time
            playlist.days = normalize_days(days)
            return True
        logger.warning(f"Playlist '{old_name}' not found.")
        return False

    def delete_playlist(self, name):
        """Deletes the playlist with the specified name."""
        self.playlists = [p for p in self.playlists if p.name != name]

    def to_dict(self):
        return {
            "playlists": [p.to_dict() for p in self.playlists],
            "active_playlist": self.active_playlist
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            playlists=[Playlist.from_dict(p) for p in data.get("playlists", [])],
            active_playlist=data.get("active_playlist")
        )

    def seconds_until_next_boundary(self, current_datetime, extra_times=()):
        """Seconds until the next playlist start/end time (or extra HH:MM time), or None."""
        times = set(extra_times)
        for playlist in self.playlists:
            times.update((playlist.start_time, playlist.end_time))
        return seconds_until_next_time(current_datetime, times)

    @staticmethod
    def should_refresh(latest_refresh, interval_seconds, current_time):
        """Determines whether a refresh should occur on the interval and latest refresh time."""
        if not latest_refresh:
            return True  # No previous refresh, so it's time to refresh

        try:
            elapsed = current_time - latest_refresh
        except TypeError:
            return True  # naive/aware mismatch from an old config; refresh rather than stall
        # A negative gap means the clock was corrected backwards (a Pi without an RTC
        # booting before NTP sync). Refresh instead of waiting for the old time to return.
        if elapsed < timedelta(0):
            return True
        return elapsed >= timedelta(seconds=interval_seconds)

class Playlist:
    """Represents a playlist with a time interval.

    Attributes:
        name (str): Name of the playlist.
        start_time (str): Playlist start time in 'HH:MM'.
        end_time (str): Playlist end time in 'HH:MM'.
        plugins (list): A list of PluginInstance objects within the playlist.
        current_plugin_index (int): Index of the currently active plugin in the playlist.
    """

    def __init__(self, name, start_time, end_time, plugins=None, current_plugin_index=None, days=None, enabled=True):
        self.name = name
        self.start_time = start_time
        self.end_time = end_time
        self.plugins = [PluginInstance.from_dict(p) for p in (plugins or [])]
        self.current_plugin_index = current_plugin_index
        self.days = normalize_days(days)  # weekdays (0 = Monday) it runs on; None = every day
        self.enabled = enabled is not False

    def is_active(self, current_time):
        """Check if the playlist is active at the given time."""
        if self.start_time <= self.end_time:
            # Non-wrapping window (EG: 09:00-15:00)
            return self.start_time <= current_time < self.end_time
        else:
            # Wrapping window across midnight (EG: 21:00-03:00)
            return current_time >= self.start_time or current_time < self.end_time

    def is_active_at(self, current_datetime):
        """True if this scene is switched on, runs on this weekday, and covers this time."""
        if not self.enabled:
            return False
        current_time = current_datetime.strftime("%H:%M")
        if not self.is_active(current_time):
            return False
        weekday = current_datetime.weekday()
        if self.start_time > self.end_time and current_time < self.end_time:
            # After midnight in a window that started the evening before (Fri 21:00-03:00
            # still runs at 01:00 on Saturday).
            weekday = (weekday - 1) % 7
        return self.days is None or weekday in self.days

    def enabled_plugins(self):
        return [p for p in self.plugins if p.enabled]

    def index_of(self, plugin_id, name):
        return next((i for i, p in enumerate(self.plugins) if p.plugin_id == plugin_id and p.name == name), None)

    def remove_plugin_at(self, index):
        """Remove the instance at index, keeping the rotation on the instance that comes next."""
        # current_plugin_index points at the instance shown last; the next one shown is index + 1.
        removed = self.plugins.pop(index)
        current = self.current_plugin_index
        if current is None:
            return removed
        if not self.plugins:
            self.current_plugin_index = None
        elif index < current:
            self.current_plugin_index = current - 1  # same instance, one place earlier
        elif index == current:
            # The last-shown instance went; carry on with the one that followed it.
            self.current_plugin_index = index - 1 if index > 0 else None
        return removed

    def reorder(self, keys):
        """Put instances in the order given as (plugin_id, name) pairs. Returns False if keys don't match."""
        lookup = {(p.plugin_id, p.name): p for p in self.plugins}
        keys = [tuple(k) for k in keys]
        if len(keys) != len(lookup) or set(keys) != set(lookup):
            return False
        current = None
        if self.current_plugin_index is not None and self.plugins:
            current = self.plugins[self.current_plugin_index % len(self.plugins)]
        self.plugins = [lookup[k] for k in keys]
        if current is not None:
            self.current_plugin_index = self.plugins.index(current)
        return True

    def add_plugin(self, plugin_data):
        """Add a new plugin instance to the playlist."""
        if self.find_plugin(plugin_data["plugin_id"], plugin_data["name"]):
            logger.warning(f"Plugin '{plugin_data['plugin_id']}' with instance '{plugin_data['name']}' already exists.")
            return False
        self.plugins.append(PluginInstance.from_dict(plugin_data))
        return True

    def update_plugin(self, plugin_id, instance_name, updated_data):
        """Updates an existing plugin instance in the playlist."""
        plugin = self.find_plugin(plugin_id, instance_name)
        if plugin:
            plugin.update(updated_data)
            return True
        logger.warning(f"Plugin '{plugin_id}' with name '{instance_name}' not found.")
        return False

    def delete_plugin(self, plugin_id, name):
        """Remove a specific plugin instance from the playlist."""
        index = self.index_of(plugin_id, name)
        if index is None:
            logger.warning(f"Plugin '{plugin_id}' with instance '{name}' not found.")
            return False
        self.remove_plugin_at(index)
        return True

    def find_plugin(self, plugin_id, name):
        """Find a plugin instance by its plugin_id and name."""
        return next((p for p in self.plugins if p.plugin_id == plugin_id and p.name == name), None)

    def get_next_plugin(self):
        """Returns the next switched-on instance and updates current_plugin_index, or None if all are paused."""
        count = len(self.plugins)
        start = -1 if self.current_plugin_index is None else self.current_plugin_index
        for step in range(1, count + 1):
            index = (start + step) % count
            if self.plugins[index].enabled:
                self.current_plugin_index = index
                return self.plugins[index]
        return None

    def get_priority(self):
        """Determine priority of a playlist, based on the time range"""
        return self.get_time_range_minutes()

    def get_time_range_minutes(self):
        """Calculate the time difference in minutes between start_time and end_time."""
        start = datetime.strptime(self.start_time, "%H:%M")
        # Handle '24:00' by converting it to '00:00' of the next day
        if self.end_time != "24:00":
            end = datetime.strptime(self.end_time, "%H:%M")
        else:
            end = datetime.strptime("00:00", "%H:%M")
            end += timedelta(days=1)

        # If the window wraps past midnight (EG: 21:00 -> 03:00), treat end as next day
        if end < start:
            end += timedelta(days=1)
            
        return int((end - start).total_seconds() // 60)

    def to_dict(self):
        return {
            "name": self.name,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "plugins": [p.to_dict() for p in self.plugins],
            "current_plugin_index": self.current_plugin_index,
            "days": self.days,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            name=data["name"],
            start_time=data["start_time"],
            end_time=data["end_time"],
            plugins=data["plugins"],
            current_plugin_index=data.get("current_plugin_index", None),
            days=data.get("days"),
            enabled=data.get("enabled", True),
        )

class PluginInstance:
    """Represents an individual plugin instance within a playlist.

    Attributes:
        plugin_id (str): Plugin id for this instance.
        name (str): Name of the plugin instance.
        settings (dict): Settings associated with the plugin.
        refresh (dict): Refresh settings, such as interval and scheduled time.
        latest_refresh (str): ISO-formatted string representing the last refresh time.
    """

    def __init__(self, plugin_id, name, settings, refresh, latest_refresh_time=None, enabled=True):
        self.plugin_id = plugin_id
        self.name = name
        self.settings = settings
        self.refresh = refresh
        self.latest_refresh_time = latest_refresh_time
        self.enabled = enabled is not False  # False = paused: kept but skipped in the rotation

    def update(self, updated_data):
        """Update attributes of the class with the dictionary values."""
        for key, value in updated_data.items():
            setattr(self, key, value)

    def should_refresh(self, current_time):
        """Checks whether the plugin should be refreshed based on its refresh settings and the current time."""
        try:
            latest_refresh_dt = self.get_latest_refresh_dt()
        except (TypeError, ValueError):
            logger.error(f"Invalid last refresh time for '{self.name}'; refreshing")
            return True
        if not latest_refresh_dt:
            return True
        # Older config files may hold naive timestamps; treat them as device-local time.
        if latest_refresh_dt.tzinfo is None and current_time.tzinfo is not None:
            latest_refresh_dt = latest_refresh_dt.replace(tzinfo=current_time.tzinfo)
        elif latest_refresh_dt.tzinfo is not None and current_time.tzinfo is None:
            latest_refresh_dt = latest_refresh_dt.replace(tzinfo=None)
        if current_time.tzinfo is not None:
            latest_refresh_dt = latest_refresh_dt.astimezone(current_time.tzinfo)
        if latest_refresh_dt > current_time:
            # The clock moved backwards (e.g. NTP corrected a Pi without a real-time
            # clock). Don't keep serving a cached image until the old time comes round.
            return True

        # Check for interval-based refresh
        if "interval" in self.refresh:
            interval = self.refresh.get("interval")
            if interval and (current_time - latest_refresh_dt) >= timedelta(seconds=interval):
                return True

        # Check for scheduled refresh (HH:MM format): once per day, at or after the scheduled time.
        if "scheduled" in self.refresh:
            scheduled_time_str = self.refresh.get("scheduled")
            try:
                scheduled_time = datetime.strptime(scheduled_time_str, "%H:%M").time()
            except (TypeError, ValueError):
                logger.error(f"Invalid scheduled refresh time '{scheduled_time_str}' for '{self.name}'")
                return False
            latest_refresh_date = latest_refresh_dt.date()
            current_date = current_time.date()

            # Determine if a refresh is needed based on scheduled time and last refresh
            if (latest_refresh_date < current_date and current_time.time() >= scheduled_time) or \
            (latest_refresh_date == current_date and latest_refresh_dt.time() < scheduled_time <= current_time.time()):
                return True

        return False

    def get_image_path(self):
        """Formats the image path for this plugin instance."""
        return f"{self.plugin_id}_{self.name.replace(' ', '_')}.png"

    def get_latest_refresh_dt(self):
        """Returns the latest refresh time as a datetime object, or None if not set."""
        latest_refresh = None
        if self.latest_refresh_time:
            latest_refresh = datetime.fromisoformat(self.latest_refresh_time)
        return latest_refresh
    
    def to_dict(self):
        return {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "plugin_settings": self.settings,
            "refresh": self.refresh,
            "latest_refresh_time": self.latest_refresh_time,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            plugin_id=data["plugin_id"],
            name=data["name"],
            settings=data["plugin_settings"],
            refresh=data["refresh"],
            latest_refresh_time=data.get("latest_refresh_time"),
            enabled=data.get("enabled", True),
        )
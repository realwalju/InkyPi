import threading
import time
import os
import logging
import psutil
import pytz
from datetime import datetime, timezone
from plugins.plugin_registry import get_plugin_instance
from utils.image_utils import compute_image_hash
from utils.stale_badge import add_stale_badge
from utils.redact import redact_secrets
from utils.thread_timeout import CallTimeout as RenderTimeout, call_with_timeout
from utils import household_note
from model import RefreshInfo, PlaylistManager
from PIL import Image

logger = logging.getLogger(__name__)

# A plugin render that takes longer than this is abandoned so one stuck network
# call or browser screenshot cannot freeze the display for good.
DEFAULT_RENDER_TIMEOUT_SECONDS = 180
# How long a web request waits for its manual refresh before giving up.
MANUAL_UPDATE_TIMEOUT_SECONDS = DEFAULT_RENDER_TIMEOUT_SECONDS + 60
# After a failed refresh, retry sooner than the full cycle interval.
RETRY_BACKOFF_SECONDS = (60, 120, 300, 600, 900)
# If the loop has been busy longer than this, it is considered hung.
HUNG_AFTER_SECONDS = 15 * 60
# Mark the screen as out of date when it has not been updated for this many
# cycle intervals (at least STALE_MIN_SECONDS).
STALE_AFTER_CYCLES = 3
STALE_MIN_SECONDS = 2 * 60 * 60


# Too many abandoned renders still running means the process is in a bad state
# (leaked browsers, a wedged driver); report unhealthy so systemd restarts it.
MAX_ABANDONED_RENDERS = 3

# A takeover its owner stops renewing for this long ends by itself, so a crashed or
# wedged plugin service cannot pause the schedule until the next restart.
TAKEOVER_LEASE_SECONDS = 15 * 60


class SlideRemoved(Exception):
    """The slide being drawn was deleted from the schedule before it finished."""


class RefreshSkipped(Exception):
    """A takeover began or ended while this refresh rendered, so it no longer applies.

    Never counted as a failure.
    """


class RequestReplaced(RuntimeError):
    """A newer manual update replaced this one before it started."""


def in_quiet_hours(device_config, current_dt):
    """True between quiet_hours_start and quiet_hours_end (HH:MM, may wrap past midnight)."""
    quiet = device_config.get_config("quiet_hours", default={}) or {}
    if not quiet.get("enabled"):
        return False
    start, end = quiet.get("start"), quiet.get("end")
    if not start or not end or start == end:
        return False
    now = current_dt.strftime("%H:%M")
    if start < end:
        return start <= now < end
    return now >= start or now < end


class _Request:
    """A manual refresh waiting for the background thread, with its own completion signal."""

    def __init__(self, action):
        self.action = action
        self.done = threading.Event()
        self.error = None


class RefreshTask:
    """Handles the logic for refreshing the display using a background thread."""

    def __init__(self, device_config, display_manager):
        self.device_config = device_config
        self.display_manager = display_manager

        self.thread = None
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.running = False
        self._pending_request = None
        # Set when settings change while the loop is busy rendering (so not waiting to
        # be notified); the loop then re-checks the schedule straight after.
        self._recheck_soon = False

        # Health information, read by the web UI and the systemd watchdog.
        self.started_at = time.monotonic()  # monotonic: NTP steps must not fake a hang
        self.busy_since = None
        self.last_loop_at = None
        self.consecutive_failures = 0
        self.last_success = None
        self.last_error = None
        self.instance_status = {}
        self._status_lock = threading.Lock()
        # Remember across restarts that the panel shows the stale badge, so it is
        # not stamped twice and the next good refresh always repaints.
        self.stale_marked = self._badge_on_screen(device_config)
        # A marker left by a display write that never finished (a hang that ended in
        # a watchdog restart, a power cut) means the panel may be blank or half drawn.
        self.force_next_display = os.path.exists(self._painting_marker())
        if self.force_next_display:
            logger.warning("The last display update did not finish; repainting on the next refresh")
        self._abandoned = {}  # plugin id -> render thread that timed out but is still running
        # {"owner", "label", "since" (epoch), "renewed" (monotonic)} while a plugin has taken
        # over the display and scheduled slides are paused. Replaced, never mutated, so
        # reads need no lock; writers hold self.condition.
        self._takeover = None
        self._takeover_generation = 0  # changes on acquire/release, even for the same owner
        self._pending_takeover_action = None

    def start(self, before_first_check=None):
        """Starts the background thread for refreshing the display.

        before_first_check runs once on that thread before its first check (the startup
        image), so the two never drive the panel at the same time. A thread restarted
        later by manual_update does not run it again.
        """
        with self.condition:
            if self.thread and self.thread.is_alive():
                return
            logger.info("Starting refresh task")
            self.thread = threading.Thread(target=self._run, args=(before_first_check,),
                                           name="inkypi-refresh", daemon=True)
            self.running = True
            self.thread.start()

    def stop(self):
        """Stops the refresh task by notifying the background thread to exit."""
        with self.condition:
            self.running = False
            self.condition.notify_all()  # Wake the thread to let it exit
        if self.thread:
            logger.info("Stopping refresh task")
            self.thread.join(timeout=10)

    # ------------------------------------------------------------------ loop

    def _sleep_time(self):
        current = self._takeover
        if current is not None:
            # Scheduled events are paused. Incoming work and explicit release
            # wake the worker; otherwise wake when this lease expires.
            return max(0, current["renewed"] + TAKEOVER_LEASE_SECONDS - time.monotonic())
        interval = self.device_config.get_config("plugin_cycle_interval_seconds", default=60 * 60)
        sleep = interval
        # After an early wake (a settings save, a manual update) sleep only until the
        # next refresh is due rather than a whole interval from now.
        try:
            latest = self.device_config.get_refresh_info().get_refresh_datetime()
            if latest is not None:
                remaining = interval - (self._get_current_datetime() - latest).total_seconds()
                if 0 < remaining < interval:
                    sleep = remaining + 1
        except Exception:
            pass
        # Wake when a household note expires so it leaves the screen on time.
        try:
            expiry = household_note.seconds_until_expiry(self.device_config)
            if expiry is not None:
                sleep = min(sleep, expiry + 1)
        except Exception:
            pass
        if self.consecutive_failures:
            backoff = RETRY_BACKOFF_SECONDS[min(self.consecutive_failures, len(RETRY_BACKOFF_SECONDS)) - 1]
            sleep = min(sleep, backoff)
        # Wake when a playlist starts or ends so short windows are not skipped.
        try:
            quiet = self.device_config.get_config("quiet_hours", default={}) or {}
            extra = [quiet.get("end")] if quiet.get("enabled") and quiet.get("end") else []
            boundary = self.device_config.get_playlist_manager().seconds_until_next_boundary(
                self._get_current_datetime(), extra)
        except Exception:
            boundary = None
        if boundary:
            sleep = min(sleep, boundary + 1)
        if self._recheck_soon:
            sleep = 1
        return max(1, sleep)

    def _run(self, before_first_check=None):
        """Background loop: wait for the cycle interval or a manual request, then refresh.

        The condition lock is held only while waiting and picking up work, never
        while a plugin renders, so the web UI stays responsive during a slow
        refresh. Exceptions are recorded and never end the loop.
        """
        if before_first_check:
            self.busy_since = time.monotonic()
            try:
                before_first_check()
            except Exception:
                logger.exception("Could not show the startup image")
            finally:
                self.busy_since = None
        first_pass = True
        while True:
            request = None
            try:
                with self.condition:
                    # Check straight away after boot: the panel may be showing data
                    # from before a power cut.
                    if (self.running and not first_pass and not self._recheck_soon
                            and self._pending_request is None and self._pending_takeover_action is None):
                        self.condition.wait(timeout=self._sleep_time())
                    first_pass = False
                    if not self.running:
                        break
                    self._expire_takeover_locked()
                    request = self._pending_request
                    self._pending_request = None
                    action = self._pending_takeover_action
                    self._pending_takeover_action = None
                    generation = self._takeover_generation

                self.last_loop_at = time.time()
                self.busy_since = time.monotonic()
                if request:
                    logger.info("Manual update requested")
                    self._refresh(request.action)
                elif action is not None:
                    self._refresh(action, generation=generation, takeover=True)
                else:
                    self._playlist_cycle()
            except RefreshSkipped:
                logger.debug("Discarding superseded refresh")
            except Exception as e:
                logger.exception("Exception during refresh")
                if request:
                    request.error = e
            finally:
                self.busy_since = None
                if request:
                    request.done.set()

        # Release anyone still waiting when the task stops.
        with self.condition:
            if self._pending_request:
                self._pending_request.error = RuntimeError("Refresh task stopped")
                self._pending_request.done.set()
                self._pending_request = None
            self._clear_takeover_locked()

    def _playlist_cycle(self):
        with self.condition:
            self._expire_takeover_locked()
            self._recheck_soon = False
            if self._takeover is not None:
                return
            generation = self._takeover_generation
        if self.device_config.get_config("log_system_stats"):
            self.log_system_stats()

        playlist_manager = self.device_config.get_playlist_manager()
        latest_refresh = self.device_config.get_refresh_info()
        current_dt = self._get_current_datetime()
        if in_quiet_hours(self.device_config, current_dt):
            logger.info("Quiet hours, skipping scheduled refresh")
            return
        self._expire_household_note(current_dt, generation)
        logger.info(f"Running interval refresh check. | current_time: {current_dt.strftime('%Y-%m-%d %H:%M:%S')}")

        playlist, plugin_instance = self._determine_next_plugin(playlist_manager, latest_refresh, current_dt)
        if not plugin_instance:
            return

        # If an instance fails, try the next ones in the playlist so one broken
        # plugin does not leave the screen unchanged for a whole cycle.
        attempts = min(len(playlist.enabled_plugins()), 3)
        last_error = None
        for attempt in range(attempts):
            if attempt:
                plugin_instance = playlist.get_next_plugin()
                if plugin_instance is None:
                    break
            try:
                self._refresh(PlaylistRefresh(playlist, plugin_instance), current_dt, generation)
                return
            except (SlideRemoved, RefreshSkipped) as e:
                logger.info(str(e))  # the schedule changed; the change woke a re-check
                return
            except Exception as e:
                last_error = e
                logger.error(f"Refresh failed for '{plugin_instance.name}': {redact_secrets(e)}")
        self.consecutive_failures += 1
        self._mark_stale_if_needed(current_dt, generation)
        if last_error:
            raise last_error

    def _expire_household_note(self, current_dt, generation):
        """Clear a note whose time is up, and repaint Today if it is on screen."""
        try:
            if not household_note.expire_if_due(self.device_config):
                return
            info = self.device_config.get_refresh_info()
            if info.refresh_type != "Playlist" or info.plugin_id != "today":
                return
            playlist = self.device_config.get_playlist_manager().get_playlist(info.playlist)
            instance = playlist.find_plugin("today", info.plugin_instance) if playlist else None
            if instance:
                logger.info("Household note expired; repainting Today")
                self._refresh(PlaylistRefresh(playlist, instance, force=True), current_dt, generation)
        except RefreshSkipped:
            return
        except Exception as e:
            logger.warning(f"Could not remove the expired note from the screen: {redact_secrets(e)}")

    def _refresh(self, refresh_action, current_dt=None, generation=None, takeover=False):
        """Generate an image for refresh_action, display it if it changed, and record the outcome."""
        current_dt = current_dt or self._get_current_datetime()
        key = refresh_action.status_key()
        self._validate_generation(generation)
        try:
            plugin_config = self.device_config.get_plugin(refresh_action.get_plugin_id())
            if plugin_config is None:
                raise ValueError(f"Plugin '{refresh_action.get_plugin_id()}' is not installed")
            plugin = get_plugin_instance(plugin_config)

            plugin_id = refresh_action.get_plugin_id()
            previous = self._abandoned.get(plugin_id)
            if previous is not None and previous.is_alive():
                # Don't pile a second browser or network call on top of a stuck one.
                raise RuntimeError(f"{plugin_id} is still finishing an earlier render that timed out")
            self._abandoned.pop(plugin_id, None)

            timeout = self.device_config.get_config("render_timeout_seconds", default=DEFAULT_RENDER_TIMEOUT_SECONDS)
            try:
                image = call_with_timeout(
                    lambda: refresh_action.execute(plugin, self.device_config, current_dt),
                    timeout,
                    name=plugin_id,
                )
            except RenderTimeout as e:
                if e.worker is not None:
                    self._abandoned[plugin_id] = e.worker
                raise
            if not isinstance(image, Image.Image):
                raise RuntimeError(f"{refresh_action.get_plugin_id()} did not produce an image")
            if not getattr(refresh_action, "updates_display", True):
                self._validate_generation(generation)
                logger.info(f"Updated cached slide without changing display. | key: {key}")
                self.device_config.write_config()
                self._record_success(key, displayed=False)
                return
            image_hash = compute_image_hash(image)

            latest_refresh = self.device_config.get_refresh_info()
            refresh_info = refresh_action.get_refresh_info()
            if takeover:
                refresh_info["refresh_type"] = "Takeover"
            refresh_info.update({"refresh_time": current_dt.isoformat(), "image_hash": image_hash})
            # Once a panel write starts the driver must finish it. Check after
            # the potentially slow render and hash, before committing its result.
            self._validate_generation(generation)
            if image_hash != latest_refresh.image_hash or self.stale_marked or self.force_next_display:
                logger.info(f"Updating display. | refresh_info: {refresh_info}")
                self._set_painting_marker(True)
                try:
                    self.display_manager.display_image(image, image_settings=plugin.config.get("image_settings", []))
                except Exception:
                    # The panel may have been cleared mid-update; repaint next time even
                    # if the image matches the last one recorded.
                    self.force_next_display = True
                    raise
                self.force_next_display = False
                # A preview-only write leaves the real panel unchanged. Keep
                # the marker so the first refresh after a restart repaints it.
                if getattr(self.display_manager, "preview_only", False) is not True:
                    self._set_painting_marker(False)
            else:
                logger.info(f"Image already displayed, skipping refresh. | refresh_info: {refresh_info}")

            self.device_config.refresh_info = RefreshInfo(**refresh_info)
            self.device_config.write_config()
        except (SlideRemoved, RefreshSkipped):
            raise  # not the plugin's fault
        except Exception as e:
            self._validate_generation(generation)
            self._record_failure(key, e)
            raise
        self._record_success(key)

    # ---------------------------------------------------------------- health

    def _painting_marker(self):
        image_file = getattr(self.device_config, "current_image_file", "")
        directory = os.path.dirname(image_file) if isinstance(image_file, str) else ""
        return os.path.join(directory or ".", ".display_in_progress")

    def _set_painting_marker(self, painting):
        path = self._painting_marker()
        try:
            if painting:
                with open(path, "w"):
                    pass
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            logger.debug("Could not update the display marker", exc_info=True)

    @staticmethod
    def _badge_on_screen(device_config):
        try:
            return getattr(device_config.get_refresh_info(), "screen_marked_stale", False) is True
        except Exception:
            return False

    def _record_success(self, key, displayed=True):
        now = time.time()
        if displayed:
            self.consecutive_failures = 0
            self.stale_marked = False
        self.last_success = {"time": now, **key}
        with self._status_lock:
            status = self.instance_status.setdefault(self._key_str(key), {**key})
            status.update({"last_success": now, "failures": 0, "error": None})

    def _record_failure(self, key, error):
        now = time.time()
        # Request errors can quote URLs with API keys or private feed tokens, and
        # this text is shown on the home page and /api/health.
        message = redact_secrets(str(error) or error.__class__.__name__)
        self.last_error = {"time": now, "message": message, **key}
        with self._status_lock:
            status = self.instance_status.setdefault(self._key_str(key), {**key})
            status.update({
                "last_error": now,
                "error": message,
                "failures": status.get("failures", 0) + 1,
            })

    def slide_errors(self):
        """{(plugin_id, slide name): message} for slides whose latest refresh failed."""
        latest = {}
        with self._status_lock:
            for status in self.instance_status.values():
                name = status.get("plugin_instance")
                if not name:
                    continue
                slide = (status.get("plugin_id"), name)
                when = max(status.get("last_error") or 0, status.get("last_success") or 0)
                if slide not in latest or when > latest[slide][0]:
                    latest[slide] = (when, status.get("error"))
        return {slide: error for slide, (_, error) in latest.items() if error}

    @staticmethod
    def _key_str(key):
        return "/".join(str(key.get(k) or "") for k in ("playlist", "plugin_id", "plugin_instance"))

    def _mark_stale_if_needed(self, current_dt, generation=None):
        """Stamp the current screen with 'not updated since' once it is clearly out of date."""
        if self.stale_marked:
            return
        latest = self.device_config.get_refresh_info().get_refresh_datetime()
        if latest is None:
            return
        interval = self.device_config.get_config("plugin_cycle_interval_seconds", default=60 * 60)
        threshold = max(STALE_MIN_SECONDS, STALE_AFTER_CYCLES * interval)
        try:
            age = (current_dt - latest).total_seconds()
        except TypeError:
            return
        if age < threshold:
            return
        image_path = self.device_config.current_image_file
        if not os.path.isfile(image_path):
            return
        try:
            with Image.open(image_path) as img:
                current = img.copy()
            time_format = self.device_config.get_config("time_format", default="12h")
            badged = add_stale_badge(current, latest, current_dt, time_format)
            self._validate_generation(generation)
            logger.warning(f"Display has not updated since {latest.isoformat()}; marking it as out of date")
            self.display_manager.display_image(badged)
            self.stale_marked = True
            refresh_info = self.device_config.get_refresh_info()
            refresh_info.screen_marked_stale = True
            self.device_config.write_config()
        except RefreshSkipped:
            return
        except Exception:
            logger.exception("Could not mark the display as out of date")

    def is_hung(self):
        busy_since = self.busy_since
        return busy_since is not None and time.monotonic() - busy_since > HUNG_AFTER_SECONDS

    def abandoned_renders(self):
        return sum(1 for worker in list(self._abandoned.values()) if worker.is_alive())

    def is_healthy(self):
        """True while the refresh thread is alive and not stuck; used by the systemd watchdog."""
        return bool(self.thread and self.thread.is_alive() and not self.is_hung()
                    and self.abandoned_renders() < MAX_ABANDONED_RENDERS)

    def get_health(self):
        """A JSON-ready summary of the refresh loop for /api/health and the web UI."""
        refresh_info = self.device_config.get_refresh_info()
        busy_since = self.busy_since
        with self._status_lock:
            instances = [dict(status) for status in self.instance_status.values()]
        with self.condition:
            self._expire_takeover_locked()
            takeover = ({k: self._takeover[k] for k in ("owner", "label", "since")}
                        if self._takeover else None)
        return {
            "healthy": self.is_healthy(),
            "running": self.running,
            "thread_alive": bool(self.thread and self.thread.is_alive()),
            "busy_seconds": round(time.monotonic() - busy_since) if busy_since else 0,
            "abandoned_renders": self.abandoned_renders(),
            "uptime_seconds": round(time.monotonic() - self.started_at),
            "consecutive_failures": self.consecutive_failures,
            "next_check_seconds": self._sleep_time(),
            "screen_marked_stale": self.stale_marked,
            "last_display": refresh_info.to_dict(),
            "takeover": takeover,
            "last_success": self.last_success,
            "last_error": self.last_error,
            "instances": sorted(instances, key=lambda s: -(s.get("last_error") or 0)),
        }

    # ---------------------------------------------------------------- public

    def _clear_takeover_locked(self):
        self._takeover = None
        self._pending_takeover_action = None
        self._takeover_generation += 1
        self._recheck_soon = True
        self.condition.notify_all()

    def _expire_takeover_locked(self):
        if self._takeover and time.monotonic() - self._takeover["renewed"] >= TAKEOVER_LEASE_SECONDS:
            logger.info("Display takeover expired for %s", self._takeover["owner"])
            self._clear_takeover_locked()

    def _validate_generation(self, generation):
        if generation is None:  # Explicit manual displays are always allowed.
            return
        with self.condition:
            self._expire_takeover_locked()
            if generation != self._takeover_generation or self._pending_request:
                raise RefreshSkipped("Display ownership changed or a manual display is waiting")

    def begin_takeover(self, owner, label):
        """Pause scheduled slides for an owner, or renew its existing lease."""
        with self.condition:
            self._expire_takeover_locked()
            if self._takeover:
                if self._takeover["owner"] != owner:
                    return False
                self._takeover = {**self._takeover, "renewed": time.monotonic()}
            else:
                self._takeover = {"owner": owner, "label": label, "since": time.time(),
                                  "renewed": time.monotonic()}
                self._takeover_generation += 1
                self.condition.notify_all()
            return True

    def request_takeover_update(self, owner, refresh_action):
        """Queue the owner's latest image request without waiting for the panel."""
        with self.condition:
            self._expire_takeover_locked()
            if not self._takeover or self._takeover["owner"] != owner or self._pending_request:
                return False
            self._pending_takeover_action = refresh_action
            self.condition.notify_all()
            return True

    def end_takeover(self, owner):
        """Discard outstanding work for this owner and re-check the schedule."""
        with self.condition:
            self._expire_takeover_locked()
            if not self._takeover or self._takeover["owner"] != owner:
                return False
            self._clear_takeover_locked()
            return True

    def manual_update(self, refresh_action, timeout=MANUAL_UPDATE_TIMEOUT_SECONDS):
        """Ask the background thread to refresh now and wait for the result."""
        if not self.running:
            logger.warning("Background refresh task is not running, unable to do a manual update")
            return
        if not (self.thread and self.thread.is_alive()):
            logger.error("Refresh thread had stopped; restarting it")
            self.start()
        request = _Request(refresh_action)
        with self.condition:
            if self._pending_request:
                # A newer request replaces one that has not started yet.
                self._pending_request.error = RequestReplaced("Replaced by a newer update request")
                self._pending_request.done.set()
            self._pending_request = request
            self._pending_takeover_action = None
            self.condition.notify_all()

        if not request.done.wait(timeout):
            raise TimeoutError("The display is still busy with another update; try again in a minute")
        if request.error:
            raise request.error

    def signal_config_change(self):
        """Notify the background thread that config has changed (e.g., interval updated)."""
        if self.running:
            with self.condition:
                self._recheck_soon = True  # in case the loop is busy and misses the notify
                self.condition.notify_all()

    def _get_current_datetime(self):
        """Retrieves the current datetime based on the device's configured timezone."""
        tz_str = self.device_config.get_config("timezone", default="UTC") or "UTC"
        try:
            tz = pytz.timezone(tz_str)
        except pytz.UnknownTimeZoneError:
            logger.error(f"Unknown timezone '{tz_str}', using UTC")
            tz = pytz.utc
        return datetime.now(tz)

    def _determine_next_plugin(self, playlist_manager, latest_refresh_info, current_dt):
        """Determines the next plugin to refresh based on the active playlist, plugin cycle interval, and current time."""
        playlist = playlist_manager.determine_active_playlist(current_dt)
        if not playlist:
            playlist_manager.active_playlist = None
            logger.info(f"No active playlist determined.")
            return None, None

        playlist_manager.active_playlist = playlist.name
        if not playlist.plugins:
            logger.info(f"Active playlist '{playlist.name}' has no plugins.")
            return None, None

        latest_refresh_dt = latest_refresh_info.get_refresh_datetime()
        plugin_cycle_interval = self.device_config.get_config("plugin_cycle_interval_seconds", default=3600)
        should_refresh = PlaylistManager.should_refresh(latest_refresh_dt, plugin_cycle_interval, current_dt)
        # A newly active playlist (a morning or evening window starting) refreshes right away.
        previous_playlist = latest_refresh_info.playlist if latest_refresh_info.refresh_type == "Playlist" else None
        if previous_playlist and previous_playlist != playlist.name:
            should_refresh = True
        # Restore the current scene after an interrupted write or takeover,
        # even if the saved image has a recent timestamp.
        if self.force_next_display or latest_refresh_info.refresh_type == "Takeover":
            should_refresh = True

        if not should_refresh:
            latest_refresh_str = latest_refresh_dt.strftime('%Y-%m-%d %H:%M:%S') if latest_refresh_dt else "None"
            logger.info(f"Not time to update display. | latest_update: {latest_refresh_str} | plugin_cycle_interval: {plugin_cycle_interval}")
            return None, None

        plugin = playlist.get_next_plugin()
        if plugin is None:
            logger.info(f"Every slide in '{playlist.name}' is paused.")
            return None, None
        logger.info(f"Determined next plugin. | active_playlist: {playlist.name} | plugin_instance: {plugin.name}")

        return playlist, plugin

    def log_system_stats(self):
        metrics = {
            'cpu_percent': psutil.cpu_percent(interval=1),
            'memory_percent': psutil.virtual_memory().percent,
            'disk_percent': psutil.disk_usage('/').percent,
            'load_avg_1_5_15': os.getloadavg(),
            'swap_percent': psutil.swap_memory().percent,
            'net_io': {
                'bytes_sent': psutil.net_io_counters().bytes_sent,
                'bytes_recv': psutil.net_io_counters().bytes_recv
            }
        }

        logger.info(f"System Stats: {metrics}")


class RefreshAction:
    """Base class for a refresh action. Subclasses should override the methods below."""

    updates_display = True

    def execute(self, plugin, device_config, current_dt):
        """Perform a refresh operation and return the updated image."""
        raise NotImplementedError("Subclasses must implement the execute method.")

    def get_refresh_info(self):
        """Return refresh metadata as a dictionary."""
        raise NotImplementedError("Subclasses must implement the get_refresh_info method.")

    def get_plugin_id(self):
        """Return the plugin ID associated with this refresh."""
        raise NotImplementedError("Subclasses must implement the get_plugin_id method.")

    def status_key(self):
        """Identify this refresh in health reports."""
        return {"playlist": None, "plugin_id": self.get_plugin_id(), "plugin_instance": None}


class ManualRefresh(RefreshAction):
    """Performs a manual refresh based on a plugin's ID and its associated settings.

    Attributes:
        plugin_id (str): The ID of the plugin to refresh.
        plugin_settings (dict): The settings for the manual refresh.
    """

    def __init__(self, plugin_id: str, plugin_settings: dict):
        self.plugin_id = plugin_id
        self.plugin_settings = plugin_settings

    def execute(self, plugin, device_config, current_dt: datetime):
        """Performs a manual refresh using the stored plugin ID and settings."""
        return plugin.generate_image(self.plugin_settings, device_config)

    def get_refresh_info(self):
        """Return refresh metadata as a dictionary."""
        return {"refresh_type": "Manual Update", "plugin_id": self.plugin_id}

    def get_plugin_id(self):
        """Return the plugin ID associated with this refresh."""
        return self.plugin_id


class PlaylistRefresh(RefreshAction):
    """Performs a refresh using a plugin instance within a playlist context.

    Attributes:
        playlist: The playlist object associated with the refresh.
        plugin_instance: The plugin instance to refresh.
        force: Re-render even if the slide's cached image is not due yet.
        display: Push the rendered image to the screen; when False, only the
            slide's cached image and timestamp are updated.
    """

    def __init__(self, playlist, plugin_instance, force=False, display=True):
        self.playlist = playlist
        self.plugin_instance = plugin_instance
        self.force = force
        self.display = bool(display)
        self.updates_display = self.display

    def get_refresh_info(self):
        """Return refresh metadata as a dictionary."""
        return {
            "refresh_type": "Playlist",
            "playlist": self.playlist.name,
            "plugin_id": self.plugin_instance.plugin_id,
            "plugin_instance": self.plugin_instance.name
        }

    def get_plugin_id(self):
        """Return the plugin ID associated with this refresh."""
        return self.plugin_instance.plugin_id

    def status_key(self):
        return {
            "playlist": self.playlist.name,
            "plugin_id": self.plugin_instance.plugin_id,
            "plugin_instance": self.plugin_instance.name,
        }

    def _follow_schedule_changes(self, device_config):
        """Point at the scene that holds this slide now; raise SlideRemoved if none does."""
        get_manager = getattr(device_config, "get_playlist_manager", None)
        if get_manager is None:
            return
        for playlist in get_manager().playlists:
            if any(instance is self.plugin_instance for instance in playlist.plugins):
                self.playlist = playlist
                return
        raise SlideRemoved(f"'{self.plugin_instance.name}' was removed while it was being drawn")

    def execute(self, plugin, device_config, current_dt: datetime):
        """Performs a refresh for the specified plugin instance within its playlist context."""
        # Determine the file path for the plugin's image
        plugin_image_path = os.path.join(device_config.plugin_image_dir, self.plugin_instance.get_image_path())

        # A missing cached image (first boot, cleared storage) means a fresh render.
        needs_render = self.force or not os.path.isfile(plugin_image_path) \
            or self.plugin_instance.should_refresh(current_dt)

        if needs_render:
            logger.info(f"Refreshing plugin instance. | plugin_instance: '{self.plugin_instance.name}'")
            image = plugin.generate_image(self.plugin_instance.settings, device_config)
            if not isinstance(image, Image.Image):
                raise RuntimeError(f"{self.plugin_instance.plugin_id} did not produce an image")
            # A render can take a minute; the slide may have been removed, moved or
            # renamed from the Schedule page meanwhile.
            self._follow_schedule_changes(device_config)
            plugin_image_path = os.path.join(device_config.plugin_image_dir, self.plugin_instance.get_image_path())
            os.makedirs(device_config.plugin_image_dir, exist_ok=True)
            image.save(plugin_image_path)
            self.plugin_instance.latest_refresh_time = current_dt.isoformat()
        else:
            logger.info(f"Not time to refresh plugin instance, using latest image. | plugin_instance: {self.plugin_instance.name}.")
            with Image.open(plugin_image_path) as img:
                image = img.copy()

        return image

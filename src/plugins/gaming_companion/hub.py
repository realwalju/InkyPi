"""Fortnite match tracking, desk reactions and SQLite history.

Adapted from Walton and Andrea's EE250 Gaming Desk Companion.
"""

import json
import sqlite3
import threading
import time
from collections import deque
from copy import deepcopy

from .companion import Companion

# ---------- MQTT topics ----------
T_GAME = "desk/game/event"
T_ACTIVITY = "desk/pc/activity"
T_EFFECT = "desk/leds/effect"
T_LED_BASE = "desk/leds/base"
T_BUTTON = "desk/input/button"
T_SENSORS = "desk/sensors"
T_NOTIFY = "desk/notify"
T_STATUS_PREFIX = "desk/status/"

BASE_EFFECTS = {"lobby", "match", "study", "off"}

# Game event type -> one-shot mood light effect
GAME_EFFECTS = {
    "elim": "elim",
    "knocked": "knocked",
    "eliminated": "eliminated",
    "victory": "victory",
}
MATCH_END_EVENTS = {"eliminated", "victory", "match_end"}
GAME_EVENTS = {"match_start", "elim", "knocked", "eliminated", "victory", "match_end"}


class TiltDetector:
    """Tilt = a bad game event (knocked/eliminated) followed closely by a burst
    of desk vibration. Neither signal alone counts.

    - event_window: how long after a bad event slams still count (s)
    - vib_window:   sliding window for summing vibration pulses (s)
    - vib_threshold: pulses in vib_window needed to count as slamming
    - cooldown:     minimum time between tilt alerts (s)
    """

    def __init__(self, event_window=15.0, vib_window=5.0, vib_threshold=2, cooldown=30.0):
        self.event_window = event_window
        self.vib_window = vib_window
        self.vib_threshold = vib_threshold
        self.cooldown = cooldown
        self.vib = deque()  # (timestamp, pulse_count)
        self.last_bad_event = None
        self.last_tilt = None

    def on_game_event(self, etype, now):
        if etype in ("knocked", "eliminated"):
            self.last_bad_event = now
        return self._check(now)

    def on_vibration(self, count, now):
        self._prune(now)
        if count > 0:
            self.vib.append((now, count))
        return self._check(now)

    def _prune(self, now):
        while self.vib and now - self.vib[0][0] > self.vib_window:
            self.vib.popleft()

    def vib_total(self, now, since=None):
        """Pulses in the sliding window (optionally only those at or after `since`)."""
        self._prune(now)
        return sum(c for ts, c in self.vib if since is None or ts >= since)

    def _check(self, now):
        if self.last_bad_event is None or now - self.last_bad_event > self.event_window:
            return False
        if self.last_tilt is not None and now - self.last_tilt < self.cooldown:
            return False
        # Only slams AFTER the bad event count - that's what makes it a reaction.
        if self.vib_total(now, since=self.last_bad_event) >= self.vib_threshold:
            self.last_tilt = now
            return True
        return False


class MatchState:
    """Tracks lobby -> playing -> dead/ended, and per-match stats.

    Dying doesn't end the match for good: in squads you spectate your team and
    can be rebooted. While "dead":
      - another "eliminated" (a teammate's death screen, the squad's
        "You placed #N" screen) is ignored instead of opening a fake new match
      - a kill means you were rebooted: the same match continues (a knock
        doesn't - the knocked bar can still be on screen after you die)
      - "victory" means your team won: the match result becomes a win
    A new bus (match_start) ends it, or MAX_MATCH after it started.
    A delayed victory can still revise the last match within MAX_MATCH.
    """

    SAME_BUS = 120          # s: the bus prompt can be detected more than once on the same bus
    MAX_MATCH = 45 * 60      # s: no match lasts longer; your squad can win long after you die
    KNOCK_GAP = 15           # s: a revive takes ~10 s, so knocks closer than this are one knock

    def __init__(self, last_match_id=0):
        self.state = "lobby"   # "lobby" | "playing" | "dead"
        self.match_id = last_match_id
        self.stats = {}
        self.ignored = False   # True if the last event didn't count (see Hub.on_game)
        self.last_knock = -1e9

    @property
    def in_match(self):
        return self.state == "playing"

    def expire_if_needed(self, now):
        """Close matches that exceeded MAX_MATCH without an end event."""
        if self.state == "dead" and now - self.stats["start"] > self.MAX_MATCH:
            self.state = "lobby"
            return None
        if self.state == "playing" and now - self.stats["start"] > self.MAX_MATCH:
            self.state = "lobby"
            self._log("timeout", now)
            return self._summary("ended", now)
        return None

    def force_end(self, now, reason="ended"):
        """Force-close an active playing match (e.g. PC stopped running Fortnite)."""
        if self.state != "playing":
            return None
        self.state = "lobby"
        self._log(reason, now)
        return self._summary("ended", now)

    def on_event(self, etype, now):
        """Returns a match summary dict when a match ends (or its result
        changes after a reboot / team win), otherwise None."""
        self.ignored = False
        if self.state == "dead" and now - self.stats["start"] > self.MAX_MATCH:
            self.state = "lobby"

        if etype == "match_start":
            if self.state == "playing" and now - self.stats["start"] < self.SAME_BUS:
                self.ignored = True
                return None
            self._start(now)
            return None

        if self.state == "lobby" and etype == "victory" and self.stats \
                and now - self.stats["start"] < self.MAX_MATCH and not self.stats.get("won"):
            self.stats["won"] = True
            self._log("victory", now)
            return self._summary("win", now)  # late victory for the last match

        if self.state == "lobby":
            if etype not in ("elim", "knocked"):
                # a death/victory screen with no match running (e.g. spectating
                # after the match already ended) - don't invent a 0-kill match
                self.ignored = True
                return None
            self._start(now)  # hub started mid-match: count from here

        if etype == "knocked" and self.state == "playing" and \
                now - self.last_knock < self.KNOCK_GAP:
            self.ignored = True  # same knock seen again (the red bar stays up while you're down)
            return None

        if self.state == "dead":
            # Only a kill proves a reboot: the red knocked bar can still be
            # detected on the death screen or on a spectated teammate.
            if etype == "elim":
                self.state = "playing"  # rebooted
                self.stats["reboots"] += 1
                self._log("reboot", now)
            elif etype == "victory":
                self.state = "lobby"
                self.stats["won"] = True
                self._log("victory", now)
                return self._summary("win", now)  # your squad won after you died
            elif etype == "match_end":
                self.state = "lobby"
                self._log("match_end", now)
                return None
            else:
                self.ignored = True
                return None

        if etype == "elim":
            self.stats["elims"] += 1
        elif etype == "knocked":
            self.stats["knocks"] += 1
            self.last_knock = now
        self._log(etype, now)

        if etype == "eliminated":
            self.state = "dead"
            return self._summary("loss", now)
        if etype in MATCH_END_EVENTS:
            self.state = "lobby"
            self.stats["won"] = etype == "victory"
            return self._summary("win" if etype == "victory" else "ended", now)
        return None

    def _log(self, etype, now):
        self.stats["timeline"].append({"t": round(now - self.stats["start"], 1), "type": etype})

    def _summary(self, result, now):
        summary = dict(self.stats, timeline=list(self.stats["timeline"]))
        summary.pop("won", None)
        summary["result"] = result
        summary["duration_s"] = round(now - self.stats["start"], 1)
        return summary

    def _start(self, now):
        self.state = "playing"
        self.match_id += 1
        self.last_knock = -1e9
        self.stats = {"match_id": self.match_id, "start": now, "elims": 0, "knocks": 0,
                      "reboots": 0, "timeline": []}


class Hub:
    NON_GAMING_END_S = 90.0   # close stale "playing" match if Fortnite isn't focused this long
    COMMIT_INTERVAL_S = 30.0  # batch high-frequency telemetry commits to protect Pi SD card
    SENSOR_LOG_S = 10.0       # log idle sensor rows to SQLite at most every 10 s
    POST_MATCH_GRACE = 20.0   # s after a match ends: stray elim/knocked don't start a new one

    @staticmethod
    def _clock():
        return time.monotonic()

    def __init__(self, publish, db_path, *, on_update=None, get_ai_config=None, tilt_threshold=2):
        self.publish = publish  # publish(topic, payload, retain=False)
        self.on_update = on_update
        self.lock = threading.RLock()  # MQTT, Flask and recap threads all touch hub state
        self.tilt = TiltDetector(vib_threshold=tilt_threshold)
        self.study_mode = False
        self.latest_sensors = {}
        self.latest_activity = {}
        self.devices = {}
        self._last_sensor_mono = None
        self._not_gaming_since = None
        self._last_end = None  # when the last end screen was seen (see POST_MATCH_GRACE)
        self._last_commit = self._clock()
        self._last_prune = self._last_commit
        self._last_sensor_log = -1e9
        self.feed = deque(maxlen=500)  # recent events for the dashboard
        self.feed_id = 0
        self.db_path = db_path
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self._init_db()
        # keep counting match ids from the database, so a hub restart doesn't
        # reuse an old id (a rebooted match replaces its earlier summary by id)
        last_id = self.db.execute("SELECT MAX(match_id) FROM matches").fetchone()[0] or 0
        self.match = MatchState(last_id)
        self.companion = Companion(on_update=self._companion_changed, get_ai_config=get_ai_config)

    def close(self):
        with self.lock:
            self.on_update = None
            self.db.commit()
            self.db.close()

    def _init_db(self):
        if self.db_path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS events  (ts REAL, topic TEXT, payload TEXT);
            CREATE TABLE IF NOT EXISTS matches (ts REAL, match_id INTEGER, summary TEXT);
            CREATE TABLE IF NOT EXISTS clips   (ts REAL, match_id INTEGER);
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
            CREATE INDEX IF NOT EXISTS idx_matches_id ON matches(match_id);
            """
        )
        # Keep the events log bounded to 7 days of history
        self.db.execute("DELETE FROM events WHERE ts < ?", (time.time() - 7 * 86400,))
        self.db.commit()

    # ---------- feed for web pages ----------
    def add_feed(self, kind, data):
        with self.lock:
            self.feed_id += 1
            self.feed.append({"id": self.feed_id, "ts": time.time(), "kind": kind, "data": data})

    def feed_since(self, since):
        with self.lock:
            events = [e for e in self.feed if e["id"] > since]
            if since <= 0:
                events = events[-50:]  # first load: just the newest
            elif len(events) > 50:
                # catching up: oldest first, the page picks up the rest next poll
                events = events[:50]
                return {"last_id": events[-1]["id"], "events": deepcopy(events)}
            return {"last_id": self.feed_id, "events": deepcopy(events)}

    def web_state(self):
        with self.lock:
            now_m = self._clock()
            rows = self.db.execute(
                "SELECT summary FROM matches ORDER BY ts DESC LIMIT 10").fetchall()
            matches = [json.loads(r[0]) for r in rows]
            for m in matches:
                m.pop("timeline", None)
            sensor_age = (round(max(0.0, now_m - self._last_sensor_mono), 1)
                          if self._last_sensor_mono is not None else None)
            return {
                "in_match": self.match.in_match,
                "match_state": self.match.state,
                "study_mode": self.study_mode,
                "match": ({k: self.match.stats[k] for k in ("match_id", "elims", "knocks", "reboots")}
                          if self.match.state in ("playing", "dead") else None),
                "sensors": deepcopy(self.latest_sensors),
                "sensor_age_s": sensor_age,
                "devices": deepcopy(self.devices),
                "activity": deepcopy(self.latest_activity),
                "vib_recent": self.tilt.vib_total(now_m),
                "companion": self.companion.snapshot(),
                "matches": matches,
                "last_id": self.feed_id,
            }

    def reset_stats(self):
        """Dashboard "Reset stats": clear match history, clips and session counters.
        A match still being played (or spectated) is kept so it's saved when it ends."""
        with self.lock:
            self.db.execute("DELETE FROM matches")
            self.db.execute("DELETE FROM clips")
            self.db.commit()
            if self.match.state == "lobby":
                self.match = MatchState(0)  # ids restart at 1; no late win for a wiped match
            self.companion.reset_session()
            self.add_feed("reset", {"stats": "cleared"})
            if self.on_update:
                self.on_update(True)

    def eink_state(self):
        with self.lock:
            state = self.companion.snapshot()
            state.update(sensors=deepcopy(self.latest_sensors), study_mode=self.study_mode,
                         in_match=self.match.in_match, match_state=self.match.state)
            return state

    def _companion_changed(self, urgent=True):
        with self.lock:
            snap = self.companion.snapshot()
            self.add_feed("companion", {"mood": snap["mood"], "message": snap["message"]})
            if self.on_update:
                self.on_update(urgent)

    # ---------- outputs ----------
    def effect(self, name):
        self.publish(T_EFFECT, {"effect": name})
        if name in BASE_EFFECTS:
            self.publish(T_LED_BASE, {"base": name}, retain=True)
        self.add_feed("effect", {"effect": name})

    def sync_lights(self):
        """Restore the current base mode when MQTT reconnects."""
        with self.lock:
            self.effect(self.base_effect())

    def base_effect(self):
        if self.study_mode:
            return "study"
        return "match" if self.match.in_match else "lobby"

    # ---------- inputs ----------
    def handle(self, topic, data, now=None):
        if not isinstance(data, dict):
            return
        logic_now = self._clock() if now is None else now
        wall_now = time.time()
        with self.lock:
            should_log = True
            immediate_commit = True
            if topic == T_SENSORS:
                immediate_commit = False
                try:
                    vib_val = int(data.get("vib") or 0)
                except (OverflowError, TypeError, ValueError):
                    vib_val = 0
                should_log = vib_val > 0 or (logic_now - self._last_sensor_log >= self.SENSOR_LOG_S)
                if should_log:
                    self._last_sensor_log = logic_now
            elif topic == T_ACTIVITY:
                immediate_commit = False

            if should_log:
                self.db.execute("INSERT INTO events VALUES (?, ?, ?)", (wall_now, topic, json.dumps(data)))
            if immediate_commit or (logic_now - self._last_commit >= self.COMMIT_INTERVAL_S):
                self.db.commit()
                self._last_commit = logic_now

            if topic == T_GAME:
                self.on_game(data, logic_now)
            elif topic == T_SENSORS:
                self.on_sensors(data, logic_now)
            elif topic == T_BUTTON:
                self.on_button(data, logic_now)
            elif topic == T_ACTIVITY:
                self.on_activity(data, logic_now)
            elif topic.startswith(T_STATUS_PREFIX):
                node = topic[len(T_STATUS_PREFIX):]
                self.devices[node] = {"online": bool(data.get("online")), "ts": wall_now}

    def on_game(self, data, now):
        etype = data.get("type")
        if not isinstance(etype, str) or etype not in GAME_EVENTS:
            return
        self._not_gaming_since = None
        self.add_feed("game", data)
        if etype == "match_start" and self.match.state == "playing" \
                and now - self.match.stats["start"] >= MatchState.SAME_BUS:
            # The end screen was missed: save the old match before the new one replaces it
            old = self.match.force_end(now, reason="next_bus")
            if old:
                self.on_match_end(old, now)
        if etype in ("elim", "knocked") and self.match.state == "lobby" \
                and self._last_end is not None and now - self._last_end < self.POST_MATCH_GRACE:
            # A late kill popup or knocked bar right after the match ended:
            # don't open a phantom new match for it
            return
        was_in_match = self.match.in_match
        summary = self.match.on_event(etype, now)
        if etype in ("victory", "match_end") and self.match.state == "lobby":
            self._last_end = now  # an end screen was seen (see POST_MATCH_GRACE)
        if self.match.ignored:
            # e.g. a teammate's death screen while you spectate, or the bus
            # prompt seen again: logged, but no reaction, stats or new match
            if etype == "knocked" and self.match.state == "dead":
                self.effect(GAME_EFFECTS["knocked"])  # spectated teammate went down: light only
            return

        if self.match.in_match and not was_in_match:
            self.study_mode = False
            if etype != "match_start":
                self.companion.reset_match()
            self.effect("match")
        if etype in GAME_EFFECTS:
            self.effect(GAME_EFFECTS[etype])
        if self.match.in_match:
            self.companion.on_game_event(etype, now)
        if self.tilt.on_game_event(etype, now):
            self.on_tilt()
        if summary:
            self.on_match_end(summary, now)

    def on_activity(self, data, now):
        self.latest_activity = data
        if self.match.state != "playing":
            self._not_gaming_since = None
            return
        if data.get("gaming") is False:
            if self._not_gaming_since is None:
                self._not_gaming_since = now
            elif now - self._not_gaming_since >= self.NON_GAMING_END_S:
                self._not_gaming_since = None
                summary = self.match.force_end(now, reason="pc_inactive")
                if summary:
                    self.on_match_end(summary, now)
        else:
            self._not_gaming_since = None

    def on_sensors(self, data, now):
        self.latest_sensors = data
        self._last_sensor_mono = now
        try:
            vib = int(data.get("vib") or 0)
        except (OverflowError, TypeError, ValueError):
            vib = 0
        if self.tilt.on_vibration(vib, now):
            self.on_tilt()
        self.tick(now)

    def tick(self, now=None, *, allow_late_night=True):
        """Close over-long matches and give late-night nudges even without a sensor board."""
        now = self._clock() if now is None else now
        with self.lock:
            if now - self._last_prune >= 86400:
                self.db.execute("DELETE FROM events WHERE ts < ?", (time.time() - 7 * 86400,))
                self.db.commit()
                self._last_prune = now
            expired = self.match.expire_if_needed(now)
            if expired:
                self.on_match_end(expired, now)
            if allow_late_night and self.match.state == "lobby" and not self.study_mode:
                self.companion.check_late_night()

    def on_button(self, data, now):
        button_id = data.get("id")
        self.add_feed("button", data)
        if button_id == "clip":
            self.db.execute("INSERT INTO clips VALUES (?, ?)", (time.time(), self.match.match_id))
            self.db.commit()
            self.effect("clip")
            self.companion.react("clip")
        elif button_id == "interact":
            self.publish(T_NOTIFY, {"msg": 0})  # stop the LED's "new message" blink
            self.effect("ping")
            self.companion.react("interact")
        elif button_id == "mode":
            self.study_mode = not self.study_mode
            self.effect(self.base_effect())
            self.companion.react("study" if self.study_mode else "lobby")

    def on_tilt(self):
        self.effect("tilt")
        self.companion.react("tilt")

    def on_match_end(self, summary, now):
        # a reboot or a squad win after you died updates the same match
        self.db.execute("DELETE FROM matches WHERE match_id = ?", (summary["match_id"],))
        self.db.execute("INSERT INTO matches VALUES (?, ?, ?)",
                        (time.time(), summary["match_id"], json.dumps(summary)))
        self.db.commit()
        self.effect(self.base_effect())  # mood light returns here after the one-shot effect
        self.publish(T_NOTIFY, {"msg": 1})  # sensor board LED double-blinks
        self.companion.on_match_end(summary)  # quick reaction now, LLM recap in background

import threading
from io import BytesIO
from unittest.mock import Mock

from PIL import Image
import pytest

from plugins.gaming_companion import companion, renderer
from plugins.gaming_companion.hub import (
    Hub, T_ACTIVITY, T_BUTTON, T_EFFECT, T_GAME, T_LED_BASE, T_NOTIFY, T_SENSORS,
    T_STATUS_PREFIX,
)


@pytest.fixture
def desk():
    published, redraws = [], []

    def publish(topic, payload, retain=False):
        published.append((topic, payload, retain))

    hub = Hub(publish, ":memory:", on_update=redraws.append)
    yield hub, published, redraws
    hub.close()


def test_match_reboot_and_squad_win_replace_the_same_history_row(desk):
    hub, published, redraws = desk
    events = ["match_start", "match_start", "elim", "knocked", "knocked", "eliminated"]
    for second, event in enumerate(events):
        hub.handle(T_GAME, {"type": event}, second)
    assert hub.web_state()["match_state"] == "dead"
    assert hub.eink_state()["session"]["games"] == 1
    hub.handle(T_GAME, {"type": "elim"}, 50)
    hub.handle(T_GAME, {"type": "eliminated"}, 70)
    hub.handle(T_GAME, {"type": "victory"}, 90)
    state = hub.web_state()
    assert state["match_state"] == "lobby"
    assert state["companion"]["session"] == {"games": 1, "wins": 1, "elims": 2, "tilts": 0}
    summary, = state["matches"]
    assert (summary["result"], summary["reboots"], summary["knocks"]) == ("win", 1, 1)
    assert (T_LED_BASE, {"base": "lobby"}, True) in published
    assert (T_EFFECT, {"effect": "victory"}, False) in published
    assert (T_NOTIFY, {"msg": 1}, False) in published
    assert redraws[0] is False and True in redraws


def test_tilt_and_buttons_use_the_original_board_protocol(desk):
    hub, published, _ = desk
    hub.handle(T_SENSORS, {"vib": 10, "temp_c": 22}, 10)
    hub.handle(T_GAME, {"type": "knocked"}, 11)
    assert hub.eink_state()["session"]["tilts"] == 0
    hub.handle(T_SENSORS, {"vib": 2, "temp_c": 22}, 12)
    assert hub.eink_state()["session"]["tilts"] == 1
    assert (T_EFFECT, {"effect": "tilt"}, False) in published
    hub.handle(T_BUTTON, {"id": "clip"}, 13)
    assert hub.db.execute("SELECT match_id FROM clips").fetchall() == [(1,)]
    hub.handle(T_BUTTON, {"id": "interact"}, 14)
    assert hub.eink_state()["mood"] == "playful"
    assert (T_NOTIFY, {"msg": 0}, False) in published
    hub.handle(T_BUTTON, {"id": "mode"}, 15)
    hub.sync_lights()
    assert hub.web_state()["study_mode"]
    assert published[-1] == (T_LED_BASE, {"base": "study"}, True)


def test_persistent_history_and_non_gaming_activity(tmp_path):
    db_path = tmp_path / "desk.db"
    for expected_id in (1, 2):
        hub = Hub(Mock(), db_path)
        try:
            hub.handle(T_GAME, {"type": "match_start"}, 1)
            hub.handle(T_ACTIVITY, {"gaming": False, "app": "other"}, 2)
            hub.handle(T_ACTIVITY, {"gaming": False, "app": "other"}, 95)
            state = hub.web_state()
            assert state["match_state"] == "lobby"
            assert [m["match_id"] for m in state["matches"]] == list(range(expected_id, 0, -1))
            assert state["matches"][0]["result"] == "ended"
        finally:
            hub.close()


def test_snapshot_is_independent_of_mutation_by_web_callers(desk):
    hub, _, _ = desk
    hub.handle(T_STATUS_PREFIX + "sensor", {"online": True})
    hub.handle(T_SENSORS, {"temp_c": 22, "vib": 0})
    hub.handle(T_GAME, {"type": "match_start"})
    state = hub.web_state()
    state["sensors"]["temp_c"] = 0
    state["devices"]["sensor"]["online"] = False
    feed = hub.feed_since(0)["events"]
    feed[0]["data"].clear()
    assert hub.web_state()["devices"]["sensor"]["online"] is True
    assert hub.eink_state()["sensors"]["temp_c"] == 22
    assert hub.feed_since(0)["events"][0]["data"]


def test_late_recap_cannot_replace_the_next_match(monkeypatch):
    api_started = threading.Event()
    release_api = threading.Event()
    recap_finished = threading.Event()
    brain = companion.Companion()

    def slow_recap(summary):
        api_started.set()
        release_api.wait(2)
        return "A delayed recap."

    recap = brain._recap

    def observed_recap(*args):
        try:
            recap(*args)
        finally:
            recap_finished.set()

    monkeypatch.setattr(brain, "_llm_recap", slow_recap)
    monkeypatch.setattr(brain, "_recap", observed_recap)
    brain.on_match_end({"match_id": 1, "result": "win"})
    try:
        assert api_started.wait(2)
        brain.react("start")
    finally:
        release_api.set()
    assert recap_finished.wait(2)
    state = brain.snapshot()
    assert state["mood"] == "focused"
    assert state["message"] != "A delayed recap."
    assert state["last_recap"]["text"] == "A delayed recap."


def test_optional_ai_uses_runtime_settings_and_local_fallback(monkeypatch):
    done = threading.Event()
    brain = companion.Companion(get_ai_config=lambda: ("test-key", "configured-model"))
    http = Mock()
    http.post.return_value.json.return_value = {"content": [{"type": "text", "text": "Nice win."}]}
    monkeypatch.setattr(companion, "get_http_session", lambda: http)
    summary = {"match_id": 1, "result": "win", "elims": 2, "knocks": 0,
               "timeline": [], "duration_s": 120}
    assert brain._llm_recap(summary) == "Nice win."
    assert http.post.call_args.kwargs["json"]["model"] == "configured-model"
    http.post.side_effect = OSError("offline")
    brain.on_update = lambda urgent: done.set() if brain.snapshot()["last_recap"] else None
    brain.on_match_end(summary)
    assert done.wait(2)
    assert "2 elims" in brain.snapshot()["last_recap"]["text"]


def test_robot_renders_at_native_and_rotated_resolutions(desk):
    hub, _, _ = desk
    state = hub.eink_state()
    state["message"] = "word" * 50
    for size in ((800, 480), (400, 300), (480, 800)):
        image = renderer.render_image(state, size)
        assert image.mode == "RGB" and image.size == size
        assert image.getextrema() == ((0, 255), (0, 255), (0, 255))
    faces = {renderer.face_png(mood, 120) for mood in renderer.MOODS}
    assert len(faces) == 12
    assert all(Image.open(BytesIO(png)).size == (120, 120) for png in faces)

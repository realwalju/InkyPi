(() => {
    const element = id => document.getElementById(id);
    const urls = element("desk").dataset;
    const select = element("service-mode");
    const reset = element("reset");
    const modeHelp = {
        off: "MQTT listening is turned off.",
        listen: "Track games and react on the desk lights. The frame follows its schedule.",
        auto: "Show the companion during games, then return to the scheduled scene."
    };
    let writing = false;
    let version = 0;
    let savedMode = select.value;

    function setText(id, value) {
        const node = element(id);
        const text = String(value ?? "—");
        if (node.textContent !== text) node.textContent = text;
    }

    function notice(id, text) {
        setText(id, text || "");
        element(id).hidden = !text;
    }

    function connection(text, status) {
        setText("connection", text);
        element("connection").dataset.status = status;
    }

    function duration(seconds) {
        if (!Number.isFinite(seconds)) return "—";
        const total = Math.max(0, Math.round(seconds));
        return total < 60 ? `${total}s` : `${Math.floor(total / 60)}m ${total % 60}s`;
    }

    function showMatches(matches) {
        const rows = [];
        for (const match of matches) {
            const row = document.createElement("tr");
            const result = {win: "Win", loss: "Loss", ended: "Ended"}[match.result] || "Ended";
            for (const value of [match.match_id, result, match.elims, match.knocks, duration(match.duration_s)]) {
                row.insertCell().textContent = value ?? "—";
            }
            rows.push(row);
        }
        if (!rows.length) {
            const row = document.createElement("tr");
            const cell = row.insertCell();
            cell.colSpan = 5;
            cell.textContent = "No matches recorded.";
            rows.push(row);
        }
        element("matches").replaceChildren(...rows);
    }

    function showEvents(events) {
        const items = [];
        for (const event of [...events].reverse()) {
            const data = event.data || {};
            const item = document.createElement("li");
            const stamp = document.createElement("time");
            stamp.textContent = new Date(event.ts * 1000).toLocaleTimeString();
            const details = {
                game: data.type, effect: data.effect, button: data.id,
                companion: data.message, reset: "Stats cleared"
            };
            const detail = String(details[event.kind] ?? "").replaceAll("_", " ");
            item.append(stamp, [event.kind, detail].filter(Boolean).join(" · "));
            items.push(item);
        }
        if (!items.length) {
            const item = document.createElement("li");
            item.textContent = "No events received.";
            items.push(item);
        }
        element("events").replaceChildren(...items);
    }

    function render(state) {
        savedMode = state.mode;
        select.value = state.mode;
        setText("mode-help", modeHelp[state.mode]);
        const broker = state.broker ? ` · ${state.broker}` : "";
        if (state.error) connection("MQTT unavailable" + broker, "error");
        else if (state.mode === "off") connection("MQTT off", "off");
        else if (state.connected) connection("MQTT connected" + broker, "connected");
        else connection("Connecting to MQTT" + broker, "pending");
        notice("broker-error", state.error);

        const bot = state.companion || {};
        const mood = bot.mood || "neutral";
        setText("mood", mood);
        const src = urls.faceUrl.replace("MOOD", encodeURIComponent(mood));
        const robot = element("robot");
        if (robot.getAttribute("src") !== src) robot.src = src;
        setText("message", bot.message || "Waiting for a game.");
        const recap = bot.last_recap;
        notice("recap", recap && recap.text !== bot.message ? `Last recap · ${recap.text}` : "");
        for (const key of ["games", "wins", "elims", "tilts"]) setText(key, bot.session?.[key] ?? 0);
        const match = state.match || {};
        const phase = state.study_mode ? "Study mode" : state.in_match ? "Playing" :
            state.match_state === "dead" ? "Spectating" : "Lobby";
        setText("match-state", match.match_id ? `${phase} · Match ${match.match_id}` : phase);
        for (const key of ["elims", "knocks", "reboots"]) setText("match-" + key, match[key]);
        const activity = state.activity || {};
        setText("activity", activity.gaming ? "Fortnite" : activity.app || "No PC reading");
        const temp = state.sensors?.temp_c;
        setText("temperature", Number.isFinite(temp)
            ? `${temp.toFixed(1)} °C / ${(temp * 9 / 5 + 32).toFixed(1)} °F` : null);
        setText("vibration", Number.isFinite(state.sensor_age_s) ? state.vib_recent : null);
        setText("sensor-age", Number.isFinite(state.sensor_age_s)
            ? `${duration(state.sensor_age_s)} ago` : "No reading yet");
        const devices = Object.entries(state.devices || {}).map(([name, info]) =>
            `${name} (${info.online ? "online" : "offline"})`);
        setText("devices", devices.join(", ") || "No devices reported");
        showMatches(state.matches || []);
        showEvents(state.recent_events || []);
    }

    async function refresh() {
        const currentVersion = ++version;
        try {
            const response = await fetch(urls.stateUrl, {cache: "no-store"});
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const state = await response.json();
            if (currentVersion === version && !writing) render(state);
        } catch {
            if (currentVersion === version) connection("Controller unavailable", "error");
        }
    }

    async function change(url, payload, success) {
        writing = true;
        version++;
        select.disabled = reset.disabled = true;
        try {
            const response = await fetch(url, {
                method: "POST", headers: {"Content-Type": "application/json"},
                body: JSON.stringify(payload)
            });
            const result = await response.json();
            if (!response.ok || !result.ok) throw new Error(result.error || "Request failed.");
            if (payload.mode) savedMode = payload.mode;
            notice("action-status", success);
        } catch (error) {
            select.value = savedMode;
            notice("action-status", error.message || "The controller could not complete the request.");
        } finally {
            writing = false;
            await refresh();
            select.disabled = reset.disabled = false;
        }
    }

    select.addEventListener("change", () =>
        change(urls.configureUrl, {mode: select.value}, "Companion mode saved."));
    reset.addEventListener("click", () => {
        if (window.confirm("Clear recorded matches, clip markers and session counts?")) {
            change(urls.resetUrl, {}, "Recorded stats cleared.");
        }
    });
    setText("mode-help", modeHelp[savedMode]);
    select.disabled = reset.disabled = false;
    async function poll() {
        if (!writing && !document.hidden) await refresh();
        window.setTimeout(poll, 2500);
    }
    poll();
})();

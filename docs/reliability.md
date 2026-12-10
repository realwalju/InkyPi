# Reliability, status, and household notes

This build is meant to run for months without attention. This page covers what it does when something goes wrong, how to check on it, and how to post a note to the frame from a phone.

## What happens when something fails

- **Network or API outage.** A refresh that fails is retried after 1, 2, 5, 10, then every 15 minutes instead of waiting a full cycle. If one slide in the scene fails, the next one is tried, so a single broken plugin does not freeze the screen. The [Schedule](schedule.md) page marks a failing slide **Not updating** with the reason.
- **Stale screen.** If nothing has refreshed for three cycle intervals (at least two hours), the current image gets a small **Not updated since …** label in the bottom-right corner, so old weather is not mistaken for today's. The label disappears with the next successful refresh.
- **Hung plugin.** A plugin render that takes longer than 180 seconds is abandoned and reported as an error. Headless Chromium is also killed after 90 seconds. Set `render_timeout_seconds` in `device.json` to change the render limit.
- **Hung process.** The service has a systemd watchdog. If the refresh loop stops, stays busy for more than 15 minutes, or leaves three timed-out renders running, systemd restarts InkyPi within about five minutes. Existing installations pick up the watchdog and the larger memory limit for Chromium renders when `sudo bash install/update.sh` reinstalls the service file.
- **Interrupted screen update.** If InkyPi was restarted or lost power partway through redrawing the panel, it redraws the screen on its first check after starting again instead of waiting for the next cycle.
- **Power cut while saving.** Settings are written to a temporary file and renamed into place, and the previous good copy is kept as `src/config/device.json.bak`. If `device.json` is unreadable at start-up, the backup is restored and the damaged file is kept as `device.json.corrupt`.
- **After a reboot or outage,** the first refresh check runs straight away instead of after a full interval. A scene that starts or ends (a morning or evening window) also triggers a check at that minute.
- **A broken plugin or setting** no longer stops the web interface from starting. A plugin that fails to load is listed in the home page status.

## Checking on the device

The web controller works with the display unplugged. Open `http://<your-pi>.local` as usual. If the driver cannot detect the panel or times out, the home page shows **Panel unavailable · Browser preview**. Scheduled slides and **Display** actions then update the browser preview. InkyPi uses the saved panel dimensions, or 800 × 480 on a fresh installation. To resume physical updates, shut down the Pi, reconnect the panel, and start it again.

The home page shows a status line under the preview: when the display last updated, with which plugin, and whether a retry is pending. Failing plugins, MQTT connection errors, low storage, and a hot CPU are listed underneath in red.

The same information is available as JSON at `http://<your-pi>/api/health`. It returns HTTP 503 when the refresh loop is stopped or stuck, so an uptime monitor such as Uptime Kuma can watch that URL. Error messages on the home page and in `/api/health` show only the host of a failing link; API keys, private calendar links, and feed tokens are removed.

## Quiet hours

**Settings → Quiet Hours** stops scheduled refreshes in a window, for example 23:00 to 06:00. The last image stays on the panel (e-ink needs no power to hold it), and **Display** buttons and notes still update it. The first refresh after quiet hours runs when the window ends.

## Household notes

A note appears at the top of the black banner on [Today](today.md), with the time it was posted. Notes can expire after a few hours or stay until cleared.

- **Home page:** type in the **Note** box, choose how long to keep it, and select **Post**. **Clear** removes it.
- **API:** `POST /api/note` with JSON `{"text": "Dog fed 7:15", "hours": 8}`, form fields, or a plain-text body. `hours` is optional; `0` or no value keeps the note until cleared. `GET /api/note` returns the current note and `DELETE /api/note` clears it. Notes are limited to 140 characters.

If a Today slide is in a scene, posting or clearing a note refreshes the display within a minute. A note that expires is removed at its expiry time, and the screen is redrawn if Today is showing (except during quiet hours).

### iPhone or iPad Shortcut

1. In **Shortcuts**, create a shortcut with **Ask for Input** (Text, prompt "Note for the frame").
2. Add **Get Contents of URL** with URL `http://<your-pi>.local/api/note`, method **POST**, request body **JSON**, and two fields: `text` set to **Provided Input**, and `hours` (Number) set to `8`.
3. Name it "Frame note". It can be run from the share sheet, a home-screen icon, or by asking Siri.

On Android, HTTP Shortcuts or Tasker can send the same request. The web interface has no login, as before, so anyone on your Wi-Fi can post a note.

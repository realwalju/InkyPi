# Today dashboard

Today puts weather, upcoming calendar events, household reminders and notes, and up to three MQTT readings on one e-ink screen. It adapts to landscape and portrait displays and renders with Pillow, without starting a browser.

## Setup

1. Open **Today** in the InkyPi web interface.
2. Enter a title and an optional reminder. Leave the reminder blank to hide it.
3. For weather, enter latitude and longitude, choose Celsius or Fahrenheit, and optionally give the location a label. [Open-Meteo](https://open-meteo.com/en/docs) supplies current temperature, conditions, feels-like temperature, today's high and low, and maximum precipitation probability. No API key is required for this personal-use setup.
4. For upcoming events, paste up to five ICS subscription URLs, one per line. These can be the same links used in the Calendar plugin; `https://` and `webcal://` links are supported. Today shows the next three events within seven days, including recurring, all-day, and ongoing events. Ended and cancelled events are omitted.
5. Optionally enter up to three MQTT topics with labels, JSON fields, and units. Topics already seen by the listener appear as suggestions. Broker configuration is shared with [MQTT Dashboard](mqtt_dashboard.md).
6. Choose **Display** to preview on the device, or add Today to a scene on the [Schedule](schedule.md) and choose how often it gets new content. The displayed time is the time of the last render, not a live clock.

## Daily helpers

- **Heads-up line.** Short callouts from the hourly forecast for the rest of the day: when rain or snow starts and stops ("Rain 3 PM–6 PM", "Rain until 10 AM"), "Freezing by 6 AM", heat, strong gusts, a high UV index, a big temperature swing, and the sunset time. Up to three are shown, most important first. On a crowded screen the first two move onto the weather panel. Turn it off with **Heads-up line: Hide**.
- **Show tomorrow from.** Set a time such as 19:00 and, from then until midnight, Today shows tomorrow's date, forecast (high, low, conditions, chance of rain, UV), tomorrow's events, and tomorrow's heads-up callouts. Leave it blank to always show today.
- **Recurring reminders.** Write one rule per line as `when: text`:

  ```text
  Wed 18:00-23:59: Bins out tonight
  Wed 18:00-23:59 every 2 weeks from 2026-12-02: Recycling goes out too
  weekdays 07:00-08:30: Pack lunches
  Sun 20:00-09:00: Water the plants
  1st, 15th: Pay the sitter
  last: Change the HVAC filter
  ```

  *when* is `daily`, `weekdays`, `weekends`, day names (`Mon,Thu` or `Mon-Fri`), days of the month (`1st`, `15th`), or `last` for the month's last day. Add an optional time window; a window whose end is earlier than its start runs past midnight. For alternate weeks, add `every 2 weeks from` a date in a week when the reminder applies. Lines that don't match are skipped, and lines starting with `#` are comments.
- **Household note.** A note posted from the home page or a phone shortcut appears first in the banner with its time. See [household notes](reliability.md#household-notes).
- **Leave-by times.** Set **Travel time** in minutes to add "leave 8:35 AM" to today's and tomorrow's events that have a physical location. Events without a location or with a video-call link are left alone, and "leave now" appears once the time has passed.

The banner shows the note first, then active recurring reminders, then the fixed reminder, two at most. Two items share the banner in compact rows.

Weather and calendar sections can be hidden independently. Blank MQTT topics hide their readings. Today does not automatically copy settings from other plugin instances.

Set the device's **timezone** and **time format** first. Calendar times, the date header, and the weather day's boundaries use that timezone. Floating calendar times (without a timezone) are interpreted in the device timezone. A missing timezone falls back to UTC.

## Missing or unavailable data

- An unconfigured section shows a setup prompt; hide that section if it is not needed.
- A failed weather request shows **Weather unavailable** while the other sections continue to render.
- A failed calendar does not hide events from working calendars. A warning identifies incomplete results. Calendar URLs are not included in this plugin's error logs.
- MQTT readings show their age. The default stale threshold is 15 minutes. Cached readings remain visible with **Offline** when the broker is disconnected; a topic with no data shows a dash, never a made-up zero.
- Dotted JSON fields can contain numbers, text, or booleans. If the payload is an object, choose a field to display. MQTT data keeps the units supplied by its publisher; the weather temperature setting does not convert sensor values.

Long event titles, labels, and reminders are shortened to fit. Smaller displays show fewer events with a **MORE** count for the remaining entries in the three-event shortlist. This is a compact overview; the existing Calendar and MQTT Dashboard plugins remain available for full views and sensor charts.

## Offline layout preview

From the project root with development dependencies installed:

```bash
python scripts/test_plugin.py
```

This renders clearly labelled sample data at several display sizes to `mock_display_output/today/`, without accessing a calendar, MQTT broker, or weather service.

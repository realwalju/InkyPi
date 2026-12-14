# Schedule: scenes and slides

The **Schedule** page (the picture icon on the home page, or `/schedule`) controls what the frame shows and when.

- A **slide** is one configured plugin, such as "Weather" or "Family Calendar". The same plugin can appear as several slides with different settings, for example two calendars.
- A **scene** is a set of slides with a time window, such as "Morning" (weekdays 6:30–9:00 AM) or "Weekend". While a scene is on, the frame rotates through its slides.

Earlier versions called scenes *playlists* and slides *plugin instances*. Existing settings load unchanged.

## What the frame shows

At any moment the frame uses one scene:

1. Scenes that are switched off, have no slides, or have every slide paused are skipped.
2. A scene counts only on its chosen days. A window that runs past midnight (Fri 10 PM – 2 AM) belongs to the day it started, so it still runs in the early hours of Saturday.
3. When several scenes cover the same time, the one with the **shortest window** wins. A Morning scene from 6:30 to 9:00 therefore overrides an all-day Default scene.

The timeline at the top of the page shows the result for each day of the week. The scene that is on now has an **On now** badge. A scene that never wins (a shorter scene covers all of its hours) is marked on its card.

When a scene starts or ends, the frame switches at that minute. It doesn't wait for the next slide change.

## Two timers

- **Change slides every** (top of the Schedule page, also in Settings) sets how often the frame moves to the next slide of the current scene.
- **Get new content** (per slide, in its **⋯** menu) sets how often that slide fetches fresh data. Between updates the slide reuses its last picture, which saves API calls. A slide set to "every 1 hour" in a scene that changes every 15 minutes is redrawn at most once an hour.

New slides start with no update interval, so you choose one. This avoids a paid plugin such as AI Image running more often than you expect.

## Common tasks

| To | Do this |
| --- | --- |
| Add a slide | **+ Add slide** under a scene, pick a plugin, set it up, then **Add to *scene***. You return to the Schedule. |
| Reorder slides | Drag the **⋮⋮** handle, or focus it and press the up and down arrow keys. |
| Skip a slide for now | Turn off its switch. It stays in the scene, marked **Paused**. |
| Take a scene out of the schedule | Turn off the switch on the scene card. |
| Show something now | **Next slide ›** at the top, or **Show on the frame now** in a slide's **⋯** menu. |
| Refresh now | **↻ Refresh now** at the top of the Schedule page, **↻ Refresh** on the home page, or **↻** on a slide row to fetch new content right away instead of waiting for its interval. |
| Refresh in the background | **⋯** → **Refresh data without changing frame** to update a slide's cached picture and timestamp without changing what is on the screen. |
| Refresh from a script or shortcut | `POST /api/refresh` with `{}` (current/active slide), `{"plugin_id": "weather"}`, or `{"playlist": "...", "plugin_id": "...", "name": "..."}`. Add `"display": false` to update only the cache. |
| Change a slide's settings | **⋯** → **Change what it shows**. |
| Reuse a slide elsewhere | **⋯** → **Copy to a scene** (the copy gets its own name and settings) or **Move to another scene**. |
| Change a scene's hours or days | **Edit** on the scene card. **All day** covers midnight to midnight. |

Slide names may use letters, numbers and spaces, and each name is unique per plugin across all scenes, because the name is part of the cached picture's file name. When you add a slide, a free name such as "Weather 2" is suggested.

## When a slide isn't updating

If a slide's last refresh failed, its row shows **Not updating** and the reason, for example *Latitude and Longitude are required*. Open **⋯** → **Change what it shows** to fix its settings. While a slide fails, the frame moves on to the next slide in the scene, so one broken slide doesn't freeze the screen. See [reliability](reliability.md) for retries and the **Not updated since …** label.

[Quiet hours](reliability.md#quiet-hours) pause automatic changes. The timeline marks them with a dotted band.

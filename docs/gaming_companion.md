# Gaming Desk Companion

InkyPi can run the Raspberry Pi hub from the Fortnite Desk Companion project. The gaming PC sends match events over MQTT. The Pi tracks the match, changes the robot’s expression, commands the ESP32 mood light, and keeps a post-match recap. Follow the match in the web controller, on the frame, or both.

## Switch an existing EE250 desk to InkyPi

Stop the standalone hub before starting InkyPi so a single process owns the panel and sends lighting commands. On a Pi with the EE250 service installed, disable its startup service.

```bash
sudo systemctl disable --now desk-hub
```

If you started `pi/hub.py` in a terminal, stop it with Ctrl+C. Leave the MQTT broker running.

Run these commands from the InkyPi checkout containing the companion to update an existing installation and enable it at boot.

```bash
sudo bash install/update.sh
sudo systemctl enable --now inkypi
```

For a fresh installation on the project's Waveshare 7.3″ Spectra 6, run `sudo bash install/install.sh -W epd7in3e` and follow the reboot prompt. The controller also works with the display unplugged. [Display and preview status](reliability.md#checking-on-the-device)

## Connect and choose a mode

1. In InkyPi, open **API Keys**. Set `MQTT_HOST` (default `localhost`) and `MQTT_PORT` (default `1883`). For an authenticated broker set `MQTT_USERNAME` and `MQTT_PASSWORD`. The companion subscribes to the EE250 desk topics independently of the MQTT Dashboard’s `MQTT_TOPICS` setting. [Mosquitto setup](mqtt_dashboard.md)
2. For AI recaps, add `ANTHROPIC_API_KEY` and optionally `ANTHROPIC_MODEL`. Enabling this sends match statistics and the event timeline to Anthropic. With no key or when a request fails, the Pi writes the recap locally.
3. After changing credentials, run `sudo systemctl restart inkypi`. In the controller, open **Gaming Desk Companion → Open live dashboard** and choose a mode.

| Mode | Behavior |
| --- | --- |
| Off (default) | The companion listener is stopped. |
| Listen only | Track matches, update the dashboard and send ESP32 effects while the frame follows its schedule. |
| Show during matches | Also put the robot on the frame during play. The companion requests at most one frame per minute. After a match ends, it keeps the screen for a 90-second recap window, then releases it to the active schedule. |

The dashboard reflects incoming events between e-paper refreshes. **Display** in the controller still works during a match. Match summaries and clip markers are stored in `src/config/gaming_companion.db`.

## Connect the PC and ESP32 boards

Use the detector, templates and firmware from the original project. On the gaming PC, open its `pc/` folder, install `requirements.txt` and run `python detector.py --broker <PI_IP>` with the broker’s actual address. Point the EE250 sensor board and mood light at the same broker. The original detector and firmware connect anonymously. A broker requiring authentication also needs MQTT username/password support in those clients. [EE250Project setup and firmware](https://github.com/realwalju/EE250Project)

| Source | MQTT topics | Example |
| --- | --- | --- |
| Game detector | `desk/game/event`, `desk/pc/activity` | `{"type":"elim"}` on the event topic |
| Sensor board | `desk/input/button`, `desk/sensors` | `{"temp_c":23.4,"vib":2}` on the sensors topic |
| Device presence | `desk/status/<device>` | `{"online":true}` |
| InkyPi to the boards | `desk/leds/effect`, `desk/leds/base`, `desk/notify` | `{"effect":"victory"}` on the effect topic |

## Try a match without the game

Select **Show during matches** and wait for the live dashboard to connect. On the Pi with `mosquitto-clients` installed, publish a start event. The commands below assume a local broker. For a remote or authenticated broker, add the appropriate `-h`, `-p`, `-u` and `-P` options.

```bash
mosquitto_pub -q 1 -t desk/game/event -m '{"type":"match_start"}'
```

Once the dashboard shows a match in progress, publish an elimination and a win.

```bash
mosquitto_pub -q 1 -t desk/game/event -m '{"type":"elim"}'
mosquitto_pub -q 1 -t desk/game/event -m '{"type":"victory"}'
```

Look for a win with one elimination in the match history, followed by the recap. With an active scene outside quiet hours, the frame or browser preview returns to the schedule after the recap window.

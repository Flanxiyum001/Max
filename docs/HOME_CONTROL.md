# Optional smart-home control (Home Assistant)

MAX can control smart-home devices on your local network through Home Assistant's REST API. These tools are only available in verified-local desktop sessions and are never exposed to cloud models or the hosted web app.

## Beginner setup

1. **Find your Home Assistant local URL**
   - Open Home Assistant in your browser on your home network and note its private IP address and port, for example `http://192.168.1.50:8123` (or `http://127.0.0.1:8123` / `http://localhost:8123` if running on the same PC).
   - Only loopback (`127.0.0.1`, `::1`, `localhost`) and private home-network IP addresses (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`) are accepted. Public IPs and public hostnames are rejected.

2. **Create a Long-Lived Access Token in Home Assistant**
   - In Home Assistant, click your **profile** (bottom-left corner).
   - Open the **Security** tab and scroll to **Long-lived access tokens**.
   - Click **Create token**, name it `MAX`, and copy the token once.
   - Keep this token secret; never commit it to Git or paste it into chat.

3. **Add the settings to your local `.env`**
   ```ini
   MAX_HOME_URL=http://192.168.1.50:8123
   MAX_HOME_TOKEN=<your-long-lived-access-token>
   # Optional: skip per-action approval prompts in verified-local desktop sessions
   # MAX_HOME_CONTROL=auto
   ```
   If `MAX_HOME_URL` or `MAX_HOME_TOKEN` is missing, the `home.*` tools are not registered.

## Allowed devices and safety boundaries

- **Allowed domains:** `light`, `switch`, `media_player`, `scene`, `climate`, `fan`.
- **Blocked domains:** `lock`, `alarm_control_panel`, `cover`, `camera`, `script`, `automation`, and all other domains are blocked and cannot be listed or controlled.
- **Ambiguous names:** If a natural name matches two or more devices, MAX lists the matching devices and asks which one you meant instead of guessing.
- **State verification:** After every action, MAX reads the device state back from Home Assistant and reports whether the change was `confirmed` or `unconfirmed`.
- **Untrusted data:** Device names and states from Home Assistant are treated as untrusted data. `MAX_HOME_TOKEN` is never logged, displayed, or sent to any AI model.

## Tools

- `home.list_devices(domain?)` (read-only): list allowed devices and their current states.
- `home.get_state(device)` (read-only): read the current state of one device by name or `entity_id`.
- `home.turn_on(device)` (effectful): turn on an allowed device.
- `home.turn_off(device)` (effectful): turn off an allowed device.
- `home.set_light(device, brightness?, color_temp_kelvin?)` (effectful): set light brightness (`0–100`) and/or color temperature in Kelvin.
- `home.media(device, action, volume?, muted?)` (effectful): control a `media_player` (`play`, `pause`, `volume`, `mute`, `on`, `off`).
- `home.run_scene(scene)` (effectful): activate a Home Assistant `scene`.

Each effectful operation requires owner approval by default. Setting `MAX_HOME_CONTROL=auto` skips approval only for the `home.*` tools in verified-local desktop sessions.

# Home Assistant on a Crestron TSW-770

Shows a Home Assistant dashboard full screen on a Crestron touch panel, and connects the panel's buttons, sensors and microphone to Home Assistant. No Crestron processor and no changed firmware needed.

- **Dashboard without browser bars.** Also solves Home Assistant getting stuck on its logo: Crestron apps have no `localStorage`, so this project provides it. Your login is remembered.
- **Buttons.** The six buttons (Power, Home, Lights, Up, Down, Microphone) become `input_button` helpers you can use in automations.
- **Proximity and light sensor** as helpers in Home Assistant.
- **Dimming.** In the dark the screen dims in small steps and returns to normal brightness when someone comes near or touches it.
- **Dark mode** follows the light in the room, on the panel only.
- **Assist** (optional). Press Microphone and talk to your Assist pipeline through the panel's microphone and speaker. This runs over SIP on your own network, not through Crestron's voice service.

This is a hobby project, not affiliated with Crestron or Home Assistant.

## Tested with

| | |
|---|---|
| Panel | TSW-770, firmware 4.0.8 (Android 12), application mode User Project |
| Home Assistant | 2026.12.4, Home Assistant OS |
| Connection | HTTPS with a valid certificate |

Other panels and plain HTTP have not been tested.

## How it works

1. A small app (`app/`) runs on the panel. It waits until Home Assistant is reachable and then opens `/local/crestron/panel.html` there.
2. That page (`www/crestron/`) loads your dashboard in an iframe, reads the panel's signals and passes them to Home Assistant using the login of the dashboard. MQTT or a separate token is not needed.
3. For Assist, a custom integration (`custom_components/crestron_assist/`) calls the panel over SIP after you press Microphone. The panel answers, and the normal Assist pipeline runs on that call.

## Installation

You need [Node.js](https://nodejs.org) on your computer, access to the Home Assistant `config` folder, and a login for the panel.

### 1. Build the app

```bash
git clone https://github.com/WTHStefan/crestron-ha-panel.git
cd crestron-ha-panel
npm install
cp app/config.example.js app/config.js
```

Put your own Home Assistant address and dashboard path in `app/config.js`, then build:

```bash
npm run build
```

This creates `archive/crestron-ha-panel.ch5z`. It also copies Crestron's library `cr-com-lib.js` to `www/crestron/`. That library has its own license and is therefore not in this repository.

### 2. Copy the files to Home Assistant

| From this repository | To Home Assistant |
|---|---|
| `www/crestron/` (after building) | `config/www/crestron/` |
| `packages/crestron_panel.yaml` | `config/packages/` |
| `custom_components/crestron_assist/` (optional) | `config/custom_components/crestron_assist/` |

If you don't use packages yet, add this to `configuration.yaml`:

```yaml
homeassistant:
  packages: !include_dir_named packages
```

If `config/www` did not exist before, Home Assistant only serves it after a restart.

**With Assist:** uncomment the last lines of `crestron_panel.yaml` and fill in the IP address of the panel.

**Without Assist:** set `assist: false` in `www/crestron/config.js`.

Check the configuration and restart Home Assistant. Then set the three sliders once, because they start at their lowest value:

| Helper | Meaning | Good start |
|---|---|---|
| `input_number.crestron_panel_dim_level` | Brightness when dimmed; 100 turns dimming off | 10 |
| `input_number.crestron_panel_dark_threshold` | At or below this light level it counts as dark | 3 |
| `input_number.crestron_panel_dim_delay` | Seconds without proximity before dimming | 30 |

### 3. Install the app on the panel

Set the application mode to **User Project** on the panel's web page (`https://<panel-ip>`). Then run, with the panel's IP address:

```bash
npx ch5-cli deploy -p -H <panel-ip> -t touchscreen archive/crestron-ha-panel.ch5z --slow-mode
```

The command asks for the user name and password of the panel. The panel then restarts its interface and shows the Home Assistant login. Log in and choose to stay logged in.

Tip: create a separate Home Assistant user without administrator rights for the panel.

## Using the buttons

Every press updates the matching `input_button`. Example:

```yaml
triggers:
  - trigger: state
    entity_id: input_button.crestron_panel_lights
    not_from: unavailable
    not_to: [unavailable, unknown]
actions:
  - action: light.toggle
    target:
      area_id: living_room
```

## Options

`www/crestron/config.js`:

| Option | Meaning |
|---|---|
| `prefix` | Start of the helper names. Use a different one for your own naming, and change the names in the package too. |
| `browserId` | The ID the panel gets in [Browser Mod](https://github.com/thomasloven/hass-browser_mod), if you use that. |
| `assist` | Whether the Microphone button starts an Assist conversation. |

`crestron_assist:` in YAML (only `host` and `trigger` are required):

| Option | Default | Meaning |
|---|---|---|
| `host` | | IP address of the panel |
| `trigger` | | Entity that starts a conversation |
| `pipeline` | preferred pipeline | ID of an Assist pipeline |
| `device_id` | | Device to pass to Assist |
| `port` | 5060 | SIP port of the panel |
| `volume` | 2.0 | Microphone amplification |
| `auto_gain` | 15 | Automatic gain, 0 to 31 |
| `noise_suppression` | 2 | Noise suppression, 0 to 4 |

## Security

- Files in `config/www` can be read by anyone who can reach your Home Assistant, without logging in. Don't put passwords or tokens in them.
- The panel answers calls automatically only during the 10 seconds after a press on Microphone. It does not check who is calling, so another device on your network could be answered in that window.
- Anyone standing at the panel can use Assist. Check which entities you [expose](https://www.home-assistant.io/voice_control/voice_remote_expose_devices/), especially locks and alarms.

## Troubleshooting

| Problem | What to check |
|---|---|
| Android error page or "404" | Are the files in `config/www/crestron/`, including `cr-com-lib.js`? Then restart the panel. |
| Changes in `www/crestron` have no effect | Restart the panel. The app then opens the page with a new version number and skips the cache. |
| Buttons do nothing | Do the helpers exist, and do their names start with `prefix`? |
| Screen dims while the lights are on | Lower the dark threshold. |
| Assist does not connect | Is `host` correct, and can Home Assistant reach the panel on UDP port 5060? See the Home Assistant log for `crestron_assist`. |

Known limitations: the panel ignores standard SIP auto-answer headers, so its ringtone is hidden by muting the audio until the call is answered. Dark mode uses internal functions of the Home Assistant frontend and may stop working after an update.

## Development

```bash
npm test
```

`test/server.py` is a small mock of Home Assistant for trying the page in a normal browser.

## License

[MIT](LICENSE). This does not cover Crestron's libraries, which are downloaded by `npm install`.

# Android Fleet Control

Desktop control panel, PC agent, serverless backend and a mobile remote for a fleet of USB-connected Android phones driven over ADB.

The code is derived from a system we built and ran in production: **2 Windows PCs, each with a rack of Android phones**, which ran scheduled browser tasks all day and were watched and controlled from a phone. This repository is a cleaned-up, generic version: site-specific logic and private configuration are removed, and the device/URL/group settings are config-driven.

## Components

| Path | Tech | What it does |
|---|---|---|
| `fleet_app.py` | Python, tkinter, ADB | The desktop panel on each fleet PC. Discovers devices, keeps their order and friendly names, shows live health (real battery, charging, temperature). Opens a URL on N devices at once, one thread per device. Runs "keep page active" automation (randomized scroll gestures, browser tab rotation). Runs scheduled tasks inside a time window, keeps the task history, reboots one or all devices. Takes remote commands from `fleet_commands.json` and publishes `fleet_state.json`. |
| `agent.py` | Python stdlib (+ optional `firebase-admin`) | Runs next to the panel. Pushes the fleet state to the backend every 30 s, sends a heartbeat, receives commands (HTTP polling or Firebase RTDB). Handles PC-level commands itself: restart ADB, restart the app, reboot the PC. |
| `worker/` | Cloudflare Worker + Durable Object | Backend. Fleet state and per-fleet command queues live in one Durable Object. Optional bearer-token auth and an optional Firebase command transport. |
| `mobile/App.js` | React Native | Remote control: fleet and PC online status, per-device health, reboot, scheduling on one or all fleets, task list with cancel and delete. |
| `scripts/` | Python | CLI helpers: run one task on many devices in parallel (`run_automation.py`) and multi-step or split-group scenarios (`group_task.py`). |

## Architecture

```
  mobile/App.js                         Cloudflare
  ┌──────────────┐  POST /fleet/cmd    ┌─────────────────────────────┐
  │ fleets       │ ──────────────────▶ │ Worker                      │
  │ devices      │                     │   └─ Durable Object FleetHub│
  │ schedule     │ ◀────────────────── │      state{fleetN}          │
  │ tasks        │  GET /fleet/state   │      queue{fleetN}          │
  └──────────────┘                     └─────────────────────────────┘
                                          ▲ POST /fleet/state  │ GET /fleet/commands
                                          │ (every 30 s)       ▼ (or Firebase RTDB)
                     ┌────────────────────────────────────────────────────┐
  fleet PC 1, PC 2   │ agent.py                                           │
                     │   │ fleet_state.json ▲      ▼ fleet_commands.json  │
                     │ fleet_app.py  (tkinter)                            │
                     │   ├─ health monitor thread                         │
                     │   ├─ scheduler tick (1 s) per group                │
                     │   └─ 1 worker thread per device ──ADB/USB──▶ 10-20 phones
                     └────────────────────────────────────────────────────┘
```

The panel and the agent only share two small JSON files, so either one can be restarted without touching the other. The agent replaces the command file atomically (`os.replace`), and the panel ignores any command whose `ts` is not newer than the last one it handled.

## Engineering notes

- **Browser tab detection without root or a browser API.** The panel runs `uiautomator dump` on the device and parses the XML. It reads the tab count from the `tab_switcher_button` node and the current URL from `url_bar` or `location_bar_edit_text`. To switch to tab N, it taps the centre of the tab-switcher bounds, dumps the UI again and taps the N-th `card_view`. If any of that fails, it swipes horizontally on the toolbar instead.
- **One thread per device, a timeout on every ADB call.** `adb_run` wraps every call in `subprocess.run(timeout=…)`. Workers wait on a per-group `threading.Event` instead of `sleep`, so STOP takes effect immediately. A hung or unplugged phone only stalls its own thread, never the fleet or the UI. Each run gets a fresh Event, so a late `set()` from an earlier run cannot kill new workers.
- **Staggered start.** Scheduled runs give each device a random entry delay (30–180 s by default) instead of hitting the network and the USB hub at the same instant. Every run starts from a clean browser: force-stop, then saved tabs removed.
- **Real temperature from three sources.** The panel tries `dumpsys thermalservice` (skin sensor) first, then `/sys/class/thermal/thermal_zone*` (millidegrees), then the battery sensor. Vendors expose temperature differently, and the battery sensor alone lags by minutes. Battery level and charging state come from `dumpsys battery`.
- **Time-window scheduler.** Each group has a queue ticked once a second. A task fires when its window opens, on tomorrow's date if the start time has already passed. It is stopped and its browsers are closed when the window closes, including windows that cross midnight. Pending tasks are saved to `tasks.json` and restored after a restart.
- **Hosting moved from Render + Firebase to a Durable Object.** The first backend was a small web service on Render's free tier. The agents pushed state every 5 s, and the service mirrored every state into Firebase Realtime Database. Constant polling used up the free instance hours, and the state mirror alone produced about 3.6 GB of Firebase egress a month. The Worker now keeps state in memory in one Durable Object, which persists it to its own storage. The agents push every 30 s and the phone reads directly from the Worker. That brought the hosting cost to zero. Firebase remains an optional command transport.

## Run

**Fleet PC** (Windows or Linux, `adb` in `PATH`, USB debugging enabled on the phones):
```bash
cp fleet_config.example.json fleet_config.json     # groups, timezone, browser package
cp agent_config.example.json agent_config.json     # server_url, fleet_id, api_token
python fleet_app.py
python agent.py
```
Tab clearing between runs uses `su`. On non-rooted devices, set `"clear_tabs_with_root": false`.

**Backend**
```bash
cd worker
wrangler secret put API_TOKEN        # optional but recommended
wrangler deploy
curl -H "Authorization: Bearer $TOKEN" https://fleet-control.<you>.workers.dev/fleet/state?id=fleet1
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"fleet":"all","cmd":"reboot_all"}' https://fleet-control.<you>.workers.dev/fleet/cmd
```

**Mobile app**: see [`mobile/README.md`](mobile/README.md).

**CLI helpers**
```bash
python scripts/run_automation.py --task screenshot --devices all
python scripts/group_task.py --scenario custom --file scenarios/my_scenario.json
```

### Commands
| Command | Handled by | Data |
|---|---|---|
| `schedule` | panel | `group`, `url`, `t_start`, `t_end` (HH:MM) |
| `start` / `stop` | panel | `group` (`stop` accepts `"all"`), optional `url` |
| `set_url` | panel | `group`, `url` |
| `cancel_task` / `delete_task` | panel | `group`, `url`, `t_start` |
| `reboot_device` / `reboot_all` / `refresh_devices` | panel | `serial` for `reboot_device` |
| `restart_adb` / `restart_app` / `reboot_pc` | agent | none |

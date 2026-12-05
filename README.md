# Android Fleet Control: desktop app + cloud backend for many phones over ADB

A Windows/Linux desktop control panel for a fleet of Android devices, plus a serverless backend, so that **several fleet PCs can be monitored and controlled remotely** from a phone or a dashboard.

This is a cleaned-up, generic version of a system I built and ran in production: 2 PCs with racks of USB-connected Android phones, controlled remotely.

## Components
| Part | Tech | What it does |
|---|---|---|
| `fleet_app.py` | Python, tkinter, ADB | Auto-discovers devices, keeps friendly names and shows a live table (model, Android version, battery, charging, **real temperature**). Runs bulk actions on selected devices in parallel threads: open a URL, run a shell command, take screenshots, reboot. Warns when a device overheats. |
| `agent.py` | Python stdlib | Runs on each fleet PC. Pushes health state to the cloud every 30 s, pulls the command queue, and handles PC-level commands (restart ADB, reboot the PC). |
| `worker/` | Cloudflare Worker + Durable Object | A single source of truth: fleet state, per-fleet command queues and bearer-token auth. There is no VPS and no database. |

```
phone / dashboard ──POST /fleet/cmd──▶ Cloudflare Worker ──▶ Durable Object (state + queues)
                                                                   ▲            │
                                              POST /fleet/state    │            │ GET /fleet/commands
                                                              agent.py (PC 1, PC 2 …)
                                                                   │ fleet_commands.json / fleet_state.json
                                                              fleet_app.py ──ADB──▶ 10–20 phones per PC
```

## Engineering notes
- **Temperature is read from three sources**: `dumpsys thermalservice`, then `/sys/class/thermal/thermal_zone*`, then the battery sensor. Vendors expose it differently, and the battery sensor alone lags by minutes.
- **Every device action runs in its own thread with timeouts**, so one hung phone never blocks the fleet or the UI.
- **An earlier version polled a Render server every 5 s and wrote every state into Firebase**: it used up the free-tier hours and moved 3.6 GB of outbound traffic. Moving to a Durable Object with a 30 s push interval brought the hosting cost to zero.
- The GUI and the agent talk through two small JSON files. Either one can restart without affecting the other.

## Run
```bash
# PC with phones (USB debugging on, adb in PATH)
python fleet_app.py
set FLEET_SERVER=https://fleet-control.<you>.workers.dev & set FLEET_ID=fleet1 & set FLEET_TOKEN=...
python agent.py

# backend
cd worker && wrangler secret put FLEET_TOKEN && wrangler deploy
curl -H "Authorization: Bearer $T" -d '{"fleet":"all","cmd":"screenshot"}' https://fleet-control.<you>.workers.dev/fleet/cmd
```

# Mobile remote control (React Native)

`App.js` is the single-screen app used to watch and control the fleets from a phone:
fleet and PC status, a per-device health table (battery, charging, temperature, reboot),
scheduling a task with a time window on one or all fleets, and the task list with cancel and delete.

## Setup
```bash
npx @react-native-community/cli init FleetControl
cd FleetControl
npm install react-native-linear-gradient
cp ../mobile/App.js ./App.js        # replace the generated App
npx react-native run-android
```

Edit the constants at the top of `App.js`:

| Constant | Meaning |
|---|---|
| `SERVER` | URL of the deployed Worker (`worker/`) |
| `API_TOKEN` | the Worker's `API_TOKEN` secret (empty if you did not set one) |
| `TZ_OFFSET_HOURS` | fleet clock, same as `tz_offset_hours` in `fleet_config.json` |
| `FLEETS` | fleet ids, same as `FLEET_IDS` in `wrangler.toml` |
| `GROUPS` | task groups, same ids as `groups` in `fleet_config.json` |

The app only talks to the Worker: `GET /fleet/state?id=…` every 5 s and `POST /fleet/cmd`.

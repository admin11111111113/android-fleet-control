"""
agent.py - connects a fleet PC to the cloud backend (worker/).

- pushes fleet_state.json to POST /fleet/state every 30 s
- polls GET /fleet/commands and hands each new command to fleet_app.py
  through fleet_commands.json (PC-level commands are handled here)
Several fleet PCs can share one backend: each has its own FLEET_ID.
"""
import json, os, subprocess, time, urllib.request
from pathlib import Path

BASE = Path(__file__).parent
SERVER = os.environ.get("FLEET_SERVER", "https://<your-worker>.workers.dev")
FLEET_ID = os.environ.get("FLEET_ID", "fleet1")
TOKEN = os.environ.get("FLEET_TOKEN", "")
STATE_FILE, CMD_FILE = BASE / "fleet_state.json", BASE / "fleet_commands.json"


def call(method, path, body=None):
    req = urllib.request.Request(f"{SERVER}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def handle(cmd):
    name = cmd.get("cmd")
    print(time.strftime("%H:%M:%S"), "command:", name, flush=True)
    if name == "restart_adb":
        subprocess.run(["adb", "kill-server"]); time.sleep(2); subprocess.run(["adb", "start-server"])
    elif name == "reboot_pc":
        subprocess.Popen(["shutdown", "/r", "/t", "10"] if os.name == "nt" else ["sudo", "reboot"])
    else:                                       # device-level -> GUI app
        CMD_FILE.write_text(json.dumps({**cmd, "ts": time.time()}), "utf-8")


def main():
    last_push = 0
    while True:
        try:
            if time.time() - last_push > 30 and STATE_FILE.exists():
                call("POST", "/fleet/state", {"fleet": FLEET_ID, "state": json.loads(STATE_FILE.read_text("utf-8"))})
                last_push = time.time()
            for cmd in call("GET", f"/fleet/commands?fleet={FLEET_ID}").get("commands", []):
                handle(cmd)
        except Exception as e:
            print("agent:", e, flush=True)
        time.sleep(3)


if __name__ == "__main__":
    main()

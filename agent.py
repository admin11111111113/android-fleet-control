"""
agent.py - fleet PC agent

Runs next to fleet_app.py on every fleet PC and connects it to the cloud backend:

  * pushes fleet_state.json (written by fleet_app.py) to  POST {SERVER_URL}/fleet/state
  * sends a heartbeat to                                   POST {SERVER_URL}/fleet/ping
  * receives remote commands and either handles them itself (PC-level commands)
    or hands them to fleet_app.py through fleet_commands.json

Command transport (pick one in agent_config.json):
  * HTTP polling  - GET {SERVER_URL}/fleet/commands?id=FLEET_ID   (default, no extra deps)
  * Firebase RTDB - listen on {FLEET_ID}/commands                  (set firebase_cred + firebase_db_url,
                                                                    needs `pip install firebase-admin`)

Configuration: agent_config.json next to this file, or environment variables
FLEET_SERVER_URL, FLEET_ID, FLEET_API_TOKEN.
"""
import json
import os
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE_DIR        = Path(__file__).parent
CONFIG_FILE     = BASE_DIR / "agent_config.json"
FLEET_CMD_FILE   = BASE_DIR / "fleet_commands.json"
FLEET_STATE_FILE = BASE_DIR / "fleet_state.json"


def load_config():
    cfg = {
        "server_url": "https://fleet-control.example.workers.dev",
        "fleet_id": "fleet1",
        "api_token": "",
        "firebase_cred": "",          # path to a service-account JSON (optional)
        "firebase_db_url": "",        # https://<project>-default-rtdb.firebaseio.com (optional)
        "restart_script": "start_fleet.bat",
        "state_interval_sec": 30,
        "ping_interval_sec": 10,
        "poll_interval_sec": 3,
    }
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    cfg["server_url"] = os.environ.get("FLEET_SERVER_URL", cfg["server_url"]).rstrip("/")
    cfg["fleet_id"]   = os.environ.get("FLEET_ID", cfg["fleet_id"])
    cfg["api_token"]  = os.environ.get("FLEET_API_TOKEN", cfg["api_token"])
    return cfg


CFG        = load_config()
FLEET_ID   = CFG["fleet_id"]
SERVER_URL = CFG["server_url"]
TAG        = "[AGENT {}]".format(FLEET_ID)


def log(msg):
    print("{} [{}] {}".format(TAG, datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ─── Firebase (optional) ─────────────────────────────────────────────────────

FB_OK = False
cmd_ref = state_ref = None
if CFG["firebase_cred"] and CFG["firebase_db_url"]:
    try:
        import firebase_admin
        from firebase_admin import credentials, db as fdb
        cred_path = Path(CFG["firebase_cred"])
        if not cred_path.is_absolute():
            cred_path = BASE_DIR / cred_path
        firebase_admin.initialize_app(credentials.Certificate(str(cred_path)),
                                      {"databaseURL": CFG["firebase_db_url"]})
        cmd_ref   = fdb.reference("{}/commands".format(FLEET_ID))
        state_ref = fdb.reference("{}/state".format(FLEET_ID))
        FB_OK = True
        log("Firebase connected")
    except Exception as e:
        log("Firebase unavailable, falling back to HTTP polling: {}".format(e))


# ─── HTTP helpers ────────────────────────────────────────────────────────────

def http(method, path, payload=None, timeout=5):
    headers = {"Content-Type": "application/json"}
    if CFG["api_token"]:
        headers["Authorization"] = "Bearer " + CFG["api_token"]
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(SERVER_URL + path, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


# ─── PC-level commands ───────────────────────────────────────────────────────

def reboot_pc():
    log("rebooting the PC in 5 s")
    if os.name == "nt":
        subprocess.Popen(["shutdown", "/r", "/t", "5"])
    else:
        subprocess.Popen(["sudo", "shutdown", "-r", "+0"])


def restart_adb():
    subprocess.run(["adb", "kill-server"], capture_output=True, timeout=15)
    time.sleep(2)
    subprocess.run(["adb", "start-server"], capture_output=True, timeout=30)
    log("ADB restarted")


def restart_app():
    script = BASE_DIR / CFG["restart_script"]
    if not script.exists():
        log("restart script not found: {}".format(script.name))
        return
    if os.name == "nt":
        subprocess.Popen(["cmd", "/c", str(script)], creationflags=0x08000000)  # CREATE_NO_WINDOW
    else:
        subprocess.Popen(["sh", str(script)])
    log("fleet app restarting")


AGENT_COMMANDS = {
    "reboot_pc":   reboot_pc,
    "restart_adb": restart_adb,
    "restart_app": restart_app,
}


def execute_cmd(data):
    """PC-level commands run here; everything else goes to fleet_app.py."""
    cmd = data.get("cmd", "")
    log("command: {} {}".format(cmd, {k: v for k, v in data.items() if k != "cmd"}))
    if cmd in AGENT_COMMANDS:
        threading.Thread(target=AGENT_COMMANDS[cmd], daemon=True).start()
        return
    try:
        # Normalize times (HH.MM -> HH:MM) and stamp a monotonic ts the app can compare
        fixed = {**data, "ts": time.time()}
        for key in ("t_start", "t_end"):
            if fixed.get(key):
                fixed[key] = str(fixed[key]).replace(".", ":")
        tmp = FLEET_CMD_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(fixed, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, FLEET_CMD_FILE)   # atomic: the app never reads half a file
    except Exception as e:
        log("cannot write fleet_commands.json: {}".format(e))
    # The command file holds one command and fleet_app polls it every 2 s:
    # give the app time to pick it up before the next one overwrites it.
    time.sleep(2.5)


# ─── Loops ───────────────────────────────────────────────────────────────────

def send_state():
    if not FLEET_STATE_FILE.exists():
        return
    try:
        state = json.loads(FLEET_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    state["_ts"] = int(time.time())        # lets the mobile app detect an offline PC
    state["_agent"] = FLEET_ID
    if FB_OK:
        try:
            state_ref.set(state)
        except Exception as e:
            log("Firebase state error: {}".format(e))
    try:
        http("POST", "/fleet/state", {"fleet": FLEET_ID, "state": state})
    except Exception:
        pass


def state_loop():
    while True:
        send_state()
        time.sleep(CFG["state_interval_sec"])


def ping_loop():
    while True:
        try:
            http("POST", "/fleet/ping", {"fleet": FLEET_ID, "ts": int(time.time()), "status": "online"})
        except Exception:
            pass
        time.sleep(CFG["ping_interval_sec"])


def listen_firebase():
    processed = set()
    log("listening on Firebase")
    while True:
        try:
            cmds = cmd_ref.get() or {}
            for key, data in cmds.items():
                if key not in processed:
                    processed.add(key)
                    execute_cmd(data)
                    cmd_ref.child(key).delete()
        except Exception as e:
            log("Firebase error: {}".format(e))
        time.sleep(2)


def poll_http():
    log("polling {}/fleet/commands".format(SERVER_URL))
    while True:
        try:
            resp = http("GET", "/fleet/commands?id={}".format(FLEET_ID)) or {}
            for data in resp.get("commands", []):
                execute_cmd(data)
        except Exception:
            pass
        time.sleep(CFG["poll_interval_sec"])


def main():
    log("starting, server {}".format(SERVER_URL))
    threading.Thread(target=listen_firebase if FB_OK else poll_http, daemon=True).start()
    threading.Thread(target=state_loop, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    log("running, Ctrl+C to stop")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()

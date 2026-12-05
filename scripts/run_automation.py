"""
run_automation.py - run one task on one or many devices in parallel.

Usage:
    python scripts/run_automation.py --task open_site --site example.com --devices all
    python scripts/run_automation.py --task install_apk --apk app.apk --devices SERIAL1,SERIAL2
    python scripts/run_automation.py --task screenshot --devices SERIAL1
    python scripts/run_automation.py --task shell --command "getprop ro.build.version.release"

Devices come from devices/devices.json:
    {"devices": [{"serial": "...", "name": "rack1-01", "status": "online"}, ...]}
"""

import argparse
import subprocess
import threading
import json
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).parent.parent
RESULTS_DIR = BASE_DIR / "results"
LOGS_DIR = BASE_DIR / "logs"
DEVICES_FILE = BASE_DIR / "devices" / "devices.json"


def load_devices() -> list[dict]:
    """Load the device list from devices.json"""
    with open(DEVICES_FILE, encoding="utf-8") as f:
        return json.load(f)["devices"]


def get_target_devices(selector: str, all_devices: list[dict]) -> list[dict]:
    """Select devices: 'all' (online only) or 'serial1,serial2'"""
    if selector == "all":
        return [d for d in all_devices if d["status"] == "online"]
    serials = [s.strip() for s in selector.split(",")]
    return [d for d in all_devices if d["serial"] in serials]


def adb(serial: str, *args) -> subprocess.CompletedProcess:
    """Run an adb command on one device"""
    cmd = ["adb", "-s", serial] + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


# ─── TASKS ───────────────────────────────────────────────────────────────────

def task_open_site(device: dict, site: str, result: dict):
    """Open a URL in the browser and take a screenshot of the result"""
    serial = device["serial"]
    url = f"https://{site}" if not site.startswith("http") else site

    print(f"[{serial}] Opening {url}")
    r = adb(serial, "shell", "am", "start", "-a", "android.intent.action.VIEW",
            "-d", url, "com.android.chrome")

    time.sleep(3)  # let the page load

    ts = datetime.now().strftime("%H%M%S")
    remote = f"/sdcard/fleet_{ts}.png"
    safe = "".join(c if c.isalnum() else "_" for c in site)[:40]
    local = RESULTS_DIR / f"{serial}_{safe}_{ts}.png"

    adb(serial, "shell", "screencap", "-p", remote)
    adb(serial, "pull", remote, str(local))
    adb(serial, "shell", "rm", remote)

    result["status"] = "ok" if r.returncode == 0 else "error"
    result["screenshot"] = str(local)
    result["log"] = r.stderr or r.stdout


def task_install_apk(device: dict, apk_path: str, result: dict):
    """Install (or reinstall) an APK"""
    serial = device["serial"]
    print(f"[{serial}] Installing {apk_path}")

    r = adb(serial, "install", "-r", apk_path)
    result["status"] = "ok" if r.returncode == 0 else "error"
    result["log"] = r.stdout + r.stderr


def task_screenshot(device: dict, result: dict):
    """Take a screenshot of the current screen"""
    serial = device["serial"]
    ts = datetime.now().strftime("%H%M%S")
    remote = f"/sdcard/fleet_shot_{ts}.png"
    local = RESULTS_DIR / f"{serial}_shot_{ts}.png"

    adb(serial, "shell", "screencap", "-p", remote)
    r = adb(serial, "pull", remote, str(local))
    adb(serial, "shell", "rm", remote)

    result["status"] = "ok" if r.returncode == 0 else "error"
    result["screenshot"] = str(local)


def task_run_shell(device: dict, command: str, result: dict):
    """Run an arbitrary shell command"""
    serial = device["serial"]
    print(f"[{serial}] Shell: {command}")
    r = adb(serial, "shell", command)
    result["status"] = "ok" if r.returncode == 0 else "error"
    result["output"] = r.stdout
    result["log"] = r.stderr


# ─── DISPATCH ────────────────────────────────────────────────────────────────

TASK_MAP = {
    "open_site": task_open_site,
    "install_apk": task_install_apk,
    "screenshot": task_screenshot,
    "shell": task_run_shell,
}


def run_on_device(device: dict, task_fn, kwargs: dict, results: dict):
    """Run a task on one device (called in its own thread)"""
    serial = device["serial"]
    result = {"device": serial, "name": device.get("name", serial),
              "started_at": datetime.now().isoformat()}
    try:
        task_fn(device, **kwargs, result=result)
    except Exception as e:
        result["status"] = "exception"
        result["log"] = str(e)
        print(f"[{serial}] ERROR: {e}")
    finally:
        result["finished_at"] = datetime.now().isoformat()
        results[serial] = result
        print(f"[{serial}] Done, status: {result.get('status')}")


def run_parallel(devices: list[dict], task_fn, kwargs: dict) -> dict:
    """Run a task on all devices in parallel, one thread per device"""
    results = {}
    threads = []

    for device in devices:
        t = threading.Thread(target=run_on_device, args=(device, task_fn, kwargs, results))
        threads.append(t)
        t.start()

    for t in threads:
        t.join()

    return results


def save_report(results: dict, task_name: str):
    """Save a JSON report"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = LOGS_DIR / f"report_{task_name}_{ts}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\nReport saved: {path}")
    return path


# ─── ENTRY POINT ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Android fleet: run a task on devices")
    parser.add_argument("--task", required=True, choices=TASK_MAP.keys(), help="Task type")
    parser.add_argument("--devices", default="all", help="'all' or 'serial1,serial2'")
    parser.add_argument("--site", help="URL for open_site")
    parser.add_argument("--apk", help="APK path for install_apk")
    parser.add_argument("--command", help="Shell command for shell")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(exist_ok=True)
    LOGS_DIR.mkdir(exist_ok=True)

    all_devices = load_devices()
    devices = get_target_devices(args.devices, all_devices)

    if not devices:
        print("No matching devices. Check devices/devices.json")
        return

    print(f"\nTask: {args.task}")
    print(f"Devices ({len(devices)}): {[d['serial'] for d in devices]}\n")

    task_fn = TASK_MAP[args.task]
    kwargs = {}
    if args.site:    kwargs["site"] = args.site
    if args.apk:     kwargs["apk_path"] = args.apk
    if args.command: kwargs["command"] = args.command

    results = run_parallel(devices, task_fn, kwargs)
    save_report(results, args.task)

    ok = sum(1 for r in results.values() if r.get("status") == "ok")
    print(f"\nResult: {ok}/{len(devices)} devices succeeded")


if __name__ == "__main__":
    main()

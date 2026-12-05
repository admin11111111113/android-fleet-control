"""
group_task.py - multi-step scenarios across device groups.

  - run one scenario on every device at once
  - give different groups of devices different jobs
  - run a custom multi-step scenario from a JSON file

Examples:
    # every device walks through the URL list in sites/sites.json
    python scripts/group_task.py --scenario site_crawl

    # group A installs an APK while group B takes screenshots
    python scripts/group_task.py --scenario split_groups --apk app.apk

    # custom scenario from a file
    python scripts/group_task.py --scenario custom --file scenarios/my_scenario.json
"""

import json
import time
import threading
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Callable

BASE_DIR = Path(__file__).parent.parent
RESULTS_DIR = BASE_DIR / "results"
LOGS_DIR = BASE_DIR / "logs"


def load_json(path: Path) -> dict | list:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def adb(serial: str, *args, timeout: int = 60) -> str:
    """Run an adb command, return stdout"""
    result = subprocess.run(
        ["adb", "-s", serial] + list(args),
        capture_output=True, text=True, timeout=timeout
    )
    return result.stdout.strip()


# ─── BASIC ACTIONS ───────────────────────────────────────────────────────────

def action_open_url(serial: str, url: str) -> dict:
    adb(serial, "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", url)
    time.sleep(2)
    return {"action": "open_url", "url": url, "status": "ok"}


def action_screenshot(serial: str, label: str = "shot") -> dict:
    ts = datetime.now().strftime("%H%M%S")
    remote = f"/sdcard/fleet_{label}_{ts}.png"
    local = RESULTS_DIR / f"{serial}_{label}_{ts}.png"
    adb(serial, "shell", "screencap", "-p", remote)
    adb(serial, "pull", remote, str(local))
    adb(serial, "shell", "rm", remote)
    return {"action": "screenshot", "file": str(local), "status": "ok"}


def action_install_apk(serial: str, apk: str) -> dict:
    out = adb(serial, "install", "-r", apk, timeout=120)
    ok = "Success" in out
    return {"action": "install_apk", "apk": apk, "status": "ok" if ok else "error", "log": out}


def action_shell(serial: str, cmd: str) -> dict:
    out = adb(serial, "shell", cmd)
    return {"action": "shell", "cmd": cmd, "output": out, "status": "ok"}


def action_wait(serial: str, seconds: int) -> dict:
    time.sleep(seconds)
    return {"action": "wait", "seconds": seconds, "status": "ok"}


ACTION_MAP: dict[str, Callable] = {
    "open_url":    action_open_url,
    "screenshot":  action_screenshot,
    "install_apk": action_install_apk,
    "shell":       action_shell,
    "wait":        action_wait,
}


# ─── SCENARIOS ───────────────────────────────────────────────────────────────

def scenario_site_crawl(devices: list[dict], sites: list[dict]) -> dict:
    """Every device visits every URL from the list, one URL at a time, in parallel"""
    all_results = {}

    for site in sites:
        url = site["url"]
        name = site["name"]
        print(f"\n--- {name} ({url}) ---")

        step_results = {}
        threads = []

        def visit(device, u=url, n=name):
            serial = device["serial"]
            r = {}
            try:
                r["open"]       = action_open_url(serial, u)
                r["screenshot"] = action_screenshot(serial, n.replace(" ", "_"))
            except Exception as e:
                r["error"] = str(e)
            step_results[serial] = r
            print(f"  [{serial}] {n}: done")

        for d in devices:
            t = threading.Thread(target=visit, args=(d,))
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        all_results[name] = step_results
        time.sleep(1)  # pause between URLs

    return all_results


def scenario_split_groups(devices: list[dict], apk_path: str) -> dict:
    """
    Split devices into 2 groups:
      group A (first half)  - installs an APK
      group B (second half) - takes screenshots
    """
    mid = len(devices) // 2
    group_a = devices[:mid]
    group_b = devices[mid:]

    results = {"group_a": {}, "group_b": {}}
    threads = []

    def run_a(d):
        s = d["serial"]
        results["group_a"][s] = action_install_apk(s, apk_path)
        print(f"  [A][{s}] APK installed")

    def run_b(d):
        s = d["serial"]
        results["group_b"][s] = action_screenshot(s, "split_test")
        print(f"  [B][{s}] screenshot taken")

    for d in group_a:
        threads.append(threading.Thread(target=run_a, args=(d,)))
    for d in group_b:
        threads.append(threading.Thread(target=run_b, args=(d,)))

    for t in threads:
        t.start()
    for t in threads:
        t.join()

    return results


def scenario_custom(devices: list[dict], scenario_file: str) -> dict:
    """
    Run a custom scenario from a JSON file. Each step runs on all devices
    in parallel; the next step starts when every device finished the previous one.

    {
      "name": "My scenario",
      "steps": [
        {"action": "open_url", "url": "https://example.com"},
        {"action": "wait", "seconds": 2},
        {"action": "screenshot", "label": "after_load"},
        {"action": "shell", "cmd": "input tap 540 960"}
      ]
    }
    """
    scenario = load_json(Path(scenario_file))
    steps = scenario.get("steps", [])
    results = {d["serial"]: [] for d in devices}

    for i, step in enumerate(steps):
        action_name = step.pop("action")
        action_fn = ACTION_MAP.get(action_name)
        if not action_fn:
            print(f"Unknown action: {action_name}")
            continue

        print(f"\nStep {i+1}: {action_name} {step}")
        threads = []

        def run_step(device, fn=action_fn, kwargs=dict(step)):
            serial = device["serial"]
            try:
                r = fn(serial, **kwargs)
                results[serial].append(r)
                print(f"  [{serial}] {action_name}: {r.get('status', '?')}")
            except Exception as e:
                results[serial].append({"action": action_name, "status": "error", "error": str(e)})

        for d in devices:
            threads.append(threading.Thread(target=run_step, args=(d,)))
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    return results


# ─── ENTRY POINT ─────────────────────────────────────────────────────────────

def main():
    import argparse

    parser = argparse.ArgumentParser(description="Android fleet: group scenarios")
    parser.add_argument("--scenario", required=True,
                        choices=["site_crawl", "split_groups", "custom"],
                        help="Scenario to run")
    parser.add_argument("--devices", default="all", help="'all' or 'serial1,serial2'")
    parser.add_argument("--apk", help="APK for split_groups")
    parser.add_argument("--file", help="Scenario JSON for custom")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(exist_ok=True)
    LOGS_DIR.mkdir(exist_ok=True)

    all_devs = load_json(BASE_DIR / "devices" / "devices.json")["devices"]
    if args.devices == "all":
        devices = [d for d in all_devs if d["status"] == "online"]
    else:
        serials = args.devices.split(",")
        devices = [d for d in all_devs if d["serial"] in serials]

    print(f"Scenario: {args.scenario}")
    print(f"Devices: {len(devices)}: {[d['serial'] for d in devices]}\n")

    if args.scenario == "site_crawl":
        sites = load_json(BASE_DIR / "sites" / "sites.json")["sites"]
        results = scenario_site_crawl(devices, sites)
    elif args.scenario == "split_groups":
        results = scenario_split_groups(devices, args.apk or "app.apk")
    elif args.scenario == "custom":
        results = scenario_custom(devices, args.file)
    else:
        results = {}

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = LOGS_DIR / f"group_{args.scenario}_{ts}.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    print(f"\nReport: {report_path}")


if __name__ == "__main__":
    main()

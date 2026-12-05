"""
fleet_app.py - desktop control panel for a fleet of Android devices over ADB.

- auto-discovers devices (`adb devices`), keeps friendly names and order
- health monitor every 30 s: battery level/charging, real temperature
  (thermalservice -> /sys thermal zones -> battery fallback), model, Android version
- bulk actions on selected devices: open URL, run shell command, screenshot, reboot
- writes fleet_state.json for the cloud agent (agent.py) and executes queued
  remote commands from fleet_commands.json

Pure standard library (tkinter + subprocess). Windows / Linux / macOS.
"""
import json, re, subprocess, threading, time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from pathlib import Path
from datetime import datetime

BASE = Path(__file__).parent
NAMES_FILE = BASE / "device_names.json"
STATE_FILE = BASE / "fleet_state.json"
CMD_FILE = BASE / "fleet_commands.json"
SHOTS = BASE / "screenshots"
MONITOR_EVERY = 30


# ---------------- ADB helpers ----------------
def adb(*args, serial=None, timeout=20):
    cmd = ["adb"] + (["-s", serial] if serial else []) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except FileNotFoundError:
        return "", "adb not found in PATH", 1
    except subprocess.TimeoutExpired:
        return "", "timeout", 1


def list_devices():
    out, _, _ = adb("devices")
    res = []
    for line in out.splitlines()[1:]:
        p = line.split()
        if len(p) >= 2:
            res.append({"serial": p[0], "state": p[1]})
    return res


def read_temperature(serial):
    """Real device temperature; vendors expose it differently, so try 3 sources."""
    out, _, _ = adb("shell", "dumpsys thermalservice 2>/dev/null | grep -i skin | head -3", serial=serial, timeout=8)
    for tok in re.findall(r"\d+(?:\.\d+)?", out):
        v = float(tok)
        if 15 <= v <= 70:
            return round(v, 1)
        if 15000 <= v <= 70000:
            return round(v / 1000, 1)
    for zone in range(30):
        zt, _, rc = adb("shell", f"cat /sys/class/thermal/thermal_zone{zone}/temp 2>/dev/null", serial=serial, timeout=3)
        if rc or not zt.strip().isdigit():
            continue
        v = int(zt.strip())
        if 15000 <= v <= 70000:
            return round(v / 1000, 1)
    return None


def read_health(serial):
    out, _, _ = adb("shell", "dumpsys battery", serial=serial, timeout=10)
    info = {}
    for line in out.splitlines():
        k, _, v = line.strip().partition(":")
        info[k.strip()] = v.strip()
    temp = read_temperature(serial)
    if temp is None and info.get("temperature", "").isdigit():
        temp = int(info["temperature"]) / 10
    model, _, _ = adb("shell", "getprop ro.product.model", serial=serial, timeout=8)
    ver, _, _ = adb("shell", "getprop ro.build.version.release", serial=serial, timeout=8)
    return {
        "battery": int(info["level"]) if info.get("level", "").isdigit() else None,
        "charging": info.get("status") == "2",
        "temp": temp,
        "model": model,
        "android": ver,
        "ts": int(time.time()),
    }


def open_url(serial, url):
    return adb("shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", url, serial=serial)


def screenshot(serial):
    SHOTS.mkdir(exist_ok=True)
    path = SHOTS / f"{serial}_{datetime.now():%Y%m%d_%H%M%S}.png"
    with open(path, "wb") as f:
        subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"], stdout=f, timeout=20)
    return path


# ---------------- GUI ----------------
class FleetApp(tk.Tk):
    COLS = ("name", "serial", "state", "model", "android", "battery", "temp", "status")

    def __init__(self):
        super().__init__()
        self.title("Android Fleet Control")
        self.geometry("980x560")
        self.names = json.loads(NAMES_FILE.read_text("utf-8")) if NAMES_FILE.exists() else {}
        self.devices = {}          # serial -> dict(state, health, status)
        self.lock = threading.Lock()
        self._build()
        self.refresh()
        threading.Thread(target=self._monitor_loop, daemon=True).start()
        threading.Thread(target=self._command_loop, daemon=True).start()

    def _build(self):
        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        for text, fn in [("Refresh", self.refresh), ("Open URL", self.act_url), ("Shell", self.act_shell),
                         ("Screenshot", self.act_shot), ("Reboot", self.act_reboot), ("Rename", self.act_rename),
                         ("Select all", lambda: self.tree.selection_set(self.tree.get_children()))]:
            ttk.Button(bar, text=text, command=fn).pack(side="left", padx=2)
        self.tree = ttk.Treeview(self, columns=self.COLS, show="headings", selectmode="extended")
        for c, w in zip(self.COLS, (130, 150, 70, 110, 70, 80, 70, 260)):
            self.tree.heading(c, text=c.capitalize())
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=6)
        self.log = tk.Text(self, height=8, bg="#111", fg="#ddd")
        self.log.pack(fill="x", padx=6, pady=6)

    def say(self, msg):
        self.after(0, lambda: (self.log.insert("end", f"[{datetime.now():%H:%M:%S}] {msg}\n"), self.log.see("end")))

    def selected(self):
        return list(self.tree.selection()) or []

    def refresh(self):
        found = list_devices()
        with self.lock:
            seen = set()
            for d in found:
                seen.add(d["serial"])
                self.devices.setdefault(d["serial"], {"health": {}, "status": ""})["state"] = d["state"]
            for s in list(self.devices):
                if s not in seen:
                    self.devices[s]["state"] = "offline"
        self.redraw()
        self.say(f"{len(found)} device(s) connected")

    def redraw(self):
        with self.lock:
            rows = sorted(self.devices.items(), key=lambda kv: self.names.get(kv[0], kv[0]))
        for s, d in rows:
            h = d["health"]
            bat = "" if h.get("battery") is None else ("⚡" if h.get("charging") else "") + f"{h['battery']}%"
            vals = (self.names.get(s, s), s, d.get("state", ""), h.get("model", ""), h.get("android", ""),
                    bat, "" if h.get("temp") is None else f"{h['temp']}°C", d.get("status", ""))
            if self.tree.exists(s):
                self.tree.item(s, values=vals)
            else:
                self.tree.insert("", "end", iid=s, values=vals)

    # ---- bulk actions (each device in its own thread) ----
    def _bulk(self, label, fn, serials=None):
        serials = serials or self.selected()
        if not serials:
            messagebox.showinfo("Fleet", "Select at least one device")
            return

        def one(s):
            self._status(s, f"{label}…")
            try:
                r = fn(s)
                self._status(s, f"{label}: ok")
                self.say(f"{self.names.get(s, s)}: {label} -> {r if r else 'ok'}")
            except Exception as e:
                self._status(s, f"{label}: {e}")
        for s in serials:
            threading.Thread(target=one, args=(s,), daemon=True).start()

    def _status(self, s, text):
        with self.lock:
            if s in self.devices:
                self.devices[s]["status"] = text
        self.after(0, self.redraw)

    def act_url(self, url=None, serials=None):
        url = url or simpledialog.askstring("Open URL", "URL:")
        if url:
            self._bulk("open url", lambda s: open_url(s, url)[2] == 0, serials)

    def act_shell(self, cmd=None, serials=None):
        cmd = cmd or simpledialog.askstring("Shell", "adb shell command:")
        if cmd:
            self._bulk("shell", lambda s: adb("shell", cmd, serial=s)[0][:200], serials)

    def act_shot(self, serials=None):
        self._bulk("screenshot", lambda s: screenshot(s).name, serials)

    def act_reboot(self, serials=None, confirm=True):
        if confirm and not messagebox.askyesno("Reboot", "Reboot selected devices?"):
            return
        self._bulk("reboot", lambda s: adb("reboot", serial=s)[2] == 0, serials)

    def act_rename(self):
        for s in self.selected()[:1]:
            n = simpledialog.askstring("Rename", "Name:", initialvalue=self.names.get(s, ""))
            if n:
                self.names[s] = n
                NAMES_FILE.write_text(json.dumps(self.names, ensure_ascii=False, indent=1), "utf-8")
                self.redraw()

    # ---- background loops ----
    def _monitor_loop(self):
        while True:
            with self.lock:
                online = [s for s, d in self.devices.items() if d.get("state") == "device"]
            for s in online:
                try:
                    h = read_health(s)
                    with self.lock:
                        self.devices[s]["health"] = h
                    if h["temp"] and h["temp"] >= 45:
                        self.say(f"⚠ {self.names.get(s, s)} is hot: {h['temp']}°C")
                except Exception as e:
                    self.say(f"monitor {s}: {e}")
            self.after(0, self.redraw)
            self._write_state()
            time.sleep(MONITOR_EVERY)

    def _write_state(self):
        with self.lock:
            state = {"ts": int(time.time()), "devices": [
                {"serial": s, "name": self.names.get(s, s), "state": d.get("state"), **d["health"]}
                for s, d in self.devices.items()]}
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")

    def _command_loop(self):
        """Commands queued by agent.py (from the cloud) are executed here."""
        last = 0
        while True:
            time.sleep(2)
            try:
                c = json.loads(CMD_FILE.read_text("utf-8")) if CMD_FILE.exists() else None
            except Exception:
                continue
            if not c or c.get("ts", 0) <= last:
                continue
            last = c["ts"]
            targets = c.get("devices") or [s for s, d in self.devices.items() if d.get("state") == "device"]
            self.say(f"remote command: {c.get('cmd')} -> {len(targets)} device(s)")
            act = {"open_url": lambda: self.act_url(c.get("url"), targets),
                   "shell": lambda: self.act_shell(c.get("shell"), targets),
                   "screenshot": lambda: self.act_shot(targets),
                   "reboot": lambda: self.act_reboot(targets, confirm=False),
                   "refresh": self.refresh}.get(c.get("cmd"))
            if act:
                self.after(0, act)


if __name__ == "__main__":
    FleetApp().mainloop()

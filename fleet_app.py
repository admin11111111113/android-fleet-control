"""
fleet_app.py - Android Fleet Control (desktop panel)

tkinter control panel for a rack of USB-connected Android devices driven over ADB.

  * discovers devices, remembers their order and friendly names
  * live health table: real battery level / charging state / temperature
  * opens a URL in a browser on N devices at once (one thread per device)
  * "keep page active" automation: randomized scrolling + browser tab rotation
  * scheduled tasks with a time window (from / to), task history
  * remote control: reads fleet_commands.json (written by agent.py) and
    publishes fleet_state.json (read by agent.py and pushed to the cloud)

Configuration: fleet_config.json next to this file (see fleet_config.example.json).
"""

import tkinter as tk
from tkinter import messagebox, simpledialog
import subprocess
import threading
import json
import re
import time
import random
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ─── CONFIG ──────────────────────────────────────────────────────────────────

BASE_DIR     = Path(__file__).parent
CONFIG_FILE  = BASE_DIR / "fleet_config.json"
FLEET_CMD    = BASE_DIR / "fleet_commands.json"
FLEET_STATE  = BASE_DIR / "fleet_state.json"
TASKS_FILE   = BASE_DIR / "devices" / "tasks.json"
NAMES_FILE   = BASE_DIR / "devices" / "names.json"
DEVICES_FILE = BASE_DIR / "devices" / "devices_list.json"

DEFAULT_CONFIG = {
    # Task groups (profiles). Each one has its own URL, schedule, queue and stop event.
    # "scroll": "down" = content grows at the top, "up" = content grows at the bottom.
    "groups": [
        {"id": "group_a", "label": "Group A", "color": "#16a34a", "scroll": "down"},
        {"id": "group_b", "label": "Group B", "color": "#2563eb", "scroll": "up"},
    ],
    "tz_offset_hours": 0,                 # schedule clock = UTC + offset
    "browser_package":  "com.kiwibrowser.browser",
    "browser_activity": "org.chromium.chrome.browser.ChromeTabbedActivity",
    "clear_tabs_with_root": True,         # rm saved tabs via `su` before each run
    "url_prefix": "https://",             # prepended when a bare host/path is given
    "auto_entry_delay": [30, 180],        # random start spread for scheduled runs, s
    "monitor_interval_sec": 30,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    return cfg


CFG        = load_config()
GROUPS     = CFG["groups"]
GROUP_IDS  = [g["id"] for g in GROUPS]
GROUP_BY_ID = {g["id"]: g for g in GROUPS}
BROWSER    = CFG["browser_package"]
TABS_GLOB  = "/data/data/{}/app_tabs/0/tab*".format(BROWSER)
TZ         = timezone(timedelta(hours=float(CFG["tz_offset_hours"])))


def now_local():
    return datetime.now(TZ)


C = {
    "bg":        "#f0f0f0",
    "white":     "#ffffff",
    "border":    "#cccccc",
    "header":    "#1e293b",
    "text":      "#111111",
    "muted":     "#666666",
    "accent":    "#2563eb",
    "green":     "#16a34a",
    "green_bg":  "#bbf7d0",
    "red":       "#dc2626",
    "yellow":    "#d97706",
}

F = {
    "normal": ("Segoe UI", 10),
    "bold":   ("Segoe UI", 10, "bold"),
    "small":  ("Segoe UI", 9),
    "big":    ("Segoe UI", 11, "bold"),
    "head":   ("Segoe UI", 10, "bold"),
}

# Task statuses (also published to the cloud / mobile app)
ST_PENDING, ST_RUNNING, ST_DONE, ST_CANCELLED = "pending", "running", "done", "cancelled"

# ─── ADB ─────────────────────────────────────────────────────────────────────

def adb_run(*args, timeout=30):
    """Run one adb command. Every call has a timeout so a hung phone never blocks a thread forever."""
    try:
        r = subprocess.run(["adb"] + list(args),
                           capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except FileNotFoundError:
        return "", "adb not found", 1
    except subprocess.TimeoutExpired:
        return "", "timeout", 1


def adb_devices():
    out, _, _ = adb_run("devices")
    result = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            result.append({"serial": parts[0], "state": parts[1]})
    return result


def ui_dump(serial):
    """Dump the current UI hierarchy (uiautomator) and return the XML text."""
    adb_run("-s", serial, "shell",
            "uiautomator dump /sdcard/ui.xml 2>/dev/null", timeout=10)
    out, _, _ = adb_run("-s", serial, "shell",
                        "cat /sdcard/ui.xml 2>/dev/null", timeout=10)
    return out


def get_current_tab(serial):
    """Return (current_url, tab_count) of the browser by parsing a uiautomator dump."""
    try:
        out = ui_dump(serial)
        if not out:
            return None, None

        # Tab counter: the square tab-switcher button carries the number as text
        tab_count_match = re.search(
            r'resource-id="[^"]*tab_switcher_button[^"]*"[^>]*text="(\d+)"', out)
        if not tab_count_match:
            tab_count_match = re.search(r'content-desc="(\d+) tabs?"', out)

        # URL from the omnibox
        url_match = re.search(
            r'resource-id="[^"]*url_bar[^"]*"[^>]*text="([^"]+)"', out)
        if not url_match:
            url_match = re.search(
                r'resource-id="[^"]*location_bar_edit_text[^"]*"[^>]*text="([^"]+)"', out)

        current_url = url_match.group(1) if url_match else None
        tab_count   = tab_count_match.group(1) if tab_count_match else None
        return current_url, tab_count
    except Exception:
        return None, None


def _center(bounds):
    x1, y1, x2, y2 = (int(v) for v in bounds)
    return (x1 + x2) // 2, (y1 + y2) // 2


def switch_to_tab(serial, tab_number):
    """Switch the browser to tab N (1-based): tap the tab switcher, then tap the N-th card."""
    try:
        out = ui_dump(serial)
        tab_btn = re.search(
            r'resource-id="[^"]*tab_switcher_button[^"]*"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', out)
        if not tab_btn:
            return False
        x, y = _center(tab_btn.groups())
        adb_run("-s", serial, "shell", "input tap {} {}".format(x, y), timeout=5)
        time.sleep(1)

        # Fresh dump of the tab overview, find the cards
        out2 = ui_dump(serial)
        tabs = re.findall(
            r'resource-id="[^"]*card_view[^"]*"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', out2)
        if tabs and 1 <= tab_number <= len(tabs):
            x, y = _center(tabs[tab_number - 1])
            adb_run("-s", serial, "shell", "input tap {} {}".format(x, y), timeout=5)
            return True
        # Close the overview again if the card was not found
        adb_run("-s", serial, "shell", "input keyevent 4", timeout=5)
        return False
    except Exception:
        return False


def close_browser(serial, clear_tabs=True):
    """Force-stop the browser and (optionally, root) delete its saved tabs."""
    adb_run("-s", serial, "shell", "am force-stop {}".format(BROWSER), timeout=8)
    if clear_tabs and CFG.get("clear_tabs_with_root"):
        time.sleep(2)
        adb_run("-s", serial, "shell", "su -c 'rm -f {}'".format(TABS_GLOB), timeout=8)


def normalize_url(url):
    url = (url or "").strip()
    if url and not url.startswith("http"):
        url = CFG["url_prefix"] + url.lstrip("/")
    return url


def short_label(url):
    """Short display label for a URL: last path segment or host."""
    m = re.search(r'/([^/]+)/?$', url.rstrip('/'))
    return (m.group(1) if m else url)[:16]

# ─── TOOLTIP ─────────────────────────────────────────────────────────────────

class Tooltip:
    def __init__(self, widget, text):
        self.widget = widget
        self.text   = text
        self.tip    = None
        widget.bind("<Enter>", self.show)
        widget.bind("<Leave>", self.hide)

    def show(self, event=None):
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + 20
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry("+{}+{}".format(x, y))
        tk.Label(self.tip, text=self.text, bg="#1e293b", fg="white",
                 font=("Segoe UI", 8), relief="flat", padx=6, pady=4,
                 wraplength=180).pack()

    def hide(self, event=None):
        if self.tip:
            self.tip.destroy()
            self.tip = None

# ─── APP ─────────────────────────────────────────────────────────────────────

class FleetApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Android Fleet Control")
        self.geometry("820x660")
        self.minsize(820, 500)
        self.configure(bg=C["bg"])

        self.devices      = []
        self._names       = self._load_names()
        self._dev_widgets = {}
        self.dev_list     = None
        self.lbl_dev_n    = None

        # Per-group state: stop events, worker flags, schedule queue
        for g in GROUP_IDS:
            setattr(self, "_stop_event_{}".format(g), threading.Event())
            setattr(self, "_tab_stop_{}".format(g), threading.Event())
            setattr(self, "_scroll_stop_{}".format(g), threading.Event())
            setattr(self, "_scroll_running_{}".format(g), False)
            setattr(self, "_tab_running_{}".format(g), False)
            setattr(self, "_queue_{}".format(g), [])

        self._build_ui()
        self._refresh_devices()
        try:
            FLEET_CMD.write_text("{}", encoding="utf-8")
        except Exception:
            pass
        self.after(800, self._load_tasks)
        self.after(1000, self._write_fleet_state)
        self.after(2000, self._periodic_state_write)
        for g in GROUP_IDS:
            self.after(1000, lambda g=g: self._tick_schedule(g))
        self.after(400, self._tick_selected)

    # ── Names / device order ─────────────────────────────────────────────────

    def _load_names(self):
        try:
            return json.loads(NAMES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_names(self):
        NAMES_FILE.parent.mkdir(exist_ok=True)
        NAMES_FILE.write_text(
            json.dumps(self._names, ensure_ascii=False, indent=2), encoding="utf-8")

    def _get_name(self, serial):
        return self._names.get(serial, serial)

    def _save_device_list(self, serials):
        DEVICES_FILE.parent.mkdir(exist_ok=True)
        DEVICES_FILE.write_text(
            json.dumps(serials, ensure_ascii=False, indent=2), encoding="utf-8")

    def _load_device_list(self):
        try:
            return json.loads(DEVICES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []

    # ── UI ───────────────────────────────────────────────────────────────────

    def _build_ui(self):
        self._tick_title()

        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=8, pady=8)
        body.columnconfigure(0, weight=0, minsize=400)  # devices
        body.columnconfigure(1, weight=1, minsize=320)  # controls + history
        body.rowconfigure(0, weight=1)

        # Column 1: devices
        dev_frame = tk.Frame(body, bg=C["bg"])
        dev_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        dev_frame.columnconfigure(0, weight=1)
        dev_frame.rowconfigure(0, weight=1)
        all_p = self._panel(dev_frame, "Devices")
        all_p.grid(row=0, column=0, sticky="nsew")
        self._build_devices(all_p)

        # Column 2: group switch, controls, history
        right = tk.Frame(body, bg=C["bg"])
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)

        mode_bar = tk.Frame(right, bg=C["bg"])
        mode_bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        ctl_p = self._panel(right, "Task")
        ctl_p.grid(row=1, column=0, sticky="nsew")

        hist_p = self._panel(right, "History")
        hist_p.grid(row=2, column=0, sticky="nsew", pady=(4, 0))
        self._build_history(hist_p)

        # One control panel per group, only the active one is shown
        for i, g in enumerate(GROUP_IDS):
            self._build_controls(ctl_p, g, hidden=(i != 0))

        self._group_mode = tk.StringVar(value=GROUP_IDS[0])
        buttons = {}

        def _switch(mode):
            self._group_mode.set(mode)
            for d in self.devices:
                d["group"] = mode
            for gid, b in buttons.items():
                if gid == mode:
                    b.config(bg=GROUP_BY_ID[gid]["color"], fg="white")
                else:
                    b.config(bg=C["white"], fg=C["text"])
            for gid in GROUP_IDS:
                frame = getattr(self, "_ctl_frame_{}".format(gid))
                if gid == mode:
                    frame.pack(fill="both", expand=True)
                else:
                    frame.pack_forget()
            self._log("Mode: {}".format(GROUP_BY_ID[mode]["label"]))

        for g in GROUPS:
            b = tk.Button(mode_bar, text=g["label"], relief="flat", font=F["bold"],
                          cursor="hand2", padx=12, pady=4,
                          command=lambda gid=g["id"]: _switch(gid))
            b.pack(side="left", padx=(0, 4))
            buttons[g["id"]] = b
        _switch(GROUP_IDS[0])

    def _panel(self, parent, title):
        f = tk.Frame(parent, bg=C["white"],
                     highlightbackground=C["border"], highlightthickness=1)
        tk.Label(f, text=title, bg=C["bg"], fg=C["text"],
                 font=F["head"], anchor="w", padx=10, pady=5).pack(fill="x")
        tk.Frame(f, bg=C["border"], height=1).pack(fill="x")
        return f

    # ── Devices ──────────────────────────────────────────────────────────────

    def _build_devices(self, parent):
        hdr_frame = parent.winfo_children()[0]
        self._btn(hdr_frame, "↻ ADB", self._refresh_devices,
                  C["accent"]).pack(side="right", padx=6)
        self.lbl_dev_n = tk.Label(hdr_frame, text="", bg=C["bg"],
                                  fg=C["muted"], font=F["small"])
        self.lbl_dev_n.pack(side="right", padx=4)

        head = tk.Frame(parent, bg=C["white"])
        head.pack(fill="x")
        for text, w in (("", 3), ("Name", 14), ("Model", 11), ("Battery", 7), ("Temp", 6), ("URL", 4)):
            tk.Label(head, text=text, bg=C["white"], fg=C["muted"],
                     font=("Segoe UI", 8), width=w, anchor="w").pack(side="left", padx=1)
        tk.Frame(parent, bg=C["border"], height=1).pack(fill="x")

        self.dev_list = tk.Frame(parent, bg=C["white"])
        self.dev_list.pack(fill="both", expand=True)

    def _refresh_devices(self):
        self._log("Scanning ADB...")
        def do():
            found = adb_devices()
            self.after(0, lambda: self._fill_devices(found))
        threading.Thread(target=do, daemon=True).start()

    def _fill_devices(self, found):
        for w in self.dev_list.winfo_children():
            w.destroy()
        self._dev_widgets = {}
        self.devices = []

        # Keep a stable order: previously seen devices first, then new ones.
        # Devices that disappeared stay in the list as "offline".
        online = {d["serial"]: d for d in found if d.get("state") == "device"}
        saved = self._load_device_list()
        all_serials = list(dict.fromkeys(saved + [d["serial"] for d in found]))
        self._save_device_list(all_serials)

        if not all_serials:
            tk.Label(self.dev_list, text="No devices", bg=C["white"],
                     fg=C["muted"], font=F["normal"], pady=8).pack()
            self._log("No devices found")
            return

        mode = getattr(self, "_group_mode", None)
        for i, serial in enumerate(all_serials):
            d = {"serial": serial, "state": "device" if serial in online else "offline"}
            d["var"]     = tk.BooleanVar(value=d["state"] == "device")
            d["base_bg"] = C["white"] if i % 2 == 0 else "#f9f9f9"
            d["group"]   = mode.get() if mode else GROUP_IDS[0]
            self.devices.append(d)
            self._make_row(d)

        n = len(online)
        self.lbl_dev_n.config(text="online: {}/{}".format(n, len(all_serials)))
        self._log("Online: {}".format(n))
        self.after(500, self._start_monitor)

    def _make_row(self, d):
        serial = d["serial"]
        online = d["state"] == "device"
        bg     = d["base_bg"]

        row = tk.Frame(self.dev_list, bg=bg)
        row.pack(fill="x")
        self._dev_widgets[serial] = {"row": row}

        tk.Checkbutton(row, variable=d["var"], bg=bg, activebackground=bg,
                       state="normal" if online else "disabled").pack(side="left")

        name_lbl = tk.Label(row, text=self._get_name(serial), bg=bg, fg=C["text"],
                            font=("Segoe UI", 9, "bold"), anchor="w",
                            cursor="hand2", width=14)
        name_lbl.pack(side="left", padx=1)
        name_lbl.bind("<Button-1>", lambda e, s=serial: self._rename(s))
        Tooltip(name_lbl, "{}\nclick to rename".format(serial))

        d["model_var"] = tk.StringVar(value="" if online else "offline")
        tk.Label(row, textvariable=d["model_var"], bg=bg, fg=C["muted"],
                 font=F["small"], width=11, anchor="w").pack(side="left", padx=1)

        d["bat_var"] = tk.StringVar(value="--%")
        tk.Label(row, textvariable=d["bat_var"], bg=bg, fg=C["accent"],
                 font=F["small"], width=7, anchor="w").pack(side="left", padx=1)

        d["temp_var"] = tk.StringVar(value="--°C")
        tk.Label(row, textvariable=d["temp_var"], bg=bg, fg=C["yellow"],
                 font=F["small"], width=6, anchor="w").pack(side="left", padx=1)

        # Link indicator: white = idle, green = URL opened on this device
        link_canvas = tk.Canvas(row, width=10, height=10, bg=bg, highlightthickness=0)
        link_canvas.pack(side="left", padx=(8, 4))
        d["link_canvas"] = link_canvas
        d["link_dot"]    = link_canvas.create_oval(1, 1, 9, 9, fill="#ffffff", outline="")

        tk.Frame(self.dev_list, bg=C["border"], height=1).pack(fill="x")

    def _set_link_dot(self, serial, color):
        d = next((x for x in self.devices if x["serial"] == serial), None)
        if d and "link_canvas" in d:
            self.after(0, lambda c=d["link_canvas"], dot=d["link_dot"]:
                       c.itemconfig(dot, fill=color))

    def _rename(self, serial):
        cur = self._names.get(serial, serial)
        new = simpledialog.askstring("Rename", "New name for {}:".format(serial),
                                     initialvalue=cur, parent=self)
        if new and new.strip():
            self._names[serial] = new.strip()
            self._save_names()
            self._fill_devices([{"serial": d["serial"], "state": d["state"]}
                                for d in self.devices])
            self._log("Renamed: {} -> {}".format(serial, new.strip()))

    def _selected(self):
        return [d for d in self.devices
                if d.get("var") and d["var"].get() and d["state"] == "device"]

    # ── Controls (one panel per group) ───────────────────────────────────────

    def _build_controls(self, parent, group, hidden=False):
        color = GROUP_BY_ID[group]["color"]

        container = tk.Frame(parent, bg=C["white"])
        setattr(self, "_ctl_frame_{}".format(group), container)
        if not hidden:
            container.pack(fill="both", expand=True)

        # Target URL
        url_frame = tk.Frame(container, bg=C["white"])
        url_frame.pack(fill="x", padx=4, pady=(8, 4))
        tk.Label(url_frame, text="Target URL:", bg=C["white"],
                 fg=C["muted"], font=("Segoe UI", 8)).pack(anchor="w")
        url_row = tk.Frame(url_frame, bg=C["white"])
        url_row.pack(fill="x", pady=(2, 0))

        url_var = tk.StringVar()
        setattr(self, "_url_var_{}".format(group), url_var)

        def paste_url():
            try:
                url_var.set(self.clipboard_get().strip())
            except Exception:
                pass

        tk.Button(url_row, text="📋", bg=color, fg="white", relief="flat",
                  font=("Segoe UI", 9), cursor="hand2", width=2,
                  command=paste_url).pack(side="right", padx=(2, 4), pady=1)
        tk.Entry(url_row, textvariable=url_var, bg="#f8f8f8", fg=C["text"],
                 insertbackground=color, relief="flat", font=("Consolas", 10),
                 highlightbackground=C["border"], highlightthickness=1,
                 bd=0).pack(side="left", fill="x", expand=True, ipady=5, padx=(1, 0))

        # Timing parameters
        params = tk.Frame(container, bg=C["white"])
        params.pack(fill="x", padx=4, pady=4)
        spins = [
            ("Entry delay, s", "delay_var_{}".format(group), 2, 300, 10,
             "Each device waits a random 2..N seconds before opening the URL"),
            ("Wait, s", "wait_var_{}".format(group), 0, 3600, 300,
             "Time on the page before the keep-active scrolling starts"),
            ("Scroll pause, s", "pause_var_{}".format(group), 10, 600, 30,
             "Max random pause between scroll gestures"),
        ]
        for col, (label, var_name, lo, hi, default, tip) in enumerate(spins):
            box = tk.Frame(params, bg=C["white"])
            box.grid(row=0, column=col, sticky="w", padx=(0, 8))
            lbl = tk.Label(box, text=label, bg=C["white"], fg=C["muted"],
                           font=("Segoe UI", 8), cursor="question_arrow")
            lbl.pack(anchor="w")
            Tooltip(lbl, tip)
            var = tk.IntVar(value=default)
            setattr(self, var_name, var)
            tk.Spinbox(box, from_=lo, to=hi, textvariable=var, width=6,
                       font=("Segoe UI", 9), relief="flat", bg="#f8f8f8").pack(anchor="w")

        tabs_box = tk.Frame(params, bg=C["white"])
        tabs_box.grid(row=0, column=3, sticky="w")
        lbl = tk.Label(tabs_box, text="Tabs", bg=C["white"], fg=C["muted"],
                       font=("Segoe UI", 8), cursor="question_arrow")
        lbl.pack(anchor="w")
        Tooltip(lbl, "Browser tabs to rotate between, e.g. 1,2")
        tabs_var = tk.StringVar(value="1,2")
        setattr(self, "tabs_var_{}".format(group), tabs_var)
        tk.Entry(tabs_box, textvariable=tabs_var, width=6, font=("Segoe UI", 9),
                 relief="flat", bg="#f8f8f8").pack(anchor="w")

        tk.Frame(container, bg=C["border"], height=1).pack(fill="x", padx=4, pady=4)

        btn_frame = tk.Frame(container, bg=C["white"])
        btn_frame.pack(fill="x", padx=4, pady=4)

        # Schedule window: from - to
        tk.Label(btn_frame, text="Schedule (HH.MM, fleet clock):", bg=C["white"],
                 fg=C["muted"], font=("Segoe UI", 8)).pack(anchor="w")
        sched_row = tk.Frame(btn_frame, bg=C["white"])
        sched_row.pack(fill="x", pady=(2, 4))
        tk.Label(sched_row, text="from", bg=C["white"], fg=C["muted"],
                 font=("Segoe UI", 8)).pack(side="left")
        t_from_var = tk.StringVar(value="")
        setattr(self, "sched_t_from_{}".format(group), t_from_var)
        tk.Entry(sched_row, textvariable=t_from_var, width=6,
                 font=("Consolas", 10, "bold"), bg=C["bg"], fg=C["text"],
                 relief="flat", justify="center").pack(side="left", padx=(2, 0))
        tk.Label(sched_row, text="to", bg=C["white"], fg=C["muted"],
                 font=("Segoe UI", 8)).pack(side="left", padx=(6, 0))
        t_to_var = tk.StringVar(value="")
        setattr(self, "sched_t_to_{}".format(group), t_to_var)
        tk.Entry(sched_row, textvariable=t_to_var, width=6,
                 font=("Consolas", 10, "bold"), bg=C["bg"], fg=C["text"],
                 relief="flat", justify="center").pack(side="left", padx=(2, 0))

        tk.Button(btn_frame, text="⏰  SCHEDULE", bg=C["yellow"], fg="white",
                  relief="flat", font=F["small"], cursor="hand2", pady=4,
                  activebackground="#b45309",
                  command=lambda g=group: self._schedule_from_ui(g)
                  ).pack(fill="x", pady=(0, 4))

        tk.Button(btn_frame, text="▶  RUN NOW", bg=color, fg="white",
                  relief="flat", font=F["small"], cursor="hand2", pady=4,
                  command=lambda g=group: self._run(g)
                  ).pack(fill="x", pady=(0, 4))

        tk.Button(btn_frame, text="■  STOP", bg=C["bg"], fg=C["red"],
                  relief="flat", font=F["small"], cursor="hand2", pady=3,
                  activebackground=C["border"],
                  command=lambda g=group: self._stop(g)
                  ).pack(fill="x")

        tg = tk.Frame(btn_frame, bg=C["white"])
        tg.pack(fill="x", pady=(6, 0))
        tg.columnconfigure(0, weight=1)
        tg.columnconfigure(1, weight=1)
        btn_scroll = tk.Button(tg, text="▶  Scroll", bg=C["green"], fg="white",
                               relief="flat", font=F["small"], cursor="hand2", pady=3,
                               command=lambda g=group: self._toggle_scroll(g))
        btn_scroll.grid(row=0, column=0, sticky="ew", padx=(0, 2))
        setattr(self, "btn_scroll_{}".format(group), btn_scroll)
        btn_tab = tk.Button(tg, text="▶  Rotate tabs", bg=C["accent"], fg="white",
                            relief="flat", font=F["small"], cursor="hand2", pady=3,
                            command=lambda g=group: self._toggle_tabs(g))
        btn_tab.grid(row=0, column=1, sticky="ew", padx=(2, 0))
        setattr(self, "btn_tab_{}".format(group), btn_tab)

        lbl_sel = tk.Label(container, text="", bg=C["white"],
                           fg=C["accent"], font=F["small"])
        lbl_sel.pack(anchor="w", padx=4, pady=(4, 4))
        setattr(self, "lbl_sel_{}".format(group), lbl_sel)

    def _group_url(self, group):
        var = getattr(self, "_url_var_{}".format(group), None)
        return normalize_url(var.get()) if var else ""

    def _tick_selected(self):
        n = len(self._selected())
        for g in GROUP_IDS:
            lbl = getattr(self, "lbl_sel_{}".format(g), None)
            if lbl:
                lbl.config(text="Selected: {}".format(n))
        self.after(400, self._tick_selected)

    # ── History ──────────────────────────────────────────────────────────────

    def _build_history(self, parent):
        inner = tk.Frame(parent, bg=C["white"])
        inner.pack(fill="both", expand=True, padx=4, pady=4)
        self.hist_frame = tk.Frame(inner, bg=C["white"])
        self.hist_frame.pack(fill="both", expand=True)

    def _history_rows(self, group=None):
        rows = []
        for row in self.hist_frame.winfo_children():
            if getattr(row, "_task", None) is None:
                continue
            if group is None or row._task["group"] == group:
                rows.append(row)
        return rows

    def _log(self, msg):
        print("[{}] {}".format(now_local().strftime("%H:%M:%S"), msg), flush=True)

    def _fmt_sec(self, v):
        v = int(v)
        if v < 60:
            return "{} s".format(v)
        m, s = v // 60, v % 60
        return "{}m {}s".format(m, s) if s else "{} min".format(m)

    # ── Run / stop ───────────────────────────────────────────────────────────

    def _run(self, group, auto=False, url=None):
        """Open the group URL on every selected device, one thread per device."""
        sel_devices = self._selected()
        if not sel_devices:
            if not auto:
                messagebox.showwarning("Fleet", "No online devices selected")
            return

        url = normalize_url(url) if url else self._group_url(group)
        if not url:
            if not auto:
                messagebox.showwarning("Fleet", "Enter a URL first")
            return

        # Stop a previous run of this group, then use a fresh Event so that
        # the old set() never kills the new workers
        getattr(self, "_stop_event_{}".format(group)).set()
        stop_ev = threading.Event()
        setattr(self, "_stop_event_{}".format(group), stop_ev)

        wait_var = getattr(self, "wait_var_{}".format(group))
        self._log("[{}] start on {} devices: {} | wait {}".format(
            group, len(sel_devices), url, self._fmt_sec(wait_var.get())))

        if not auto:
            row = self._add_task_row(group, url, None, None, source="desktop")
            if row:
                row._status_var.set(ST_RUNNING)

        def run_worker(d):
            serial = d["serial"]

            # Random entry delay spreads the load (and the network spike) over time
            if auto:
                lo, hi = CFG["auto_entry_delay"]
                delay = random.randint(lo, max(lo, hi))
            else:
                delay_v = getattr(self, "delay_var_{}".format(group), None)
                delay = random.randint(2, max(2, delay_v.get() if delay_v else 10))
            if stop_ev.wait(delay):
                return

            # Start from a clean browser: no restored tabs
            close_browser(serial)
            if stop_ev.is_set():
                return

            adb_run("-s", serial, "shell",
                    "am start -n {}/{} --activity-single-top -d '{}'".format(
                        BROWSER, CFG["browser_activity"], url), timeout=10)
            time.sleep(3)
            self._set_link_dot(serial, C["green"])

            # Stay on the page, then keep it active
            if stop_ev.wait(wait_var.get()):
                return
            self._auto_scroll_worker(serial, stop_ev, group)

        for d in sel_devices:
            threading.Thread(target=run_worker, args=(d,), daemon=True).start()

    def _stop(self, group=None):
        groups = [group] if group else GROUP_IDS
        for g in groups:
            ev = getattr(self, "_stop_event_{}".format(g), None)
            if ev:
                ev.set()
            for attr in ("_tab_stop_", "_scroll_stop_"):
                getattr(self, attr + g).set()
            setattr(self, "_scroll_running_{}".format(g), False)
            setattr(self, "_tab_running_{}".format(g), False)
            btn_s = getattr(self, "btn_scroll_{}".format(g), None)
            if btn_s:
                btn_s.config(text="▶  Scroll", bg=C["green"])
            btn_t = getattr(self, "btn_tab_{}".format(g), None)
            if btn_t:
                btn_t.config(text="▶  Rotate tabs", bg=C["accent"])

        for d in self.devices:
            if "link_canvas" in d:
                d["link_canvas"].itemconfig(d["link_dot"], fill="#ffffff")
        self._log("Stopped {}".format(group or "all"))

        targets = [d["serial"] for d in self.devices if d.get("state") == "device"]
        def close_all(serials):
            for s in serials:
                close_browser(s)
                # Second pass in case the browser was still shutting down
                close_browser(s)
        threading.Thread(target=close_all, args=(targets,), daemon=True).start()

        for g in groups:
            self._cancel_running_rows(g)
            q = getattr(self, "_queue_{}".format(g), [])
            for i, task in enumerate(q):
                if task.get("fired") and not task.get("stopped"):
                    task["stopped"] = True
                    q.pop(i)
                    break
        self.after(300, self._write_fleet_state)

    # ── Keep-active automation: scrolling ────────────────────────────────────

    def _toggle_scroll(self, group):
        running_attr = "_scroll_running_{}".format(group)
        btn = getattr(self, "btn_scroll_{}".format(group), None)

        if not getattr(self, running_attr, False):
            sel = self._selected()
            if not sel:
                messagebox.showwarning("Fleet", "Select a device")
                return
            stop_ev = threading.Event()
            setattr(self, "_scroll_stop_{}".format(group), stop_ev)
            setattr(self, running_attr, True)
            if btn:
                btn.config(text="■  Stop scroll", bg=C["red"])
            p_max = getattr(self, "pause_var_{}".format(group)).get()
            self._log("[{}] scroll on {} devices".format(group, len(sel)))
            for d in sel:
                threading.Thread(target=self._scroll_worker,
                                 args=(d, p_max, stop_ev), daemon=True).start()
        else:
            setattr(self, running_attr, False)
            getattr(self, "_scroll_stop_{}".format(group)).set()
            if btn:
                btn.config(text="▶  Scroll", bg=C["green"])
            self._log("[{}] scroll stopped".format(group))

    def _scroll_worker(self, d, pause_max, stop_ev):
        """Manual scroll mode: random pauses, three gesture styles (slow / fast / far)."""
        serial = d["serial"]
        while not stop_ev.is_set():
            if stop_ev.wait(random.uniform(10, max(10, pause_max))):
                return
            cx = random.randint(330, 370)
            cy = random.randint(1800, 2000)
            style = random.choice(["slow", "fast", "far"])
            if style == "slow":
                delta, speed = random.randint(100, 250), random.randint(1200, 2000)
            elif style == "fast":
                delta, speed = random.randint(200, 400), random.randint(400, 700)
            else:
                delta, speed = random.randint(500, 900), random.randint(300, 500)
            end_y = min(2350, cy + delta)
            adb_run("-s", serial, "shell",
                    "input swipe {} {} {} {} {}".format(cx, cy, cx, end_y, speed), timeout=5)
            if stop_ev.wait(random.uniform(2, 5)):
                return
        self._log("[{}] scroll finished".format(self._get_name(serial)))

    def _auto_scroll_worker(self, serial, stop_event, group):
        """Scheduled-run scroll: direction depends on where new content appears."""
        direction = GROUP_BY_ID.get(group, {}).get("scroll", "down")
        pause_max = getattr(self, "pause_var_{}".format(group)).get()
        while not stop_event.is_set():
            if stop_event.wait(random.uniform(10, max(10, pause_max))):
                return
            cx = random.randint(330, 370)
            style = random.choice(["slow", "fast", "far"])
            if style == "slow":
                delta, speed = random.randint(100, 200), random.randint(1200, 2000)
            elif style == "fast":
                delta, speed = random.randint(200, 350), random.randint(400, 700)
            else:
                delta, speed = random.randint(350, 600), random.randint(300, 500)

            if direction == "up":
                # New content at the bottom: swipe up (Y decreases)
                cy = random.randint(1900, 2100)
                end_y = max(1500, cy - delta)
            else:
                # New content at the top: short swipe down, capped so the
                # gesture never reaches the top edge and triggers pull-to-refresh
                cy = random.randint(1700, 1900)
                end_y = min(2050, cy + min(delta, 250))

            adb_run("-s", serial, "shell",
                    "input swipe {} {} {} {} {}".format(cx, cy, cx, end_y, speed), timeout=5)

    # ── Keep-active automation: tab rotation ─────────────────────────────────

    def _parse_tabs(self, group):
        raw = getattr(self, "tabs_var_{}".format(group)).get()
        tabs = [int(x) for x in re.findall(r"\d+", raw) if int(x) > 0]
        return tabs or [1, 2]

    def _toggle_tabs(self, group):
        running_attr = "_tab_running_{}".format(group)
        btn = getattr(self, "btn_tab_{}".format(group), None)

        if not getattr(self, running_attr, False):
            sel = self._selected()
            if not sel:
                messagebox.showwarning("Fleet", "Select a device")
                return
            tabs = self._parse_tabs(group)
            stop_ev = threading.Event()
            setattr(self, "_tab_stop_{}".format(group), stop_ev)
            setattr(self, running_attr, True)
            if btn:
                btn.config(text="■  Stop tabs", bg=C["red"])
            interval_max = max(60, getattr(self, "wait_var_{}".format(group)).get())
            self._log("[{}] tab rotation {} on {} devices".format(group, tabs, len(sel)))
            for d in sel:
                threading.Thread(target=self._tab_worker,
                                 args=(d, tabs, interval_max, stop_ev), daemon=True).start()
        else:
            setattr(self, running_attr, False)
            getattr(self, "_tab_stop_{}".format(group)).set()
            if btn:
                btn.config(text="▶  Rotate tabs", bg=C["accent"])
            self._log("[{}] tab rotation stopped".format(group))

    def _tab_worker(self, d, tabs, interval_max, stop_ev):
        """Every 60..interval_max seconds switch to the next tab in the list.

        Primary path: uiautomator dump -> tap tab switcher -> tap the N-th card.
        Fallback: horizontal swipe on the toolbar (Chromium-based browsers switch tabs on it).
        """
        serial = d["serial"]
        name = self._get_name(serial)
        idx = 0
        while not stop_ev.is_set():
            wait = random.randint(60, interval_max)
            self._log("[{}] next tab in {}".format(name, self._fmt_sec(wait)))
            if stop_ev.wait(wait):
                return

            idx = (idx + 1) % len(tabs)
            target = tabs[idx]
            url, count = get_current_tab(serial)
            ok = False
            if count is None or target <= int(count):
                ok = switch_to_tab(serial, target)
            if not ok:
                y = random.randint(55, 75)
                speed = random.randint(300, 500)
                x1, x2 = (150, 950) if idx % 2 == 0 else (950, 150)
                adb_run("-s", serial, "shell",
                        "input swipe {} {} {} {} {}".format(x1, y, x2, y, speed), timeout=5)
            self._log("[{}] tab {} active ({})".format(name, target, "tap" if ok else "swipe"))

    # ── Health monitor ───────────────────────────────────────────────────────

    def _read_health(self, serial):
        """Real battery level / charging state / temperature of one device."""
        out, _, _ = adb_run("-s", serial, "shell", "dumpsys battery", timeout=10)
        bat_level, bat_status, bat_temp = "", "", None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("level:"):
                bat_level = line.split(":")[1].strip()
            elif line.startswith("temperature:"):
                try:
                    val = int(line.split(":")[1].strip()) / 10
                    if val > 0:
                        bat_temp = round(val, 1)
                except ValueError:
                    pass
            elif line.startswith("status:"):
                bat_status = line.split(":")[1].strip()

        # Temperature, source 1: thermal service (skin sensor)
        temp = None
        therm_out, _, _ = adb_run("-s", serial, "shell",
            "dumpsys thermalservice 2>/dev/null | grep -i skin | head -3", timeout=8)
        for line in therm_out.splitlines():
            for p in line.replace(",", " ").replace("=", " ").split():
                try:
                    val = float(p)
                except ValueError:
                    continue
                if 20 <= val <= 60:
                    temp = round(val, 1)
                elif 20000 <= val <= 60000:
                    temp = round(val / 1000, 1)
                if temp is not None:
                    break
            if temp is not None:
                break

        # Source 2: kernel thermal zones (millidegrees)
        if temp is None:
            for zone in range(0, 30):
                zt, _, _ = adb_run("-s", serial, "shell",
                    "cat /sys/class/thermal/thermal_zone{}/temp 2>/dev/null".format(zone),
                    timeout=3)
                try:
                    val = int(zt.strip())
                except ValueError:
                    continue
                if 20000 <= val <= 60000:
                    temp = round(val / 1000, 1)
                    break
                if 20 <= val <= 60:
                    temp = float(val)
                    break

        # Source 3: battery sensor as the last resort
        if temp is None:
            temp = bat_temp

        if not bat_level:
            bat_str = "--%"
        elif bat_status == "2":          # BATTERY_STATUS_CHARGING
            bat_str = "⚡{}%".format(bat_level)
        else:
            bat_str = "🔋{}%".format(bat_level)
        return bat_str, temp

    def _start_monitor(self):
        """Background loop: refresh health of every online device."""
        if getattr(self, "_monitor_running", False):
            return
        self._monitor_running = True

        def loop():
            while True:
                for d in list(self.devices):
                    if d.get("state") != "device":
                        continue
                    serial = d["serial"]
                    try:
                        if not d.get("_model"):
                            model, _, _ = adb_run("-s", serial, "shell",
                                                  "getprop ro.product.model", timeout=8)
                            d["_model"] = model.strip()
                        bat_str, temp = self._read_health(serial)

                        def update_ui(d=d, bs=bat_str, t=temp):
                            d["bat_var"].set(bs)
                            d["temp_var"].set("{}°C".format(t) if t is not None else "--°C")
                            d["model_var"].set(d.get("_model", ""))
                        self.after(0, update_ui)
                    except Exception:
                        pass
                time.sleep(CFG["monitor_interval_sec"])

        threading.Thread(target=loop, daemon=True).start()
        threading.Thread(target=self._cmd_listener, daemon=True).start()
        self._log("Health monitor started")

    # ── Clock / scheduler ────────────────────────────────────────────────────

    def _tick_title(self):
        self.title("Android Fleet Control  |  {}".format(now_local().strftime("%H:%M:%S")))
        self.after(1000, self._tick_title)

    def _fire_date(self, t_start):
        """If the start time already passed today, the task goes to tomorrow."""
        now = now_local()
        if t_start <= now.strftime("%H:%M"):
            return (now.date() + timedelta(days=1)).isoformat()
        return now.date().isoformat()

    @staticmethod
    def _end_date(task):
        """A window like 22:00-02:00 ends on the next day."""
        fd = task["fire_date"]
        if task["t_end"] > task["t_start"]:
            return fd
        return (datetime.fromisoformat(fd) + timedelta(days=1)).date().isoformat()

    @staticmethod
    def _parse_hhmm(s):
        s = s.strip().replace(",", ".").replace("-", ".").replace(":", ".")
        if not s:
            raise ValueError("empty time")
        p = s.split(".")
        h, m = int(p[0]), int(p[1]) if len(p) > 1 else 0
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError("bad time")
        return "{:02d}:{:02d}".format(h, m)

    def _schedule_from_ui(self, group):
        try:
            t_from = self._parse_hhmm(getattr(self, "sched_t_from_{}".format(group)).get())
            t_to   = self._parse_hhmm(getattr(self, "sched_t_to_{}".format(group)).get())
        except Exception as e:
            messagebox.showwarning("Fleet", "Time format: HH.MM ({})".format(e))
            return
        url = self._group_url(group)
        if not url:
            messagebox.showwarning("Fleet", "Enter a URL first")
            return
        self._enqueue(group, url, t_from, t_to, source="desktop")

    def _enqueue(self, group, url, t_start, t_end, source, fire_date=None):
        fd = fire_date or self._fire_date(t_start)
        getattr(self, "_queue_{}".format(group)).append(
            {"url": url, "t_start": t_start, "t_end": t_end,
             "fire_date": fd, "fired": False, "stopped": False})
        self._add_task_row(group, url, t_start, t_end, source=source, fire_date=fd)
        self._save_task(group, url, t_start, t_end, ST_PENDING, fd)
        self.after(300, self._write_fleet_state)

    def _find_row(self, group, url, t_start):
        for row in self._history_rows(group):
            t = row._task
            if t["url"] == url and (t["t_start"] or "") == (t_start or ""):
                return row
        return None

    def _tick_schedule(self, group):
        """Once a second: fire the head of the queue when its window opens, stop it when it closes."""
        now = now_local()
        current = now.strftime("%H:%M")
        today = now.date().isoformat()
        q = getattr(self, "_queue_{}".format(group))
        if q:
            task = q[0]
            row = self._find_row(group, task["url"], task["t_start"])
            if not task.get("fired"):
                if row is None or row._status_var.get() == ST_CANCELLED:
                    q.pop(0)
                elif today >= task["fire_date"] and current >= task["t_start"]:
                    task["fired"] = True
                    for attr in ("_stop_event_", "_tab_stop_"):
                        getattr(self, attr + group).clear()
                    row._status_var.set(ST_RUNNING)
                    self._set_task_status(task, ST_RUNNING)
                    self._run(group, auto=True, url=task["url"])
                    self.after(500, self._write_fleet_state)
            elif not task.get("stopped") and (today, current) >= (self._end_date(task), task["t_end"]):
                task["stopped"] = True
                if row is not None:
                    row._status_var.set(ST_DONE)
                self._set_task_status(task, ST_DONE)
                for attr in ("_stop_event_", "_tab_stop_", "_scroll_stop_"):
                    getattr(self, attr + group).set()
                setattr(self, "_scroll_running_{}".format(group), False)
                serials = [d["serial"] for d in self.devices if d.get("state") == "device"]
                def close_tabs():
                    for s in serials:
                        adb_run("-s", s, "shell", "am force-stop {}".format(BROWSER), timeout=5)
                threading.Thread(target=close_tabs, daemon=True).start()
                for d in self.devices:
                    if "link_canvas" in d:
                        d["link_canvas"].itemconfig(d["link_dot"], fill="#ffffff")
                q.pop(0)
                self.after(500, self._write_fleet_state)
        self.after(1000, lambda g=group: self._tick_schedule(g))

    # ── Task persistence (tasks.json) ────────────────────────────────────────

    def _read_tasks(self):
        try:
            return json.loads(TASKS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _write_tasks(self, tasks):
        TASKS_FILE.parent.mkdir(exist_ok=True)
        TASKS_FILE.write_text(json.dumps(tasks[:50], ensure_ascii=False, indent=2),
                              encoding="utf-8")

    def _save_task(self, group, url, t_start, t_end, status, fire_date):
        tasks = self._read_tasks()
        tasks.insert(0, {"group": group, "url": url, "t_start": t_start, "t_end": t_end,
                         "fire_date": fire_date, "status": status,
                         "created": now_local().strftime("%Y-%m-%d %H:%M")})
        self._write_tasks(tasks)

    def _set_task_status(self, task, status):
        tasks = self._read_tasks()
        for t in tasks:
            if t.get("url") == task.get("url") and t.get("t_start") == task.get("t_start"):
                t["status"] = status
        self._write_tasks(tasks)

    def _load_tasks(self):
        """Restore pending tasks after a restart (only those whose window is still ahead)."""
        now = now_local()
        today, now_str = now.date().isoformat(), now.strftime("%H:%M")
        for t in reversed(self._read_tasks()):
            if t.get("status") != ST_PENDING:
                continue
            g, url = t.get("group"), t.get("url")
            if g not in GROUP_IDS or not url or not t.get("t_start") or not t.get("t_end"):
                continue
            fd = t.get("fire_date", today)
            if fd > today or (fd == today and t["t_end"] > now_str):
                if self._find_row(g, url, t["t_start"]) is None:
                    getattr(self, "_queue_{}".format(g)).append(
                        {"url": url, "t_start": t["t_start"], "t_end": t["t_end"],
                         "fire_date": fd, "fired": False, "stopped": False})
                    self._add_task_row(g, url, t["t_start"], t["t_end"],
                                       source="restored", fire_date=fd)

    # ── Task rows ────────────────────────────────────────────────────────────

    def _add_task_row(self, group, url, t_from, t_to, source="desktop",
                      fire_date=None, dev_count=None):
        if dev_count is None:
            dev_count = sum(1 for d in self.devices if d.get("state") == "device")
        rows = self.hist_frame.winfo_children()
        if len(rows) >= 10:
            # Drop finished rows first; never silently drop a pending one
            for w in rows:
                st = getattr(w, "_status_var", None)
                if st is None or st.get() in (ST_DONE, ST_CANCELLED):
                    w.destroy()

        row = tk.Frame(self.hist_frame, bg=C["white"])
        row._task = {"group": group, "url": url, "t_start": t_from, "t_end": t_to,
                     "fire_date": fire_date, "source": source, "devices": dev_count}
        row.pack(fill="x", pady=1)

        src_icon = "💻" if source in ("desktop", "restored") else "📱"
        tk.Label(row, text=src_icon, bg=C["white"], font=("Segoe UI", 9)
                 ).pack(side="left", padx=(0, 2))
        tk.Label(row, text=short_label(url), bg=C["white"],
                 fg=GROUP_BY_ID[group]["color"], font=("Segoe UI", 9, "bold"),
                 anchor="w", width=16).pack(side="left")
        if t_from and t_to:
            today = now_local().date().isoformat()
            fd = fire_date or today
            tk.Label(row, text="{}.{}".format(fd[8:10], fd[5:7]), bg=C["white"],
                     fg=C["accent"] if fd > today else C["muted"],
                     font=("Segoe UI", 8)).pack(side="left", padx=(0, 2))
            tk.Label(row, text="{}-{}".format(t_from, t_to), bg=C["white"],
                     fg=C["muted"], font=("Segoe UI", 9)).pack(side="left", padx=4)

        status_var = tk.StringVar(value=ST_PENDING)
        colors = {ST_PENDING: C["text"], ST_RUNNING: C["yellow"],
                  ST_DONE: C["green"], ST_CANCELLED: C["red"]}
        status_lbl = tk.Label(row, textvariable=status_var, bg=C["white"],
                              fg=C["text"], font=("Segoe UI", 9, "bold"), anchor="w")
        status_lbl.pack(side="left")
        status_var.trace_add("write", lambda *_: status_lbl.config(
            fg=colors.get(status_var.get(), C["muted"])))
        row._status_var = status_var

        tk.Button(row, text="✕", bg=C["white"], fg=C["red"], relief="flat",
                  font=("Segoe UI", 9, "bold"), cursor="hand2", padx=4, bd=0,
                  activebackground=C["white"],
                  command=lambda r=row: self._cancel_row(r, destroy=True)
                  ).pack(side="right")
        return row

    def _cancel_row(self, row, destroy=False):
        """Cancel a task row: drop it from the queue, stop it if it is running."""
        try:
            t = row._task
            g = t["group"]
            st = row._status_var.get()
            q = getattr(self, "_queue_{}".format(g), [])
            for i, task in enumerate(q):
                if task["url"] == t["url"] and task["t_start"] == (t["t_start"] or ""):
                    task["stopped"] = True
                    q.pop(i)
                    break
            if st in (ST_PENDING, ST_RUNNING):
                row._status_var.set(ST_CANCELLED)
                self._set_task_status(t, ST_CANCELLED)
            if st == ST_RUNNING:
                self._stop(g)
            if destroy:
                row.destroy()
            self.after(300, self._write_fleet_state)
        except Exception:
            pass

    def _cancel_running_rows(self, group):
        for row in self._history_rows(group):
            if row._status_var.get() == ST_RUNNING:
                row._status_var.set(ST_CANCELLED)

    # ── Fleet state (read by agent.py) ───────────────────────────────────────

    def _periodic_state_write(self):
        self._write_fleet_state()
        self.after(5000, self._periodic_state_write)

    def _write_fleet_state(self):
        try:
            online = sum(1 for d in self.devices if d.get("state") == "device")
            groups = {}
            for g in GROUP_IDS:
                tasks = []
                for row in self._history_rows(g):
                    t = row._task
                    status = row._status_var.get()
                    if status == ST_CANCELLED:
                        continue
                    tasks.append({
                        "id": "{}|{}".format(t["url"], t["t_start"] or ""),
                        "label": short_label(t["url"]), "url": t["url"],
                        "date": t["fire_date"], "t_start": t["t_start"], "t_end": t["t_end"],
                        "status": status, "source": t["source"], "devices": t["devices"],
                    })
                ev = getattr(self, "_stop_event_{}".format(g), None)
                is_running = (ev is not None and not ev.is_set() and online > 0
                              and any(x["status"] == ST_RUNNING for x in tasks))
                groups[g] = {
                    "label": GROUP_BY_ID[g]["label"],
                    "url": self._group_url(g),
                    "status": "running" if is_running else
                              ("waiting" if any(x["status"] == ST_PENDING for x in tasks) else "stopped"),
                    "tasks": tasks,
                }

            devices = []
            for d in self.devices:
                bat_raw = d["bat_var"].get() if d.get("bat_var") else ""
                m = re.search(r"\d+", bat_raw)
                temp_m = re.search(r"[\d.]+", d["temp_var"].get()) if d.get("temp_var") else None
                devices.append({
                    "serial": d["serial"],
                    "name": self._get_name(d["serial"]),
                    "model": d.get("_model") or "Android",
                    "online": d.get("state") == "device",
                    "battery": int(m.group()) if m else None,
                    "charging": bat_raw.startswith("⚡"),
                    "temp": float(temp_m.group()) if temp_m else None,
                })

            state = {"devices_online": online, "devices": devices, "groups": groups,
                     "clock": now_local().strftime("%H:%M")}
            FLEET_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ── Remote commands (fleet_commands.json, written by agent.py) ───────────

    def _cmd_listener(self):
        last_ts = 0
        while True:
            try:
                if FLEET_CMD.exists():
                    data = json.loads(FLEET_CMD.read_text(encoding="utf-8") or "{}")
                    ts = data.get("ts", 0)
                    if ts > last_ts:
                        last_ts = ts
                        self.after(0, lambda d=data: self._handle_cmd(d))
            except Exception:
                pass
            time.sleep(2)

    def _handle_cmd(self, data):
        cmd   = data.get("cmd")
        group = data.get("group")
        if group not in GROUP_IDS and group != "all":
            group = None
        self._log("remote command: {} {}".format(cmd, group or ""))

        if cmd == "start" and group and group != "all":
            self._run(group, url=data.get("url"))
        elif cmd == "stop":
            self._stop(None if group in (None, "all") else group)
        elif cmd == "set_url" and group and data.get("url"):
            getattr(self, "_url_var_{}".format(group)).set(normalize_url(data["url"]))
        elif cmd == "schedule" and group and group != "all":
            self._schedule_from_remote(group, data)
        elif cmd in ("cancel_task", "delete_task") and group:
            self._task_from_remote(group, data, delete=(cmd == "delete_task"))
        elif cmd == "reboot_all":
            self._reboot_all_devices()
        elif cmd == "reboot_device" and data.get("serial"):
            self._reboot_one_device(data["serial"])
        elif cmd == "refresh_devices":
            self._refresh_devices()
        self._write_fleet_state()

    def _schedule_from_remote(self, group, data):
        url = normalize_url(data.get("url", ""))
        try:
            t_start = self._parse_hhmm(data.get("t_start", ""))
            t_end   = self._parse_hhmm(data.get("t_end", ""))
        except Exception:
            return
        if not url or self._find_row(group, url, t_start) is not None:
            return
        self._enqueue(group, url, t_start, t_end, source="remote")

    def _task_from_remote(self, group, data, delete=False):
        """Cancel/delete a task by (url, t_start); fall back to the row index."""
        url = normalize_url(data.get("url", "")) if data.get("url") else ""
        t_start = (data.get("t_start") or "").replace(".", ":")
        rows = self._history_rows(group)
        target = None
        if url:
            target = next((r for r in rows if r._task["url"] == url and
                           (not t_start or (r._task["t_start"] or "") == t_start)), None)
        elif 0 <= data.get("index", -1) < len(rows):
            target = rows[data["index"]]
        if target is not None:
            self._cancel_row(target, destroy=delete)

    def _reboot_all_devices(self):
        serials = [d["serial"] for d in self.devices if d.get("state") == "device"]
        def do_reboot():
            for s in serials:
                adb_run("-s", s, "reboot", timeout=10)
        threading.Thread(target=do_reboot, daemon=True).start()

    def _reboot_one_device(self, serial):
        threading.Thread(target=lambda: adb_run("-s", serial, "reboot", timeout=10),
                         daemon=True).start()

    def _btn(self, parent, text, cmd, color=None):
        return tk.Button(parent, text=text, bg=C["bg"], fg=color or C["text"],
                         relief="flat", font=F["small"], cursor="hand2",
                         padx=8, pady=4, activebackground=C["border"],
                         activeforeground=color or C["text"], command=cmd)


if __name__ == "__main__":
    app = FleetApp()

    def on_close():
        # Stop every group and leave the browsers closed with no saved tabs
        for g in GROUP_IDS:
            for attr in ("_stop_event_", "_tab_stop_", "_scroll_stop_"):
                ev = getattr(app, attr + g, None)
                if ev:
                    ev.set()
        serials = [d["serial"] for d in app.devices if d.get("state") == "device"]
        def close_all():
            for s in serials:
                close_browser(s)
        t = threading.Thread(target=close_all, daemon=False)
        t.start()
        t.join(timeout=15)
        app.destroy()

    app.protocol("WM_DELETE_WINDOW", on_close)
    app.mainloop()

"""
G29 RPM LED Controller — GUI Edition
Drives Logitech G29 shift indicator LEDs from FH5 / ETS2 engine RPM.
"""

import sys
import os
import json
import time
import struct
import socket
import mmap
import subprocess
import threading
import tkinter as tk
import customtkinter as ctk
from PIL import Image, ImageDraw

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

G29_VENDOR_ID = 0x046D
G29_PRODUCT_IDS = [0xC24F, 0xC260]

LED_STATES = [0x00, 0x01, 0x03, 0x07, 0x0F, 0x1F]

DEFAULT_THRESHOLDS = [60, 70, 80, 85, 90]
DEFAULT_BLINK = 95
BLINK_INTERVAL = 0.05

FH5_DEFAULT_PORT = 5300
FH5_PACKET_MIN_SIZE = 324
FH5_OFF_IS_RACE_ON = 0
FH5_OFF_MAX_RPM = 8
FH5_OFF_IDLE_RPM = 12
FH5_OFF_CURRENT_RPM = 16

ETS2_SHM_NAME = "Local\\SCSTelemetry"
ETS2_SHM_SIZE = 32 * 1024
ETS2_OFF_SDK_ACTIVE = 0
ETS2_OFF_PAUSED = 4
ETS2_OFF_RPM_MAX = 740
ETS2_OFF_RPM_CURRENT = 952
ETS2_DEFAULT_IDLE_RPM = 550.0

POLL_HZ = 60
POLL_INTERVAL = 1.0 / POLL_HZ
AUTO_TIMEOUT = 3.0

SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")

LED_COLORS_ON = ["#22c55e", "#22c55e", "#f59e0b", "#f59e0b", "#ef4444"]
LED_COLORS_OFF = ["#1e3a1e", "#1e3a1e", "#3a2e10", "#3a2e10", "#3a1515"]

GAME_PROCESSES = {
    "fh5": ["ForzaHorizon5.exe", "forza_gaming.desktop.x64_release_final.exe"],
    "ets2": ["eurotrucks2.exe", "amtrucks.exe"],
}

APP_NAME = "G29 RPM LEDs"
BG_DARK = "#1a1a2e"
BG_CARD = "#16213e"
BG_CARD_ALT = "#0f3460"
ACCENT = "#e94560"
TEXT_PRIMARY = "#eee"
TEXT_DIM = "#7a7a9a"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class Settings:
    def __init__(self):
        self.mode = "auto"
        self.port = FH5_DEFAULT_PORT
        self.thresholds = list(DEFAULT_THRESHOLDS)
        self.blink_threshold = DEFAULT_BLINK
        self.steering_range = 900
        self.load()

    def load(self):
        try:
            with open(SETTINGS_FILE, "r") as f:
                data = json.load(f)
            self.mode = data.get("mode", self.mode)
            self.port = data.get("port", self.port)
            self.thresholds = data.get("thresholds", self.thresholds)
            self.blink_threshold = data.get("blink_threshold", self.blink_threshold)
            self.steering_range = data.get("steering_range", self.steering_range)
        except Exception:
            pass

    def save(self):
        data = {
            "mode": self.mode,
            "port": self.port,
            "thresholds": self.thresholds,
            "blink_threshold": self.blink_threshold,
            "steering_range": self.steering_range,
        }
        try:
            with open(SETTINGS_FILE, "w") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Game Process Detection
# ---------------------------------------------------------------------------

def detect_running_games():
    """Return set of detected games: {'fh5', 'ets2'} or empty set."""
    detected = set()
    try:
        output = subprocess.check_output(
            "tasklist /NH /FO CSV", shell=True, text=True,
            timeout=3, stderr=subprocess.DEVNULL
        ).lower()
        for game, procs in GAME_PROCESSES.items():
            for proc in procs:
                if proc.lower() in output:
                    detected.add(game)
                    break
    except Exception:
        pass
    return detected


# ---------------------------------------------------------------------------
# G29 HID
# ---------------------------------------------------------------------------

class G29:
    def __init__(self):
        import hid
        self.device = None
        self.product_id = None
        for pid in G29_PRODUCT_IDS:
            try:
                d = hid.device()
                d.open(G29_VENDOR_ID, pid)
                self.device = d
                self.product_id = pid
                break
            except Exception:
                continue
        if self.device is None:
            raise RuntimeError("G29 not found. Check USB connection.")

    def set_leds(self, state: int):
        payload = bytes([0x00, 0xF8, 0x12, state & 0x1F, 0x00, 0x00, 0x00, 0x01])
        self.device.write(payload)

    def set_range(self, degrees: int):
        """Set steering operating range (40-900 degrees)."""
        degrees = max(40, min(900, degrees))
        low = degrees & 0xFF
        high = (degrees >> 8) & 0xFF
        payload = bytes([0x00, 0xF8, 0x81, low, high, 0x00, 0x00, 0x00])
        self.device.write(payload)

    def close(self):
        if self.device:
            try:
                self.set_leds(0x00)
            except Exception:
                pass
            self.device.close()
            self.device = None


# ---------------------------------------------------------------------------
# Telemetry Sources
# ---------------------------------------------------------------------------

class FH5Source:
    def __init__(self, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.settimeout(0.1)

    def poll(self):
        try:
            data, _ = self.sock.recvfrom(1024)
        except socket.timeout:
            return None
        if len(data) < FH5_PACKET_MIN_SIZE:
            return None
        is_race_on = struct.unpack_from("<i", data, FH5_OFF_IS_RACE_ON)[0]
        if is_race_on == 0:
            return None
        max_rpm = struct.unpack_from("<f", data, FH5_OFF_MAX_RPM)[0]
        idle_rpm = struct.unpack_from("<f", data, FH5_OFF_IDLE_RPM)[0]
        current_rpm = struct.unpack_from("<f", data, FH5_OFF_CURRENT_RPM)[0]
        if max_rpm <= 0:
            return None
        return (current_rpm, idle_rpm, max_rpm)

    def close(self):
        self.sock.close()


class ETS2Source:
    def __init__(self):
        self.mm = None
        try:
            self.mm = mmap.mmap(-1, ETS2_SHM_SIZE, tagname=ETS2_SHM_NAME, access=mmap.ACCESS_READ)
        except Exception:
            pass

    def poll(self):
        if self.mm is None:
            try:
                self.mm = mmap.mmap(-1, ETS2_SHM_SIZE, tagname=ETS2_SHM_NAME, access=mmap.ACCESS_READ)
            except Exception:
                return None
        try:
            sdk_active = struct.unpack_from("<I", self.mm, ETS2_OFF_SDK_ACTIVE)[0]
            if sdk_active == 0:
                return None
            paused = struct.unpack_from("<I", self.mm, ETS2_OFF_PAUSED)[0]
            if paused != 0:
                return None
            rpm_max = struct.unpack_from("<f", self.mm, ETS2_OFF_RPM_MAX)[0]
            rpm_current = struct.unpack_from("<f", self.mm, ETS2_OFF_RPM_CURRENT)[0]
            if rpm_max <= 0:
                return None
            return (rpm_current, ETS2_DEFAULT_IDLE_RPM, rpm_max)
        except Exception:
            return None

    def close(self):
        if self.mm:
            self.mm.close()
            self.mm = None


# ---------------------------------------------------------------------------
# RPM -> LED logic
# ---------------------------------------------------------------------------

def rpm_to_led_state(current, idle, max_rpm, thresholds):
    if max_rpm <= idle:
        return 0x00
    pct = (current - idle) / (max_rpm - idle) * 100
    pct = max(0.0, min(100.0, pct))
    state = 0x00
    for i, t in enumerate(thresholds):
        if pct >= t:
            state = LED_STATES[i + 1]
        else:
            break
    return state


def apply_blink(current, idle, max_rpm, state, blink_threshold):
    if max_rpm <= idle:
        return state
    pct = (current - idle) / (max_rpm - idle) * 100
    if pct >= blink_threshold:
        if int(time.time() / BLINK_INTERVAL) % 2 == 0:
            return 0x1F
        else:
            return 0x00
    return state


def rpm_percentage(current, idle, max_rpm):
    if max_rpm <= idle:
        return 0.0
    pct = (current - idle) / (max_rpm - idle)
    return max(0.0, min(1.0, pct))


# ---------------------------------------------------------------------------
# Telemetry Worker Thread
# ---------------------------------------------------------------------------

class TelemetryWorker:
    def __init__(self, app):
        self.app = app
        self.running = False
        self.thread = None
        self.g29 = None
        self.fh5 = None
        self.ets2 = None

    def start(self, mode, port, thresholds, blink_threshold, steering_range=900):
        if self.running:
            return
        self.mode = mode
        self.port = port
        self.thresholds = list(thresholds)
        self.blink_threshold = blink_threshold
        self.steering_range = steering_range
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)
            self.thread = None

    def update_thresholds(self, thresholds, blink_threshold):
        self.thresholds = list(thresholds)
        self.blink_threshold = blink_threshold

    def _run(self):
        try:
            self.g29 = G29()
            self.g29.set_range(self.steering_range)
            self.app.after(0, lambda: self.app.set_status("Connected & listening", "#22c55e"))
        except RuntimeError as e:
            self.app.after(0, lambda: self.app.set_status(str(e), "#ef4444"))
            self.running = False
            self.app.after(0, self.app.on_worker_stopped)
            return

        try:
            if self.mode in ("fh5", "auto"):
                self.fh5 = FH5Source(self.port)
            if self.mode in ("ets2", "auto"):
                self.ets2 = ETS2Source()
        except Exception as e:
            self.app.after(0, lambda: self.app.set_status(f"Source error: {e}", "#ef4444"))
            self._cleanup()
            self.app.after(0, self.app.on_worker_stopped)
            return

        prev_state = -1
        active_source = None
        last_data_time = 0.0

        while self.running:
            rpm_data = None
            source_label = ""

            if self.mode == "fh5":
                rpm_data = self.fh5.poll()
                source_label = "Forza Horizon 5"
            elif self.mode == "ets2":
                rpm_data = self.ets2.poll()
                source_label = "Euro Truck Sim 2"
            else:
                if active_source == "fh5" or active_source is None:
                    if self.fh5:
                        rpm_data = self.fh5.poll()
                    if rpm_data:
                        active_source = "fh5"
                        source_label = "Forza Horizon 5"
                        last_data_time = time.time()
                if rpm_data is None and (active_source == "ets2" or active_source is None or
                                          time.time() - last_data_time > AUTO_TIMEOUT):
                    if self.ets2:
                        rpm_data = self.ets2.poll()
                    if rpm_data:
                        active_source = "ets2"
                        source_label = "Euro Truck Sim 2"
                        last_data_time = time.time()
                if rpm_data is None and active_source and time.time() - last_data_time > AUTO_TIMEOUT:
                    active_source = None
                if not source_label:
                    source_label = ""

            if rpm_data:
                current_rpm, idle_rpm, max_rpm = rpm_data
                state = rpm_to_led_state(current_rpm, idle_rpm, max_rpm, self.thresholds)
                state = apply_blink(current_rpm, idle_rpm, max_rpm, state, self.blink_threshold)
                pct = rpm_percentage(current_rpm, idle_rpm, max_rpm)

                if state != prev_state:
                    try:
                        self.g29.set_leds(state)
                    except Exception:
                        pass
                    prev_state = state

                self.app.after(0, lambda c=current_rpm, m=max_rpm, p=pct, s=state, sl=source_label:
                    self.app.update_display(c, m, p, s, sl))
            else:
                if prev_state != 0x00:
                    try:
                        self.g29.set_leds(0x00)
                    except Exception:
                        pass
                    prev_state = 0x00
                self.app.after(0, lambda sl=source_label:
                    self.app.update_display(0, 0, 0, 0x00, sl, waiting=True))

            time.sleep(POLL_INTERVAL)

        self._cleanup()
        self.app.after(0, self.app.on_worker_stopped)

    def _cleanup(self):
        if self.g29:
            self.g29.close()
            self.g29 = None
        if self.fh5:
            self.fh5.close()
            self.fh5 = None
        if self.ets2:
            self.ets2.close()
            self.ets2 = None
        self.running = False

    def test_leds(self):
        def _cycle():
            try:
                g29 = G29()
                self.app.after(0, lambda: self.app.set_status("Testing LEDs...", "#f59e0b"))
                for state in LED_STATES:
                    g29.set_leds(state)
                    self.app.after(0, lambda s=state: self.app.update_led_circles(s))
                    time.sleep(0.35)
                for _ in range(6):
                    g29.set_leds(0x1F)
                    self.app.after(0, lambda: self.app.update_led_circles(0x1F))
                    time.sleep(0.08)
                    g29.set_leds(0x00)
                    self.app.after(0, lambda: self.app.update_led_circles(0x00))
                    time.sleep(0.08)
                g29.set_leds(0x00)
                g29.close()
                self.app.after(0, lambda: self.app.update_led_circles(0x00))
                self.app.after(0, lambda: self.app.set_status("LED test complete", "#22c55e"))
            except RuntimeError as e:
                self.app.after(0, lambda: self.app.set_status(str(e), "#ef4444"))
            finally:
                self.app.after(0, lambda: self.app.test_btn.configure(state="normal"))

        self.app.test_btn.configure(state="disabled")
        threading.Thread(target=_cycle, daemon=True).start()


# ---------------------------------------------------------------------------
# System Tray
# ---------------------------------------------------------------------------

def create_tray_icon(app):
    try:
        import pystray
    except ImportError:
        return None

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    colors = ["#22c55e", "#22c55e", "#f59e0b", "#f59e0b", "#ef4444"]
    for i, color in enumerate(colors):
        x = 6 + i * 12
        draw.ellipse([x, 24, x + 10, 34], fill=color)
    draw.rectangle([4, 40, 60, 56], fill="#333333", outline="#555555")

    def on_show(icon, item):
        icon.stop()
        app.after(0, app.show_from_tray)

    def on_quit(icon, item):
        icon.stop()
        app.after(0, app.quit_app)

    menu = pystray.Menu(
        pystray.MenuItem("Show", on_show, default=True),
        pystray.MenuItem("Quit", on_quit),
    )
    return pystray.Icon(APP_NAME, img, APP_NAME, menu)


# ---------------------------------------------------------------------------
# GUI Application
# ---------------------------------------------------------------------------

class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.settings = Settings()
        self.worker = TelemetryWorker(self)
        self.tray_icon = None
        self.is_running = False

        self._build_ui()
        self._load_settings_to_ui()
        self._detect_wheel()
        self._start_game_detection()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Unmap>", self._on_minimize)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.title(APP_NAME)
        self.geometry("440x900")
        self.minsize(420, 870)
        self.resizable(True, True)
        self.configure(fg_color=BG_DARK)

        ctk.set_appearance_mode("dark")

        # --- Status Cards Row ---
        status_row = ctk.CTkFrame(self, fg_color="transparent")
        status_row.pack(fill="x", padx=16, pady=(14, 6))
        status_row.columnconfigure(0, weight=1)
        status_row.columnconfigure(1, weight=1)

        # Wheel Card
        self.wheel_card = ctk.CTkFrame(status_row, fg_color=BG_CARD, corner_radius=12)
        self.wheel_card.grid(row=0, column=0, sticky="nsew", padx=(0, 5))

        ctk.CTkLabel(self.wheel_card, text="WHEEL", font=ctk.CTkFont(size=10),
                     text_color=TEXT_DIM).pack(anchor="w", padx=14, pady=(10, 0))
        self.wheel_dot = ctk.CTkLabel(self.wheel_card, text="", font=ctk.CTkFont(size=13, weight="bold"),
                                       text_color="#ef4444")
        self.wheel_dot.pack(anchor="w", padx=14, pady=(2, 10))

        # Game Card
        self.game_card = ctk.CTkFrame(status_row, fg_color=BG_CARD, corner_radius=12)
        self.game_card.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        ctk.CTkLabel(self.game_card, text="GAME", font=ctk.CTkFont(size=10),
                     text_color=TEXT_DIM).pack(anchor="w", padx=14, pady=(10, 0))
        self.game_dot = ctk.CTkLabel(self.game_card, text="Scanning...", font=ctk.CTkFont(size=13, weight="bold"),
                                      text_color=TEXT_DIM)
        self.game_dot.pack(anchor="w", padx=14, pady=(2, 10))

        # --- RPM Display ---
        rpm_frame = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=12)
        rpm_frame.pack(fill="x", padx=16, pady=6)

        self.rpm_label = ctk.CTkLabel(rpm_frame, text="0", font=ctk.CTkFont(size=48, weight="bold"),
                                       text_color=TEXT_PRIMARY)
        self.rpm_label.pack(padx=16, pady=(14, 0))

        self.rpm_sub = ctk.CTkLabel(rpm_frame, text="RPM", font=ctk.CTkFont(size=13),
                                     text_color=TEXT_DIM)
        self.rpm_sub.pack(pady=(0, 4))

        # Progress bar
        bar_frame = ctk.CTkFrame(rpm_frame, fg_color="transparent")
        bar_frame.pack(fill="x", padx=16, pady=(0, 4))

        self.rpm_bar = ctk.CTkProgressBar(bar_frame, height=14, corner_radius=7,
                                           fg_color="#0d1b2a", progress_color="#22c55e")
        self.rpm_bar.pack(fill="x")
        self.rpm_bar.set(0)

        self.pct_label = ctk.CTkLabel(rpm_frame, text="0%", font=ctk.CTkFont(size=20, weight="bold"),
                                       text_color=TEXT_DIM)
        self.pct_label.pack(pady=(2, 4))

        # LED Circles
        led_row = ctk.CTkFrame(rpm_frame, fg_color="transparent")
        led_row.pack(pady=(0, 14))
        self.led_canvases = []
        for i in range(5):
            canvas = tk.Canvas(led_row, width=36, height=36, bg=BG_CARD,
                               highlightthickness=0, bd=0)
            canvas.pack(side="left", padx=5)
            canvas.create_oval(3, 3, 33, 33, fill=LED_COLORS_OFF[i],
                               outline="#333", width=2, tags="led")
            self.led_canvases.append(canvas)

        # --- Game Mode Selection ---
        mode_frame = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=12)
        mode_frame.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(mode_frame, text="MODE", font=ctk.CTkFont(size=10),
                     text_color=TEXT_DIM).pack(anchor="w", padx=14, pady=(10, 6))

        mode_btn_row = ctk.CTkFrame(mode_frame, fg_color="transparent")
        mode_btn_row.pack(fill="x", padx=14, pady=(0, 4))

        self.mode_var = ctk.StringVar(value=self.settings.mode)
        self.mode_buttons = {}
        for label, val in [("FH5", "fh5"), ("ETS2", "ets2"), ("Auto", "auto")]:
            btn = ctk.CTkButton(mode_btn_row, text=label, width=80, height=32,
                                font=ctk.CTkFont(size=12, weight="bold"),
                                fg_color="#333", hover_color="#444", corner_radius=8,
                                command=lambda v=val: self._set_mode(v))
            btn.pack(side="left", padx=(0, 6))
            self.mode_buttons[val] = btn

        # Port row
        port_row = ctk.CTkFrame(mode_frame, fg_color="transparent")
        port_row.pack(fill="x", padx=14, pady=(4, 10))
        ctk.CTkLabel(port_row, text="FH5 UDP Port", font=ctk.CTkFont(size=11),
                     text_color=TEXT_DIM).pack(side="left")
        self.port_entry = ctk.CTkEntry(port_row, width=70, height=28, font=ctk.CTkFont(size=12),
                                        fg_color="#0d1b2a", border_color="#333", corner_radius=6)
        self.port_entry.pack(side="right")

        # --- Steering Range ---
        steer_frame = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=12)
        steer_frame.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(steer_frame, text="STEERING RANGE", font=ctk.CTkFont(size=10),
                     text_color=TEXT_DIM).pack(anchor="w", padx=14, pady=(10, 6))

        steer_row = ctk.CTkFrame(steer_frame, fg_color="transparent")
        steer_row.pack(fill="x", padx=14, pady=(0, 4))

        self.steer_value_label = ctk.CTkLabel(steer_row, text="900°",
                                               font=ctk.CTkFont(size=20, weight="bold"),
                                               text_color=ACCENT)
        self.steer_value_label.pack(side="right", padx=(8, 0))

        self.steer_slider = ctk.CTkSlider(steer_row, from_=40, to=900, number_of_steps=86,
                                           height=14, fg_color="#0d1b2a",
                                           progress_color=ACCENT, button_color=ACCENT,
                                           button_hover_color="#c73550",
                                           command=self._on_steer_change)
        self.steer_slider.pack(side="left", fill="x", expand=True)

        # Preset buttons
        preset_row = ctk.CTkFrame(steer_frame, fg_color="transparent")
        preset_row.pack(fill="x", padx=14, pady=(0, 10))
        for deg in [270, 360, 540, 720, 900]:
            ctk.CTkButton(preset_row, text=f"{deg}°", width=52, height=26,
                          font=ctk.CTkFont(size=11), corner_radius=6,
                          fg_color="#333", hover_color="#444",
                          command=lambda d=deg: self._set_steer_preset(d)).pack(side="left", padx=(0, 4))

        # --- Thresholds ---
        thresh_frame = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=12)
        thresh_frame.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(thresh_frame, text="LED THRESHOLDS", font=ctk.CTkFont(size=10),
                     text_color=TEXT_DIM).pack(anchor="w", padx=14, pady=(10, 6))

        slider_defs = [
            ("LED 1", "#22c55e"), ("LED 2", "#22c55e"),
            ("LED 3", "#f59e0b"), ("LED 4", "#f59e0b"),
            ("LED 5", "#ef4444"), ("Blink", "#ff4d6d"),
        ]
        self.threshold_sliders = []
        self.threshold_value_labels = []

        for i, (label, color) in enumerate(slider_defs):
            row = ctk.CTkFrame(thresh_frame, fg_color="transparent")
            row.pack(fill="x", padx=14, pady=1)

            ctk.CTkLabel(row, text=label, font=ctk.CTkFont(size=11),
                         text_color=TEXT_DIM, width=50, anchor="w").pack(side="left")

            val_label = ctk.CTkLabel(row, text="60%", font=ctk.CTkFont(size=11, weight="bold"),
                                     text_color=color, width=36, anchor="e")
            val_label.pack(side="right")
            self.threshold_value_labels.append(val_label)

            slider = ctk.CTkSlider(row, from_=10, to=100, number_of_steps=90, height=14,
                                   fg_color="#0d1b2a",
                                   progress_color=color, button_color=color,
                                   button_hover_color=color,
                                   command=lambda v, idx=i: self._on_threshold_change(idx, v))
            slider.pack(side="right", fill="x", expand=True, padx=(6, 6))
            self.threshold_sliders.append(slider)

        # Threshold buttons
        thresh_btn_row = ctk.CTkFrame(thresh_frame, fg_color="transparent")
        thresh_btn_row.pack(fill="x", padx=14, pady=(6, 10))

        ctk.CTkButton(thresh_btn_row, text="Reset", width=70, height=28,
                      font=ctk.CTkFont(size=11), fg_color="#333", hover_color="#444",
                      corner_radius=6, command=self._reset_thresholds).pack(side="right")

        # --- Action Buttons ---
        action_frame = ctk.CTkFrame(self, fg_color="transparent")
        action_frame.pack(fill="x", padx=16, pady=(6, 4))

        self.start_btn = ctk.CTkButton(action_frame, text="Start", height=42,
                                       font=ctk.CTkFont(size=15, weight="bold"),
                                       fg_color="#22c55e", hover_color="#16a34a",
                                       text_color="#000", corner_radius=10,
                                       command=self.toggle_start)
        self.start_btn.pack(fill="x", pady=(0, 6))

        btn_row2 = ctk.CTkFrame(action_frame, fg_color="transparent")
        btn_row2.pack(fill="x")
        btn_row2.columnconfigure(0, weight=1)
        btn_row2.columnconfigure(1, weight=1)
        btn_row2.columnconfigure(2, weight=1)

        self.test_btn = ctk.CTkButton(btn_row2, text="Test LEDs", height=34,
                                      font=ctk.CTkFont(size=12),
                                      fg_color=BG_CARD, hover_color="#1a2d50",
                                      corner_radius=8, command=self._test_leds)
        self.test_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self.save_btn = ctk.CTkButton(btn_row2, text="Save", height=34,
                                      font=ctk.CTkFont(size=12),
                                      fg_color=BG_CARD, hover_color="#1a2d50",
                                      corner_radius=8, command=self._save_clicked)
        self.save_btn.grid(row=0, column=1, sticky="ew", padx=3)

        self.refresh_btn = ctk.CTkButton(btn_row2, text="Refresh", height=34,
                                         font=ctk.CTkFont(size=12),
                                         fg_color=BG_CARD, hover_color="#1a2d50",
                                         corner_radius=8, command=self._refresh_all)
        self.refresh_btn.grid(row=0, column=2, sticky="ew", padx=(3, 0))

        # --- Status Bar ---
        self.status_label = ctk.CTkLabel(self, text="Ready", font=ctk.CTkFont(size=11),
                                          text_color=TEXT_DIM)
        self.status_label.pack(pady=(6, 10))

    # --------------------------------------------------------- Mode buttons
    def _set_mode(self, mode):
        self.mode_var.set(mode)
        self._update_mode_buttons()

    def _update_mode_buttons(self):
        current = self.mode_var.get()
        for val, btn in self.mode_buttons.items():
            if val == current:
                btn.configure(fg_color=ACCENT, hover_color="#c73550", text_color="#fff")
            else:
                btn.configure(fg_color="#333", hover_color="#444", text_color=TEXT_PRIMARY)

    # ------------------------------------------------------ Settings load/save
    def _load_settings_to_ui(self):
        self.mode_var.set(self.settings.mode)
        self._update_mode_buttons()
        self.port_entry.delete(0, "end")
        self.port_entry.insert(0, str(self.settings.port))
        for i, val in enumerate(self.settings.thresholds):
            self.threshold_sliders[i].set(val)
            self.threshold_value_labels[i].configure(text=f"{int(val)}%")
        self.threshold_sliders[5].set(self.settings.blink_threshold)
        self.threshold_value_labels[5].configure(text=f"{int(self.settings.blink_threshold)}%")
        self.steer_slider.set(self.settings.steering_range)
        self.steer_value_label.configure(text=f"{self.settings.steering_range}°")

    def _save_settings_from_ui(self):
        self.settings.mode = self.mode_var.get()
        try:
            self.settings.port = int(self.port_entry.get())
        except ValueError:
            self.settings.port = FH5_DEFAULT_PORT
        self.settings.thresholds = [int(self.threshold_sliders[i].get()) for i in range(5)]
        self.settings.blink_threshold = int(self.threshold_sliders[5].get())
        self.settings.steering_range = int(self.steer_slider.get())
        self.settings.save()

    def _save_clicked(self):
        self._save_settings_from_ui()
        self._apply_steering_range()
        self.set_status("Settings saved & applied", "#22c55e")
        self.after(2000, lambda: self.set_status("Ready", TEXT_DIM) if "saved" in self.status_label.cget("text") else None)

    # -------------------------------------------------------- Threshold sliders
    def _on_threshold_change(self, idx, value):
        val = int(value)
        self.threshold_value_labels[idx].configure(text=f"{val}%")
        if self.worker.running:
            thresholds = [int(self.threshold_sliders[i].get()) for i in range(5)]
            blink = int(self.threshold_sliders[5].get())
            self.worker.update_thresholds(thresholds, blink)

    def _reset_thresholds(self):
        for i, val in enumerate(DEFAULT_THRESHOLDS):
            self.threshold_sliders[i].set(val)
            self.threshold_value_labels[i].configure(text=f"{val}%")
        self.threshold_sliders[5].set(DEFAULT_BLINK)
        self.threshold_value_labels[5].configure(text=f"{DEFAULT_BLINK}%")
        if self.worker.running:
            self.worker.update_thresholds(DEFAULT_THRESHOLDS, DEFAULT_BLINK)

    # ------------------------------------------------------- Steering range
    def _on_steer_change(self, value):
        deg = int(value)
        # Snap to nearest 10
        deg = round(deg / 10) * 10
        deg = max(40, min(900, deg))
        self.steer_value_label.configure(text=f"{deg}°")

    def _set_steer_preset(self, degrees):
        self.steer_slider.set(degrees)
        self.steer_value_label.configure(text=f"{degrees}°")
        self._apply_steering_range(degrees)

    def _apply_steering_range(self, degrees=None):
        if degrees is None:
            degrees = int(self.steer_slider.get())
            degrees = round(degrees / 10) * 10
            degrees = max(40, min(900, degrees))
        def _send():
            try:
                g29 = G29()
                g29.set_range(degrees)
                g29.close()
                self.after(0, lambda: self.set_status(f"Steering set to {degrees}°", "#22c55e"))
            except RuntimeError as e:
                self.after(0, lambda: self.set_status(str(e), "#ef4444"))
        threading.Thread(target=_send, daemon=True).start()

    # ------------------------------------------------------- Wheel detection
    def _detect_wheel(self):
        def _check():
            try:
                import hid
                for pid in G29_PRODUCT_IDS:
                    try:
                        d = hid.device()
                        d.open(G29_VENDOR_ID, pid)
                        d.close()
                        self.after(0, lambda: self.wheel_dot.configure(
                            text="Connected", text_color="#22c55e"))
                        return
                    except Exception:
                        continue
                self.after(0, lambda: self.wheel_dot.configure(
                    text="Not detected", text_color="#ef4444"))
            except Exception:
                self.after(0, lambda: self.wheel_dot.configure(
                    text="HID error", text_color="#ef4444"))
        threading.Thread(target=_check, daemon=True).start()

    # ------------------------------------------------------- Game detection
    def _start_game_detection(self):
        """Periodically check if FH5/ETS2 is running and update the UI."""
        def _poll():
            games = detect_running_games()
            if "fh5" in games and "ets2" in games:
                label, color = "FH5 + ETS2 running", "#22c55e"
            elif "fh5" in games:
                label, color = "Forza Horizon 5", "#22c55e"
            elif "ets2" in games:
                label, color = "Euro Truck Sim 2", "#22c55e"
            else:
                label, color = "No game detected", TEXT_DIM
            self.after(0, lambda: self.game_dot.configure(text=label, text_color=color))

        def _loop():
            while True:
                _poll()
                time.sleep(5)

        threading.Thread(target=_loop, daemon=True).start()

    def _refresh_all(self):
        self._detect_wheel()
        self.set_status("Refreshing...", TEXT_DIM)

    # ------------------------------------------------------- Start / Stop
    def toggle_start(self):
        if self.is_running:
            self._stop()
        else:
            self._start()

    def _start(self):
        self._save_settings_from_ui()
        mode = self.mode_var.get()
        try:
            port = int(self.port_entry.get())
        except ValueError:
            port = FH5_DEFAULT_PORT
        thresholds = [int(self.threshold_sliders[i].get()) for i in range(5)]
        blink = int(self.threshold_sliders[5].get())

        steer = int(self.steer_slider.get())
        steer = round(steer / 10) * 10

        self.is_running = True
        self.start_btn.configure(text="Stop", fg_color="#ef4444", hover_color="#dc2626")
        self.test_btn.configure(state="disabled")
        self.set_status("Connecting...", "#f59e0b")
        self.worker.start(mode, port, thresholds, blink, steer)

    def _stop(self):
        self.set_status("Stopping...", "#f59e0b")
        self.worker.stop()

    def on_worker_stopped(self):
        self.is_running = False
        self.start_btn.configure(text="Start", fg_color="#22c55e", hover_color="#16a34a")
        self.test_btn.configure(state="normal")
        self.update_led_circles(0x00)
        self.rpm_bar.set(0)
        self.rpm_label.configure(text="0")
        self.rpm_sub.configure(text="RPM")
        self.pct_label.configure(text="0%")
        if "Stopping" in self.status_label.cget("text"):
            self.set_status("Stopped", TEXT_DIM)

    def _test_leds(self):
        if self.is_running:
            return
        self.worker.test_leds()

    # ------------------------------------------------------- Display updates
    def update_display(self, current_rpm, max_rpm, pct, state, source, waiting=False):
        if waiting:
            self.rpm_label.configure(text="--")
            self.rpm_sub.configure(text="Waiting for game data...")
            self.pct_label.configure(text="")
            self.rpm_bar.set(0)
            self.update_led_circles(0x00)
        else:
            self.rpm_label.configure(text=f"{current_rpm:.0f}")
            self.rpm_sub.configure(text=f"/ {max_rpm:.0f} RPM  •  {source}")
            self.pct_label.configure(text=f"{pct * 100:.0f}%")
            self.rpm_bar.set(pct)
            if pct >= 0.90:
                self.rpm_bar.configure(progress_color="#ef4444")
                self.pct_label.configure(text_color="#ef4444")
            elif pct >= 0.75:
                self.rpm_bar.configure(progress_color="#f59e0b")
                self.pct_label.configure(text_color="#f59e0b")
            else:
                self.rpm_bar.configure(progress_color="#22c55e")
                self.pct_label.configure(text_color=TEXT_DIM)
            self.update_led_circles(state)

    def update_led_circles(self, state):
        for i in range(5):
            on = bool(state & (1 << i))
            color = LED_COLORS_ON[i] if on else LED_COLORS_OFF[i]
            self.led_canvases[i].itemconfig("led", fill=color)

    def set_status(self, text, color=TEXT_DIM):
        self.status_label.configure(text=text, text_color=color)

    # ------------------------------------------------------- System Tray
    def _on_minimize(self, event=None):
        if self.state() == "iconic":
            self.minimize_to_tray()

    def minimize_to_tray(self):
        self.withdraw()
        try:
            self.tray_icon = create_tray_icon(self)
            if self.tray_icon:
                threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception:
            self.deiconify()

    def show_from_tray(self):
        self.tray_icon = None
        self.deiconify()
        self.lift()
        self.focus_force()

    # ------------------------------------------------------- Close
    def on_close(self):
        self.quit_app()

    def quit_app(self):
        self._save_settings_from_ui()
        if self.worker.running:
            self.worker.stop()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()

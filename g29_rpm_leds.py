"""
G29 RPM LED Controller — Drives Logitech G29 shift indicator LEDs
from Forza Horizon 5 or Euro Truck Simulator 2 engine RPM telemetry.
"""

import sys
import time
import struct
import socket
import mmap
import ctypes

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Logitech G29 HID
G29_VENDOR_ID = 0x046D
G29_PRODUCT_IDS = [0xC24F, 0xC260]  # PS3 mode, PS4/PC mode

# LED bitmask states (cumulative, 5 LEDs)
LED_STATES = [0x00, 0x01, 0x03, 0x07, 0x0F, 0x1F]

# RPM thresholds (percentage of effective RPM range) for each LED level
RPM_THRESHOLDS = [0.60, 0.70, 0.80, 0.85, 0.90]

# Blink at redline
BLINK_THRESHOLD = 0.95
BLINK_INTERVAL = 0.05  # 50ms per toggle = 10Hz blink

# FH5 UDP
FH5_DEFAULT_PORT = 5300
FH5_PACKET_MIN_SIZE = 324
# Offsets in the FH5 "Sled" format (Dash format has +12 offset but RPM fields are the same)
FH5_OFF_IS_RACE_ON = 0     # int32
FH5_OFF_MAX_RPM = 8        # float
FH5_OFF_IDLE_RPM = 12      # float
FH5_OFF_CURRENT_RPM = 16   # float

# ETS2 Shared Memory (RenCloud scs-sdk-plugin)
ETS2_SHM_NAME = "Local\\SCSTelemetry"
ETS2_SHM_SIZE = 32 * 1024
ETS2_OFF_SDK_ACTIVE = 0    # uint32
ETS2_OFF_PAUSED = 4        # uint32
ETS2_OFF_RPM_MAX = 740     # float
ETS2_OFF_RPM_CURRENT = 952 # float
ETS2_DEFAULT_IDLE_RPM = 550.0

# Update rate
POLL_HZ = 60
POLL_INTERVAL = 1.0 / POLL_HZ

# Auto-mode fallback timeout
AUTO_TIMEOUT = 3.0


# ---------------------------------------------------------------------------
# G29 HID Controller
# ---------------------------------------------------------------------------

class G29:
    def __init__(self):
        import hid
        self.device = None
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
            raise RuntimeError(
                "G29 not found. Make sure the wheel is connected via USB.\n"
                "Try setting the mode switch on the wheel to PS3 if it's not detected."
            )

    def set_leds(self, state: int):
        """Write LED state byte to G29. state is a 5-bit bitmask (0x00-0x1F)."""
        payload = bytes([0x00, 0xF8, 0x12, state & 0x1F, 0x00, 0x00, 0x00, 0x01])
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
# RPM → LED mapping
# ---------------------------------------------------------------------------

def rpm_to_led_state(current: float, idle: float, max_rpm: float) -> int:
    """Convert RPM values to a 5-bit LED bitmask."""
    if max_rpm <= idle:
        return 0x00
    pct = (current - idle) / (max_rpm - idle)
    pct = max(0.0, min(1.0, pct))

    state = 0x00
    for i, threshold in enumerate(RPM_THRESHOLDS):
        if pct >= threshold:
            state = LED_STATES[i + 1]
        else:
            break
    return state


def apply_blink(current: float, idle: float, max_rpm: float, state: int) -> int:
    """If near redline, blink all LEDs on/off."""
    if max_rpm <= idle:
        return state
    pct = (current - idle) / (max_rpm - idle)
    if pct >= BLINK_THRESHOLD:
        # Toggle based on time
        if int(time.time() / BLINK_INTERVAL) % 2 == 0:
            return 0x1F
        else:
            return 0x00
    return state


# ---------------------------------------------------------------------------
# Forza Horizon 5 — UDP telemetry source
# ---------------------------------------------------------------------------

class FH5Source:
    def __init__(self, port: int = FH5_DEFAULT_PORT):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.settimeout(0.1)
        self.port = port

    def poll(self):
        """Returns (current_rpm, idle_rpm, max_rpm) or None."""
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


# ---------------------------------------------------------------------------
# Euro Truck Simulator 2 — shared memory telemetry source
# ---------------------------------------------------------------------------

class ETS2Source:
    def __init__(self):
        self.mm = None
        try:
            self.mm = mmap.mmap(-1, ETS2_SHM_SIZE, tagname=ETS2_SHM_NAME, access=mmap.ACCESS_READ)
        except Exception:
            pass  # Shared memory doesn't exist yet — game not running

    def poll(self):
        """Returns (current_rpm, idle_rpm, max_rpm) or None."""
        if self.mm is None:
            # Try to open again (game may have started)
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
# LED visual for console output
# ---------------------------------------------------------------------------

def led_visual(state: int) -> str:
    """Return a 5-char visual of which LEDs are on."""
    chars = []
    for i in range(5):
        if state & (1 << i):
            chars.append("\u25cf")  # filled circle
        else:
            chars.append("\u00b7")  # middle dot
    return "".join(chars)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def print_usage():
    print("G29 RPM LED Controller")
    print("Usage: python g29_rpm_leds.py [mode] [options]")
    print()
    print("Modes:")
    print("  fh5   - Forza Horizon 5 (UDP telemetry)")
    print("  ets2  - Euro Truck Simulator 2 (shared memory)")
    print("  auto  - Auto-detect active game (default)")
    print()
    print("Options:")
    print("  --port PORT  - UDP port for FH5 (default: 5300)")
    print()
    print("Setup:")
    print("  FH5:  Enable Data Out in game settings -> IP 127.0.0.1, port 5300")
    print("  ETS2: Install scs-sdk-plugin DLL in bin/win_x64/plugins/")


def main():
    # Parse args
    mode = "auto"
    port = FH5_DEFAULT_PORT
    args = sys.argv[1:]

    if "--help" in args or "-h" in args:
        print_usage()
        return

    i = 0
    while i < len(args):
        if args[i] in ("fh5", "ets2", "auto"):
            mode = args[i]
        elif args[i] == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
            i += 1
        i += 1

    # Connect to G29
    print("Connecting to G29...")
    try:
        g29 = G29()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    print(f"G29 connected (product ID: 0x{g29.product_id:04X})")

    # Initialize sources
    fh5 = None
    ets2 = None

    if mode in ("fh5", "auto"):
        fh5 = FH5Source(port)
        print(f"FH5: Listening on UDP port {port}")

    if mode in ("ets2", "auto"):
        ets2 = ETS2Source()
        print("ETS2: Watching shared memory")

    print(f"Mode: {mode.upper()} | Press Ctrl+C to quit")
    print()

    prev_state = -1
    active_source = None  # for auto mode: "fh5" or "ets2"
    last_data_time = 0.0

    try:
        while True:
            rpm_data = None
            source_label = ""

            if mode == "fh5":
                rpm_data = fh5.poll()
                source_label = "FH5"
            elif mode == "ets2":
                rpm_data = ets2.poll()
                source_label = "ETS2"
            else:
                # Auto mode — try active source first, fallback to other
                if active_source == "fh5" or active_source is None:
                    if fh5:
                        rpm_data = fh5.poll()
                    if rpm_data:
                        active_source = "fh5"
                        source_label = "FH5"
                        last_data_time = time.time()

                if rpm_data is None and (active_source == "ets2" or active_source is None or
                                          time.time() - last_data_time > AUTO_TIMEOUT):
                    if ets2:
                        rpm_data = ets2.poll()
                    if rpm_data:
                        active_source = "ets2"
                        source_label = "ETS2"
                        last_data_time = time.time()

                if rpm_data is None and active_source and time.time() - last_data_time > AUTO_TIMEOUT:
                    active_source = None  # reset, try both again

                if not source_label:
                    source_label = "---"

            if rpm_data:
                current_rpm, idle_rpm, max_rpm = rpm_data
                state = rpm_to_led_state(current_rpm, idle_rpm, max_rpm)
                state = apply_blink(current_rpm, idle_rpm, max_rpm, state)

                if state != prev_state:
                    g29.set_leds(state)
                    prev_state = state

                pct = (current_rpm - idle_rpm) / (max_rpm - idle_rpm) if max_rpm > idle_rpm else 0
                pct = max(0.0, min(1.0, pct))
                print(f"\r[{source_label}] {current_rpm:7.0f} / {max_rpm:.0f} RPM ({pct*100:4.0f}%) LEDs: {led_visual(state)}  ", end="", flush=True)
            else:
                if prev_state != 0x00:
                    g29.set_leds(0x00)
                    prev_state = 0x00
                print(f"\r[{source_label}] Waiting for game data...          ", end="", flush=True)

            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\n\nShutting down...")
    finally:
        g29.close()
        if fh5:
            fh5.close()
        if ets2:
            ets2.close()
        print("LEDs off. Goodbye!")


if __name__ == "__main__":
    main()

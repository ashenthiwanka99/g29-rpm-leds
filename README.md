# G29 RPM LED Controller

Drives the Logitech G29 shift indicator LEDs using engine RPM from Forza Horizon 5 or Euro Truck Simulator 2.

## Setup

### 1. Install dependencies

```
cd D:\g29-rpm-leds
pip install -r requirements.txt
```

### 2. Game-specific setup

#### Forza Horizon 5

1. Open FH5 → **Settings** → **HUD and Gameplay**
2. Scroll to **Data Out**
3. Set **Data Out** to **ON**
4. Set **Data Out IP Address** to `127.0.0.1`
5. Set **Data Out IP Port** to `5300`

#### Euro Truck Simulator 2

1. Download the latest **scs-sdk-plugin** DLL from:
   https://github.com/RenCloud/scs-sdk-plugin/releases
2. Extract `scs-telemetry.dll` to your ETS2 install folder:
   ```
   <Steam>\steamapps\common\Euro Truck Simulator 2\bin\win_x64\plugins\
   ```
   Create the `plugins` folder if it doesn't exist.
3. Launch ETS2 — the plugin loads automatically.

### 3. G29

- Connect the G29 via USB
- If not detected, try setting the **mode switch** (on the wheel) to **PS3**
- The app auto-detects both PS3 mode (0xC24F) and PS4/PC mode (0xC260)

## Usage

### GUI App (recommended)

```bash
python g29_rpm_gui.py
```

Features:
- Toggle between FH5 / ETS2 / Auto mode
- Live RPM bar with color-coded progress (green → orange → red)
- Visual LED indicator circles
- Adjustable LED threshold sliders (customize when each LED lights up)
- Test LEDs button (cycles through patterns without a game running)
- Settings auto-saved between sessions
- Minimizes to system tray

### Console App

```bash
python g29_rpm_leds.py fh5         # Forza Horizon 5
python g29_rpm_leds.py ets2        # Euro Truck Simulator 2
python g29_rpm_leds.py auto        # Auto-detect (default)
python g29_rpm_leds.py fh5 --port 5400   # Custom UDP port
```

Press **Ctrl+C** to quit (LEDs turn off automatically).

## LED Behavior

| RPM Range   | LEDs                    |
|-------------|-------------------------|
| 0-59%       | All off                 |
| 60-69%      | 1 green                 |
| 70-79%      | 2 green                 |
| 80-84%      | 3 (+ orange)            |
| 85-89%      | 4 (+ orange)            |
| 90-100%     | 5 (all on)              |
| 95%+        | All LEDs blink (shift!) |

RPM percentage is calculated from idle RPM to max RPM. Thresholds are adjustable in the GUI.

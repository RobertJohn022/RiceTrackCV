# RiceTrack Agricultural Rover — Complete System Documentation

Welcome to the **RiceTrack Rover** documentation. This guide explains the complete hardware, network, firmware, control algorithms, computer vision pipeline, and field operation workflow so any team member, operator, or future developer can understand, set up, and operate the system from scratch.

---

## 1. System Overview & Architecture

RiceTrack is a semi-autonomous agricultural rover designed for **paddy field crop health monitoring** (calibrated to **PhilRice Muñoz / IRRI 4-Panel Leaf Color Chart** standards for inbred rice such as *NSIC Rc 222 / Tubigan 18*).

It uses a **Hybrid Distributed Architecture** that separates **real-time motor & sensor control** from **high-bandwidth video streaming & AI analysis**:

```mermaid
flowchart TD
    subgraph ESP32["ESP32-WROOM-32 (Real-Time Motor & Sensor Brain)"]
        AP["Wi-Fi Access Point<br/>SSID: RiceTrack-Rover<br/>IP: 192.168.4.1"]
        MPU["MPU-6050 IMU (I2C 400kHz)<br/>• Boot Base-Tilt Calibration<br/>• Zero-Velocity Drift Lock<br/>• PID Straight-Line Compass<br/>• 4-Phase Anti-Overshoot 90° Turn"]
        GPS["NEO-6M GPS (UART2 @ 9600)<br/>• NMEA $GPGGA/$GNGGA Parser<br/>• Live Lat / Lon / Sats"]
        PWM["Dual BTS7960 43A Drivers (1kHz PWM)<br/>• Left & Right MY1016Z2 24V Motors"]
        ESP_WEB["Direct Web Controller (Port 80)<br/>• Backup Drive Pad<br/>• Live /telemetry JSON API"]
        AP --> ESP_WEB
        MPU --> PWM
        ESP_WEB --> PWM
        GPS --> ESP_WEB
    end

    subgraph RPI["Raspberry Pi 4B (Vision, AI & Mission Hub)"]
        WIFI["Wi-Fi Client (wlan0)<br/>Static IP: 192.168.4.50<br/>Auto-Connect Watchdog Service"]
        FASTAPI["FastAPI Web App (Port 8000)<br/>web_app.py + templates/index.html"]
        CV["OpenCV / IRRI LCC Vision Engine<br/>• Vegetation Segmentation<br/>• Hue / CIE Lab Canopy Health"]
        DB["SQLite Database (ricetrack.db)<br/>• Inspection Records & Thumbnails<br/>• Validation & CSV/PDF Reports"]
        ROVING["Instructed Roving Planner<br/>• Multi-leg Field Missions<br/>• Inverted Step Retrace"]
        WIFI --> FASTAPI
        FASTAPI --> CV
        FASTAPI --> DB
        FASTAPI --> ROVING
    end

    subgraph USER["Operator Smartphone / Laptop"]
        UI1["Full RiceTrack Web App<br/>http://192.168.4.50:8000"]
        UI2["ESP32 Direct Backup Pad<br/>http://192.168.4.1"]
    end

    RPI <-->|"Wi-Fi HTTP (/cmd & /telemetry)<br/>+ Optional USB Serial"| ESP32
    USER <-->|"Wi-Fi (RiceTrack-Rover)"| RPI
    USER <-->|"Wi-Fi (RiceTrack-Rover)"| ESP32
```

### Why This Architecture?
- **Steady motor timing**: Motor PWM, gyro heading stabilization, and the 90° braking sequence run directly on the ESP32 in C++, so they are not affected by Linux scheduling or by the camera and vision load on the Raspberry Pi. The control code runs once per main-loop pass; the loop also serves HTTP and reads the GPS, so its rate is not fixed and was not measured.
- **No Internet Required in the Field**: The ESP32 creates its own local Wi-Fi network (`RiceTrack-Rover`). Both the Raspberry Pi (`192.168.4.50`) and the operator's smartphone connect directly to it.
- **Resilient Dual-Channel Sync**: The Raspberry Pi automatically syncs MPU-6050 and NEO-6M GPS telemetry from the ESP32 over Wi-Fi (`http://192.168.4.1/telemetry`) as well as USB Serial if connected.

---

## 2. Hardware Wiring & Pinout

### ESP32-WROOM-32 Pinout
| Subsystem | Component Pin | ESP32 GPIO | Notes |
| :--- | :--- | :--- | :--- |
| **Left BTS7960 Driver** | `RPWM` / `LPWM` | `GPIO 32` / `GPIO 33` | 1 kHz, 10-bit LEDC PWM |
| **Left BTS7960 Driver** | `R_EN` / `L_EN` | `GPIO 25` / `GPIO 26` | Driven `HIGH` to enable |
| **Right BTS7960 Driver** | `RPWM` / `LPWM` | `GPIO 18` / `GPIO 19` | 1 kHz, 10-bit LEDC PWM |
| **Right BTS7960 Driver** | `R_EN` / `L_EN` | `GPIO 27` / `GPIO 14` | Driven `HIGH` to enable |
| **MPU-6050 (IMU)** | `SDA` / `SCL` | `GPIO 21` / `GPIO 22` | 400 kHz Fast I2C (`0x68`) |
| **NEO-6M GPS** | `TX` $\rightarrow$ `RX2` | `GPIO 16` | 9600 baud NMEA input |
| **NEO-6M GPS** | `RX` $\leftarrow$ `TX2` | `GPIO 17` | 9600 baud NMEA output |
| **Status LED** | Built-in LED | `GPIO 2` | `HIGH` when motors active |

### Raspberry Pi Connections
| Subsystem | Connection | Notes |
| :--- | :--- | :--- |
| **Pi Camera Module v2.1** | 15-pin CSI-2 ribbon | Sony IMX219, binned full-sensor mode 1640×1232, 48.8° vertical field of view |
| **ESP32 command link** | USB serial, 115200 baud | newline-delimited JSON, plus Wi-Fi as the alternate path |
| **Power** | 24V → 5.1V buck converter | USB-C, or header pins 2/4 with GND on pin 6 |

Nothing is wired to the Pi's GPIO header for the ESP32 link. There is no
hardware-UART connection between the two boards.

### Serial Protocol (115200 baud, newline-delimited JSON)
| Direction | Message | Meaning |
| :--- | :--- | :--- |
| Pi → ESP32 | `{"c":"m","l":0.75,"r":0.75}` | motor duty per side, signed |
| Pi → ESP32 | `{"c":"s"}` | stop |
| Pi → ESP32 | `{"c":"t","dir":"left","deg":90}` | closed-loop turn |
| Pi → ESP32 | `{"c":"ry"}` / `{"c":"p"}` | zero the yaw / ping |
| ESP32 → Pi | `{"t":"i","r":..,"p":..,"y":..,"ok":1}` | IMU, 20 Hz |
| ESP32 → Pi | `{"t":"k"}` / `{"t":"ack",..}` / `{"t":"turn_done",..}` | pong / yaw zeroed / turn finished |

The driver state reports only the duty and direction the ESP32 is driving the
pins to. A BTS7960 has no feedback wire, so neither board can tell whether a
driver or a motor is physically attached.

### Verified Drivetrain Polarity
| Command | Left Motor PWM | Right Motor PWM | Physical Motion |
| :--- | :--- | :--- | :--- |
| **Forward (`W` / `↑`)** | `+speed` | `+speed` | Straight forward (Gyro PID Locked) |
| **Backward (`S` / `↓`)** | `-speed` | `-speed` | Straight reverse (Gyro PID Locked) |
| **Left Turn (`A` / `←`)** | `-speed` | `+speed` | Pivot Left (Counter-Clockwise) |
| **Right Turn (`D` / `→`)** | `+speed` | `-speed` | Pivot Right (Clockwise) |
| **Release / `Space` / `▢`** | `0.0` | `0.0` | Instant Stop (Press-and-Hold Safety) |

---

## 3. Core Control Algorithms (ESP32 Firmware)

All real-time motion and sensor fusion logic lives in `esp32_firmware/ricetrack_esp32_ap_web/ricetrack_esp32_ap_web.ino`.

### A. Automatic Bootup Calibration & Zero-Velocity Drift Lock
1. **Bootup Base-Level Calibration**: On power-on, the ESP32 samples 200 full 14-byte MPU-6050 frames (with hardware 42 Hz Digital Low-Pass Filter enabled to reject motor vibration). Whatever physical angle the rover rests at becomes `0.0°` Roll and `0.0°` Pitch, and all 3 gyro biases (`gx`, `gy`, `gz`) are zeroed.
2. **Zero-Velocity Auto-Bias Tracking**: Whenever both motors are stopped (`left_duty == 0` and `right_duty == 0`) and the rover is not being spun by hand (`|gz| < 2.5°/s`), `yaw_deg` is **locked solid** (zero drift) while `gz_bias` continuously adapts (`0.992 * gz_bias + 0.008 * gz`) to cancel thermal warm-up drift.

### B. Real-Time PID Compass Straight-Line Hold
Uneven paddy soil, tire pressure differences, or slight RPM differences between left and right MY1016Z2 motors naturally make differential-drive rovers curve.
- Whenever `forward` or `backward` starts, the ESP32 locks the current heading as `heading_lock_target = yaw_deg`.
- At ~200 Hz, it computes heading error $e = \text{normalize}(\theta_{\text{yaw}} - \theta_{\text{target}})$ and applies a full **PID PWM trim**:
  $$\text{trim} = K_p \cdot e + K_i \int e\,dt + K_d \cdot \omega_z$$
  - $K_p = 0.035$: Immediate centering stiffness ($3.5\%$ PWM per degree).
  - $K_i = 0.015$: Automatically learns and cancels steady motor/wheel drag so error settles at **$0.0^\circ$ dead center**.
  - $K_d = 0.008$: Uses live gyro rotation rate ($\omega_z$) to resist sudden bumps before the rover drifts.
  - Up to **35% differential PWM authority**, preserved even at 100% throttle.
- If the MPU-6050 is mounted inverted on the chassis, a 1-click **🔄 Flip Sign** button reverses the Z-axis sign without reflashing.

### C. 4-Phase Anti-Overshoot Precision Turn Controller
Heavy 24V geared rovers carry high rotational inertia; cutting power at 90° causes 20°–40° of momentum skid. RiceTrack eliminates overshoot with a non-blocking 4-phase state machine:
1. **Controlled Cruise & Deceleration**: Cruises at `42%` power, linearly ramps down to `27%` crawl speed between `35°` and `12°` remaining, and creeps in at `27%`.
2. **Lead Cutoff & Active Reverse Plug**: At `3.2°` remaining, fires a **45 ms reverse torque pulse (`32%`)** to instantly cancel gearbox rotor momentum.
3. **Chassis Settle**: Pauses `120 ms` for physical settling and measures final residual error.
4. **Micro-Nudge**: If residual error exceeds `2.5°`, fires a `50 ms` crawl pulse.

The sequence is designed to settle within about a degree of the target. The
achieved accuracy has not been measured yet and must be reported from the field
tests, not assumed. The turn integrates the absolute gyro rate, so it measures
how far the rover turned but not in which direction; if the MPU-6050 is mounted
inverted, use **Flip Sign** so the heading hold and the turn agree.

### D. Loss of Contact
The firmware has no command timeout: once told to drive, it keeps driving until
it receives a stop. The Raspberry Pi stops a held manual command when the
operator's page stops asking for telemetry for 2.5 seconds, and repeats an
unanswered stop until the ESP32 answers. A survey ends if the ESP32 sends
nothing for 3 seconds. If the Pi crashes or its link to the ESP32 is gone, only the master
switch stops the rover, so keep someone at it during every run.

---

## 4. Computer Vision & Web Application (Raspberry Pi 4B)

The Raspberry Pi runs a FastAPI backend (`web_app.py`) serving a responsive web interface (`templates/index.html`) on **port 8000**.

### Web Interface Tabs
1. **Control**:
   - **Live Camera Viewport**: live view from the Pi Camera (white balance locked per session), with **Start / Stop live view**, camera source and **Segmentation** overlay, and **Upload photo**. The live view is a small preview (480 pixels wide, JPEG quality 60, at most about 15 pictures a second). The page asks for the newest picture only after the last one has arrived, so a slow Wi-Fi link lowers the frame rate instead of building up a delay. Captured and survey photos do not use the preview: they are taken from the camera's 1640×1232 frame. To change the preview, edit `LIVE_VIEW_WIDTH` and `LIVE_VIEW_JPEG_QUALITY` in `web_app.py`.
   - **Manual mode**: press-and-hold drive pad (`↑ ← ▢ → ↓`), **Capture**, and a **Controls** button that opens the keyboard shortcuts.
   - **Automatic mode (crop survey)**: set the number of captures, the distance between them and the crop side (left/right). The rover drives forward, turns 90° toward the crop, captures and evaluates, turns back, repeats, then turns 180° and returns to the start. The **Speed factor** (seconds per metre) below the Start button converts distance to driving time; only the survey uses it. Shows the current and next step; **Abort** stops all motors immediately.
   - **Capturing card**: latest record, image status, IMU tilt and GPS toggles, the current standard, the analysis summary, and hardware diagnostics.
2. **Field Map**: Leaflet map (built into `templates/index.html`, works offline). With internet the background is satellite or street pictures; without it the map switches by itself to **offline mode**, which draws the same plots, path and pins on a plain grid marked in metres and stops requesting pictures. Choosing **Offline (grid)** in the map's layer button keeps it offline. No map pictures are stored. Shows each rice plot as a polygon coloured by its newest capture on the chosen date, a pin where the rover was for each capture, and the rover path. Opening the map or switching site zooms to that site's rover path (or to its plots when no path is set). Click a plot for details; add, edit and delete plots here.
3. **Records**: every saved evaluation, filterable by month, plot, variety and status. Open a record to see the full-quality and segmented images, download them, **edit** its plot, variety, GPS or height, or **delete** it. **Export CSV** for all records.
4. **Validation**: manual reference readings (ruler height and Leaf Color Chart panel) paired with records, with height MAE/RMSE, panel MAE and panel agreement. Readings can be added, **edited** and **deleted**; **Export CSV**.
5. **Standards**: one card per rice variety: Leaf Color Chart hue bands for Panels 2–5 (with **Calibrate** from a photo of the physical chart), whether Panel 5 counts as healthy, the healthy height range, and the Health Index weights (leaf colour / height, default 70/30).
6. **Settings (gear icon, bottom of the sidebar)**: display options, **Camera mounting** (camera height, distance to crops, camera tilt, crop depth below the rover's ground, and the resulting measurable height), **Driving** (max tilt, which locks **Capture** and stops an automatic survey, but not manual driving), compass controls (`Zero heading`, `Flip sign`, `Turn 90°`), keyboard shortcuts, and the PDF manual. The **?** beside each camera, driving and compass setting explains it.

### How an evaluation works
- **Leaf colour**: rice pixels are separated from the background (Excess Green + Otsu), the median hue is matched to the variety's LCC panel bands.
- **Height**: the topmost plant pixel in each image column is converted to centimetres with the camera height, distance, tilt and field of view; average, minimum (5th percentile) and maximum (95th percentile) are reported. The camera must be below the plant tops, so plants shorter than camera height + crop depth are recorded as "not measured". A height is also refused when fewer than 20% of columns show plants, when the canopy runs past the top of the frame, or when the rover is tilted more than 3°.
- **Coordinates**: a capture is geotagged with the **average of the last few GPS fixes** (the "gps_n" setting, 5 by default), as required by FR4, and only when there is a real fix. Without one the record keeps an empty GPS field rather than a guessed position.
- **Verdict**: Health Index = colour weight × colour score + height weight × height score; **Healthy** at 80 or more. Each score is 100 at the centre of the variety's healthy range and falls linearly to 80 at its edges.
- **Not** part of the verdict: median CIELAB L\*, a\*, b\* and the Dark Green Color Index are recorded for analysis only. There is no CIELAB distance (ΔE) comparison and no species check — any green pixel passing the thresholds counts as canopy, weeds included. Each capture is judged against the variety of the plot it was taken beside (nearest mapped plot within 25 m of the GPS position), or the current standard when it is outside every plot.

- **Time, position and tilt** are noted when the photo is taken, not when Evaluate is pressed. The Pi has no clock battery, so timestamps follow the clock of the phone or laptop that has the page open.

### Where data is stored
- `ricetrack.db` (SQLite): records, validation readings, varieties, plots, settings.
- `captures/<date>/`: every capture as `<record ID>.jpg` (full quality) and `<record ID>_segmented.jpg` (smaller, leaf pixels marked). Record IDs are the capture date plus a number for that day, e.g. `2026-11-23-04`.
- Back up `ricetrack.db` and the `captures` folder together.

### Syncing the rover and the laptop
The rover and the laptop each run RiceTrack with their own `ricetrack.db`. **Records → Sync**, pressed on the laptop (`http://localhost:8000`) while it is on the `RiceTrack-Rover` Wi-Fi and the rover is standing still, joins the two:
- Records, validation readings, sites, plots and varieties end up the same on both. The newer edit wins, and a deletion on one is repeated on the other. Rover settings and the choice of current standard are kept separate.
- Photos move from the Pi to the laptop's `captures` folder. The Pi deletes a photo only after the laptop's saved copy has the same SHA-256 checksum. The Pi keeps the record and its small thumbnail.
- Record IDs follow the rover's. A laptop record whose ID the rover used for another capture gets the next free number.
- An interrupted sync can be run again and carries on. The database is copied to `backups/` before each sync (the last 5 are kept), and the laptop's photos of a record deleted on the rover are moved to `captures/deleted/`.

---

## 5. Key Project Files

| File / Folder | Purpose |
| :--- | :--- |
| `esp32_firmware/ricetrack_esp32_ap_web/ricetrack_esp32_ap_web.ino` | Main ESP32 firmware (Wi-Fi AP, PWM motors, MPU-6050 PID compass, 4-phase turn controller, NEO-6M GPS, direct web UI). |
| `esp32_firmware/esp32_mpu_gps_test/esp32_mpu_gps_test.ino` | Standalone zero-library diagnostic sketch for testing MPU-6050 + NEO-6M GPS in Arduino Serial Monitor. |
| `web_app.py` | FastAPI backend server, camera manager, instructed roving worker, ESP32 Wi-Fi/Serial telemetry sync, and REST APIs. |
| `templates/index.html` | Responsive RiceTrack Web UI (Control, Field Map, Records, Validation, Standards, Settings & Accessibility). |
| `vision.py` | OpenCV vegetation segmentation, IRRI 4-Panel LCC classification, Hue & CIE Lab crop health scoring. |
| `database.py` | SQLite persistence (`ricetrack.db`) for inspection records, thumbnails, validation pairs, and auto-drive paths. |
| `rover_sync.py` | The Sync button: merges the laptop's and the rover's databases and moves photos to the laptop. |
| `esp32_hardware.py` | Serial bridge, motor driver abstraction, IMU/GPS models, and PiCamera2/OpenCV camera provider. |
| `common.py` | Shared agronomic `STANDARDS` defaults and constants. |
| `captures/` | Saved capture images, one folder per day (created automatically). |
| `connect_to_esp32_ap.sh` | Configures Raspberry Pi `wlan0` as a static-IP (`192.168.4.50`) client of `RiceTrack-Rover` and installs the auto-reconnect watchdog. |
| `esp32_wifi_watchdog.sh` | Background daemon (`esp32-wifi-connect.service`) that keeps the Pi automatically connected to the ESP32 AP on boot and after reboots. |
| `enable_autostart.sh` | One-command setup for full autonomous field boot (Wi-Fi watchdog + `ricetrack.service` web server). |

---

## 6. Setup & Deployment Guide

### Step 1: Flash the ESP32
1. Open `esp32_firmware/ricetrack_esp32_ap_web/ricetrack_esp32_ap_web.ino` in **Arduino IDE**.
2. Select Board: **ESP32 Dev Module** (or `DOIT ESP32 DEVKIT V1`) and your COM port.
3. Click **Upload (➔)**.
4. Keep the rover **stationary for 1 second** on power-up while the MPU-6050 auto-calibrates its base tilt level and gyro bias.

### Step 2: Configure the Raspberry Pi (One-Time Setup)
```bash
cd ~/robo_cam-main   # or ~/Rice-robocam/robo_cam-main
chmod +x setup_rpi.sh connect_to_esp32_ap.sh esp32_wifi_watchdog.sh enable_autostart.sh
./setup_rpi.sh
sudo ./enable_autostart.sh
```
This installs Python dependencies, configures `wlan0` to connect automatically to `RiceTrack-Rover` at static IP **`192.168.4.50`**, and enables both `esp32-wifi-connect.service` and `ricetrack.service` on boot.

### Step 3: Operate in the Field
1. Flip the main power switch ON (keep rover still for 1 second at boot).
2. On your smartphone or laptop, connect to Wi-Fi:
   - **SSID**: `RiceTrack-Rover`
   - **Password**: `ricetrack123`
   *(On Android, if prompted "No internet connection", tap **Keep Connected** or temporarily disable Mobile Data so the phone routes local IPs properly).*
3. Open your browser:
   - **Full RiceTrack Web App**: `http://192.168.4.50:8000`
   - **ESP32 Direct Backup Controller**: `http://192.168.4.1`

---

## 7. Maintenance & Troubleshooting

| Issue | Cause & Quick Fix |
| :--- | :--- |
| **Cannot `git pull` on Pi (keeps switching back to `RiceTrack-Rover`)** | The field Wi-Fi watchdog is active. Pause it temporarily: `sudo systemctl stop esp32-wifi-connect.service`, connect to internet Wi-Fi, run `git pull`, then restart: `sudo systemctl restart ricetrack.service && sudo systemctl start esp32-wifi-connect.service`. |
| **Camera busy on port `8001`** | `ricetrack.service` is already running on port `8000` holding `/dev/video0`. Do not start a second manual `python3 web_app.py`; instead run `sudo systemctl restart ricetrack.service`. |
| **Phone cannot reach `192.168.4.50:8000`** | Disable Mobile Data (4G/5G) on Android when connected to the offline `RiceTrack-Rover` Wi-Fi, or verify Pi connection with `sudo systemctl status esp32-wifi-connect.service`. |
| **MPU-6050 turns left but Yaw goes negative** | MPU-6050 board is mounted inverted. Open **Settings (`⚙️`)** $\to$ click **🔄 Flip Sign** (or click **🔄 Flip** on `http://192.168.4.1`). |
| **GPS shows `Searching` / `No GPS detected`** | NEO-6M requires a clear outdoor view of the sky for 30–90 seconds on cold start. Verify `GPS TX -> GPIO 16` and `GPS RX -> GPIO 17` using `esp32_mpu_gps_test.ino`. |
| **Changes to the code don't show up** | The running server still has the old code. After replacing files run `sudo systemctl restart ricetrack.service` (or stop and start `run_web.sh`), then reload the page. |
| **Drive pad does nothing** | The web app sends motion commands over USB serial when the ESP32 answers on it, otherwise over Wi-Fi to `http://192.168.4.1/cmd`. Check that the Pi is on `RiceTrack-Rover` (`sudo systemctl status esp32-wifi-connect.service`) or that the USB cable is connected. |
| **Disable Auto-Boot for Home Development** | Run `sudo ./disable_autostart.sh`. Re-enable anytime with `sudo ./enable_autostart.sh`. |

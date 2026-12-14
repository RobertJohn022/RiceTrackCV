# RiceTrack — Raspberry Pi 4B + ESP32 Agricultural Rover

Rice crop health monitoring and rover control for the panicle initiation stage.

The system is split in two. An **ESP32-WROOM-32** handles everything that has to
happen on time: motor PWM, the MPU-6050 gyro, and the NEO-6M GPS. A **Raspberry
Pi 4B** handles everything that needs a computer: the camera, the computer
vision, the SQLite database, and the web app the operator uses in the field.

Hardware: **Raspberry Pi Camera Module v2.1** (Sony IMX219, 15-pin CSI ribbon),
**NEO-6M GPS**, **MPU-6050 IMU**, **two BTS7960 motor drivers**, **two MY1016Z2
24 V DC motors**, **two 12 V 12 Ah e-bike batteries in series (24 V, 12 Ah)** with a 40 A
inline fuse and a master switch / E-stop, and a **24 V → 5 V buck converter**.

---

## 1. System architecture

```mermaid
flowchart TB
    BAT["2 x 12V 12Ah E-Bike Batteries in Series (24V 12Ah)"]
    FUSE["40A DC Inline Blade Fuse"]
    SW["Master Power Switch / E-Stop"]
    BUCK["24V -> 5V 5A Buck Converter"]

    ESP["ESP32-WROOM-32 DevKit V1<br/>• 1 kHz motor PWM (LEDC, 10-bit)<br/>• MPU-6050 complementary filter<br/>• PID heading hold + 4-phase turns<br/>• NEO-6M NMEA parser<br/>• Wi-Fi access point 192.168.4.1<br/>• 2 s command-loss failsafe"]

    RPI["Raspberry Pi 4B<br/>• FastAPI web app, port 8000<br/>• OpenCV ExG + IRRI LCC analysis<br/>• Picamera2 (Camera Module v2.1)<br/>• SQLite database (ricetrack.db)<br/>• Wi-Fi client 192.168.4.50"]

    CAM["Raspberry Pi Camera Module v2.1<br/>(15-pin CSI ribbon, 1640x1232)"]
    GPS["NEO-6M GPS Module"]
    IMU["MPU-6050 IMU"]
    BTS_L["Left BTS7960 Driver"]
    BTS_R["Right BTS7960 Driver"]
    MOT_L["Left MY1016Z2 Motor"]
    MOT_R["Right MY1016Z2 Motor"]
    PHONE["Operator phone or laptop"]

    BAT -->|"B+ (12 AWG)"| FUSE
    FUSE --> SW
    SW -->|"24V (12 AWG)"| BTS_L
    SW -->|"24V (12 AWG)"| BTS_R
    SW -->|"24V"| BUCK
    BUCK -->|"5.1V 5A"| RPI

    CAM -->|"CSI-2 ribbon"| RPI
    RPI <-->|"USB serial, 115200 baud JSON"| ESP
    RPI <-->|"Wi-Fi: /cmd and /telemetry"| ESP
    PHONE <-->|"Wi-Fi: port 8000 on the Pi"| RPI
    PHONE <-->|"Wi-Fi: port 80 backup pad"| ESP

    ESP -->|"GPIO 16/17 (UART2, 9600)"| GPS
    ESP <-->|"GPIO 21/22 (I2C, 0x68)"| IMU
    ESP -->|"GPIO 25/26 EN, 32/33 PWM"| BTS_L
    ESP -->|"GPIO 27/14 EN, 18/19 PWM"| BTS_R
    BTS_L -->|"M+ / M- (14 AWG)"| MOT_L
    BTS_R -->|"M+ / M- (14 AWG)"| MOT_R
```

---

## 2. Pinout and wiring

### A. Power and ground

* **Traction:** the two 12 V batteries are wired in series (24 V). Battery (+) → 40 A blade fuse → master switch / E-stop → both
  BTS7960 `B+` in parallel, and a branch to the buck converter `In+`.
* **Logic:** buck converter 5 V out → Raspberry Pi (USB-C, or header pins 2/4
  with GND on pin 6).
* **ESP32 power:** normally over the same USB cable that carries the serial
  link to the Pi. It can also be fed 5 V on `VIN` from the buck converter.
* **Star ground:** battery `B-`, buck `In-` and `Out-`, and both BTS7960 `B-`
  all land on one heavy-gauge terminal block, so motor return current never
  flows through the logic ground.

### B. Raspberry Pi ↔ ESP32 link

The two boards talk over **USB serial** and over the **ESP32's Wi-Fi access
point**. There is no hardware-UART wiring between them; nothing is connected to
the Pi's GPIO 14/15.

| Path | Address | Carries |
| :--- | :--- | :--- |
| USB serial | 115200 baud, newline-delimited JSON | commands; IMU at 20 Hz; GPS and driver state at 1 Hz |
| Wi-Fi | `http://192.168.4.1/cmd`, `/telemetry` | the same commands and telemetry when the cable is out |

The web app picks the link per command: serial when the ESP32 is really
answering on it, Wi-Fi otherwise. A `stop` always goes out on **both**.

### C. Raspberry Pi Camera Module v2.1

* Plugs into the Pi's 15-pin CSI connector between the micro-HDMI ports and
  the audio jack. Silver contacts face the micro-HDMI ports.
* Driven with `Picamera2` in a binned full-sensor mode (1640×1232), so the
  frame covers the lens's whole 48.8° vertical field of view. The plant-height
  maths needs that angle, and a plain 1280×720 request can return a cropped
  mode with a narrower view.
* White balance is locked at start-up (see Section 5).

### D. Sensors and motor drivers (all on the ESP32)

> The BTS7960 (IBT-2) board already has a 74HC244 logic buffer between its
> input pins and the power stage, so wiring the ESP32's 3.3 V outputs straight
> to the driver inputs is fine, as long as the star ground and the 40 A fuse
> are in place.

| Component | Pin | ESP32 GPIO | Function | Wire |
| :--- | :--- | :--- | :--- | :--- |
| NEO-6M GPS | `TX` | 16 (RX2) | NMEA in, 9600 baud | 24–26 AWG |
| NEO-6M GPS | `RX` | 17 (TX2) | configuration out | 24–26 AWG |
| NEO-6M GPS | `VCC` / `GND` | 3.3V / GND | sensor power | 24–26 AWG |
| MPU-6050 | `SDA` | 21 | I2C data, address 0x68 | 24–26 AWG |
| MPU-6050 | `SCL` | 22 | I2C clock, 400 kHz | 24–26 AWG |
| MPU-6050 | `VCC` / `GND` | 3.3V / GND | sensor power | 24–26 AWG |
| Left BTS7960 | `R_EN` / `L_EN` | 25 / 26 | driver enable (held HIGH) | 22–24 AWG |
| Left BTS7960 | `RPWM` / `LPWM` | 32 / 33 | LEDC PWM, 1 kHz, 10-bit | 22–24 AWG |
| Left BTS7960 | `B+` / `B-` | 24 V bus / star ground | traction supply | 12–14 AWG |
| Left BTS7960 | `M+` / `M-` | left MY1016Z2 | drive output | 14 AWG |
| Right BTS7960 | `R_EN` / `L_EN` | 27 / 14 | driver enable (held HIGH) | 22–24 AWG |
| Right BTS7960 | `RPWM` / `LPWM` | 18 / 19 | LEDC PWM, 1 kHz, 10-bit | 22–24 AWG |
| Right BTS7960 | `B+` / `B-` | 24 V bus / star ground | traction supply | 12–14 AWG |
| Right BTS7960 | `M+` / `M-` | right MY1016Z2 | drive output | 14 AWG |
| Status LED | built-in | 2 | HIGH while a motor is driven | — |

---

## 3. Flash the ESP32

1. Open `firmware/ricetrack_esp32_ap_web/ricetrack_esp32_ap_web.ino` in
   the Arduino IDE. This is the firmware the web app expects; the other
   sketches in that folder are diagnostics only.
2. Board: **ESP32 Dev Module** (or DOIT ESP32 DEVKIT V1). Pick your port.
3. Upload. No third-party libraries are needed (`WiFi.h`, `WebServer.h`,
   `Wire.h`).
4. Keep the rover **still for about a second** at power-up while the MPU-6050
   takes its 200-sample base-tilt and gyro-bias calibration.

---

## 4. Raspberry Pi setup

```bash
cd ~/robo_cam-main            # or wherever the project folder is
chmod +x setup_rpi.sh connect_to_esp32_ap.sh esp32_wifi_watchdog.sh enable_autostart.sh
./setup_rpi.sh                # Python dependencies and permissions
sudo ./enable_autostart.sh    # Wi-Fi watchdog + ricetrack.service on boot
```

`enable_autostart.sh` configures `wlan0` to join **RiceTrack-Rover** at the
static address **192.168.4.50** and enables two services: `esp32-wifi-connect`
(keeps the Pi on the rover's network) and `ricetrack` (the web app).

In the field:

* **Wi-Fi (hosted by the ESP32):** SSID `RiceTrack-Rover`, password `ricetrack123`
* **Web app:** `http://192.168.4.50:8000`
* **ESP32 backup drive pad:** `http://192.168.4.1`

On Android, if the phone says "no internet", choose **Keep Connected** or turn
mobile data off so local addresses route properly.

Manual control without rebooting: `./run_web.sh`. Turn auto-start off with
`sudo ./disable_autostart.sh`.

---

## 5. Crop health evaluation

* **Segmentation:** Excess Green (`ExG = 2G − R − B`) thresholded with Otsu,
  then limited to HSV saturation ≥ 40 and value 12–250, cleaned with a 5×5
  open/close. A frame with under 3% green is refused.
* **Leaf colour:** the **median hue** of the leaf pixels is matched to the
  variety's IRRI Leaf Color Chart bands (Panels 2–5). Panel 4 is healthy, and
  Panel 5 counts as healthy by default, following PhilRice's LCC critical value
  of 4. Bands are calibrated per variety from a photo of the physical chart
  taken with the rover camera (Standards → Calibrate).
* **Colour settings:** white balance is locked to Daylight at start-up and then
  frozen for the session. With automatic white balance, two photos of the same
  field seconds apart differed by 10 hue units.
* **Plant height:** estimated from the topmost leaf pixel in each image column
  using a pinhole-camera model and four measured inputs (camera height,
  distance to the row, camera tilt, crop depth below the rover's ground). The
  camera pole is **0.8 m**, and the camera must sit **below** the plant tops. The app reports an average plus the
  5th and 95th percentiles, and **refuses to report a height** when the view is
  wrong — see `vision.estimate_canopy_height`.
* **Verdict:** Health Index = 70% colour score + 30% height score, Healthy at
  80 or above. Each score is 100 at the centre of the variety's healthy range
  and falls linearly to 80 at its edges (floored at 0). Weights are set per
  variety. When height could not be measured, the index is the colour score
  alone.
* **Also recorded, for analysis only:** median CIELAB L\*, a\*, b\* and the Dark
  Green Color Index. These do not decide the verdict.
* **Storage:** records go to `data/ricetrack.db`; every capture is also saved
  as a full-quality JPEG and a segmented copy under `data/captures/<date>/`.
  Records and validation readings export as CSV from the web interface.

There is **no** species or "is this really a plant" check. Any green pixel that
passes the thresholds is counted as canopy, so weeds and green objects in frame
are counted too.

---

## 6. Driving and the automatic survey

### Manual

Press-and-hold drive pad, or `W A S D` with `Space` to stop and `Enter` to
capture (all rebindable in Settings). The ESP32 holds a straight heading with a
PID trim on gyro yaw while driving forward or backward.

### Automatic crop survey

Set the number of captures, the spacing in metres, and which side the crop is
on. The rover then repeats: drive forward → turn 90° toward the crop → steady,
capture, evaluate and save → turn 90° back. After the last capture it turns
180° and drives back to the start.

* Distance is **timed, not measured** — the rover has no wheel encoders. Set
  the seconds-per-metre in Settings → Driving after timing a measured run.
* Turns close the loop on MPU-6050 yaw, with the ESP32's own four-phase braking
  controller (deceleration, a short reverse pulse, a settle, then a micro-nudge).
* **Abort** stops all motors immediately, and a tilt above the limit
  (15° by default) stops the survey.

### Safety

* 40 A inline fuse and a master switch / E-stop on the battery positive.
* The ESP32 stops the motors by itself if it hears no command for 2 seconds, so
  a dropped Wi-Fi link or a crashed Pi cannot leave the rover driving. The Pi
  and the phone page both resend a held command about twice a second.
* The Pi stops a held manual command if the operator's page stops polling.
* **Keep someone at the E-stop during every field test anyway.**

---

## 7. Project layout

```
web_app.py            FastAPI server and REST API
index.html            the whole web interface (markup only)
static/css/           page styles, one file per area
static/js/            page behaviour, one file per area
static/leaflet/       Leaflet 1.9.4, served locally so the map works offline

common.py             STANDARDS defaults and the Leaf Color Chart band rules
database.py           SQLite records, varieties, plots, validation readings
vision.py             segmentation, leaf colour, plant height, LCC calibration
esp32_hardware.py     serial bridge, motors, IMU, GPS, camera
pdf_manuals.py        generates the PDF manual

data/                 ricetrack.db, captures/<date>/, auto_drive_path.json
docs/                 system documentation and the schematic
firmware/             ESP32 sketches and the Pi camera server
drivers/              CP2102 USB-UART driver for Windows
archive/desktop_app/  the retired PySide6 application, kept for reference
```

The PySide6 desktop application was retired once the web app covered the same
ground. It is kept under `archive/desktop_app/` because the paper refers to it;
it is not maintained and should not be run against the current database.

"""
pdf_manuals.py
--------------
Comprehensive, precise, and concise PDF generator for RiceTrack:
  1. Complete System & Hardware Manual (Raspberry Pi 4B, Raspberry Pi Camera
     Module v2.1, ESP32-WROOM-32, NEO-6M GPS, MPU-6050 IMU Gyroscope,
     2x BTS7960 Drivers, 2x MY1016Z2 Motors, two 12V 12Ah e-bike batteries in
     series (24V 12Ah) + 24V->5V Buck Converter).
  2. IRRI 4-Panel LCC Calibration & Mathematical Vision Specification
     (ExG + Otsu Segmentation, Median HSV Hue, CIELAB L*a*b*, Health Index, MAE/RMSE).
  3. Step-by-Step Overall Operating Instructions (Web App, 5-Tab Workflow,
     Automatic Crop Survey, Safety).
  4. Live Calibration Standards & Field Validation Summary Snapshot.
"""

from datetime import datetime
import io
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from common import STANDARDS, healthy_panels, lcc_bands
import database
from vision import IRRI_LCC_REFERENCES

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PDF_PATH = BASE_DIR / "data" / "RiceTrack_Complete_Manual_Calibration_and_Instructions.pdf"

# Brand Palette for Print-Ready PDF
DARK_GREEN = colors.HexColor("#14532d")
EMERALD = colors.HexColor("#2ea043")
LIGHT_GREEN_BG = colors.HexColor("#ecfdf3")
SLATE_DARK = colors.HexColor("#0f172a")
SLATE_MUTED = colors.HexColor("#475569")
BORDER_GRAY = colors.HexColor("#cbd5e1")
ROW_ALT = colors.HexColor("#f8fafc")
WARN_RED = colors.HexColor("#b91c1c")


def _draw_header_footer(canvas, doc):
    """Render running header and page number footer on every page."""
    canvas.saveState()
    w, h = A4

    # Top header bar
    canvas.setStrokeColor(EMERALD)
    canvas.setLineWidth(1.2)
    canvas.line(15 * mm, h - 14 * mm, w - 15 * mm, h - 14 * mm)

    canvas.setFont("Helvetica-Bold", 8.5)
    canvas.setFillColor(DARK_GREEN)
    canvas.drawString(15 * mm, h - 11.5 * mm, "RICETRACK — SYSTEM MANUAL, IRRI LCC CALIBRATION & OPERATING INSTRUCTIONS")

    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(SLATE_MUTED)
    canvas.drawRightString(w - 15 * mm, h - 11.5 * mm, f"PhilRice Muñoz · {STANDARDS['variety']}")

    # Bottom footer bar
    canvas.setStrokeColor(BORDER_GRAY)
    canvas.setLineWidth(0.6)
    canvas.line(15 * mm, 13 * mm, w - 15 * mm, 13 * mm)

    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(SLATE_MUTED)
    canvas.drawString(
        15 * mm,
        8.5 * mm,
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')} · Validated Reference: IRRI 4-Panel LCC (Sir Jasper Talada)",
    )
    canvas.setFont("Helvetica-Bold", 8)
    canvas.drawRightString(w - 15 * mm, 8.5 * mm, f"Page {doc.page}")
    canvas.restoreState()


def _make_table(data, col_widths=None, header_bg=DARK_GREEN):
    t = Table(data, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), header_bg),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 8.5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 1), (-1, -1), 8),
        ("TEXTCOLOR", (0, 1), (-1, -1), SLATE_DARK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 1), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4.5),
        ("GRID", (0, 0), (-1, -1), 0.5, BORDER_GRAY),
    ]
    for row_idx in range(1, len(data)):
        if row_idx % 2 == 0:
            style_cmds.append(("BACKGROUND", (0, row_idx), (-1, row_idx), ROW_ALT))
    t.setStyle(TableStyle(style_cmds))
    return t


def build_manual_pdf_bytes() -> bytes:
    """Build the complete RiceTrack Manual, Calibration & Instructions PDF and return raw bytes."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="RiceTrack Complete Manual, Calibration & Operating Instructions",
        author="RiceTrack System (PhilRice Muñoz)",
    )

    base_styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "DocTitle",
        parent=base_styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=18,
        leading=22,
        textColor=DARK_GREEN,
        alignment=0,
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "DocSubtitle",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=9.5,
        leading=13,
        textColor=SLATE_MUTED,
        spaceAfter=10,
    )
    h1_style = ParagraphStyle(
        "SectionH1",
        parent=base_styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=12.5,
        leading=16,
        textColor=DARK_GREEN,
        spaceBefore=10,
        spaceAfter=5,
    )
    h2_style = ParagraphStyle(
        "SectionH2",
        parent=base_styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13,
        textColor=SLATE_DARK,
        spaceBefore=7,
        spaceAfter=3,
    )
    body_style = ParagraphStyle(
        "BodyCompact",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        textColor=SLATE_DARK,
        spaceAfter=4,
    )
    bullet_style = ParagraphStyle(
        "BulletCompact",
        parent=body_style,
        leftIndent=12,
        firstLineIndent=-8,
        spaceAfter=2.5,
    )
    cell_style = ParagraphStyle(
        "CellText",
        parent=body_style,
        fontSize=7.8,
        leading=10.5,
        spaceAfter=0,
    )
    cell_bold = ParagraphStyle(
        "CellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )

    story = []

    # =========================================================================
    # COVER / TITLE BANNER
    # =========================================================================
    story.append(Paragraph("RICETRACK: COMPREHENSIVE SYSTEM MANUAL, CALIBRATION &amp; OPERATING GUIDE", title_style))
    story.append(
        Paragraph(
            f"<b>Target Crop Variety:</b> {STANDARDS['variety']} &nbsp;|&nbsp; "
            f"<b>Controllers:</b> Raspberry Pi 4B + ESP32-WROOM-32 &nbsp;|&nbsp; "
            f"<b>Vision Reference:</b> Physical IRRI 4-Panel Leaf Color Chart (Panels 2–5)",
            subtitle_style,
        )
    )
    story.append(HRFlowable(width="100%", thickness=1.5, color=EMERALD, spaceAfter=8))

    # =========================================================================
    # SECTION 1: OVERALL SYSTEM ARCHITECTURE & HARDWARE MANUAL
    # =========================================================================
    story.append(Paragraph("1. HARDWARE ARCHITECTURE &amp; ESP32-WROOM-32 WIRING MANUAL", h1_style))
    story.append(
        Paragraph(
            "RiceTrack is a remotely operated agricultural field rover with an automatic crop survey mode. "
            "The work is split between two boards. The <b>Raspberry Pi 4B</b> runs the RiceTrack application, "
            "the <b>Raspberry Pi Camera Module v2.1</b> (Sony IMX219, 15-pin CSI ribbon), the IRRI Leaf Color "
            "Chart (LCC) vision analysis and the SQLite database. The <b>ESP32-WROOM-32</b> handles everything "
            "that must happen on time: the <b>MPU-6050 6-axis IMU</b> for tilt and heading, the <b>NEO-6M GPS "
            "receiver</b> for geotagging, and dual <b>BTS7960 43A H-Bridge Motor Drivers</b> powering dual "
            "<b>MY1016Z2 24V DC geared wheel motors</b>. The ESP32 hosts the rover's own Wi-Fi network "
            "(RiceTrack-Rover); the Pi talks to it over that Wi-Fi or over USB serial.",
            body_style,
        )
    )

    hw_rows = [
        ["Hardware Module", "Module Pin", "ESP32-WROOM-32 Connection", "ESP32 GPIO / Bus / Spec"],
        [
            Paragraph("<b>Raspberry Pi 4B</b>", cell_bold),
            Paragraph("USB / Wi-Fi", cell_style),
            Paragraph("USB serial (115200 baud JSON) or Wi-Fi to 192.168.4.1", cell_style),
            Paragraph("Runs the RiceTrack app on port 8000; joins RiceTrack-Rover at 192.168.4.50", cell_style),
        ],
        [
            Paragraph("<b>Raspberry Pi Camera Module v2.1</b>", cell_bold),
            Paragraph("15-pin CSI ribbon", cell_style),
            Paragraph("Raspberry Pi 4B CSI port (not the ESP32)", cell_style),
            Paragraph("Sony IMX219, Picamera2, binned full-sensor mode 1640×1232, 48.8° vertical FOV", cell_style),
        ],
        [
            Paragraph("<b>IMU Gyroscope MPU-6050</b>", cell_bold),
            Paragraph("SDA / SCL<br/>VCC / GND", cell_style),
            Paragraph("GPIO 21 (SDA) / GPIO 22 (SCL)<br/>3.3V Rail &amp; Common GND", cell_style),
            Paragraph("GPIO 21 (I2C SDA), GPIO 22 (I2C SCL)<br/>I2C addr 0x68 via ESP32 (alt 0x69), 20 Hz", cell_style),
        ],
        [
            Paragraph("<b>NEO-6M GPS Module</b>", cell_bold),
            Paragraph("TX / RX<br/>VCC / GND", cell_style),
            Paragraph("GPIO 16 (UART2 RX) / GPIO 17 (UART2 TX)<br/>3.3V Rail &amp; Common GND", cell_style),
            Paragraph("GPIO 16 (UART2 RX) &lt;- GPS TX, GPIO 17 (UART2 TX) -&gt; GPS RX<br/>UART2 @ 9600 baud (NMEA)", cell_style),
        ],
        [
            Paragraph("<b>Left BTS7960 Motor Driver</b>", cell_bold),
            Paragraph("R_En, L_En<br/>RPWM, LPWM<br/>B+/B-, M+/M-", cell_style),
            Paragraph("Standard GPIOs (Enable)<br/>Hardware PWM0 GPIOs<br/>24V Battery -&gt; Left MY1016Z2", cell_style),
            Paragraph("GPIO 25 (R_En), GPIO 26 (L_En)<br/>GPIO 32 (RPWM), GPIO 33 (LPWM) @ 1 kHz PWM<br/>Drive duty 65% (~0.6 m/s), Turn duty 50%", cell_style),
        ],
        [
            Paragraph("<b>Right BTS7960 Motor Driver</b>", cell_bold),
            Paragraph("R_En, L_En<br/>RPWM, LPWM<br/>B+/B-, M+/M-", cell_style),
            Paragraph("Standard GPIOs (Enable)<br/>Hardware PWM0 GPIOs<br/>24V Battery -&gt; Right MY1016Z2", cell_style),
            Paragraph("GPIO 27 (R_En), GPIO 14 (L_En)<br/>GPIO 18 (RPWM), GPIO 19 (LPWM) @ 1 kHz PWM<br/>Differential skid-steering (FWD/REV/LEFT/RIGHT)", cell_style),
        ],
        [
            Paragraph("<b>Two 12V 12Ah E-Bike Batteries in Series (24V 12Ah) &amp; Buck Converter (24V-&gt;5V)</b>", cell_bold),
            Paragraph("B+ / B- (40A fuse, master switch / E-stop)<br/>In+/In- -&gt; Out+/Out-", cell_style),
            Paragraph("24V direct to both BTS7960 B+/B-<br/>5.1V out to the Raspberry Pi", cell_style),
            Paragraph("24V high-current motor bus; 5V logic supply to the Pi. The ESP32 is powered over its USB "
                      "cable from the Pi (or 5V on VIN).", cell_style),
        ],
    ]
    story.append(_make_table(hw_rows, col_widths=[42 * mm, 28 * mm, 50 * mm, 60 * mm]))
    story.append(Spacer(1, 6))

    # =========================================================================
    # SECTION 2: MPU-6050 GYROSCOPE & SENSOR FUSION SPECIFICATION
    # =========================================================================
    story.append(Paragraph("2. IMU GYROSCOPE (MPU-6050) &amp; SAFETY CUTOFF CALIBRATION", h2_style))
    story.append(
        Paragraph(
            "• <b>Register Initialization:</b> Wake command writes <b>0x00</b> to power management register "
            "<b>REG_PWR_MGMT_1 (0x6B)</b> on I2C address <b>0x68</b>.<br/>"
            "• <b>14-Byte Atomic Burst Read (20 Hz / 50 ms):</b> Reads registers <b>0x3B..0x48</b> unpacking "
            "signed 16-bit big-endian Accelerometer (<b>ax, ay, az</b> @ 16,384 LSB/g) and Gyroscope "
            "(<b>gx, gy, gz</b> @ 131.0 LSB/deg/s).<br/>"
            "• <b>Complementary Sensor Fusion Filter:</b> Eliminates gyroscope integration drift while rejecting "
            "high-frequency chassis vibration:<br/>"
            "&nbsp;&nbsp;&nbsp;&nbsp;<i>Roll = 0.80 × (Roll_prev + gx × dt) + 0.20 × atan2(ay, az)</i><br/>"
            "&nbsp;&nbsp;&nbsp;&nbsp;<i>Pitch = 0.80 × (Pitch_prev + gy × dt) + 0.20 × atan2(-ax, sqrt(ay² + az²))</i><br/>"
            f"• <b>Automatic Tilt Safety Cutoff:</b> Whenever <b>max(|Roll|, |Pitch|) &gt; {STANDARDS['tilt']}°</b>, "
            "RiceTrack stops the automatic crop survey and alerts the operator. Plant height is not measured "
            "when the rover is tilted more than 3°, because tilt distorts the height reading.",
            body_style,
        )
    )

    # =========================================================================
    # SECTION 3: IRRI 4-PANEL LCC CALIBRATION & VISION MANUAL
    # =========================================================================
    story.append(Paragraph("3. IRRI 4-PANEL LEAF COLOR CHART (LCC) CALIBRATION MANUAL", h1_style))
    story.append(
        Paragraph(
            "RiceTrack's computer vision pipeline (<b>vision.py</b>) is grounded directly in the physical "
            "<b>IRRI 4-Panel Leaf Color Chart (Panels 2, 3, 4, and 5)</b> validated at PhilRice Muñoz:",
            body_style,
        )
    )
    story.append(
        Paragraph(
            "1. <b>Vegetation segmentation:</b> <b>Excess Green (ExG = 2G − R − B)</b> is normalized and thresholded "
            "with Otsu's method, then limited to pixels with HSV Saturation ≥ 40 and Value 12–250. A 5×5 morphological "
            "open and close removes speckle. A photo is rejected when less than 3% of the frame is segmented.<br/>"
            "2. <b>Classification:</b> the <b>median HSV Hue</b> of the segmented pixels is compared with the Hue bands "
            "below. Hue outside 30–85 is reported as <i>Out of range</i> (Needs Inspection).",
            body_style,
        )
    )

    lcc_rows = [
        ["IRRI LCC Panel", "Hue Band (OpenCV 0–179)", "Calibrated Core HSV (H, S, V)", "Calibrated CIELAB (L*, a*, b*)", "Agronomic Status"],
    ]
    # Bands and healthy panels come from the current standard, so the manual
    # always prints what the classifier actually uses.
    bands = lcc_bands()
    healthy = healthy_panels()
    tone_names = {2: "Yellowish", 3: "Yellow Green", 4: "Healthy Green", 5: "Dark Green"}
    hue_bands_map = {n: f"{bands[n][0]} – {bands[n][1]} ({tone_names[n]})" for n in (2, 3, 4, 5)}
    for ref in IRRI_LCC_REFERENCES:
        pnum = ref["panel_num"]
        hsv_str = f"({ref['hsv'][0]:.0f}, {ref['hsv'][1]:.0f}, {ref['hsv'][2]:.0f})"
        lab_str = f"({ref['lab'][0]:.0f}, {ref['lab'][1]:.0f}, {ref['lab'][2]:.0f})"
        lcc_rows.append(
            [
                Paragraph(f"<b>{ref['panel']}</b>", cell_bold),
                Paragraph(hue_bands_map.get(pnum, "--"), cell_style),
                Paragraph(hsv_str, cell_style),
                Paragraph(lab_str, cell_style),
                Paragraph(f"<b>{'Healthy' if pnum in healthy else 'Needs Inspection'}</b>", cell_bold),
            ]
        )
    story.append(_make_table(lcc_rows, col_widths=[38 * mm, 40 * mm, 34 * mm, 36 * mm, 32 * mm]))
    story.append(Spacer(1, 5))

    story.append(
        Paragraph(
            "• <b>CIELAB L*a*b*:</b> the median L*, a*, b* of the segmented pixels is stored with every record as "
            "supporting color data for later validation. It does not change the classification. The chart readings in "
            "the table are reference values for that calibration work.<br/>"
            "• <b>Health Index (HI) &amp; Error Metrics:</b><br/>"
            "&nbsp;&nbsp;<i>Score(x) = max(0, min(100, 100 − 20 × |x − c| / h))</i>, where c is the centre of the "
            "healthy range and h is half its width (100 at the centre, 80 at either edge)<br/>"
            "&nbsp;&nbsp;<i>ColorScore</i> uses the hue span of the healthy panels; <i>HeightScore</i> uses the "
            "variety's healthy height range<br/>"
            "&nbsp;&nbsp;<i>HealthIndex (HI) = 0.70 × ColorScore + 0.30 × HeightScore</i> (weights set per variety). "
            "When height is not measured, HI = ColorScore. <b>Healthy when HI ≥ 80.</b><br/>"
            "&nbsp;&nbsp;<i>MAE = (1/N) Σ |CV − Ref|</i> &nbsp;|&nbsp; <i>RMSE = sqrt((1/N) Σ (CV − Ref)²)</i>",
            body_style,
        )
    )

    story.append(PageBreak())

    # =========================================================================
    # SECTION 4: OVERALL OPERATING INSTRUCTIONS
    # =========================================================================
    story.append(Paragraph("4. OVERALL OPERATING INSTRUCTIONS (WEB APPLICATION)", h1_style))

    story.append(Paragraph("4.1 Starting the System", h2_style))
    story.append(
        Paragraph(
            "• <b>Windows (development):</b> double-click <b>run_web.bat</b>, or run <b>py web_app.py</b>.<br/>"
            "• <b>Raspberry Pi (field):</b> run <b>./run_web.sh</b>, or let <b>ricetrack.service</b> start it on boot "
            "(see <b>enable_autostart.sh</b>).<br/>"
            "• The server binds to <b>http://localhost:8000</b> on Windows and "
            "<b>http://192.168.4.50:8000</b> on the rover network.<br/>"
            "• The earlier PySide6 desktop application has been retired; it is kept under "
            "<b>archive/desktop_app/</b> for reference only.",
            body_style,
        )
    )

    story.append(Paragraph("4.2 Step-by-Step Workflow Across All 5 Tabs", h2_style))
    tabs_guide = [
        [
            "Tab Name",
            "Primary Controls & Shortcuts",
            "Standard Operating Procedure (SOP)",
        ],
        [
            Paragraph("<b>1. Control</b>", cell_bold),
            Paragraph(
                "• <b>W A S D</b> or press-and-hold drive pad: manual driving<br/>"
                "• <b>Space</b> / release: stop<br/>"
                "• <b>Enter</b>: capture and evaluate<br/>"
                "• <b>Abort</b>: stops the automatic survey at once<br/>"
                "(keys can be rebound in Settings)",
                cell_style,
            ),
            Paragraph(
                "1. Start the live view. On the rover the camera is the Pi Camera on the CSI ribbon; on a laptop the "
                "list falls back to a USB camera. <b>Upload photo</b> evaluates a saved image.<br/>"
                "2. Turn on <b>Segmentation</b> to see which pixels are counted as leaf.<br/>"
                "3. <b>Manual mode:</b> drive to the crop, then press <b>Capture</b>.<br/>"
                "4. <b>Automatic mode (crop survey):</b> set the number of captures, the spacing in metres and the "
                "crop side. The rover drives forward, turns 90° toward the crop, captures and evaluates, turns back, "
                "repeats, then turns 180° and returns to the start. Distance is timed (Settings → Driving), not measured.",
                cell_style,
            ),
        ],
        [
            Paragraph("<b>2. Field Map</b>", cell_bold),
            Paragraph(
                "• Site and survey-date selectors<br/>"
                "• Plot polygons and capture pins<br/>"
                "• Rover path",
                cell_style,
            ),
            Paragraph(
                "1. Pick a site and survey date. Each plot is coloured by its newest capture on that date.<br/>"
                "2. Add, edit or delete sites and plots; give each plot its rice variety.<br/>"
                "3. Click a plot or pin for details. The map library works offline; the satellite background needs internet.",
                cell_style,
            ),
        ],
        [
            Paragraph("<b>3. Records</b>", cell_bold),
            Paragraph(
                "• Filters: Month, Plot, Variant, Status<br/>"
                "• Expandable Detail Drawer<br/>"
                "• Field Report (CSV) Export",
                cell_style,
            ),
            Paragraph(
                "1. Filter stored SQLite inspections by Month, Plot, Variant, or Health Status.<br/>"
                "2. Click any row to expand its stored JPEG thumbnail, GPS coordinates, Median Hue swatch, CIELAB (L*/a*/b*), Avg Height, and Agronomic Verdict.<br/>"
                "3. Click <b>Field Report (CSV)</b> to export all records for spreadsheet analysis.",
                cell_style,
            ),
        ],
        [
            Paragraph("<b>4. Validation</b>", cell_bold),
            Paragraph(
                "• + Add Manual Reading<br/>"
                "• Height MAE / RMSE cards<br/>"
                "• LCC Panel MAE &amp; Agreement<br/>"
                "• Export CSV",
                cell_style,
            ),
            Paragraph(
                "1. Click <b>+ Add Manual Reading</b> and select an existing CV capture record.<br/>"
                "2. Enter the ground-truth reference height (cm) measured with a ruler, and pick the closest "
                "<b>Leaf Color Chart panel (2–5)</b> by holding the physical chart beside the leaf.<br/>"
                "3. The system computes Height Error (cm), Panel Error (LCC panel steps), Color Score, Height Score "
                "and Health Index (HI), and updates <b>Height MAE/RMSE</b>, <b>Panel MAE</b> and "
                "<b>Panel Agreement</b> automatically.",
                cell_style,
            ),
        ],
        [
            Paragraph("<b>5. Standards</b>", cell_bold),
            Paragraph(
                "• One standard per rice variety<br/>"
                "• LCC Panel 2–5 hue bands + Calibrate<br/>"
                "• Panel 5 healthy toggle<br/>"
                "• Healthy height range, Health Index weights",
                cell_style,
            ),
            Paragraph(
                "1. Select the variety, or add, rename or delete one.<br/>"
                "2. Set the hue band of each LCC panel, or press <b>Calibrate</b> and photograph the physical chart.<br/>"
                "3. Set the healthy height range and the leaf colour / height weights (default 70 / 30).<br/>"
                "4. <b>Save</b> updates live classification and recomputes stored record and validation statuses.<br/>"
                "Camera mounting, max tilt and GPS samples are under <b>Settings</b> (gear icon).",
                cell_style,
            ),
        ],
    ]
    story.append(_make_table(tabs_guide, col_widths=[30 * mm, 52 * mm, 98 * mm]))
    story.append(Spacer(1, 8))

    # =========================================================================
    # SECTION 5: LIVE CALIBRATION & VALIDATION SNAPSHOT FROM DATABASE
    # =========================================================================
    story.append(Paragraph("5. ACTIVE CALIBRATION STANDARDS &amp; VALIDATION SNAPSHOT", h1_style))

    metrics = database.validation_metrics()
    records = database.fetch_records()
    auto_path = database.fetch_auto_drive_path(limit=10)

    h_mae = f"{metrics['height_mae']:.2f} cm" if metrics["height_mae"] is not None else "N/A"
    h_rmse = f"{metrics['height_rmse']:.2f} cm" if metrics["height_rmse"] is not None else "N/A"
    p_mae = f"{metrics['panel_mae']:.2f}" if metrics["panel_mae"] is not None else "N/A"
    p_agree = f"{metrics['panel_agreement']:.0f}%" if metrics["panel_agreement"] is not None else "N/A"

    snap_rows = [
        ["Active Parameter / Metric", "Configured / Measured Value", "Operational Notes"],
        [
            Paragraph("<b>Target Rice Variety</b>", cell_bold),
            Paragraph(str(STANDARDS["variety"]), cell_style),
            Paragraph("Calibrated with Sir Jasper Talada (PhilRice Muñoz)", cell_style),
        ],
        [
            Paragraph("<b>Healthy HSV Hue Band</b>", cell_bold),
            Paragraph(f"{STANDARDS['hue'][0]} to {STANDARDS['hue'][1]} (Ideal: {(STANDARDS['hue'][0] + STANDARDS['hue'][1]) / 2:.1f})", cell_style),
            Paragraph("IRRI LCC Panel 4 (Healthy Green); Panel 5 also counts as healthy when enabled", cell_style),
        ],
        [
            Paragraph("<b>Healthy Plant Height Range</b>", cell_bold),
            Paragraph(f"{STANDARDS['height'][0]} to {STANDARDS['height'][1]} cm (Pole: {STANDARDS['pole']} m)", cell_style),
            Paragraph("Provisional healthy height for the panicle initiation stage; set per variety", cell_style),
        ],
        [
            Paragraph("<b>Safety &amp; Auto-Drive Limits</b>", cell_bold),
            Paragraph(
                f"Max Tilt: {STANDARDS['tilt']}° | GPS Samples Averaged: {STANDARDS['gps_n']}",
                cell_style,
            ),
            Paragraph(f"Total Stored Records: {len(records)} | Logged Auto Cycles: {len(auto_path)}", cell_style),
        ],
        [
            Paragraph("<b>Live Validation Accuracy (N = " + str(metrics["n"]) + ")</b>", cell_bold),
            Paragraph(f"Height MAE: {h_mae} (RMSE: {h_rmse}) | LCC Panel MAE: {p_mae} (Agreement: {p_agree})", cell_style),
            Paragraph("Thresholds: Height Error <= 2.0 cm, Panel Error = 0 (exact match)", cell_style),
        ],
    ]
    story.append(KeepTogether([_make_table(snap_rows, col_widths=[50 * mm, 62 * mm, 68 * mm])]))

    doc.build(story, onFirstPage=_draw_header_footer, onLaterPages=_draw_header_footer)
    return buf.getvalue()


def generate_pdf_file(output_path: Path | str = DEFAULT_PDF_PATH) -> Path:
    """Write the complete PDF manual to disk and return its Path."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    pdf_bytes = build_manual_pdf_bytes()
    out.write_bytes(pdf_bytes)
    return out


if __name__ == "__main__":
    saved = generate_pdf_file()
    print(f"Generated PDF Manual: {saved} ({saved.stat().st_size} bytes)")


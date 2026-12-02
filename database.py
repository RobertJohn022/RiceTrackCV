"""
database.py
-------------
SQLite-backed storage for RiceTrack operational records and validation data.

Operational records contain the CV result. Validation readings are stored
separately so manual/reference measurements do not masquerade as rover/CV
measurements.
"""

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from common import (
    HEALTHY_PANEL, HUE_LIMITS, LCC_PANELS, STANDARDS, classify_hue_bands,
    default_lcc_panels, healthy_hue_span, hue_is_healthy, lcc_bands,
)

DB_PATH = Path(__file__).resolve().parent / "ricetrack.db"
AUTO_DRIVE_JSON_PATH = Path(__file__).resolve().parent / "auto_drive_path.json"
FARM_CAPTURES_DIR = Path(__file__).resolve().parent / "farm_captures"

DEFAULT_PLOT = "A-01"
DEFAULT_VARIANT = "NSIC Rc 222"
DEFAULT_GPS = "15.67170, 120.89280"
DEFAULT_AVG_HEIGHT = 100.0
DEFAULT_HEIGHT_REPORT = "healthy"

# Nothing in the capture pipeline measures plant height yet, so a record
# carries the placeholder DEFAULT_AVG_HEIGHT. Records marked with this report
# are judged on leaf colour alone: comparing a variety's height range against a
# number nobody measured would flag every capture of a short variety.
HEIGHT_NOT_MEASURED = "not measured"

# Rover-wide settings persisted in app_settings. They do not change with the
# rice variety. Values are (STANDARDS key, type, default, min, max).
ROVER_SETTINGS = {
    "pole": (float, 0.5, 0.3, 3.0),                 # camera height above ground, m (below the canopy)
    "camera_distance": (float, 1.0, 0.2, 5.0),      # camera to crop row, m
    "camera_tilt": (float, 0.0, 0.0, 60.0),         # camera's fixed downward tilt on the rod, degrees
    "crop_offset": (float, 0.0, -1.0, 2.0),         # plant base below the rover's ground, m
    "gps_n": (int, 5, 1, 30),
    "tilt": (int, 15, 1, 45),
    "auto_drive_s": (int, 5, 1, 60),
    "sec_per_meter": (float, 3.0, 0.5, 30.0),
}

VARIETY_NAME_MAX = 60
HUE_MIN, HUE_MAX = HUE_LIMITS      # OpenCV hue units
PANEL_NUMS = tuple(n for n, _p, _t in LCC_PANELS)            # 2, 3, 4, 5
PANEL_NAMES = {n: panel for n, panel, _t in LCC_PANELS}
HEIGHT_MIN, HEIGHT_MAX = 10, 250   # cm

# Health Index (thesis): HI = 70% colour score + 30% height score, Healthy at
# HI >= 80. Each score is 100 at the centre of the healthy range and falls
# linearly to HI_EDGE_SCORE at its edges, so "inside the range" and
# "score >= 80" mean the same thing for each part.
HI_EDGE_SCORE = 80.0
HI_HEALTHY = 80.0
# Leaf colour's share of the Health Index, in percent; height gets the rest.
# Set per variety on the Standards tab. Must stay between 21 and 79: at 80 or
# more a perfect colour passes even with a height score of 0 (height would
# never matter), and at 20 or less the same happens the other way round.
DEFAULT_COLOR_WEIGHT = 70
COLOR_WEIGHT_MIN, COLOR_WEIGHT_MAX = 21, 79

_DISTINCT_ALLOWED = {"plot", "variant", "status"}


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _add_column_if_missing(conn, table: str, column: str, definition: str):
    existing = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL,
                plot TEXT NOT NULL,
                variant TEXT NOT NULL,
                gps TEXT NOT NULL,
                avg_height REAL NOT NULL,
                avg_hue REAL NOT NULL,
                height_report TEXT NOT NULL,
                leaf_report TEXT NOT NULL,
                status TEXT NOT NULL,
                image BLOB
            )
            """
        )

        # Demo color-calibration fields. They are nullable so existing DBs
        # remain compatible with older records.
        _add_column_if_missing(conn, "records", "lab_l", "REAL")
        _add_column_if_missing(conn, "records", "lab_a", "REAL")
        _add_column_if_missing(conn, "records", "lab_b", "REAL")
        _add_column_if_missing(conn, "records", "hue_method", "TEXT")
        _add_column_if_missing(conn, "records", "segmentation_v_min", "INTEGER")
        _add_column_if_missing(conn, "records", "file_path", "TEXT")
        # Measured canopy height spread (cm) and Dark Green Color Index.
        _add_column_if_missing(conn, "records", "min_height", "REAL")
        _add_column_if_missing(conn, "records", "max_height", "REAL")
        _add_column_if_missing(conn, "records", "dgci", "REAL")
        _add_column_if_missing(conn, "records", "health_index", "REAL")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS validation_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                manual_height REAL NOT NULL,
                manual_hue REAL NOT NULL,
                height_error REAL NOT NULL,
                hue_error REAL NOT NULL,
                color_score REAL NOT NULL,
                height_score REAL NOT NULL,
                health_index REAL NOT NULL,
                status TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(record_id) REFERENCES records(id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_validation_record_id "
            "ON validation_readings(record_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_validation_created_at "
            "ON validation_readings(created_at)"
        )
        # Rice varieties: each one is a named set of healthy ranges. Exactly
        # one row has is_current = 1, and that row is what evaluation uses.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS varieties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                hue_lo INTEGER NOT NULL,
                hue_hi INTEGER NOT NULL,
                height_lo REAL NOT NULL,
                height_hi REAL NOT NULL,
                is_current INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        # hue_lo / hue_hi are Panel 4 (healthy). Panels 2, 3 and 5 sit beside
        # them so every variety carries its own full Leaf Color Chart.
        for n in (2, 3, 5):
            _add_column_if_missing(conn, "varieties", f"p{n}_lo", "INTEGER")
            _add_column_if_missing(conn, "varieties", f"p{n}_hi", "INTEGER")
        # 1 = Panel 5 (dark green) also counts as healthy (PhilRice: LCC >= 4).
        _add_column_if_missing(conn, "varieties", "p5_healthy", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "varieties", "color_weight",
                               f"INTEGER NOT NULL DEFAULT {DEFAULT_COLOR_WEIGHT}")

        # Which variety a record was judged against. Linked by id so renaming
        # a variety does not orphan its records.
        _add_column_if_missing(conn, "records", "variety_id", "INTEGER")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auto_drive_cycles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_num INTEGER NOT NULL,
                logged_at TEXT NOT NULL,
                mode TEXT NOT NULL,
                direction TEXT NOT NULL,
                interval_s INTEGER NOT NULL,
                gps TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                sats INTEGER NOT NULL DEFAULT 0,
                roll REAL NOT NULL DEFAULT 0.0,
                pitch REAL NOT NULL DEFAULT 0.0,
                speed_mps REAL NOT NULL DEFAULT 0.0,
                median_hue REAL,
                status TEXT NOT NULL DEFAULT 'Auto Drive',
                record_id TEXT
            )
            """
        )


def _compute_status(color_ok: bool, height_ok: bool) -> str:
    if color_ok and height_ok:
        return "Healthy"
    if not color_ok and not height_ok:
        return "Needs Inspection - both"
    return "Needs Inspection - " + ("color" if not color_ok else "height")


def _colour(bands: dict | None = None, p5_healthy: bool | None = None,
            color_weight: int | None = None) -> dict:
    """A variety's leaf-colour standard: its four panel bands, whether Panel 5
    counts as healthy, and colour's weight in the Health Index (percent).
    Anything left out comes from the current standard."""
    return {
        "bands": bands if bands is not None else lcc_bands(),
        "p5_healthy": STANDARDS.get("p5_healthy", True) if p5_healthy is None else bool(p5_healthy),
        "color_weight": int(STANDARDS.get("color_weight", DEFAULT_COLOR_WEIGHT)
                            if color_weight is None else color_weight),
    }


def _row_colour(row) -> dict:
    keys = row.keys()
    p5 = row["p5_healthy"] if "p5_healthy" in keys and row["p5_healthy"] is not None else 1
    w = row["color_weight"] if "color_weight" in keys and row["color_weight"] is not None \
        else DEFAULT_COLOR_WEIGHT
    return _colour(_row_bands(row), bool(p5), int(w))


def _judge(avg_hue: float, avg_height: float, height_report: str,
           colour: dict, height_rng) -> tuple[str, float]:
    """(status, health_index) of one record against one variety.

    Health Index = colour weight x colour score + height weight x height score
    (see _health_index_scores). Healthy when HI >= 80. Otherwise the status
    names the part that scored below 80. When height was not measured, the
    index is the colour score alone.
    """
    measured = height_report != HEIGHT_NOT_MEASURED
    c_score, h_score, hi = _health_index_scores(
        avg_height if measured else None, avg_hue, colour, height_rng)
    if hi >= HI_HEALTHY:
        return "Healthy", hi
    color_low = c_score < HI_EDGE_SCORE
    height_low = measured and h_score < HI_EDGE_SCORE
    if color_low and height_low:
        return "Needs Inspection - both", hi
    return "Needs Inspection - " + ("height" if height_low else "color"), hi


def _record_status(avg_hue: float, avg_height: float, height_report: str,
                   colour: dict, height_rng) -> str:
    return _judge(avg_hue, avg_height, height_report, colour, height_rng)[0]


def compute_test_status(manual_height: float, manual_hue: float,
                        colour: dict | None = None, height_rng=None) -> str:
    """Return the Test-* status for a manual/reference reading.

    Same rule as a record (Health Index >= 80), against the current standard
    unless a variety's colour standard and height range are given.
    """
    colour = colour or _colour()
    height_rng = height_rng or STANDARDS["height"]
    status, _hi = _judge(manual_hue, manual_height, "measured", colour, height_rng)
    if status == "Healthy":
        return "Test - Healthy"
    part = status.rsplit(" - ", 1)[1]
    return "Test - Unhealthy - " + ("color + height" if part == "both" else part)


def _range_score(x: float, lo: float, hi: float) -> float:
    """100 at the centre of [lo, hi], HI_EDGE_SCORE at either edge, falling
    linearly beyond and floored at 0."""
    centre = (lo + hi) / 2.0
    half = max((hi - lo) / 2.0, 0.5)
    score = 100.0 - (100.0 - HI_EDGE_SCORE) * abs(x - centre) / half
    return max(0.0, min(100.0, score))


def _health_index_scores(manual_height, manual_hue: float,
                         colour: dict | None = None, height_rng=None):
    """Colour score, height score and Health Index against a variety's ranges.

    Hue bands are whole numbers read as lo <= hue < hi + 1 (see in_band), so
    the colour range runs to hi + 1. A height of None (not measured) gives a
    height score of 0 and an index made of the colour score alone.
    """
    colour = colour or _colour()
    height_rng = height_rng or STANDARDS["height"]
    lo, hi = healthy_hue_span(colour["bands"], colour["p5_healthy"])
    color_score = _range_score(float(manual_hue), lo, hi + 1)
    if manual_height is None:
        return color_score, 0.0, color_score
    height_score = _range_score(float(manual_height), float(height_rng[0]), float(height_rng[1]))
    w = colour["color_weight"] / 100.0
    health_index = w * color_score + (1.0 - w) * height_score
    return color_score, height_score, health_index


def recompute_variety_statuses(variety_id: int) -> int:
    """Re-judge every record (and its validation readings) of one variety
    against that variety's saved ranges. Returns the number of records touched.

    Records of other varieties are left alone: changing NSIC Rc 160's hue band
    must not rewrite verdicts that were made against NSIC Rc 222.
    """
    with _connect() as conn:
        v = conn.execute("SELECT * FROM varieties WHERE id = ?", (variety_id,)).fetchone()
        if v is None:
            return 0
        colour = _row_colour(v)
        height_rng = (v["height_lo"], v["height_hi"])

        recs = conn.execute(
            "SELECT id, avg_height, avg_hue, height_report FROM records WHERE variety_id = ?",
            (variety_id,),
        ).fetchall()
        for r in recs:
            # Status, panel name and height verdict all follow the variety's
            # current ranges. An unmeasured height stays unmeasured.
            _panel, tone, _status = classify_hue_bands(
                float(r["avg_hue"]), colour["bands"], colour["p5_healthy"])
            height_report = r["height_report"]
            if height_report != HEIGHT_NOT_MEASURED:
                height_report = ("healthy" if height_rng[0] <= float(r["avg_height"]) <= height_rng[1]
                                 else "out of range")
            status, hi = _judge(r["avg_hue"], r["avg_height"], height_report, colour, height_rng)
            conn.execute(
                "UPDATE records SET status = ?, health_index = ?, leaf_report = ?, "
                "height_report = ? WHERE id = ?",
                (status, round(hi, 1), tone, height_report, r["id"]),
            )

        vals = conn.execute(
            """
            SELECT v.id, v.manual_height, v.manual_hue
            FROM validation_readings AS v JOIN records AS r ON r.id = v.record_id
            WHERE r.variety_id = ?
            """,
            (variety_id,),
        ).fetchall()
        for row in vals:
            mh, mhue = float(row["manual_height"]), float(row["manual_hue"])
            c_score, h_score, h_idx = _health_index_scores(mh, mhue, colour, height_rng)
            conn.execute(
                "UPDATE validation_readings SET color_score = ?, height_score = ?, "
                "health_index = ?, status = ? WHERE id = ?",
                (c_score, h_score, h_idx,
                 compute_test_status(mh, mhue, colour, height_rng), row["id"]),
            )
    return len(recs)


def recompute_all_statuses():
    """Re-judge every record against the variety it belongs to.

    The desktop Standards tab edits STANDARDS in place and then calls this, so
    the current variety row is first brought in line with STANDARDS.
    """
    current = get_current_variety()
    if current is not None:
        lo, hi = STANDARDS["hue"]
        h_lo, h_hi = STANDARDS["height"]
        if (current["hue_lo"], current["hue_hi"], current["height_lo"], current["height_hi"]) != \
                (lo, hi, h_lo, h_hi):
            with _connect() as conn:
                conn.execute(
                    "UPDATE varieties SET hue_lo = ?, hue_hi = ?, height_lo = ?, height_hi = ?, "
                    "updated_at = ? WHERE id = ?",
                    (int(lo), int(hi), float(h_lo), float(h_hi), _now(), current["id"]),
                )
    for v in list_varieties():
        recompute_variety_statuses(v["id"])


def _next_id(conn, plot: str) -> str:
    count = conn.execute(
        "SELECT COUNT(*) FROM records WHERE plot = ?", (plot,)
    ).fetchone()[0]
    return f"{plot}-{count + 1:02d}"


def insert_record(record: dict) -> str:
    """Insert one operational inspection record and return its ID."""
    plot = record.get("plot", DEFAULT_PLOT)
    gps = record.get("gps", DEFAULT_GPS)
    avg_hue = float(record["avg_hue"])
    leaf_report = record["leaf_report"]
    image_bytes = record.get("image")
    captured_at = record.get("captured_at") or datetime.now().isoformat(timespec="seconds")

    # Judge against the current standard, and remember which one it was.
    current = get_current_variety()
    variety_id = current["id"] if current else None
    variant = record.get("variant") or (current["name"] if current else DEFAULT_VARIANT)
    colour = _colour(current["bands"], current["p5_healthy"], current["color_weight"]) \
        if current else _colour()
    height_rng = (current["height_lo"], current["height_hi"]) if current else STANDARDS["height"]

    if record.get("avg_height") is None:
        # No height measurement in this capture: store the schema placeholder
        # and say so, rather than claiming the plant is 100 cm tall.
        avg_height = DEFAULT_AVG_HEIGHT
        height_report = HEIGHT_NOT_MEASURED
    else:
        avg_height = float(record["avg_height"])
        height_report = record.get("height_report") or (
            "healthy" if height_rng[0] <= avg_height <= height_rng[1] else "out of range")

    status, health_index = _judge(avg_hue, avg_height, height_report, colour, height_rng)
    status = record.get("status") or status
    record["status_final"] = status
    record["health_index"] = round(health_index, 1)
    record["variety_name"] = variant

    with _connect() as conn:
        record_id = _next_id(conn, plot)

        # Automatically save image to the farm_captures/ folder
        file_path_rel = None
        try:
            FARM_CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
            ts_str = captured_at.replace(":", "").replace("-", "").replace("T", "_")
            filename = f"capture_{record_id}_{ts_str}.jpg"
            target_path = FARM_CAPTURES_DIR / filename
            raw_bgr = record.get("raw_bgr")
            if raw_bgr is not None:
                import cv2
                cv2.imwrite(str(target_path), raw_bgr, [cv2.IMWRITE_JPEG_QUALITY, 95])
                file_path_rel = f"farm_captures/{filename}"
            elif image_bytes:
                with open(target_path, "wb") as f:
                    f.write(image_bytes)
                file_path_rel = f"farm_captures/{filename}"

            # If annotated/segmented overlay is provided, also save it
            seg_bgr = record.get("seg_bgr")
            if seg_bgr is not None:
                import cv2
                seg_filename = f"capture_{record_id}_{ts_str}_seg.jpg"
                cv2.imwrite(str(FARM_CAPTURES_DIR / seg_filename), seg_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
        except Exception:
            file_path_rel = None

        record["saved_file_path"] = file_path_rel

        conn.execute(
            """
            INSERT INTO records
                (id, captured_at, plot, variant, gps, avg_height, avg_hue,
                 height_report, leaf_report, status, image,
                 lab_l, lab_a, lab_b, hue_method, segmentation_v_min, file_path,
                 variety_id, min_height, max_height, dgci, health_index)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                captured_at,
                plot,
                variant,
                gps,
                avg_height,
                avg_hue,
                height_report,
                leaf_report,
                status,
                image_bytes,
                record.get("lab_l"),
                record.get("lab_a"),
                record.get("lab_b"),
                record.get("hue_method", "median"),
                record.get("segmentation_v_min", 12),
                file_path_rel,
                variety_id,
                record.get("min_height") if height_report != HEIGHT_NOT_MEASURED else None,
                record.get("max_height") if height_report != HEIGHT_NOT_MEASURED else None,
                record.get("dgci"),
                record["health_index"],
            ),
        )
    return record_id


def fetch_records(month=None, plot=None, variant=None, status=None) -> list:
    """Return matching operational records, newest first."""
    query = "SELECT * FROM records WHERE 1=1"
    params = []

    if month and month != "All":
        query += " AND strftime('%Y-%m', captured_at) = ?"
        params.append(month)
    if plot and plot != "All":
        query += " AND plot = ?"
        params.append(plot)
    if variant and variant != "All":
        query += " AND variant = ?"
        params.append(variant)
    if status and status != "All":
        if status == "Needs Inspection":
            query += " AND status LIKE 'Needs Inspection%'"
        else:
            query += " AND status = ?"
            params.append(status)

    query += " ORDER BY captured_at DESC"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def distinct(column: str) -> list:
    if column not in _DISTINCT_ALLOWED:
        raise ValueError(f"Unsupported column for distinct(): {column}")
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {column} FROM records ORDER BY {column}"
        ).fetchall()
    return [row[0] for row in rows]


def distinct_months() -> list:
    """Distinct YYYY-MM values present in captured_at, newest first."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT strftime('%Y-%m', captured_at) AS m
            FROM records
            WHERE captured_at IS NOT NULL
            ORDER BY m DESC
            """
        ).fetchall()
    return [row[0] for row in rows if row[0]]


def insert_validation_reading(
    record_id: str,
    manual_height: float,
    manual_hue: float,
    notes: str = "",
) -> int:
    """Store one manual/reference measurement linked to a CV record."""
    try:
        manual_height = float(manual_height)
        manual_hue = float(manual_hue)
    except (TypeError, ValueError) as exc:
        raise ValueError("Manual height and hue must be numeric.") from exc

    if not math.isfinite(manual_height) or not math.isfinite(manual_hue):
        raise ValueError("Manual height and hue must be finite values.")
    if not (0.0 <= manual_hue <= 179.0):
        raise ValueError("Manual hue must be between 0 and 179.")
    if manual_height <= 0.0:
        raise ValueError("Manual height must be greater than 0 cm.")

    with _connect() as conn:
        cv_row = conn.execute(
            """
            SELECT r.avg_height, r.avg_hue, v.*
            FROM records AS r LEFT JOIN varieties AS v ON v.id = r.variety_id
            WHERE r.id = ?
            """,
            (record_id,),
        ).fetchone()
        if cv_row is None:
            raise ValueError(f"CV record {record_id} was not found.")

        # Score the reading against the variety the record was captured under.
        if cv_row["hue_lo"] is not None:
            colour = _row_colour(cv_row)
            height_rng = (cv_row["height_lo"], cv_row["height_hi"])
        else:
            colour, height_rng = _colour(), STANDARDS["height"]

        color_score, height_score, health_index = _health_index_scores(
            manual_height, manual_hue, colour, height_rng
        )
        height_error = abs(float(cv_row["avg_height"]) - manual_height)
        hue_error = abs(float(cv_row["avg_hue"]) - manual_hue)
        status = compute_test_status(manual_height, manual_hue, colour, height_rng)

        cursor = conn.execute(
            """
            INSERT INTO validation_readings
                (record_id, created_at, manual_height, manual_hue,
                 height_error, hue_error, color_score, height_score,
                 health_index, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                datetime.now().isoformat(timespec="seconds"),
                manual_height,
                manual_hue,
                height_error,
                hue_error,
                color_score,
                height_score,
                health_index,
                status,
                notes.strip(),
            ),
        )
        last_id = cursor.lastrowid
        return int(last_id) if last_id is not None else 0


def fetch_validation_pairs() -> list:
    """Return stored validation readings joined to their CV records."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                v.id AS validation_id,
                v.record_id,
                r.captured_at,
                r.plot,
                r.avg_height AS cv_height,
                r.height_report AS cv_height_report,
                r.avg_hue AS cv_hue,
                r.lab_l AS cv_lab_l,
                r.lab_a AS cv_lab_a,
                r.lab_b AS cv_lab_b,
                v.manual_height,
                v.manual_hue,
                v.height_error,
                v.hue_error,
                v.color_score,
                v.height_score,
                v.health_index,
                v.status,
                v.notes,
                v.created_at
            FROM validation_readings AS v
            JOIN records AS r ON r.id = v.record_id
            ORDER BY v.created_at DESC, v.id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def validation_metrics() -> dict:
    """Live MAE / RMSE of the CV readings against the manual reference readings.

    Height error only counts pairs whose CV height was actually measured from
    the image; a record holding the placeholder would make the error mean
    nothing. n_height says how many pairs that leaves.
    """
    rows = fetch_validation_pairs()
    n = len(rows)
    measured = [r for r in rows if r.get("cv_height_report") != HEIGHT_NOT_MEASURED]
    height_errors = [float(r["height_error"]) for r in measured]
    hue_errors = [float(r["hue_error"]) for r in rows]

    def mae(errs):
        return sum(abs(e) for e in errs) / len(errs) if errs else None

    def rmse(errs):
        return math.sqrt(sum(e * e for e in errs) / len(errs)) if errs else None

    return {
        "n": n,
        "n_height": len(measured),
        "height_mae": mae(height_errors),
        "height_rmse": rmse(height_errors),
        "hue_mae": mae(hue_errors),
        "hue_rmse": rmse(hue_errors),
    }


def log_auto_drive_cycle(entry: dict) -> dict:
    """
    Persist one 5-second Auto Train Drive cycle into BOTH:
      1. SQLite `auto_drive_cycles` GPS path table in `ricetrack.db`
      2. JSON file `auto_drive_path.json` (GPS Path + Telemetry log)
    """
    logged_at = entry.get("logged_at") or datetime.now().isoformat(timespec="seconds")
    cycle_num = int(entry.get("cycle_num", 1))
    mode = str(entry.get("mode", "train_pulse"))
    direction = str(entry.get("direction", "forward"))
    interval_s = int(entry.get("interval_s", STANDARDS.get("auto_drive_s", 5)))
    lat = float(entry.get("lat", 15.67170))
    lon = float(entry.get("lon", 120.89280))
    gps_str = str(entry.get("gps") or f"{lat:.5f}, {lon:.5f}")
    sats = int(entry.get("sats", 0))
    roll = float(entry.get("roll", 0.0))
    pitch = float(entry.get("pitch", 0.0))
    speed_mps = float(entry.get("speed_mps", 0.6))
    median_hue = entry.get("median_hue")
    median_hue_val = float(median_hue) if median_hue is not None else None
    status = str(entry.get("status") or "Auto Drive")
    record_id = entry.get("record_id")

    with _connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO auto_drive_cycles
                (cycle_num, logged_at, mode, direction, interval_s,
                 gps, lat, lon, sats, roll, pitch, speed_mps,
                 median_hue, status, record_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle_num,
                logged_at,
                mode,
                direction,
                interval_s,
                gps_str,
                lat,
                lon,
                sats,
                roll,
                pitch,
                speed_mps,
                median_hue_val,
                status,
                record_id,
            ),
        )
        row_id = int(cursor.lastrowid or 0)
        rows = conn.execute(
            "SELECT * FROM auto_drive_cycles ORDER BY id ASC LIMIT 500"
        ).fetchall()

    path_list = [dict(r) for r in rows]
    payload = {
        "updated_at": logged_at,
        "total_cycles": len(path_list),
        "latest_cycle": cycle_num,
        "latest_direction": direction,
        "latest_gps": gps_str,
        "gps_path": path_list,
    }
    try:
        AUTO_DRIVE_JSON_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass

    return {
        "id": row_id,
        "cycle_num": cycle_num,
        "logged_at": logged_at,
        "direction": direction,
        "gps": gps_str,
        "lat": lat,
        "lon": lon,
        "json_path": str(AUTO_DRIVE_JSON_PATH.name),
    }


def fetch_auto_drive_path(limit: int = 100) -> list:
    """Return logged Auto Train Drive GPS path waypoints ordered chronologically."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM auto_drive_cycles ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------------------
# Rice varieties (named healthy-range standards) and rover-wide settings
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row_bands(row) -> dict:
    """All four panel bands of a varieties row, filling any gap from defaults."""
    lo, hi = int(row["hue_lo"]), int(row["hue_hi"])
    fallback = default_lcc_panels(lo, hi)
    bands = {HEALTHY_PANEL: (lo, hi)}
    keys = row.keys()
    for n in (2, 3, 5):
        a, b = f"p{n}_lo", f"p{n}_hi"
        if a in keys and row[a] is not None and row[b] is not None:
            bands[n] = (int(row[a]), int(row[b]))
        else:
            bands[n] = fallback[n]
    return bands


def _variety_dict(row, record_count: int | None = None) -> dict:
    bands = _row_bands(row)
    d = {
        "id": row["id"],
        "name": row["name"],
        "hue": list(bands[HEALTHY_PANEL]),             # Panel 4, the healthy band
        "panels": {str(n): list(bands[n]) for n in PANEL_NUMS},
        "p5_healthy": _row_colour(row)["p5_healthy"],
        "color_weight": _row_colour(row)["color_weight"],
        "height": [float(row["height_lo"]), float(row["height_hi"])],
        "is_current": bool(row["is_current"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if record_count is not None:
        d["record_count"] = int(record_count)
    return d


def _clean_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("Give the variety a name.")
    if len(name) > VARIETY_NAME_MAX:
        raise ValueError(f"Keep the name to {VARIETY_NAME_MAX} characters or fewer.")
    return name


def _clean_bands(panels: dict) -> dict:
    """Validate the four LCC panel bands.

    Each band is whole-number hue within 0-179, low <= high, and the panels
    run in order without overlapping: 2 below 3 below 4 below 5. Gaps are
    allowed; a hue in a gap reads as "Out of range".
    """
    out = {}
    for n in PANEL_NUMS:
        raw = panels.get(n, panels.get(str(n)))
        try:
            lo, hi = (int(round(float(v))) for v in raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{PANEL_NAMES[n]} needs a low and a high hue.") from exc
        if lo < HUE_MIN or hi > HUE_MAX:
            raise ValueError(f"{PANEL_NAMES[n]} must stay within hue {HUE_MIN} to {HUE_MAX}.")
        if lo > hi:
            raise ValueError(f"{PANEL_NAMES[n]}: the low hue is above the high hue.")
        out[n] = (lo, hi)
    for below, above in zip(PANEL_NUMS, PANEL_NUMS[1:]):
        if out[above][0] <= out[below][1]:
            raise ValueError(
                f"{PANEL_NAMES[above]} must start above {PANEL_NAMES[below]} "
                f"(which ends at {out[below][1]})."
            )
    return out


def _clean_weight(weight) -> int:
    try:
        w = int(round(float(weight)))
    except (TypeError, ValueError) as exc:
        raise ValueError("Leaf color weight must be a number.") from exc
    if not COLOR_WEIGHT_MIN <= w <= COLOR_WEIGHT_MAX:
        raise ValueError(f"Leaf color weight must be between {COLOR_WEIGHT_MIN} and "
                         f"{COLOR_WEIGHT_MAX}%, so both color and height count.")
    return w


def _clean_height(height_lo, height_hi):
    try:
        height_lo, height_hi = float(height_lo), float(height_hi)
    except (TypeError, ValueError) as exc:
        raise ValueError("Height range must be numbers.") from exc
    if not (math.isfinite(height_lo) and math.isfinite(height_hi)):
        raise ValueError("Height range must be finite numbers.")
    if height_lo > height_hi:
        raise ValueError("The lowest healthy height is above the highest.")
    if height_lo < HEIGHT_MIN or height_hi > HEIGHT_MAX:
        raise ValueError(f"Height range must stay within {HEIGHT_MIN} to {HEIGHT_MAX} cm.")
    return round(height_lo, 1), round(height_hi, 1)


def _panel_args(bands: dict) -> tuple:
    """Column values in the order hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, p5_lo, p5_hi."""
    return (bands[4][0], bands[4][1], bands[2][0], bands[2][1],
            bands[3][0], bands[3][1], bands[5][0], bands[5][1])


def list_varieties() -> list:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT v.*, (SELECT COUNT(*) FROM records r WHERE r.variety_id = v.id) AS n
            FROM varieties AS v ORDER BY v.name COLLATE NOCASE
            """
        ).fetchall()
    return [_variety_dict(r, r["n"]) for r in rows]


def get_variety(variety_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT v.*, (SELECT COUNT(*) FROM records r WHERE r.variety_id = v.id) AS n
            FROM varieties AS v WHERE v.id = ?
            """,
            (int(variety_id),),
        ).fetchone()
    return _variety_dict(row, row["n"]) if row else None


def get_current_variety() -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM varieties WHERE is_current = 1 ORDER BY id LIMIT 1"
        ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"], "name": row["name"],
        "hue_lo": int(row["hue_lo"]), "hue_hi": int(row["hue_hi"]),
        "height_lo": float(row["height_lo"]), "height_hi": float(row["height_hi"]),
        "bands": _row_bands(row),
        "p5_healthy": _row_colour(row)["p5_healthy"],
        "color_weight": _row_colour(row)["color_weight"],
    }


def create_variety(name, panels: dict, height_lo, height_hi, p5_healthy: bool = True,
                   color_weight=DEFAULT_COLOR_WEIGHT) -> dict:
    """Add a variety. `panels` maps 2, 3, 4, 5 to (low, high) hue."""
    name = _clean_name(name)
    color_weight = _clean_weight(color_weight)
    bands = _clean_bands(panels)
    height_lo, height_hi = _clean_height(height_lo, height_hi)
    now = _now()
    try:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO varieties (name, hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, "
                "p5_lo, p5_hi, height_lo, height_hi, p5_healthy, color_weight, is_current, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (name, *_panel_args(bands), height_lo, height_hi, int(bool(p5_healthy)),
                 color_weight, now, now),
            )
            new_id = int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f'A variety named "{name}" already exists.') from exc
    return get_variety(new_id)


def update_variety(variety_id: int, name, panels: dict | None = None,
                   height_lo=None, height_hi=None, p5_healthy: bool | None = None,
                   color_weight=None) -> dict:
    """Rename a variety and/or save its panel bands and height range, then
    re-judge that variety's records. Anything left as None keeps its value."""
    existing = get_variety(variety_id)
    if existing is None:
        raise ValueError("That variety no longer exists.")
    name = _clean_name(name)
    bands = _clean_bands(panels if panels is not None else existing["panels"])
    color_weight = _clean_weight(existing["color_weight"] if color_weight is None else color_weight)
    height_lo, height_hi = _clean_height(
        existing["height"][0] if height_lo is None else height_lo,
        existing["height"][1] if height_hi is None else height_hi,
    )
    try:
        with _connect() as conn:
            conn.execute(
                "UPDATE varieties SET name = ?, hue_lo = ?, hue_hi = ?, p2_lo = ?, p2_hi = ?, "
                "p3_lo = ?, p3_hi = ?, p5_lo = ?, p5_hi = ?, height_lo = ?, height_hi = ?, "
                "p5_healthy = ?, color_weight = ?, updated_at = ? WHERE id = ?",
                (name, *_panel_args(bands), height_lo, height_hi,
                 int(existing["p5_healthy"] if p5_healthy is None else bool(p5_healthy)),
                 color_weight, _now(), int(variety_id)),
            )
            if name != existing["name"]:
                # Records keep the id; refresh the display name they carry.
                conn.execute("UPDATE records SET variant = ? WHERE variety_id = ?",
                             (name, int(variety_id)))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f'A variety named "{name}" already exists.') from exc

    recompute_variety_statuses(int(variety_id))
    if existing["is_current"]:
        load_standards()
    return get_variety(variety_id)


def set_current_variety(variety_id: int) -> dict:
    if get_variety(variety_id) is None:
        raise ValueError("That variety no longer exists.")
    with _connect() as conn:
        conn.execute("UPDATE varieties SET is_current = 0 WHERE is_current = 1")
        conn.execute("UPDATE varieties SET is_current = 1 WHERE id = ?", (int(variety_id),))
    load_standards()
    return get_variety(variety_id)


def delete_variety(variety_id: int) -> None:
    v = get_variety(variety_id)
    if v is None:
        return
    if v["is_current"]:
        raise ValueError("Set another variety as the current standard before deleting this one.")
    if v.get("record_count"):
        n = v["record_count"]
        raise ValueError(
            f"{v['name']} has {n} record{'s' if n != 1 else ''} judged against it, "
            "so it is kept. Rename it instead if the name is wrong."
        )
    with _connect() as conn:
        conn.execute("DELETE FROM varieties WHERE id = ?", (int(variety_id),))


def get_rover_settings() -> dict:
    return {key: STANDARDS.get(key, spec[1]) for key, spec in ROVER_SETTINGS.items()}


def save_rover_settings(values: dict) -> dict:
    """Validate and persist rover-wide settings, and apply them to STANDARDS."""
    clean = {}
    for key, (kind, _default, lo, hi) in ROVER_SETTINGS.items():
        if key not in values or values[key] is None:
            continue
        try:
            val = kind(values[key]) if kind is float else int(round(float(values[key])))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be a number.") from exc
        if not (lo <= val <= hi) or (kind is float and not math.isfinite(val)):
            raise ValueError(f"{key} must be between {lo:g} and {hi:g}.")
        clean[key] = round(val, 2) if kind is float else val
    with _connect() as conn:
        for key, val in clean.items():
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"rover.{key}", json.dumps(val)),
            )
    STANDARDS.update(clean)
    return get_rover_settings()


def load_standards() -> None:
    """Make STANDARDS reflect the stored current variety and rover settings.

    Everything that judges a capture (vision.classify_hue, insert_record,
    compute_test_status) reads STANDARDS, so this is what "set as the current
    standard" ultimately does.
    """
    current = get_current_variety()
    if current is not None:
        STANDARDS["variety"] = current["name"]
        STANDARDS["hue"] = (current["hue_lo"], current["hue_hi"])
        STANDARDS["height"] = (current["height_lo"], current["height_hi"])
        STANDARDS["lcc_panels"] = dict(current["bands"])
        STANDARDS["p5_healthy"] = current["p5_healthy"]
        STANDARDS["color_weight"] = current["color_weight"]

    with _connect() as conn:
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key LIKE 'rover.%'"
        ).fetchall()
    stored = {r["key"][len("rover."):]: r["value"] for r in rows}
    for key, (kind, default, lo, hi) in ROVER_SETTINGS.items():
        if key in stored:
            try:
                val = kind(json.loads(stored[key]))
                if lo <= val <= hi:
                    STANDARDS[key] = val
                    continue
            except (TypeError, ValueError):
                pass
        STANDARDS.setdefault(key, default)


def _seed_and_migrate() -> bool:
    """First-run setup, safe to repeat on every start.

    Returns True when existing records were changed and need re-judging.
    """
    now = _now()
    changed = False
    with _connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM varieties").fetchone()[0]
        if n == 0:
            from common import lcc_bands
            h_lo, h_hi = STANDARDS["height"]
            conn.execute(
                "INSERT INTO varieties (name, hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, "
                "p5_lo, p5_hi, height_lo, height_hi, is_current, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (STANDARDS["variety"], *_panel_args(lcc_bands()),
                 float(h_lo), float(h_hi), now, now),
            )

        # Varieties saved before panels 2, 3 and 5 were per-variety only have a
        # healthy band. Lay the other three around it, once.
        for row in conn.execute(
                "SELECT id, hue_lo, hue_hi FROM varieties WHERE p2_lo IS NULL").fetchall():
            b = default_lcc_panels(row["hue_lo"], row["hue_hi"])
            conn.execute(
                "UPDATE varieties SET p2_lo = ?, p2_hi = ?, p3_lo = ?, p3_hi = ?, "
                "p5_lo = ?, p5_hi = ? WHERE id = ?",
                (b[2][0], b[2][1], b[3][0], b[3][1], b[5][0], b[5][1], row["id"]),
            )
        # Exactly one current standard.
        if conn.execute("SELECT COUNT(*) FROM varieties WHERE is_current = 1").fetchone()[0] == 0:
            conn.execute(
                "UPDATE varieties SET is_current = 1 WHERE id = (SELECT MIN(id) FROM varieties)")

        current = conn.execute(
            "SELECT id, name FROM varieties WHERE is_current = 1 ORDER BY id LIMIT 1").fetchone()

        # Records from before varieties existed belong to the original standard.
        # Their variant was the hard-coded default, so give them its full name.
        conn.execute(
            "UPDATE records SET variant = ? WHERE variety_id IS NULL AND variant = ?",
            (current["name"], DEFAULT_VARIANT),
        )
        cur = conn.execute("UPDATE records SET variety_id = ? WHERE variety_id IS NULL",
                           (current["id"],))
        changed = changed or cur.rowcount > 0

        # Older builds stored the 100 cm placeholder as a "healthy" measured
        # height. Nothing ever measured it, so mark those rows honestly, once.
        done = conn.execute(
            "SELECT 1 FROM app_settings WHERE key = 'migration.height_placeholder'").fetchone()
        if not done:
            cur = conn.execute(
                "UPDATE records SET height_report = ? WHERE avg_height = ? AND height_report = ?",
                (HEIGHT_NOT_MEASURED, DEFAULT_AVG_HEIGHT, DEFAULT_HEIGHT_REPORT),
            )
            changed = changed or cur.rowcount > 0
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.height_placeholder', ?)",
                (json.dumps(now),),
            )

        # Panel 5 now counts as healthy by default and the Health Index scores
        # changed, so every verdict and validation score is refreshed once.
        if not conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'migration.hi_verdict_v3'").fetchone():
            changed = changed or conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] > 0
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.hi_verdict_v3', ?)",
                (json.dumps(now),),
            )

        # Persist the rover settings the first time so later edits have a row.
        for key, (kind, default, _lo, _hi) in ROVER_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                (f"rover.{key}", json.dumps(STANDARDS.get(key, default))),
            )
    return changed


init_db()
_migrated = _seed_and_migrate()
load_standards()
if _migrated:
    # Pre-existing records now follow the rules above (height only judged
    # when measured), so bring their verdicts up to date once.
    recompute_all_statuses()

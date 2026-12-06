# coding=utf-8
"""Circuit-outline generation for OctoPrint-F1Sisyphus.

Builds a one-time, cacheable G-code outline of a track from OpenF1 data: pick
one clean representative lap for a circuit's most recent past race, fetch
that lap's car-location points, and convert them to G1 moves through the same
table-mapping transform used for live tracking.

pick_reference_lap / filter_points_to_lap / points_to_gcode / circuit_cache_path
are pure (data in, data out) and unit-tested directly. build_circuit_gcode is
the I/O-coupled orchestration shell -- it takes a live OpenF1Client and is
exercised only via the replay verification plan, the same boundary
octoprint_sandtable draws around _power_off_sequence.
"""

import datetime
import re
import unicodedata

try:
    from . import lettering
    from .openf1 import OpenF1Error
except ImportError:
    # Tests import these pure modules standalone (sys.path trick, no parent
    # package), the same boundary octoprint_sandtable draws around cycle.py/plug.py.
    import lettering
    from openf1 import OpenF1Error


class CircuitError(Exception):
    """Raised when a circuit outline cannot be built (missing race/lap/location
    data); the caller decides whether to abort or soft-skip."""


def pick_reference_lap(laps):
    """laps: list of dicts with date_start/lap_duration/is_pit_out_lap.

    Filters to clean laps (is_pit_out_lap is False and lap_duration is
    truthy) and returns the one with the MINIMUM lap_duration -- the fastest
    clean lap, a single deterministic pick. Raises ValueError if none qualify.
    """
    clean = [lap for lap in laps if not lap.get("is_pit_out_lap") and lap.get("lap_duration")]
    if not clean:
        raise ValueError("No clean lap (non pit-out, with a recorded duration) found")
    return min(clean, key=lambda lap: lap["lap_duration"])


def filter_points_to_lap(points, lap_date_start, lap_duration_seconds):
    """points: list of dicts with ISO8601 'date' strings. Keeps points whose
    date falls within [lap_date_start, lap_date_start + lap_duration_seconds],
    sorted by date. Pure datetime parsing, no I/O."""
    start = _parse_iso(lap_date_start)
    end = start + datetime.timedelta(seconds=lap_duration_seconds)
    in_window = [p for p in points if p.get("date") and start <= _parse_iso(p["date"]) <= end]
    in_window.sort(key=lambda p: p["date"])
    return in_window


def compute_bounds(points):
    """points: list of dicts with 'x'/'y'. Returns (min_x, max_x, min_y, max_y)
    in OpenF1 track units, or None if no point carries both x and y. Pure --
    this is how a transform's bounds get calibrated, whether for a circuit
    outline (bounds from the reference lap's own points) or for live tracking
    (bounds from a calibration sample, see __init__.py's _calibrate_bounds)."""
    xs = [p["x"] for p in points if "x" in p]
    ys = [p["y"] for p in points if "y" in p]
    if not xs or not ys:
        return None
    return (min(xs), max(xs), min(ys), max(ys))


def make_transform(bounds, table_min_x, table_max_x, table_min_y, table_max_y, margin, flip_x, flip_y):
    """Builds a (x, y) -> (tx, ty) | None closure: uniform scale-to-fit (track
    aspect ratio preserved) + center + margin + optional flip. Pure -- ported
    out of __init__.py's _transform so the same math can calibrate a fresh
    bounds per circuit outline instead of reusing live-tracking's self._bounds
    (which isn't set yet while the outline is being drawn)."""
    if not bounds:
        return lambda x, y: None

    min_x, max_x, min_y, max_y = bounds
    span_x = max_x - min_x
    span_y = max_y - min_y
    if span_x <= 0 or span_y <= 0:
        return lambda x, y: None

    avail_w = (table_max_x - table_min_x) - 2 * margin
    avail_h = (table_max_y - table_min_y) - 2 * margin
    if avail_w <= 0 or avail_h <= 0:
        return lambda x, y: None

    # Uniform scale so the track's aspect ratio (its real shape) is preserved.
    scale = min(avail_w / span_x, avail_h / span_y)
    offset_x = (avail_w - span_x * scale) / 2
    offset_y = (avail_h - span_y * scale) / 2

    def _transform(x, y):
        nx = (x - min_x) * scale
        ny = (y - min_y) * scale
        if flip_x:
            nx = span_x * scale - nx
        if flip_y:
            ny = span_y * scale - ny
        tx = table_min_x + margin + offset_x + nx
        ty = table_min_y + margin + offset_y + ny
        return (tx, ty)

    return _transform


def points_to_gcode(points, transform_fn, feedrate, closed_loop=True):
    """Maps each point's (x, y) through transform_fn (same uniform
    scale/center/margin/flip semantics as __init__.py's _transform) into
    'G1 X.. Y.. F<feedrate>' lines. Closes the loop by repeating the first
    transformed point at the end, if requested. Returns the full gcode text."""
    lines = []
    first = None
    for p in points:
        if "x" not in p or "y" not in p:
            continue
        txy = transform_fn(p["x"], p["y"])
        if txy is None:
            continue
        tx, ty = txy
        if first is None:
            first = (tx, ty)
        lines.append("G1 X{:.2f} Y{:.2f} F{}".format(tx, ty, feedrate))

    if closed_loop and first is not None:
        lines.append("G1 X{:.2f} Y{:.2f} F{}".format(first[0], first[1], feedrate))

    return "\n".join(lines) + ("\n" if lines else "")


BOUNDS_TAG = "; f1sisyphus bounds="


def bounds_header(bounds):
    """G-code comment line recording the track-unit bounds an outline was
    drawn with, so live tracking can reuse the exact same mapping and the
    traced car lands on the drawn track. OctoPrint strips ';' comments before
    sending, so GRBL never sees it."""
    return "{}{}\n".format(BOUNDS_TAG, ",".join(repr(float(v)) for v in bounds))


def parse_bounds_header(text):
    """(min_x, max_x, min_y, max_y) from the first lines of an outline written
    with bounds_header(), or None (older cached outlines have no header)."""
    for line in text.splitlines()[:5]:
        if line.startswith(BOUNDS_TAG):
            try:
                vals = tuple(float(v) for v in line[len(BOUNDS_TAG):].split(","))
            except ValueError:
                return None
            if len(vals) == 4 and vals[1] > vals[0] and vals[3] > vals[2]:
                return vals
            return None
    return None


_OUTLINE_MOVE = re.compile(r"^G1 X-?\d+\.\d\d Y-?\d+\.\d\d F\d+$")


def is_plugin_outline(text):
    """True when the first lines of a file are this plugin's own outline
    output (the bounds header, or before 0.2.0 plain 'G1 Xa.bc Yd.ef F3000'
    moves), so it can be rebuilt from OpenF1 at will. Anything else in the
    circuits folder (a drawing made with another tool) is the user's own and
    must be kept as it is."""
    lines = [line for line in text.splitlines()[:5] if line.strip()]
    if not lines:
        return False
    if lines[0].startswith(BOUNDS_TAG):
        return True
    return all(_OUTLINE_MOVE.match(line) for line in lines)


def clamp_to_table(tx, ty, table_min_x, table_max_x, table_min_y, table_max_y):
    """Last line of defence: a live point outside the calibrated bounds (pit
    lane, a different racing line, a bad calibration) must never become a
    move outside the table's travel."""
    return (min(max(tx, table_min_x), table_max_x), min(max(ty, table_min_y), table_max_y))


def _slug(text):
    """'Montréal' -> 'montreal', 'Yas Marina Circuit' -> 'yas-marina-circuit'."""
    if not text:
        return ""
    ascii_text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")


def circuit_file_stem(circuit_key, circuit_name=None, location=None):
    """File name (no extension) for a circuit outline: OpenF1's circuit_short_name
    and location, e.g. 'yas-marina-circuit_yas-marina', 'singapore_marina-bay';
    a location that says the same as the name is left out ('monza'). Without
    names (e.g. a circuit_key_override) it falls back to the key ('70')."""
    parts = []
    for text in (circuit_name, location):
        s = _slug(text)
        if s and s not in parts:
            parts.append(s)
    return "_".join(parts) if parts else str(circuit_key)


def circuit_cache_path(circuits_folder, circuit_key, circuit_name=None, location=None):
    """Pure path-naming helper: '{circuits_folder}/{circuit_file_stem}.gcode'.
    Called with the key only it gives the pre-0.2.1 name '{circuits_folder}/{key}.gcode'."""
    return "{}/{}.gcode".format(circuits_folder, circuit_file_stem(circuit_key, circuit_name, location))


LABEL_TAG = "; f1sisyphus label="


def label_gcode(label, outline_points, table_bounds, margin, feedrate):
    """G-code that writes `label` (e.g. 'ABU DHABI GP') beside the outline and
    then brings the ball onto the outline's start, so the outline G-code can
    follow unchanged (see lettering.label_route). Starts with a LABEL_TAG
    comment. Returns (gcode, note): gcode is "" when the label doesn't fit,
    note says where it went or why it was left out."""
    table_min_x, table_max_x, table_min_y, table_max_y = table_bounds
    area = (table_min_x + margin, table_max_x - margin, table_min_y + margin, table_max_y - margin)
    # The ball starts from home (bottom-left: min x, min y) after the boot homing.
    route, info = lettering.label_route(label, outline_points, area, start_near=(table_min_x, table_min_y))
    if route is None:
        return "", "label {!r} left out: {}".format(label, info)
    note = "label {!r}: {} strip, letters {:.0f} mm".format(label, info["strip"], info["letter_height"])
    lines = ["{}{}".format(LABEL_TAG, label)]
    for x, y in route:
        line = "G1 X{:.2f} Y{:.2f} F{}".format(x, y, feedrate)
        if line != lines[-1]:
            lines.append(line)
    return "\n".join(lines) + "\n", note


def edge_return_moves(from_xy, table_bounds, feedrate):
    """G-code moves that bring the ball from `from_xy` (where an eraser left
    it) home to the bottom-left corner (min x, min y), where circuit files
    start, along the table's edges: straight onto the nearest edge, then
    round the border the short way. The new grooves stay at the edge instead
    of crossing the freshly wiped sand. Empty when the ball is already home."""
    min_x, max_x, min_y, max_y = (float(v) for v in table_bounds)
    x = min(max(float(from_xy[0]), min_x), max_x)
    y = min(max(float(from_xy[1]), min_y), max_y)
    gaps = [("left", x - min_x), ("bottom", y - min_y), ("right", max_x - x), ("top", max_y - y)]
    edge = min(gaps, key=lambda g: g[1])[0]  # ties go to the edge listed first
    route = {
        "left": [(min_x, y)],
        "bottom": [(x, min_y)],
        "right": [(max_x, y), (max_x, min_y)],
        "top": [(x, max_y), (min_x, max_y)],
    }[edge] + [(min_x, min_y)]
    lines, here = [], (float(from_xy[0]), float(from_xy[1]))
    for px, py in route:
        if abs(px - here[0]) < 0.01 and abs(py - here[1]) < 0.01:
            continue
        lines.append("G1 X{:.2f} Y{:.2f} F{}".format(px, py, feedrate))
        here = (px, py)
    return lines


def build_circuit_gcode(openf1_client, circuit_key, driver_number, now_utc, table_bounds, margin, flip_x, flip_y,
                        feedrate, label=None, report=None):
    """Orchestrates: get_latest_past_race_at_circuit (else the latest
    qualifying there) -> get_laps ->
    pick_reference_lap -> get_location -> filter_points_to_lap ->
    compute_bounds -> make_transform -> points_to_gcode. Raises CircuitError
    with a clear message at any missing-data step.

    table_bounds = (table_min_x, table_max_x, table_min_y, table_max_y).
    Bounds for the transform are calibrated from the reference lap's own
    points (not the live-tracking self._bounds, which isn't calibrated yet
    while the outline is being drawn -- see __init__.py's _get_or_build_circuit_path).

    label: text written beside the outline before it is drawn (the Grand
    Prix name); the bounds header stays the first line and the outline's
    own moves are the same as without a label. report: optional callable
    given a one-line note about the label."""
    try:
        past_race = openf1_client.get_latest_past_race_at_circuit(circuit_key, now_utc)
        if past_race is None:
            # A circuit back on the calendar after years (2027: Portimao and
            # Istanbul, last raced 2020-21; OpenF1 starts in 2023): its
            # qualifying the day before gives the same outline and bounds.
            past_race = openf1_client.get_latest_past_session_at_circuit(circuit_key, now_utc, "Qualifying")
        if past_race is None:
            raise CircuitError("No past race or qualifying found at circuit_key={!r} yet".format(circuit_key))

        session_key = past_race["session_key"]
        laps = openf1_client.get_laps(session_key, driver_number) or []
        try:
            lap = pick_reference_lap(laps)
        except ValueError as exc:
            raise CircuitError(str(exc))

        points = openf1_client.get_location(session_key, driver_number) or []
        in_lap = filter_points_to_lap(points, lap["date_start"], lap["lap_duration"])
        if not in_lap:
            raise CircuitError(
                "No location points found within the reference lap window for session_key={!r}".format(session_key)
            )

        bounds = compute_bounds(in_lap)
        if bounds is None:
            raise CircuitError("Reference lap points have no x/y data for session_key={!r}".format(session_key))

        table_min_x, table_max_x, table_min_y, table_max_y = table_bounds
        transform_fn = make_transform(bounds, table_min_x, table_max_x, table_min_y, table_max_y, margin, flip_x, flip_y)
        outline = points_to_gcode(in_lap, transform_fn, feedrate)
        lead_in = ""
        if label:
            outline_points = [transform_fn(p["x"], p["y"]) for p in in_lap if "x" in p and "y" in p]
            outline_points = [xy for xy in outline_points if xy is not None]
            lead_in, note = label_gcode(label, outline_points, table_bounds, margin, feedrate)
            if report:
                report(note)
        return bounds_header(bounds) + lead_in + outline
    except OpenF1Error as exc:
        raise CircuitError(str(exc))


def _parse_iso(date_str):
    return datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))

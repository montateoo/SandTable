# coding=utf-8
"""Blackout-safe homing for the SandTable -- pure logic, no OctoPrint imports.

THE PROBLEM
    Blackouts cut power without warning. GRBL forgets where the carriage is,
    and homing straight away from a spot right next to the frame can slam the
    carriage into it.

THE IDEA (the user's design)
    Split the work area into sectors (2x2 quadrants by default). Every time the
    carriage changes sector, persist the sector to non-volatile storage. At the
    next power-on (blackout or clean shutdown alike) first move AWAY from the
    nearest edges -- towards the centre -- and only then run the homing cycle.
    Writing only on a sector change keeps writes rare.

WHAT THIS MODULE ADDS ON TOP
    The position OctoPrint has *sent* is ahead of where the carriage physically
    is: GRBL acknowledges a line as soon as it is queued, and keeps ~16 moves
    in its planner. A single queued line can also cross the whole table (eraser
    sweeps). Persisting the sector of the last *sent* target could therefore
    point the escape move straight at the edge the carriage is actually next
    to. So the tracker does not remember one point: it remembers the bounding
    box of every motion that may still be in flight (the last `window_moves`
    motion lines), and the persisted "sector" is that box rounded OUT to whole
    sectors. When the box covers a single quadrant the behaviour is exactly
    the original idea; when it spans both halves of an axis, the escape on that
    axis is 0 -- we never move towards an edge the carriage might be next to.

HOMING PINS THE PRECISE BOX
    Rounding out to sectors loses the one case that matters most: after the
    escape the carriage sits in the middle of the table, so homing's box
    (escape point .. home) spans both halves of each axis and the sector is
    "unknown". If that homing is cut short (power, an OctoPrint restart: seen
    on the real table 2026-12-05) the next boot would home WITHOUT escaping --
    and homing from the wrong spot misses the X switch and grinds the carriage
    along an edge. So when homing starts, the precise box is persisted too
    ("pinned"); it stays valid while the carriage cannot leave it, and on an
    axis whose sector says "anywhere" the escape is computed from it instead
    (escape_vector_for). Ordinary drawing still writes sectors only.

All coordinates are G-code (work) coordinates in mm -- the same frame the
drawings use -- so the escape is a relative move in that frame and does not
depend on how the machine is wired or where its home switches are.
"""

from __future__ import absolute_import, division

import json
import math
import os
import re
import threading
import time
from collections import deque, namedtuple

STATE_VERSION = 1
DEFAULT_WINDOW_MOVES = 32  # GRBL on an Uno queues ~16 planner blocks + 1 serial line; 2x margin
DEFAULT_GRID = 2  # 2x2 = the four quadrants of the original design

# Upper bound on how long GRBL can still be busy with what it has been sent.
# Over-estimating only delays the "carriage has settled" collapse (less
# precision for a minute); under-estimating would be unsafe -- so be generous.
_V_FLOOR_MM_S = 5.0  # assume nothing moves slower than this...
_PER_MOVE_OVERHEAD_S = 3.0  # ...plus a full accelerate/decelerate per move
_IDLE_MARGIN_S = 10.0
_UNKNOWN_LEN_MM = 600.0  # length to assume for a move whose extent is unknown
_HOMING_DURATION_S = 120.0
_TINY_MOVE_MM = 0.05  # GRBL may drop sub-step moves, so they must not take a window slot

# Realistic (not worst-case) estimate of the motion GRBL still has queued,
# used to tell "still drawing" from "frozen" after the last line of a file.
PLANNER_BLOCKS = 16  # GRBL on an Uno: 15 usable planner blocks, +1 being parsed
_RAPID_MM_S = 50.0  # G0: well under $110/$111 (10000 mm/min), so an overestimate
_PER_BLOCK_ACCEL_S = 1.0  # stop/start at each corner ($120/$121 = 50 mm/s^2)

Bounds = namedtuple("Bounds", "min_x max_x min_y max_y")

# x, y: the box in mm, already rounded out to sector edges.
# cells: (i0, i1, j0, j1) inclusive sector indices along X and Y.
Region = namedtuple("Region", "x y cells grid")

_WORD_RE = re.compile(r"([A-Z])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))")
_PAREN_RE = re.compile(r"\([^)]*\)")
_AXIS_WORD_RE = re.compile(r"[XYZ]\s*[-+]?[\d.]")


# --------------------------------------------------------------- intervals
# An interval is a (lo, hi) tuple in mm, or None meaning "unknown -- could be
# anywhere on that axis".

def _union(a, b):
    if a is None or b is None:
        return None
    return (min(a[0], b[0]), max(a[1], b[1]))


def _shift(a, d):
    if a is None:
        return None
    return (a[0] + d, a[1] + d)


def _expand(a, r):
    if a is None:
        return None
    return (a[0] - r, a[1] + r)


def _point(v):
    return (float(v), float(v))


def _width(a):
    return 0.0 if a is None else a[1] - a[0]


# ------------------------------------------------------------------ sectors
def _quantize_axis(iv, lo, hi, n):
    """Round an interval OUT to whole sectors. Unknown -> the whole axis."""
    size = (hi - lo) / float(n)
    if iv is None:
        return (lo, hi), (0, n - 1)
    a = min(max(iv[0], lo), hi)
    b = min(max(iv[1], lo), hi)
    i0 = min(max(int(math.floor((a - lo) / size)), 0), n - 1)
    i1 = min(max(int(math.ceil((b - lo) / size)) - 1, 0), n - 1)
    i1 = max(i0, i1)  # a point exactly on a sector line belongs to either side
    return (lo + i0 * size, lo + (i1 + 1) * size), (i0, i1)


def region_of(box, bounds, grid=DEFAULT_GRID):
    """The sectors the carriage may be in, given its possible-position box."""
    grid = max(1, int(grid))
    ix, iy = box
    x, (i0, i1) = _quantize_axis(ix, bounds.min_x, bounds.max_x, grid)
    y, (j0, j1) = _quantize_axis(iy, bounds.min_y, bounds.max_y, grid)
    return Region(x=x, y=y, cells=(i0, i1, j0, j1), grid=grid)


def region_key(region, bounds):
    """Changes exactly when what we would persist changes."""
    return (region.cells, region.grid, tuple(bounds))


def is_unknown(region):
    i0, i1, j0, j1 = region.cells
    n = region.grid
    return n > 1 and i0 == 0 and i1 == n - 1 and j0 == 0 and j1 == n - 1


def _axis_escape(iv, lo, hi):
    """Move that best centres `iv` while keeping all of it inside [lo, hi].

    For a carriage known to be in the low half of a 2-sector axis this is
    +quarter-width: wherever it is in that half it ends up in the middle half,
    at least a quarter of the table away from both edges. If `iv` spans the
    whole axis the only safe move is 0.
    """
    mid = (iv[0] + iv[1]) / 2.0
    move = (lo + hi) / 2.0 - mid
    move = max(lo - iv[0], min(hi - iv[1], move))
    return move if abs(move) >= 0.5 else 0.0


def escape_vector(region, bounds):
    dx = _axis_escape(region.x, bounds.min_x, bounds.max_x)
    dy = _axis_escape(region.y, bounds.min_y, bounds.max_y)
    return dx, dy


def _clip(iv, lo, hi):
    return (min(max(iv[0], lo), hi), min(max(iv[1], lo), hi))


def escape_vector_for(box, region, bounds):
    """escape_vector(region), except that on an axis where the sectors allow
    no move (the box spans both halves) the precise box is used: it is a
    superset of where the carriage can be too, so centring it is just as safe.
    After an interrupted homing this turns "escape 0, home from anywhere" into
    a move towards the middle."""
    dx, dy = escape_vector(region, bounds)
    ix, iy = box if box is not None else (None, None)
    if not dx and ix is not None:
        dx = _axis_escape(_clip(ix, bounds.min_x, bounds.max_x), bounds.min_x, bounds.max_x)
    if not dy and iy is not None:
        dy = _axis_escape(_clip(iy, bounds.min_y, bounds.max_y), bounds.min_y, bounds.max_y)
    return dx, dy


def known_box(box):
    """`box` as plain floats if both axes are known, else None."""
    if box is None or box[0] is None or box[1] is None:
        return None
    (x0, x1), (y0, y1) = box
    return ((float(x0), float(x1)), (float(y0), float(y1)))


def box_within(inner, outer):
    """True if every position `inner` allows is inside `outer` (both (ix, iy);
    an unknown axis of `inner` is never inside a known one)."""
    for a, b in zip(inner, outer):
        if b is None:
            continue
        if a is None or a[0] < b[0] - 1e-6 or a[1] > b[1] + 1e-6:
            return False
    return True


def describe_box(box):
    ix, iy = box
    axis = lambda name, iv: "{} {:.0f}-{:.0f} mm".format(name, iv[0], iv[1]) if iv else name + " anywhere"
    return "{}, {}".format(axis("X", ix), axis("Y", iy))


def escape_gcode(dx, dy, feedrate):
    """Relative move towards the centre, then a dwell. GRBL only answers the
    G4 once every queued move has finished, so its 'ok' means 'arrived'."""
    words = []
    if dx:
        words.append("X{:.2f}".format(dx))
    if dy:
        words.append("Y{:.2f}".format(dy))
    if not words:
        return []
    return [
        "G91",
        "G1 {} F{}".format(" ".join(words), int(round(feedrate))),
        "G90",
        "G4 P0.5",
    ]


def describe_region(region):
    if is_unknown(region):
        return "unknown (anywhere on the table)"
    text = "X {:.0f}-{:.0f} mm, Y {:.0f}-{:.0f} mm".format(
        region.x[0], region.x[1], region.y[0], region.y[1]
    )
    if region.grid == 2:
        i0, i1, j0, j1 = region.cells
        xs = "?" if i0 != i1 else ("low" if i0 == 0 else "high")
        ys = "?" if j0 != j1 else ("low" if j0 == 0 else "high")
        text += " (quadrant X {} / Y {})".format(xs, ys)
    return text


def is_motion_command(cmd):
    """True for anything that could move the carriage (used to hold other
    plugins/scripts back while the boot-safety sequence owns the machine)."""
    raw = (cmd or "").strip().upper()
    if not raw:
        return False
    if raw.startswith("$J=") or raw.startswith("$H"):
        return True
    if raw.startswith("$"):
        return False
    raw = _PAREN_RE.sub("", raw.split(";", 1)[0])
    if _AXIS_WORD_RE.search(raw):
        return True
    return bool(re.search(r"G\s*0*(28|30|38)(?!\.1)", raw))


_SETTING_WRITE_RE = re.compile(r"^\$(\d+)\s*=")
_DWELL_RE = re.compile(r"G\s*0*4(?![\d.])")
GUARDED_SETTINGS = (20, 21, 22)  # soft limits, hard limits, homing


def is_guarded_command(cmd):
    """What the guard holds back from everyone else while the boot-safety
    sequence owns the machine: anything that moves, plus dwells and writes to
    the limit/homing settings. The Event Manager's homing on connect
    (G04P20. / $21=1 / $H / $21=0) would otherwise stall the sequence for 20 s
    with its dwell, or flip $21 under it."""
    if is_motion_command(cmd):
        return True
    raw = (cmd or "").strip().upper()
    m = _SETTING_WRITE_RE.match(raw)
    if m:
        return int(m.group(1)) in GUARDED_SETTINGS
    if not raw or raw.startswith("$"):
        return False
    raw = _PAREN_RE.sub("", raw.split(";", 1)[0])
    return bool(_DWELL_RE.search(raw))


def park_vector(pos, bounds, margin):
    """Smallest move that leaves the carriage at least `margin` mm inside every
    edge (used just before a scheduled power-off). A sand table draws with
    every move, so this moves only an axis that is too close to an edge, and
    only as far as needed. pos: (ix, iy) intervals; unknown axes stay put."""
    def axis(iv, lo, hi):
        if iv is None:
            return 0.0
        m = max(0.0, min(float(margin), (hi - lo) / 2.0 - 1.0))
        a, b = lo + m, hi - m
        if iv[1] - iv[0] > b - a:
            move = (lo + hi) / 2.0 - (iv[0] + iv[1]) / 2.0
        elif iv[0] < a:
            move = a - iv[0]
        elif iv[1] > b:
            move = b - iv[1]
        else:
            move = 0.0
        return move if abs(move) >= 0.5 else 0.0

    return axis(pos[0], bounds.min_x, bounds.max_x), axis(pos[1], bounds.min_y, bounds.max_y)


# ------------------------------------------------------------------ tracker
class MotionTracker(object):
    """Where can the carriage physically be right now?

    Fed every G-code line OctoPrint actually sends (the gcode.sent hook).
    Keeps the current commanded position as a box (it can be uncertain, e.g.
    after a feed-hold + reset) and a window of the last `window_moves` motion
    lines' bounding boxes. The carriage is inside the union of that window as
    long as GRBL cannot hold more than `window_moves` lines in flight.

    Absolute coordinates only mean something once homing has established the
    frame (`frame_valid`); before that, absolute moves make that axis unknown.
    Relative moves (like the escape move itself) are fine either way.
    """

    def __init__(self, window_moves=DEFAULT_WINDOW_MOVES):
        self._window = deque(maxlen=max(2, int(window_moves)))
        self._pos = (None, None)
        self.absolute = True
        self.motion_mode = 0  # GRBL power-on default is G0
        self.inches = False
        self.plane_xy = True
        self.feed = None  # mm/min
        self.frame_valid = False
        self.held = False
        self._last_motion_ts = None
        self._recent = deque(maxlen=PLANNER_BLOCKS)  # (sent_at, length_mm, speed_mm_s or None)

    # ---- state
    def seed(self, box):
        """Start from a persisted box (carriage hasn't moved since)."""
        self._pos = tuple(box)
        self._window.clear()
        self._window.append((self._pos[0], self._pos[1], 0.0))
        self._last_motion_ts = None

    def box(self):
        if not self._window:
            return self._pos
        ix = iy = None
        first = True
        for ex, ey, _ in self._window:
            if first:
                ix, iy, first = ex, ey, False
            else:
                ix = _union(ix, ex)
                iy = _union(iy, ey)
        return (ix, iy)

    @property
    def position(self):
        return self._pos

    def _collapse(self, pos):
        self._pos = pos
        self._window.clear()
        self._window.append((pos[0], pos[1], 0.0))
        self._last_motion_ts = None
        self._recent.clear()

    def queued_motion_seconds(self, now):
        """How long GRBL may realistically still be moving: the last
        PLANNER_BLOCKS motion lines at their programmed speed (+1 s each to
        accelerate), minus the time since the last one was sent. GRBL acks a
        line as soon as it is queued, so after the last line of a file the
        carriage can keep drawing for minutes (eraser sweeps of 370 mm)."""
        if not self._recent:
            return 0.0
        total = sum(length / (v if v else _V_FLOOR_MM_S) + _PER_BLOCK_ACCEL_S
                    for _, length, v in self._recent)
        return max(0.0, total - (now - self._recent[-1][0]))

    def mark_idle(self):
        """Everything sent has been executed: the carriage is at the commanded position."""
        self._collapse(self._pos)

    def tick(self, now):
        """Collapse the window once GRBL must have finished everything it was sent."""
        if self.held or self._last_motion_ts is None:
            return False
        drain = sum(e[2] for e in self._window) + _IDLE_MARGIN_S
        if now - self._last_motion_ts >= drain:
            self.mark_idle()
            return True
        return False

    # ---- controller events
    def on_controller_reset(self):
        """Serial reconnect / power-on: GRBL stopped wherever it was (somewhere
        in the window) and forgot its coordinates until the next homing."""
        self._collapse(self.box())
        self.frame_valid = False
        self.held = False
        self.absolute = True
        self.motion_mode = 0
        self.inches = False
        self.feed = None

    def on_soft_reset(self):
        """Ctrl-X: the queue is flushed, the carriage stops inside the window.
        GRBL keeps its coordinates unless it raises ALARM:3 (see on_position_lost)."""
        self._collapse(self.box())
        self.held = False

    def on_position_lost(self):
        self._collapse(self.box())
        self.frame_valid = False
        self.held = False

    def on_homing_started(self, home, now):
        """`home`: (x, y) in G-code coordinates where homing leaves the carriage, or None."""
        if home is None:
            entry = (None, None)
            new_pos = (None, None)
        else:
            new_pos = (_point(home[0]), _point(home[1]))
            entry = (_union(self._pos[0], new_pos[0]), _union(self._pos[1], new_pos[1]))
        self._window.append((entry[0], entry[1], _HOMING_DURATION_S))
        self._pos = new_pos
        self.frame_valid = False
        self.held = False
        self._last_motion_ts = now

    def on_homed(self, home):
        pos = (None, None) if home is None else (_point(home[0]), _point(home[1]))
        self._collapse(pos)
        self.frame_valid = True
        self.absolute = True

    def on_homing_failed(self):
        self.on_position_lost()

    # ---- G-code
    def feed_line(self, line, now):
        """Returns True if the possible-position box may have changed."""
        raw = (line or "").strip()
        if not raw:
            return False
        if raw == "!":
            self.held = True
            return False
        if raw == "~":
            self.held = False
            return False
        if raw in ("\x18", "\x85"):  # soft reset / jog cancel: queue flushed
            self.on_soft_reset()
            return True
        up = raw.upper()
        if up.startswith("$J="):
            return self._apply(up[3:], now, jog=True)
        if up.startswith("$"):
            return False  # $H is reported via on_homing_*; $X, $$, $nn=... don't move
        return self._apply(up, now, jog=False)

    def _apply(self, text, now, jog):
        text = _PAREN_RE.sub("", text.split(";", 1)[0])
        words = _WORD_RE.findall(text)
        if not words:
            return False

        gs, axes, arc, mcodes = [], {}, {}, []
        feed = None
        for letter, val in words:
            try:
                v = float(val)
            except ValueError:
                continue
            if letter == "G":
                gs.append(v)
            elif letter in ("X", "Y", "Z"):
                axes[letter] = v
            elif letter in ("I", "J", "R"):
                arc[letter] = v
            elif letter == "F":
                feed = v
            elif letter == "M":
                mcodes.append(v)

        absolute = self.absolute
        mode = "jog" if jog else self.motion_mode
        inches = self.inches
        plane_xy = self.plane_xy
        machine = False
        special = None  # "frame" | "goto" | "store"
        for g in gs:
            g = round(g, 1)
            if g in (0, 1, 2, 3):
                if not jog:
                    mode = int(g)
            elif g == 80:
                mode = None
            elif g == 90:
                absolute = True
            elif g == 91:
                absolute = False
            elif g == 20:
                inches = True
            elif g == 21:
                inches = False
            elif g == 17:
                plane_xy = True
            elif g in (18, 19):
                plane_xy = False
            elif g in (10, 92, 92.1, 54, 55, 56, 57, 58, 59):
                special = "frame"
            elif g in (28, 30, 38.2, 38.3, 38.4, 38.5):
                special = "goto"
            elif g in (28.1, 30.1):
                special = "store"
            elif g == 53:
                machine = True

        k = 25.4 if inches else 1.0
        if not jog:  # $J= modifiers apply to that jog only
            self.absolute = absolute
            self.inches = inches
            self.plane_xy = plane_xy
            self.motion_mode = mode
            if feed is not None:
                self.feed = feed * k
            if 2 in mcodes or 30 in mcodes:  # program end resets these modes
                self.absolute = True
                self.motion_mode = 1

        if special == "frame":
            # G92 / G10 / G54-59 relabel coordinates: our absolute frame no longer
            # matches the physical table until the next homing.
            self.frame_valid = False
            return False
        if special == "store":
            return False
        if special == "goto":
            # Destination is a stored machine position we don't know.
            self._push((None, None), (None, None), _UNKNOWN_LEN_MM, now)
            return True

        has_xy = "X" in axes or "Y" in axes
        if not has_xy and "Z" not in axes:
            return False
        if mode is None:
            return False

        start = self._pos
        end = list(start)
        for idx, letter in ((0, "X"), (1, "Y")):
            if letter not in axes:
                continue
            v = axes[letter] * k
            if machine:
                end[idx] = None
            elif absolute:
                end[idx] = _point(v) if self.frame_valid else None
            else:
                end[idx] = _shift(start[idx], v)
        seg = [_union(start[0], end[0]), _union(start[1], end[1])]

        arc_factor = 1.0
        if mode in (2, 3):
            arc_factor = 2.5  # arc length can exceed its bounding-box diagonal
            if not plane_xy:
                seg = [None, None]
            elif "R" in arc:
                # Every point of a radius-r circle through `start` is within 2r of it.
                r2 = 2.0 * abs(arc["R"]) * k
                seg = [_union(seg[0], _expand(start[0], r2)), _union(seg[1], _expand(start[1], r2))]
            else:
                ci = arc.get("I", 0.0) * k
                cj = arc.get("J", 0.0) * k
                r = math.hypot(ci, cj)
                cx, cy = _shift(start[0], ci), _shift(start[1], cj)
                seg = [_union(seg[0], _expand(cx, r)), _union(seg[1], _expand(cy, r))]

        if seg[0] is None or seg[1] is None:
            length = _UNKNOWN_LEN_MM
        else:
            length = math.hypot(_width(seg[0]), _width(seg[1])) * arc_factor

        speed = feed * k / 60.0 if (jog and feed) else (self.feed / 60.0 if self.feed else None)
        real_speed = _RAPID_MM_S if (mode == 0 and not jog) else speed
        self._push((seg[0], seg[1]), (end[0], end[1]), length, now, speed, real_speed)
        return True

    def _push(self, seg, end, length, now, speed=None, real_speed=None):
        tiny = (
            self._window
            and seg[0] is not None
            and seg[1] is not None
            and math.hypot(_width(seg[0]), _width(seg[1])) < _TINY_MOVE_MM
        )
        v = _V_FLOOR_MM_S if not speed else min(_V_FLOOR_MM_S, speed)
        duration = length / v + _PER_MOVE_OVERHEAD_S
        if tiny:
            ex, ey, d = self._window[-1]
            self._window[-1] = (_union(ex, seg[0]), _union(ey, seg[1]), d)
        else:
            self._window.append((seg[0], seg[1], duration))
        self._recent.append((now, length, real_speed))
        self._pos = (end[0], end[1])
        self._last_motion_ts = now


# -------------------------------------------------------------- persistence
def state_payload(region, bounds, now=None, box=None):
    """box: the pinned precise box (see the module doc), or None."""
    data = {
        "version": STATE_VERSION,
        "x": [region.x[0], region.x[1]],
        "y": [region.y[0], region.y[1]],
        "cells": list(region.cells),
        "grid": region.grid,
        "bounds": list(bounds),
        "unknown": is_unknown(region),
        "saved_at": time.time() if now is None else now,
    }
    box = known_box(box)
    if box is not None:
        data["box"] = [list(box[0]), list(box[1])]
    return data


def _valid_box(x, y):
    return (x, y) if x[0] <= x[1] and y[0] <= y[1] else None


def pinned_box_from_state(data):
    """The pinned precise box of a state file, or None. Older plugin versions
    ignore the key (and read the sector, "unknown" after a homing)."""
    try:
        if not data or int(data.get("version", 0)) != STATE_VERSION or not data.get("box"):
            return None
        bx, by = data["box"]
        return _valid_box((float(bx[0]), float(bx[1])), (float(by[0]), float(by[1])))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None


def box_from_state(data):
    """The persisted box (the pinned precise one if any, else the sector), or
    None if the file is missing/corrupt/unknown."""
    pinned = pinned_box_from_state(data)
    if pinned is not None:
        return pinned
    try:
        if not data or int(data.get("version", 0)) != STATE_VERSION or data.get("unknown"):
            return None
        x = (float(data["x"][0]), float(data["x"][1]))
        y = (float(data["y"][0]), float(data["y"][1]))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None
    return _valid_box(x, y)


def load_state(path):
    try:
        with open(path, "r") as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return None


def save_state_atomic(path, data):
    """Old file or new file after a power cut -- never a half-written one."""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    if hasattr(os, "O_DIRECTORY"):  # POSIX: make the rename itself durable
        fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class AsyncPersister(object):
    """Writes the latest submitted state on a background thread, so the serial
    hooks never block on the SD card. Bursts coalesce to the newest state."""

    def __init__(self, path, logger=None, start=True):
        self._path = path
        self._logger = logger
        self._cv = threading.Condition()
        self._pending = None
        self._busy = False
        self.writes = 0
        self.last_saved_at = None
        self.last_error = None
        if start:
            t = threading.Thread(target=self._loop, name="sandtable-sector-writer")
            t.daemon = True
            t.start()

    def submit(self, payload):
        with self._cv:
            self._pending = payload
            self._cv.notify_all()

    def flush(self, timeout=5.0):
        # Monotonic deadline + short waits: on Python 3.7 Condition.wait()
        # times out on the wall clock, which NTP steps by hours after a boot.
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._pending is not None or self._busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, 0.1))
        return True

    def _loop(self):
        while True:
            with self._cv:
                while self._pending is None:
                    self._cv.wait()
                payload, self._pending = self._pending, None
                self._busy = True
            try:
                save_state_atomic(self._path, payload)
                self.writes += 1
                self.last_saved_at = payload.get("saved_at")
                self.last_error = None
            except Exception as exc:  # keep the writer alive whatever happens
                self.last_error = str(exc)
                if self._logger:
                    self._logger.exception("SandTable: could not persist the carriage sector")
            finally:
                with self._cv:
                    self._busy = False
                    self._cv.notify_all()


# ---------------------------------------------- temporary GRBL settings
# The sequence can change a few GRBL settings for its own duration -- soft
# limits off ($20=0: before homing GRBL believes it is at 0,0 and refuses an
# escape towards -X/-Y) and hard limits on ($21=1: a limit switch touched
# during the escape stops the carriage at once) -- and must always put them
# back. GRBL keeps settings in EEPROM, so a blackout between "change" and
# "put back" would leave them changed for good, and the next run would read
# the changed value as the original. So the originals are persisted BEFORE
# anything is changed, and cleared once they are back.
RESTORE_VERSION = 1


def norm_setting(value):
    """'1', '1.000', 1 -> '1'; None stays None."""
    if value is None:
        return None
    s = str(value).strip()
    try:
        f = float(s)
    except ValueError:
        return s or None
    return str(int(f)) if f == int(f) else s


def plan_setting_overrides(current, temporary, pending):
    """Which settings to change now, and which originals to put back after.

    current:   {num: value} as GRBL reports it now ($$)
    temporary: {num: value} wanted for the duration of the sequence
    pending:   {num: original} persisted by a run that never put them back
               (those originals win over what GRBL reports now)
    Returns (apply, restore), both {num: value}. A setting whose current value
    is unknown is left alone.
    """
    restore = {}
    for num, orig in (pending or {}).items():
        if norm_setting(orig) is not None:
            restore[int(num)] = norm_setting(orig)
    apply = {}
    for num, value in (temporary or {}).items():
        num, value = int(num), norm_setting(value)
        orig = restore.get(num, norm_setting(current.get(num)))
        if orig is None or orig == value:
            continue
        restore[num] = orig
        if norm_setting(current.get(num)) != value:
            apply[num] = value
    for num in list(restore):
        if num not in apply and norm_setting(current.get(num)) == restore[num]:
            del restore[num]  # already back to its original
    return apply, restore


def restore_payload(restore, now=None):
    return {
        "version": RESTORE_VERSION,
        "restore": {str(k): v for k, v in sorted(restore.items())},
        "saved_at": time.time() if now is None else now,
    }


def restore_from_state(data):
    """{num: original} still to put back, or {} if none/missing/corrupt."""
    try:
        if not data or int(data.get("version", 0)) != RESTORE_VERSION:
            return {}
        out = {}
        for k, v in (data.get("restore") or {}).items():
            if norm_setting(v) is not None:
                out[int(k)] = norm_setting(v)
        return out
    except (TypeError, ValueError, AttributeError):
        return {}


# ------------------------------------------------------ recovery sequence
def run_recovery(io, dx, dy, escape_feedrate, homing_command, homing_timeout,
                 temp_settings=None, pending_restore=None, homing_settings=None):
    """Escape towards the centre, then home.

    If the escape move fails, it does NOT home: homing right next to the frame
    is exactly what pulls the carriage into the edge (seen on the real table,
    2026-12-02). It stops with a blocking error instead.

    `io` provides:
      send(cmd, timeout) -> (status, line)  status: ok | error | alarm | timeout
      soft_reset()        Ctrl-X (GRBL needs it after a critical alarm)
      grbl_setting(num)   last seen value of $num as a string, or None
      motion_settled()    called once the escape move has completed
      log(level, msg)
      save_restore(d)     (optional) persist {num: original} to put back;
                          called BEFORE GRBL settings change, {} once restored

    temp_settings: {num: value} set before the escape and held until the end,
      e.g. {20: 0} (soft limits off).
    homing_settings: {num: value} set only right before homing, e.g. {21: 1}
      (hard limits). Not during the escape: GRBL raises ALARM:1 when a limit
      switch is RELEASED too, so a carriage resting on a switch would abort
      the escape at its first millimetre.
    Every changed setting is put back at the end, whatever happens.
    pending_restore: {num: original} a previous run left changed.

    Returns a dict: escaped, homed, error (str or None), blocking (bool --
    True when GRBL is known to be stuck in an alarm and nothing should print),
    notes (list of str), restore_pending ({num: value} not put back).
    """
    result = {"escaped": False, "homed": False, "error": None, "blocking": False, "notes": [],
              "dx": dx, "dy": dy, "restore_pending": {}}

    io.send("$$", 15)  # read settings ($20 soft limits, $22 homing) -- harmless, allowed in alarm
    homing_off = bool(homing_command) and norm_setting(io.grbl_setting(22)) == "0"
    wanted = dict((int(k), v) for k, v in (temp_settings or {}).items())
    homing_nums = set(int(k) for k in (homing_settings or {}))
    for k, v in (homing_settings or {}).items():
        wanted[int(k)] = v
    nums = set(GUARDED_SETTINGS) | set(wanted) | set(int(n) for n in (pending_restore or {}))
    current = dict((n, io.grbl_setting(n)) for n in nums)
    apply, restore = plan_setting_overrides(current, {} if homing_off else wanted, pending_restore)
    apply_homing = dict((k, v) for k, v in apply.items() if k in homing_nums)
    apply = dict((k, v) for k, v in apply.items() if k not in homing_nums)
    save = getattr(io, "save_restore", None)
    if save is not None and (restore or pending_restore):
        save(dict(restore))  # BEFORE changing anything: a blackout now must not lose the originals

    try:
        if homing_off:
            result["error"] = (
                "GRBL homing is disabled ($22=0): no escape or homing done. "
                "Boot safety needs a homing cycle to re-establish the position."
            )
            return result

        applied = set()
        for num in sorted(apply):
            cmd = "${}={}".format(num, apply[num])
            status, line = io.send(cmd, 15)
            if status == "ok":
                applied.add(num)
            else:
                result["notes"].append("could not set {}: {} {}".format(cmd, status, line or ""))
        if norm_setting(current.get(20)) == "1" and 20 not in applied:
            result["notes"].append(
                "GRBL soft limits are on ($20=1): before homing GRBL may refuse the escape move."
            )

        status, line = io.send("$X", 15)
        if status != "ok":
            io.log("warning", "unlock ($X) answered {} {}".format(status, line or ""))

        if dx or dy:
            cmds = escape_gcode(dx, dy, escape_feedrate)
            travel = math.hypot(dx, dy)
            move_timeout = travel / max(escape_feedrate / 60.0, 1.0) + 30.0
            failed = None
            for cmd in cmds:
                status, line = io.send(cmd, move_timeout if cmd.startswith("G4") else 15)
                if status != "ok":
                    failed = (cmd, status, line)
                    break
            if failed is None:
                result["escaped"] = True
                io.motion_settled()
                io.log("info", "escape move done (X{:+.1f} Y{:+.1f} mm)".format(dx, dy))
            else:
                cmd, status, line = failed
                io.log("warning", "escape move failed at {!r}: {} {} -- NOT homing".format(
                    cmd, status, line or ""))
                if status == "alarm":
                    io.soft_reset()  # hard/soft-limit alarms lock GRBL until Ctrl-X
                    io.send("$X", 45)
                io.send("G90", 15)
                result["error"] = (
                    "escape move failed at {!r}: {} {}. Not homing: the carriage may still be next to "
                    "the frame. Move it towards the middle, then press 'Escape + home now'.".format(
                        cmd, status, line or "")
                )
                result["blocking"] = True
                return result

        if not homing_command:
            result["notes"].append("no homing command configured: escape only")
            return result

        for num in sorted(apply_homing):
            cmd = "${}={}".format(num, apply_homing[num])
            status, line = io.send(cmd, 15)
            if status != "ok":
                result["notes"].append("could not set {}: {} {}".format(cmd, status, line or ""))

        status, line = io.send(homing_command, homing_timeout)
        if status == "ok":
            result["homed"] = True
            io.send("G90", 15)
        elif status == "timeout":
            result["error"] = "no answer to {} within {}s".format(homing_command, homing_timeout)
        else:
            hint = ""
            if line and line.strip().lower() == "error:5":
                hint = " (homing not enabled in GRBL: $22=0)"
            result["error"] = "homing failed: {}{}".format(line or status, hint)
            result["blocking"] = True
        return result
    finally:
        # Put the originals back whatever happened (settings may be written
        # in ALARM too). Whatever doesn't go through stays persisted for the
        # next run.
        failed = {}
        for num in sorted(restore):
            cmd = "${}={}".format(num, restore[num])
            status, line = io.send(cmd, 15)
            if status != "ok":
                failed[num] = restore[num]
                result["notes"].append("could not put back {}: {} {} (retried at the next run)".format(
                    cmd, status, line or ""))
        if save is not None and restore:
            save(failed)
        result["restore_pending"] = failed

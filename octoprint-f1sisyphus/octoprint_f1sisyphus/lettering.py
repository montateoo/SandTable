# coding=utf-8
"""Single-stroke lettering for the sand table: the Grand Prix name written
beside the circuit outline, e.g. "ABU DHABI GP".

The ball can't lift, so a label must be ONE continuous path. Every glyph
starts and ends on the baseline and the letters are joined along it, so the
text sits on a ruled line. Inside a glyph the path may go back over its own
strokes: a groove ridden twice looks the same as one ridden once.

Because the baseline is drawn under every letter, letters whose own bottom
stroke is just a bar would vanish into it. E, L and Z (and 2) therefore end
their bottom bar with a small upturned toe, which keeps E apart from F and L
apart from I.

Glyphs are drawn on a grid 6 units tall (the cap height) and about 4 wide.
Pure (no I/O) and unit-tested.
"""

import math
import re
import unicodedata

CAP = 6.0          # cap height in glyph units
LETTER_GAP = 2.0   # baseline run between two glyphs
SPACE = 3.0        # extra run for a space (word gap = LETTER_GAP + SPACE)

# glyph -> (advance width, polyline). The polyline starts and ends at y=0.
GLYPHS = {
    "A": (4, [(0, 0), (2, 6), (3.2, 2.4), (0.8, 2.4), (3.2, 2.4), (4, 0)]),
    "B": (4, [(0, 0), (0, 6), (2.8, 6), (3.6, 5.2), (3.6, 4), (2.8, 3.2), (0, 3.2), (3, 3.2), (4, 2.2),
              (4, 1), (3, 0), (0, 0)]),
    "C": (4, [(1, 0), (0, 1), (0, 5), (1, 6), (3, 6), (4, 5), (3, 6), (1, 6), (0, 5), (0, 1), (1, 0), (3, 0),
              (4, 1), (3, 0)]),
    "D": (4, [(0, 0), (0, 6), (2.4, 6), (4, 4.4), (4, 1.6), (2.4, 0), (0, 0)]),
    "E": (4, [(0, 0), (0, 6), (4, 6), (4, 4.6), (4, 6), (0, 6), (0, 3.2), (3, 3.2), (0, 3.2), (0, 0), (4, 0),
              (4, 1.5), (4, 0)]),
    "F": (4, [(0, 0), (0, 6), (4, 6), (4, 4.6), (4, 6), (0, 6), (0, 3.2), (3, 3.2), (0, 3.2), (0, 0)]),
    "G": (4, [(1, 0), (0, 1), (0, 5), (1, 6), (3, 6), (4, 5), (3, 6), (1, 6), (0, 5), (0, 1), (1, 0), (3, 0),
              (4, 1), (4, 2.6), (2.2, 2.6), (4, 2.6), (4, 1), (3, 0)]),
    "H": (4, [(0, 0), (0, 6), (0, 3), (4, 3), (4, 6), (4, 0)]),
    "I": (0, [(0, 0), (0, 6), (0, 0)]),
    "J": (4, [(1, 0), (0, 1.4), (1, 0), (3, 0), (4, 1), (4, 6), (4, 1), (3, 0)]),
    "K": (4, [(0, 0), (0, 6), (0, 2.2), (4, 6), (1.6, 3.72), (4, 0)]),
    "L": (3.6, [(0, 0), (0, 6), (0, 0), (3.6, 0), (3.6, 1.5), (3.6, 0)]),
    "M": (4.4, [(0, 0), (0, 6), (2.2, 2.4), (4.4, 6), (4.4, 0)]),
    "N": (4, [(0, 0), (0, 6), (4, 0), (4, 6), (4, 0)]),
    "O": (4, [(1, 0), (0, 1), (0, 5), (1, 6), (3, 6), (4, 5), (4, 1), (3, 0), (1, 0)]),
    "P": (3.8, [(0, 0), (0, 6), (2.8, 6), (3.8, 5), (3.8, 3.8), (2.8, 2.8), (0, 2.8), (0, 0)]),
    "Q": (4, [(1, 0), (0, 1), (0, 5), (1, 6), (3, 6), (4, 5), (4, 1), (3, 0), (1, 0), (3, 0), (3.5, 0.5),
              (2.2, 1.8), (4.5, -0.5), (4, 0)]),
    "R": (3.8, [(0, 0), (0, 6), (2.8, 6), (3.8, 5), (3.8, 3.8), (2.8, 2.8), (0, 2.8), (1.6, 2.8), (3.8, 0)]),
    "S": (4, [(1, 0), (0, 1.2), (1, 0), (3, 0), (4, 1), (4, 2.2), (3, 3), (1, 3), (0, 3.8), (0, 5), (1, 6),
              (3, 6), (4, 4.8), (3, 6), (1, 6), (0, 5), (0, 3.8), (1, 3), (3, 3), (4, 2.2), (4, 1), (3, 0)]),
    "T": (4, [(2, 0), (2, 6), (0, 6), (4, 6), (2, 6), (2, 0)]),
    "U": (4, [(1, 0), (0, 1), (0, 6), (0, 1), (1, 0), (3, 0), (4, 1), (4, 6), (4, 1), (3, 0)]),
    "V": (4, [(2, 0), (0, 6), (2, 0), (4, 6), (2, 0)]),
    "W": (5, [(1.2, 0), (0, 6), (1.2, 0), (2.5, 4.2), (3.8, 0), (5, 6), (3.8, 0)]),
    "X": (4, [(0, 0), (4, 6), (2, 3), (0, 6), (4, 0)]),
    "Y": (4, [(2, 0), (2, 3), (0, 6), (2, 3), (4, 6), (2, 3), (2, 0)]),
    "Z": (4, [(0, 0), (4, 6), (0, 6), (4, 6), (0, 0), (4, 0), (4, 1.5), (4, 0)]),
    "0": (3.6, [(1, 0), (0, 1), (0, 5), (1, 6), (2.6, 6), (3.6, 5), (3.6, 1), (2.6, 0), (1, 0)]),
    "1": (2.4, [(1.6, 0), (1.6, 6), (0.2, 4.6), (1.6, 6), (1.6, 0)]),
    "2": (4, [(0, 0), (4, 3.8), (4, 5), (3, 6), (1, 6), (0, 5), (1, 6), (3, 6), (4, 5), (4, 3.8), (0, 0),
              (4, 0), (4, 1.5), (4, 0)]),
    "3": (4, [(1, 0), (0, 1.2), (1, 0), (3, 0), (4, 1), (4, 2.4), (3, 3.2), (1.6, 3.2), (3, 3.2), (4, 4),
              (4, 5), (3, 6), (1, 6), (0, 5), (1, 6), (3, 6), (4, 5), (4, 4), (3, 3.2), (4, 2.4), (4, 1),
              (3, 0)]),
    "4": (4, [(3, 0), (3, 6), (0, 2), (4, 2), (3, 2), (3, 0)]),
    "5": (4, [(1, 0), (0, 1.2), (1, 0), (3, 0), (4, 1), (4, 2.6), (3, 3.6), (0.2, 3.6), (0.4, 6), (4, 6),
              (0.4, 6), (0.2, 3.6), (3, 3.6), (4, 2.6), (4, 1), (3, 0)]),
    "6": (4, [(1, 0), (3, 0), (4, 1), (4, 2.6), (3, 3.4), (0, 3.4), (0, 5), (1, 6), (3.6, 6), (1, 6),
              (0, 5), (0, 1), (1, 0)]),
    "7": (4, [(1.4, 0), (4, 6), (0, 6), (4, 6), (1.4, 0)]),
    "8": (4, [(1, 0), (0, 1), (0, 2.4), (1, 3.2), (3, 3.2), (3.8, 4), (3.8, 5.2), (3, 6), (1, 6), (0.2, 5.2),
              (0.2, 4), (1, 3.2), (3, 3.2), (4, 2.4), (4, 1), (3, 0), (1, 0)]),
    "9": (4, [(0.4, 0), (3, 0), (4, 1), (4, 5), (3, 6), (1, 6), (0, 5), (0, 3.6), (1, 2.8), (4, 2.8), (4, 1),
              (3, 0)]),
}


def gp_label(meeting_name):
    """'Abu Dhabi Grand Prix' -> 'ABU DHABI GP', 'São Paulo Grand Prix' ->
    'SAO PAULO GP'. Characters the font lacks become spaces; None when
    nothing drawable is left."""
    if not meeting_name:
        return None
    text = re.sub(r"(?i)\bgrand\s+prix\b", "GP", str(meeting_name))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").upper()
    text = " ".join("".join(ch if ch in GLYPHS else " " for ch in text).split())
    return text or None


def text_polyline(text):
    """The whole label as one continuous polyline in glyph units: starts at
    (0, 0), baseline y=0, cap height CAP, reading toward +x. Characters
    without a glyph are skipped; spaces widen the baseline run."""
    points = []
    cursor = 0.0
    pending_gap = 0.0
    for ch in text.upper():
        if ch == " ":
            if points:
                pending_gap = SPACE  # a run of spaces is one word gap
            continue
        glyph = GLYPHS.get(ch)
        if glyph is None:
            continue
        advance, path = glyph
        if points:
            cursor += LETTER_GAP + pending_gap
        pending_gap = 0.0
        for x, y in path:
            point = (cursor + x, float(y))
            if not points or points[-1] != point:
                points.append(point)
        cursor += advance
    return points


def _extent(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), max(xs), min(ys), max(ys)


# strip -> how glyph units (gx along the text, gy up the letters) map to table
# axes. Left/right strips take the text vertically with its baseline toward
# the circuit: the left one reads bottom to top (letter tops toward the table
# edge), the right one top to bottom. Above the circuit the text reads
# normally, baseline down toward it; below the circuit it reads normally too,
# so there its baseline faces away.
_ORIENT = {
    "left": lambda gx, gy: (-gy, gx),
    "right": lambda gx, gy: (gy, -gx),
    "above": lambda gx, gy: (gx, gy),
    "below": lambda gx, gy: (gx, gy),
}
_PREFERENCE = ("left", "right", "above", "below")


def place_label(text, outline_points, area, gap=12.0, min_height=20.0, max_height=40.0):
    """Lays the label out in the free strip beside the outline that fits the
    biggest letters (a clearly bigger strip beats an earlier one in
    _PREFERENCE, so the left strip wins ties).

    outline_points: the outline as drawn, in table mm. area: (min_x, max_x,
    min_y, max_y), the drawable table area (margin already taken off). gap:
    clear sand kept between the outline's bounding box and the text, which
    sits right against that gap, centred along the strip. Letter height is
    capped at max_height; a strip that only fits letters lower than
    min_height is not used.

    Returns (points, baseline, info): the label's polyline in table mm, the
    indices of its points on the baseline facing the circuit (the ones a
    leader line may leave from), and {"strip", "letter_height"}; or
    (None, None, reason) when it doesn't fit."""
    glyph_pts = text_polyline(text or "")
    if len(glyph_pts) < 2:
        return None, None, "nothing to write"
    gx0, gx1, gy0, gy1 = _extent(glyph_pts)
    length_units = gx1 - gx0
    depth_units = gy1 - gy0
    ax0, ax1, ay0, ay1 = area
    ox0, ox1, oy0, oy1 = _extent(outline_points)
    strips = {
        "left": (ax0, ox0 - gap, ay0, ay1),
        "right": (ox1 + gap, ax1, ay0, ay1),
        "above": (ax0, ax1, oy1 + gap, ay1),
        "below": (ax0, ax1, ay0, oy0 - gap),
    }

    best = None
    for name in _PREFERENCE:
        x0, x1, y0, y1 = strips[name]
        vertical = name in ("left", "right")
        across, along = (x1 - x0, y1 - y0) if vertical else (y1 - y0, x1 - x0)
        if across <= 0 or along <= 0:
            continue
        unit = min(max_height / CAP, across / depth_units, along / length_units)
        if best is None or unit > best[0] * 1.05:
            best = (unit, name)
    if best is None or best[0] * CAP < min_height:
        height = 0.0 if best is None else best[0] * CAP
        return None, None, "no free strip beside the outline fits letters {:.0f} mm high (needs {:.0f})".format(
            height, min_height)

    unit, name = best
    x0, x1, y0, y1 = strips[name]
    orient = _ORIENT[name]
    pts = [orient(gx * unit, gy * unit) for gx, gy in glyph_pts]
    px0, px1, py0, py1 = _extent(pts)
    if name == "left":      # against the gap on the right, centred vertically
        dx, dy = x1 - px1, (y0 + y1 - py0 - py1) / 2.0
    elif name == "right":
        dx, dy = x0 - px0, (y0 + y1 - py0 - py1) / 2.0
    elif name == "above":
        dx, dy = (x0 + x1 - px0 - px1) / 2.0, y0 - py0
    else:
        dx, dy = (x0 + x1 - px0 - px1) / 2.0, y1 - py1
    pts = [(x + dx, y + dy) for x, y in pts]

    last = len(glyph_pts) - 1
    if name == "below":     # baseline faces away: leave from an end of it
        baseline = [0, last]
    else:
        baseline = [i for i, (_, gy) in enumerate(glyph_pts) if gy == 0]
    return pts, baseline, {"strip": name, "letter_height": unit * CAP}


def path_to_start(outline_points, from_xy):
    """The ball leaves from_xy for the outline's nearest point and rides the
    shorter way round to the outline's first point (start / finish), so the
    outline that follows is drawn exactly as without a label and still ends
    on the start/finish line. Returns those points, the outline's first point
    itself left out (the outline's own first move goes there).
    outline_points: the closed lap, its first point not repeated."""
    n = len(outline_points)
    if n < 2:
        return []
    k = _nearest(outline_points, from_xy)
    if k == 0:
        return []

    def seg(i, j):
        (ax, ay), (bx, by) = outline_points[i], outline_points[j]
        return math.hypot(bx - ax, by - ay)

    forward = sum(seg(i, (i + 1) % n) for i in range(k, n))
    backward = sum(seg(i, i - 1) for i in range(k, 0, -1))
    if forward < backward:
        return list(outline_points[k:])
    return list(outline_points[k:0:-1])


def _nearest(points, xy):
    x, y = xy
    return min(range(len(points)), key=lambda i: (points[i][0] - x) ** 2 + (points[i][1] - y) ** 2)


def _dist2(a, b):
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


LEADER_SLACK = 3.0  # mm a leader line may grow to save riding back over the text


def label_route(text, outline_points, area, start_near, **layout):
    """The whole lead-in drawn before the outline: the label, then the short
    leader line to the outline, then along the outline to its start.

    The label is drawn from whichever end is nearer start_near (where the
    ball should be: home, after the boot homing), so the ball's approach
    doesn't cut across the letters. It then rides back over its own groove
    (invisible) to the baseline point nearest the outline and leaves from
    there, which keeps the one visible connecting line short.

    Returns (points, info) in table mm, or (None, reason). layout: keyword
    arguments for place_label."""
    pts, baseline, info = place_label(text, outline_points, area, **layout)
    if pts is None:
        return None, info
    last = len(pts) - 1
    forward = _dist2(pts[0], start_near) <= _dist2(pts[last], start_near)
    # Leave from the baseline point nearest the outline; of points within
    # LEADER_SLACK of the nearest, the one that needs the least riding back.
    reach = {i: math.sqrt(_dist2(pts[i], outline_points[_nearest(outline_points, pts[i])])) for i in baseline}
    shortest = min(reach.values())
    near = [i for i in baseline if reach[i] <= shortest + LEADER_SLACK]
    s = max(near) if forward else min(near)
    if forward:
        route = pts + pts[last - 1:s - 1 if s > 0 else None:-1]
    else:
        route = pts[::-1] + pts[1:s + 1]
    route += path_to_start(outline_points, pts[s])
    return route, info

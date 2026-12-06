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
        # A circuit as wide as tall fills the table both ways: no strip. Its
        # bounding box usually has a big empty pocket, though (Monaco,
        # Qatar, Australia, Hungary in 2027).
        inside = _place_inside(glyph_pts, outline_points, area, gap, min_height, max_height)
        if inside is not None:
            return inside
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


INSIDE_GRID = 2.0  # mm: resolution of the free-sand map used for a label inside the outline's box


def _place_inside(glyph_pts, outline_points, area, gap, min_height, max_height):
    """The label in the largest empty pocket inside the outline's bounding box,
    at least `gap` from the track everywhere: horizontal or vertical (reading
    bottom to top), whichever takes the bigger letters (horizontal on a tie),
    centred in the pocket. Same return as place_label (strip "inside"), or None."""
    step = INSIDE_GRID
    ax0, ax1, ay0, ay1 = area
    cols = int((ax1 - ax0) / step) + 1
    rows = int((ay1 - ay0) / step) + 1
    blocked = [[0] * cols for _ in range(rows)]
    reach = int(math.ceil((gap + step) / step))
    limit = (gap + step / 2.0) ** 2
    pts = list(outline_points) + [outline_points[0]]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        for k in range(n + 1):
            px = x0 + (x1 - x0) * k / float(n)
            py = y0 + (y1 - y0) * k / float(n)
            ci, cj = int(round((py - ay0) / step)), int(round((px - ax0) / step))
            for i in range(max(0, ci - reach), min(rows, ci + reach + 1)):
                dy2 = (ay0 + i * step - py) ** 2
                row = blocked[i]
                for j in range(max(0, cj - reach), min(cols, cj + reach + 1)):
                    if dy2 + (ax0 + j * step - px) ** 2 <= limit:
                        row[j] = 1
    # 2-D prefix sums: any blocked point inside a window -> it doesn't fit
    acc = [[0] * (cols + 1) for _ in range(rows + 1)]
    for i in range(rows):
        run = 0
        for j in range(cols):
            run += blocked[i][j]
            acc[i + 1][j + 1] = acc[i][j + 1] + run

    def spots(w_mm, h_mm):
        nw, nh = int(math.ceil(w_mm / step)) + 1, int(math.ceil(h_mm / step)) + 1
        out = []
        for i in range(rows - nh + 1):
            for j in range(cols - nw + 1):
                if acc[i + nh][j + nw] - acc[i][j + nw] - acc[i + nh][j] + acc[i][j] == 0:
                    out.append((i, j))
        return out

    gx0, gx1, gy0, gy1 = _extent(glyph_pts)
    length, depth = gx1 - gx0, gy1 - gy0
    best = None
    for name, box in (("above", lambda u: (length * u, depth * u)), ("left", lambda u: (depth * u, length * u))):
        lo, hi = min_height / CAP, max_height / CAP
        if not spots(*box(lo)):
            continue
        if spots(*box(hi)):
            lo = hi
        while hi - lo > 0.05:  # bigger letters fit in fewer places: bisect
            mid = (lo + hi) / 2.0
            lo, hi = (mid, hi) if spots(*box(mid)) else (lo, mid)
        if best is None or lo > best[0] + 1e-9:
            best = (lo, name)
    if best is None:
        return None
    unit, name = best
    w_mm, h_mm = (length * unit, depth * unit) if name == "above" else (depth * unit, length * unit)
    found = spots(w_mm, h_mm)
    ci = sum(i for i, _ in found) / float(len(found))
    cj = sum(j for _, j in found) / float(len(found))
    i, j = min(found, key=lambda s: (s[0] - ci) ** 2 + (s[1] - cj) ** 2)
    placed = [_ORIENT[name](gx * unit, gy * unit) for gx, gy in glyph_pts]
    px0, _, py0, _ = _extent(placed)
    nw, nh = int(math.ceil(w_mm / step)) + 1, int(math.ceil(h_mm / step)) + 1
    # centre the text in its window (the window is up to one grid step larger)
    dx = ax0 + j * step + ((nw - 1) * step - w_mm) / 2.0 - px0
    dy = ay0 + i * step + ((nh - 1) * step - h_mm) / 2.0 - py0
    placed = [(x + dx, y + dy) for x, y in placed]
    baseline = [k for k, (_, gy) in enumerate(glyph_pts) if gy == 0]
    return placed, baseline, {"strip": "inside", "letter_height": unit * CAP}


def _ride(outline_points, i, j):
    """Outline indices from i to j (both included), the shorter way round."""
    n = len(outline_points)

    def seg(a, b):
        (ax, ay), (bx, by) = outline_points[a], outline_points[b]
        return math.hypot(bx - ax, by - ay)

    fwd = [(i + k) % n for k in range((j - i) % n + 1)]
    bwd = [(i - k) % n for k in range((i - j) % n + 1)]
    length = lambda idx: sum(seg(a, b) for a, b in zip(idx, idx[1:]))  # noqa: E731
    return fwd if length(fwd) <= length(bwd) else bwd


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
    if info["strip"] == "inside":
        return _inside_route(pts, baseline, outline_points, start_near), info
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


def _inside_route(pts, baseline, outline_points, start_near):
    """Lead-in for a label inside the outline's box. A straight line from home
    would cross the track, so the ball rides the outline's own path (drawn
    over right after, so it doesn't show) to the point nearest the label,
    crosses on the short leader, writes the label, comes back the same way and
    rides on to the start/finish. Visible extras: the line from home to the
    track and the leader."""
    reach = {i: math.sqrt(_dist2(pts[i], outline_points[_nearest(outline_points, pts[i])])) for i in baseline}
    b = min(baseline, key=lambda i: (reach[i], i))
    k_label = _nearest(outline_points, pts[b])
    k_home = _nearest(outline_points, start_near)
    route = [outline_points[k] for k in _ride(outline_points, k_home, k_label)]
    last = len(pts) - 1
    if b > 0:
        label = pts[b::-1] + pts[1:] + pts[last - 1:b - 1:-1]
    else:
        label = pts + pts[last - 1::-1]
    route += label
    route.append(outline_points[k_label])
    route += path_to_start(outline_points, outline_points[k_label])[1:]
    return route

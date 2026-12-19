"""Explicit edge-only nested-macro power connections for GF180 D.

This module is also copied as a self-contained OpenROAD Python program. It uses
only existing native Via4 definitions and extends real M4 supply columns to real
same-net M5 rails. It never introduces full-height stripes through MIM plates.
"""

from pathlib import Path
import hashlib
import json
import re
import math


def edge_extension(column, rails, *, origin_y, edge_um=25, overlap_um=1, top_y=None):
    """Short same-net M4 extension from a tall column to a parent M5 rail outside the macro.

    A column within `edge_um` of the macro bottom (`origin_y`) is extended
    down to the nearest rail between the macro bottom and the column; with
    `top_y` (macro top) a column that ends within `edge_um` of the top is
    extended up to the nearest rail between the column and the macro top. The
    second form serves S/FN/FS placements, where the column's supply end
    faces the opposite side of the die.
    """
    x0, y0, x1, y1 = column
    if y1 - y0 <= 2 * (x1 - x0):
        raise ValueError('supply column is not at a macro bottom or top edge')
    xc = (x0 + x1) / 2

    def bottom():
        choices = [r for r in rails if r[0] <= xc <= r[2] and origin_y <= r[1] < r[3] <= y0]
        if not choices:
            raise ValueError('no same-net parent rail below supply column')
        rail = max(choices, key=lambda r: r[3])
        a, z = rail[1], rail[3]
        if y0 + overlap_um - a > edge_um:
            raise ValueError('power extension exceeds edge band')
        return (x0, a, x1, y0 + overlap_um), (xc, (a + z) / 2)

    def top():
        choices = [r for r in rails if r[0] <= xc <= r[2] and y1 <= r[1] < r[3] <= top_y]
        if not choices:
            raise ValueError('no same-net parent rail above supply column')
        rail = min(choices, key=lambda r: r[1])
        a, z = rail[1], rail[3]
        if z - (y1 - overlap_um) > edge_um:
            raise ValueError('power extension exceeds edge band')
        return (x0, y1 - overlap_um, x1, z), (xc, (a + z) / 2)

    attempts = []
    if 0 <= y0 - origin_y <= edge_um:
        attempts.append(bottom)
    if top_y is not None and 0 <= top_y - y1 <= edge_um:
        attempts.append(top)
    if not attempts:
        raise ValueError('supply column is not at a macro bottom or top edge')
    first = None
    for attempt in attempts:
        try:
            return attempt()
        except ValueError as error:
            first = first or error
    raise first


#: OpenDB orientation -> DEF orientation (LibreLane's MACROS names): W=R90, E=R270, FW=MXR90, FE=MYR90.
ODB_ORIENTATIONS = {
    'R0': 'N',
    'R180': 'S',
    'MY': 'FN',
    'MX': 'FS',
    'R90': 'W',
    'R270': 'E',
    'MXR90': 'FW',
    'MYR90': 'FE',
}


def placed_master_rect(rect, width, height, odb_orientation, bbox_lower_left):
    """Master-frame rectangle -> die coordinates, for an instance whose placed bbox starts at `bbox_lower_left`."""
    if odb_orientation not in ODB_ORIENTATIONS:
        raise ValueError(f'unsupported instance orientation {odb_orientation}')
    return place_rect(rect, width, height, ODB_ORIENTATIONS[odb_orientation], bbox_lower_left)


def phase_aligned_location(location, *, pitch=12.0, phase=0.0):
    if (
        len(location) != 2
        or not 0 <= phase < pitch
        or pitch <= 0
        or any(not math.isfinite(v) or v < 0 for v in location)
    ):
        raise ValueError('invalid power-grid phase/location')
    return [round(math.ceil((v - phase) / pitch - 1e-9) * pitch + phase, 6) for v in location]


def power_conflict(rectangle, net, obstacles, spacing=0.0):
    """First other-net obstacle the rectangle touches (or comes within `spacing` of), else None."""
    for obstacle in obstacles:
        if obstacle['net'] == net:
            continue
        box = obstacle['rect']
        if (
            rectangle[0] - spacing <= box[2]
            and rectangle[2] + spacing >= box[0]
            and rectangle[1] - spacing <= box[3]
            and rectangle[3] + spacing >= box[1]
        ):
            return obstacle
    return None


# ---------------------------------------------------------------------------
# Predictive supply-reach model (pure geometry; standard library only).
#
# LibreLane's PDN step contacts a macro supply pin only where a same-net
# top-level Metal5 strap overlaps a Metal4 pin shape (the macro grid's single
# connect rule is "Metal4 Metal5"). The model below reproduces that rule from
# the PDN parameters and the macro LEF, so an unreachable supply is reported
# before the container flow starts. It was calibrated against the real
# pdngen/check_power_grid behaviour; see docs/guides/macros.md.
# ---------------------------------------------------------------------------
PIN_LAYER = 'Metal4'
STRAP_LAYER = 'Metal5'
#: Smallest Metal4-pin / Metal5-strap contact (um, both directions) that
#: OpenROAD turns into a Via4 (calibrated; see docs/guides/macros.md).
MIN_CONTACT_UM = 0.8
#: Smallest same-net pin/strap overlap (um, both directions) known to leave pdngen's macro grid non-empty (native evidence below).
MACRO_GRID_MIN_OVERLAP_UM = 0.165
#: PDN-0179 ("Unable to repair all channels"). pdngen leaves a *channel* between a macro's Metal4 PDN fence (macro_obstructions)
#: and a core edge. The stdcell grid then has to fit its own strap group into that sliver next to the straps already there, and
#: fails when it cannot. Whether it does depends on the strap phase, so the failure is not monotonic in the gap. Measured on the
#: fenced flow (tests/test_pdn_channel_configs.py; ~/mg/final-round/W4-pdn/sweep_{orig,tt,big}_fence.jsonl): failures occur for
#: fence gaps from below zero (the left edge) up to 5.9 um (orig top edge), 1.4 um (TinyTapeout-like 346.64 x 325.36 die and pitch 16 /
#: offset 5 die). No gap below the clearance is safe, so channel_bounds has no free window and
#: clearance = n x width + (n-1) x spacing of the nominal strap group (the larger of the horizontal/vertical straps) + halo / 2 + 0.5 um
#: (9.2 um for the default 3-net 1.6/1.7 um PDN). The bound is validated for 1.6/1.7 um straps and a 1 um halo only: a 2 um / 2 um strap
#: group could not be calibrated with the probe harness (it fails at every gap there) and is covered by the native alt_pitch case only.
CHANNEL_NO_FREE_UM = float('-inf')  # no free window: fences reaching the core edge fail too
CHANNEL_CLEARANCE_EXTRA_UM = 0.5
CHANNEL_CLEARANCE_UM = 9.2  # reference value of the default PDN (channel_bounds computes it for any grid)
ORIENTATIONS = ('N', 'S', 'FN', 'FS', 'W', 'E', 'FW', 'FE')
QUARTER_TURNS = ('W', 'E', 'FW', 'FE')
LOCATION_GRID_UM = 0.005
_EPS = 1e-9


class PowerReachError(ValueError):
    """A macro supply pin will not reach a same-net top-level strap."""

    def __init__(self, message, findings=()):
        super().__init__(message)
        self.findings = list(findings)


def placed_size(size, orientation):
    """(width,height) of the placed bounding box: quarter turns swap the macro's sides."""
    if orientation not in ORIENTATIONS:
        raise ValueError(f'unsupported orientation {orientation}')
    return (size[1], size[0]) if orientation in QUARTER_TURNS else (size[0], size[1])


def transform_rect(rect, width, height, orientation):
    """Macro-local [x0,y0,x1,y1] -> placed-bbox-relative rectangle.

    DEF semantics, checked against OpenDB placed pin geometry (tests/test_pdn_orientations.py):
    S rotates 180 degrees, FN mirrors about the vertical axis, FS about the horizontal axis,
    W (R90) maps (x,y)->(H-y,x), E (R270) (x,y)->(y,W-x), FW (MXR90) (x,y)->(y,x) and
    FE (MYR90) (x,y)->(H-y,W-x). The unplaced cell occupies [0,0,width,height]; the placed
    bbox is [0,0,width,height] or, for quarter turns, [0,0,height,width].
    """
    if orientation not in ORIENTATIONS:
        raise ValueError(f'unsupported orientation {orientation}')
    x0, y0, x1, y1 = (float(v) for v in rect)
    if orientation == 'N':
        xs, ys = (x0, x1), (y0, y1)
    elif orientation == 'S':
        xs, ys = (width - x0, width - x1), (height - y0, height - y1)
    elif orientation == 'FN':
        xs, ys = (width - x0, width - x1), (y0, y1)
    elif orientation == 'FS':
        xs, ys = (x0, x1), (height - y0, height - y1)
    elif orientation == 'W':
        xs, ys = (height - y0, height - y1), (x0, x1)
    elif orientation == 'E':
        xs, ys = (y0, y1), (width - x0, width - x1)
    elif orientation == 'FW':
        xs, ys = (y0, y1), (x0, x1)
    else:
        xs, ys = (height - y0, height - y1), (width - x0, width - x1)
    return [min(xs), min(ys), max(xs), max(ys)]


def place_rect(rect, width, height, orientation, location):
    """Rectangle in die coordinates; `location` is the placed bbox lower-left."""
    x0, y0, x1, y1 = transform_rect(rect, width, height, orientation)
    return [x0 + location[0], y0 + location[1], x1 + location[0], y1 + location[1]]


def core_area(die, site, margins=(12, 12, 4, 4)):
    """LibreLane absolute-sizing core: die minus site-multiple margins, snapped.

    `site` is (width,height) of the standard-cell site; `margins` are the
    LEFT/RIGHT/BOTTOM/TOP_MARGIN_MULT defaults (12/12/4/4 sites/rows).
    Columns snap down to whole sites from the left, rows to whole rows from
    the bottom, which is what OpenROAD's initialize_floorplan reports.
    """
    sw, sh = site
    left, right, bottom, top = margins
    x0 = left * sw
    y0 = bottom * sh
    x1 = x0 + math.floor(round((die[2] - right * sw - x0) / sw, 6)) * sw
    y1 = y0 + math.floor(round((die[3] - top * sh - y0) / sh, 6)) * sh
    if not (x1 > x0 and y1 > y0):
        raise ValueError('die too small for the standard-cell core margins')
    return [round(v, 6) for v in (x0, y0, x1, y1)]


class PdnGrid:
    """Top-level stdcell PDN: Metal5 horizontal and Metal4 vertical straps.

    Strap centres (verified against a real GeneratePDN database):
    centre = core origin + offset + k*pitch + i*(width+spacing), where i is the
    index in [primary power, ground, *secondary power] and straps span the
    core. Only straps wholly inside the core exist.
    """

    def __init__(
        self,
        core,
        power_nets,
        ground,
        *,
        hpitch,
        hoffset,
        vpitch,
        voffset,
        hwidth=1.6,
        hspacing=1.7,
        vwidth=1.6,
        vspacing=1.7,
        halo=1.0,
    ):
        if len(core) != 4 or not core[2] > core[0] or not core[3] > core[1]:
            raise ValueError('invalid core area')
        if not power_nets:
            raise ValueError('a PDN grid needs at least one power net')
        self.core = tuple(float(v) for v in core)
        self.nets = [power_nets[0], ground, *power_nets[1:]]
        if len(set(self.nets)) != len(self.nets):
            raise ValueError('PDN power and ground nets must be distinct')
        self.hpitch, self.hoffset, self.hwidth, self.hspacing = hpitch, hoffset, hwidth, hspacing
        self.vpitch, self.voffset, self.vwidth, self.vspacing = vpitch, voffset, vwidth, vspacing
        for pitch, width, spacing in ((hpitch, hwidth, hspacing), (vpitch, vwidth, vspacing)):
            if pitch <= 0 or width <= 0 or spacing < 0:
                raise ValueError('invalid PDN pitch/width/spacing')
            if len(self.nets) * (width + spacing) - spacing > pitch + _EPS:
                raise ValueError('PDN nets do not fit in one strap pitch')
        self.halo = float(halo)
        self._cache = {}

    @classmethod
    def from_config(cls, cfg, core):
        """Build from a LibreLane config dict; the pitch/offset keys are mandatory."""
        for key in ('PDN_HPITCH', 'PDN_HOFFSET', 'PDN_VPITCH', 'PDN_VOFFSET', 'VDD_NETS', 'GND_NETS'):
            if key not in cfg:
                raise ValueError(f'config lacks {key}; the PDN grid cannot be predicted')
        grounds = set(cfg['GND_NETS'])
        if len(grounds) != 1:
            raise ValueError('exactly one common ground net is required to predict the PDN')
        return cls(
            core,
            list(cfg['VDD_NETS']),
            next(iter(grounds)),
            hpitch=float(cfg['PDN_HPITCH']),
            hoffset=float(cfg['PDN_HOFFSET']),
            vpitch=float(cfg['PDN_VPITCH']),
            voffset=float(cfg['PDN_VOFFSET']),
            hwidth=float(cfg.get('PDN_HWIDTH', 1.6)),
            hspacing=float(cfg.get('PDN_HSPACING', 1.7)),
            vwidth=float(cfg.get('PDN_VWIDTH', 1.6)),
            vspacing=float(cfg.get('PDN_VSPACING', 1.7)),
            halo=max(float(cfg.get('PDN_HORIZONTAL_HALO', 1.0)), float(cfg.get('PDN_VERTICAL_HALO', 1.0))),
        )

    def straps(self, layer=None, net=None):
        """[(net, [x0,y0,x1,y1]), ...] for the strap layer (horizontal) or the pin layer (vertical); default: the strap layer."""
        strap, pin = _A['strap_layer'], _A['pin_layer']
        if layer is None:
            layer = strap
        if layer not in (strap, pin):
            raise ValueError(f'only {pin}/{strap} straps are modelled')
        key = (layer, net)
        if key in self._cache:
            return self._cache[key]
        cx0, cy0, cx1, cy1 = self.core
        horizontal = layer == strap
        pitch, offset, width, spacing = (
            (self.hpitch, self.hoffset, self.hwidth, self.hspacing)
            if horizontal
            else (self.vpitch, self.voffset, self.vwidth, self.vspacing)
        )
        lo, hi = (cy0, cy1) if horizontal else (cx0, cx1)
        out = []
        for i, name in enumerate(self.nets):
            if net is not None and name != net:
                continue
            k = 0
            while True:
                centre = lo + offset + k * pitch + i * (width + spacing)
                if centre + width / 2 > hi + _EPS:
                    break
                if centre - width / 2 >= lo - _EPS:
                    a, b = centre - width / 2, centre + width / 2
                    out.append((name, [cx0, a, cx1, b] if horizontal else [a, cy0, b, cy1]))
                k += 1
        out.sort(key=lambda s: (s[1][1], s[1][0]))
        self._cache[key] = out
        return out


def overlap(a, b):
    """(dx,dy) overlap extents of two rectangles, 0 when disjoint."""
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])), max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def _drop_collinear(pts):
    """Remove one vertex at a time that lies on a straight run with both neighbours (duplicates included)."""
    pts = list(pts)
    while len(pts) > 4:
        n = len(pts)
        for i, p in enumerate(pts):
            a, b = pts[i - 1], pts[(i + 1) % n]
            if (abs(a[0] - p[0]) <= _EPS and abs(p[0] - b[0]) <= _EPS) or (
                abs(a[1] - p[1]) <= _EPS and abs(p[1] - b[1]) <= _EPS
            ):
                del pts[i]
                break
        else:
            break
    return pts


def rectilinear_rects(points):
    """Exact rectangle decomposition of a rectilinear LEF POLYGON (horizontal slabs).

    A polygon with an odd number of vertices is rectilinear only if two consecutive edges are collinear (the
    sky130A generator writes keep-out rings as a frame joined by a zero-width slit). With the technology setting
    `accept_degenerate_polygons` (sky130A) the collinear vertices are dropped first; GF180 keeps rejecting such a
    polygon. A polygon that is still odd, too short or not rectilinear is rejected."""
    pts = [(float(x), float(y)) for x, y in points]
    if len(pts) % 2 and _A['accept_degenerate_polygons']:
        pts = _drop_collinear(pts)
    if len(pts) < 4 or len(pts) % 2:
        raise ValueError('malformed rectilinear polygon')
    edges = []
    for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
        if abs(ax - bx) > _EPS and abs(ay - by) > _EPS:
            raise ValueError('non-rectilinear polygon')
        if abs(ax - bx) <= _EPS and abs(ay - by) > _EPS:
            edges.append((ax, min(ay, by), max(ay, by)))
    ys = sorted({round(y, 6) for _, y in pts})
    rects = []
    for y0, y1 in zip(ys, ys[1:]):
        mid = (y0 + y1) / 2
        xs = sorted(x for x, lo, hi in edges if lo < mid < hi)
        for a, b in zip(xs[0::2], xs[1::2]):
            if (
                rects
                and abs(rects[-1][0] - a) <= _EPS
                and abs(rects[-1][2] - b) <= _EPS
                and abs(rects[-1][3] - y0) <= _EPS
            ):
                rects[-1][3] = y1
            else:
                rects.append([a, y0, b, y1])
    return rects


def parse_lef(text):
    """{'size':(w,h),'pins':{name:{'use':..., 'shapes':[(layer,rect)]}},'obs':[(layer,rect)]}.

    Only what supply prediction needs: macro size, supply-pin shapes (RECT
    and rectilinear POLYGON) and obstructions.
    """
    size = re.search(r'\bSIZE\s+([-+\d.eE]+)\s+BY\s+([-+\d.eE]+)', text)
    if not size:
        raise ValueError('LEF has no SIZE')

    def shapes(body):
        layer = None
        out = []
        for statement in body.split(';'):
            words = statement.split()
            if not words:
                continue
            if words[0] == 'LAYER' and len(words) > 1:
                layer = words[1]
            elif words[0] == 'RECT' and layer and len(words) >= 5:
                x0, y0, x1, y1 = (float(v) for v in words[-4:])
                out.append((layer, [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]))
            elif words[0] == 'POLYGON' and layer:
                nums = [float(v) for v in words[1:]]
                if len(nums) >= 8 and len(nums) % 2 == 0:
                    for rect in rectilinear_rects(list(zip(nums[0::2], nums[1::2]))):
                        out.append((layer, rect))
        return out

    pins = {}
    for match in re.finditer(r'^[ \t]*PIN\s+(\S+)\s*\n(.*?)^[ \t]*END\s+\1\s*$', text, re.S | re.M):
        body = match.group(2)
        use = re.search(r'\bUSE\s+(\w+)', body)
        ports = re.findall(r'\bPORT\b(.*?)\bEND\b', body, re.S)
        pins[match.group(1)] = dict(
            use=use.group(1).upper() if use else None, shapes=[s for port in ports for s in shapes(port)]
        )
    obs = []
    for match in re.finditer(r'^[ \t]*OBS\b(.*?)^[ \t]*END\b', text, re.S | re.M):
        obs += shapes(match.group(1))
    return dict(size=(float(size.group(1)), float(size.group(2))), pins=pins, obs=obs)


def metal4_extent(lef):
    """Bounding box of every PDN-pin-layer (Metal4 on GF180) pin and obstruction shape of a macro, or None."""
    pin = _A['pin_layer']
    rects = [r for data in lef['pins'].values() for layer, r in data['shapes'] if layer == pin]
    rects += [r for layer, r in lef.get('obs', []) if layer == pin]
    if not rects:
        return None
    return [
        min(r[0] for r in rects),
        min(r[1] for r in rects),
        max(r[2] for r in rects),
        max(r[3] for r in rects),
    ]


_EDGE_AXIS = {'left': ('x', 1), 'bottom': ('y', 1), 'right': ('x', -1), 'top': ('y', -1)}


def channel_bounds(grid, edge=None):
    """(free_um, clearance_um) for the distance from a macro's PDN fence to a core edge.

    The fence (macro_obstructions) is the obstruction pdngen sees; the channel is the sliver between it and the core
    edge. Measured with the fence in place (tests/test_pdn_channel_configs.py), PDN-0179 occurs for fence gaps from well below
    zero (a fence reaching past the left core edge fails too) up to a few um, and for a wide strap group (2 um straps, 2 um halo)
    up to the strap group width, so no gap below `clearance_um` is safe: free is minus infinity and
    clearance = n x width + (n-1) x spacing (the larger of the horizontal and vertical straps) + halo / 2 + 0.5 um.
    The edge argument is accepted for callers that want per-edge bounds; the rule is the same for all four edges.
    """
    n = len(grid.nets)
    group = max(n * grid.hwidth + (n - 1) * grid.hspacing, n * grid.vwidth + (n - 1) * grid.vspacing)
    return CHANNEL_NO_FREE_UM, round(group + grid.halo / 2 + CHANNEL_CLEARANCE_EXTRA_UM, 6)


def _fence_gaps(grid, inst):
    """{edge: gap}: distance from the macro's PDN fence to each core edge."""
    ((_, fence),) = macro_obstructions(grid, [inst])
    cx0, cy0, cx1, cy1 = grid.core
    return dict(left=fence[0] - cx0, right=cx1 - fence[2], bottom=fence[1] - cy0, top=cy1 - fence[3])


def channel_findings(grid, instances, *, clearance_um=None, free_um=None):
    """Macros whose PDN fence leaves a PDN-0179 channel at a core edge, plus Metal4 shapes outside the core.

    One finding per instance and core edge whose fence gap lies strictly between `free_um` and `clearance_um`
    (default channel_bounds). `gap_um` is the fence gap, `m4_gap_um` the gap of the placed Metal4 extent, `shape` that extent.
    """
    out = []
    cx0, cy0, cx1, cy1 = grid.core
    for inst in instances:
        extent = metal4_extent(inst['lef'])
        if extent is None:
            continue
        width, height = inst['lef']['size']
        x0, y0, x1, y1 = shape = place_rect(extent, width, height, inst['orientation'], inst['location'])
        fence = _fence_gaps(grid, inst)
        for edge, m4gap in (('left', x0 - cx0), ('right', cx1 - x1), ('bottom', y0 - cy0), ('top', cy1 - y1)):
            gap = fence[edge]
            bounds = channel_bounds(grid, edge)
            free = bounds[0] if free_um is None else free_um
            clear = bounds[1] if clearance_um is None else clearance_um
            if m4gap < -_EPS or free + _EPS < gap < clear - _EPS:
                out.append(
                    dict(
                        instance=inst['name'],
                        edge=edge,
                        gap_um=round(gap, 6),
                        m4_gap_um=round(m4gap, 6),
                        shape=[round(v, 6) for v in shape],
                        free_um=free,
                        clearance_um=clear,
                        message=f"{inst['name']}: Metal4 shape {[round(v, 3) for v in shape]} is {m4gap:.3f} um from the "
                        f"core {edge} edge (PDN fence {gap:.3f} um); "
                        + (
                            "it lies outside the core"
                            if m4gap < 0
                            else f"a fence gap below {clear:g} um leaves a PDN channel that pdngen may fail to repair (PDN-0179)"
                        ),
                    )
                )
    return out


def channel_warnings(grid, instances, *, clearance_um=None):
    """Messages of channel_findings (kept for callers that only print)."""
    return [f['message'] for f in channel_findings(grid, instances, clearance_um=clearance_um)]


class ChannelRepairError(PowerReachError):
    """A macro's Metal4 shapes leave a core-edge channel that pdngen cannot be trusted to repair (PDN-0179)."""


def nearest_safe_location(grid, instance, *, predicate=None, clearance_um=None, free_um=None):
    """Nearest [x,y] (0.005 um grid) with no channel finding and `predicate(trial)` true, or None.

    Candidates move one axis to the gap of exactly `clearance_um` (away from
    the edge) (the flush target only exists with a free window), for every violated edge, and
    pairs of those moves; the displacement is the Manhattan distance.
    """
    x, y = instance['location']
    moves = {'x': [0.0], 'y': [0.0]}
    for f in channel_findings(grid, [instance], clearance_um=clearance_um, free_um=free_um):
        axis, sign = _EDGE_AXIS[f['edge']]
        free = f['free_um'] if free_um is None else free_um
        clear = f['clearance_um'] if clearance_um is None else clearance_um
        for target in (clear + LOCATION_GRID_UM, free - 0.05) if free >= 0 else (clear + LOCATION_GRID_UM,):
            moves[axis].append(sign * (target - f['gap_um']))
    best = None
    for dx in moves['x']:
        for dy in moves['y']:
            location = [_snap(x + dx), _snap(y + dy)]
            if location[0] < 0 or location[1] < 0:
                continue
            trial = dict(instance, location=location)
            if channel_findings(grid, [trial], clearance_um=clearance_um, free_um=free_um):
                continue
            if predicate is not None and not predicate(trial):
                continue
            distance = abs(location[0] - x) + abs(location[1] - y)
            if best is None or distance < best[0] - _EPS:
                best = (distance, location)
    return best[1] if best else None


def check_channels(grid, instances, *, clearance_um=None, free_um=None, predicate=None):
    """Raise ChannelRepairError naming instance, Metal4 shape, edge and nearest safe location."""
    findings = channel_findings(grid, instances, clearance_um=clearance_um, free_um=free_um)
    if not findings:
        return []
    by_name = {i['name']: i for i in instances}
    lines = []
    for f in findings:
        safe = nearest_safe_location(
            grid, by_name[f['instance']], predicate=predicate, clearance_um=clearance_um, free_um=free_um
        )
        f['nearest_safe_location'] = safe
        f['reason'] = f['message']
        lines.append(
            f"{f['instance']}: Metal4 shape {f['shape']} is {f['m4_gap_um']:.3f} um from the core {f['edge']} edge, its PDN fence "
            f"{f['gap_um']:.3f} um (allowed: fence gap >= {f['clearance_um']:g} um); nearest safe location "
            + (str(safe) if safe else 'none found')
        )
    raise ChannelRepairError(
        'PDN channel repair (PDN-0179) is predicted to fail; the flow was not started: ' + '; '.join(lines),
        findings,
    )


def _nearest_strap(grid, net, rects):
    best = None
    for name, strap in grid.straps(_A['strap_layer'], net):
        for rect in rects:
            gap = max(strap[1] - rect[3], rect[1] - strap[3], 0.0)
            if best is None or gap < best[0] - _EPS:
                best = (gap, strap)
    return best


def overlap_area(a, b):
    dx, dy = overlap(a, b)
    return dx * dy


def own_m5(inst):
    """Placed strap-layer (Metal5 on GF180) shapes (pins and obstructions) of one macro instance."""
    width, height = inst['lef']['size']
    strap = _A['strap_layer']
    shapes = [
        r for data in inst['lef']['pins'].values() for metal_name, r in data['shapes'] if metal_name == strap
    ]
    shapes += [r for metal_name, r in inst['lef'].get('obs', []) if metal_name == strap]
    return [place_rect(r, width, height, inst['orientation'], inst['location']) for r in shapes]


def predict_supply_reach(grid, instances, *, min_contact_um=None):
    """One finding per instance supply pin: does a same-net Metal5 strap contact it?

    `instances`: iterable of dicts with `name`, `lef` (parse_lef output),
    `location` ([x,y] of the placed bbox lower-left), `orientation` and
    `nets` (macro pin -> top-level net). A pin is reached when some Metal4
    shape overlaps a strap of ITS OWN net by at least `min_contact_um` in both
    directions; overlap with another net's strap never counts (no bridge may
    join two domains). Straps are the ones that survive the macros' own Metal5
    shapes (see supply_straps). A pin whose only shapes are on Metal3 is never
    direct (`m3_rects` lists them for the bridge); a pin with a Metal5 shape or
    any other layer is unsupported and says so.
    """
    min_contact_um = _A['min_contact_um'] if min_contact_um is None else min_contact_um
    pin_layer, strap_layer, lower_layer = _A['pin_layer'], _A['strap_layer'], _A['lower_layer']
    supported = (pin_layer, lower_layer)
    findings = []
    straps_by_net = {}

    def straps(net):
        if net not in straps_by_net:
            straps_by_net[net] = supply_straps(grid, instances, strap_layer, net)
        return straps_by_net[net]

    for inst in instances:
        width, height = inst['lef']['size']
        for pin, net in sorted(inst['nets'].items()):
            data = inst['lef']['pins'].get(pin)
            if data is None or data['use'] not in ('POWER', 'GROUND'):
                continue

            def placed(layer):
                return [
                    place_rect(r, width, height, inst['orientation'], inst['location'])
                    for metal_name, r in data['shapes']
                    if metal_name == layer
                ]

            rects = placed(pin_layer)
            m3 = placed(lower_layer)
            layers = sorted({layer for layer, _ in data['shapes']}) or ['none']
            item = dict(
                instance=inst['name'],
                pin=pin,
                net=net,
                reached=False,
                contacts=[],
                pin_rects=rects,
                m3_rects=m3,
            )
            if net not in grid.nets:
                item['reason'] = f'net {net} is not a PDN supply net'
            elif set(layers) - set(supported):
                item['reason'] = (
                    f'unsupported supply pin layer(s) {", ".join(sorted(set(layers) - set(supported)))} (layers: {", ".join(layers)}); '
                    f'supply pins are contacted on {pin_layer} (directly) or {lower_layer} (through a {_A["lower_cut"]}/{_A["pin_cut"]} bridge, macro_power_bridges)'
                )
            elif any(overlap_area(r, m5) > _EPS for r in rects for m5 in own_m5(inst)):
                item['reason'] = (
                    f'{pin_layer} supply pin overlaps a {strap_layer} obstruction of its own macro: pdngen aborts with '
                    f'PDN-0006 ("blocked by obstructions on {strap_layer}"), unsupported'
                )
                item['pdn0006'] = True
            elif not rects:
                item['reason'] = (
                    (
                        f'pin has no {pin_layer} shape (layers: {", ".join(layers)}); a {lower_layer} supply pin is contacted only through '
                        f'a {_A["lower_cut"]}/{_A["pin_cut"]} bridge (enable macro_power_bridges)'
                    )
                    if m3
                    else f'pin has no {pin_layer} shape (layers: {", ".join(layers)})'
                )
            else:
                for _, strap in straps(net):
                    for rect in rects:
                        dx, dy = overlap(rect, strap)
                        if dx >= min_contact_um - _EPS and dy >= min_contact_um - _EPS:
                            item['contacts'].append(
                                dict(strap=strap, overlap_um=[round(dx, 6), round(dy, 6)])
                            )
                item['reached'] = bool(item['contacts'])
                if not item['reached']:
                    nearest = None
                    for name, strap in straps(net):
                        for rect in rects:
                            gap = max(strap[1] - rect[3], rect[1] - strap[3], 0.0)
                            if nearest is None or gap < nearest[0] - _EPS:
                                nearest = (gap, strap)
                    if nearest is None:
                        item['reason'] = f'no {net} {strap_layer} strap exists inside the core'
                    else:
                        item['nearest_strap'] = nearest[1]
                        item['gap_um'] = round(nearest[0], 6)
                        item['reason'] = (
                            f'no {net} {strap_layer} strap overlaps the {pin_layer} pin by >= {min_contact_um} um; '
                            f'nearest {net} strap y[{nearest[1][1]:.3f},{nearest[1][3]:.3f}] is {nearest[0]:.3f} um away'
                        )
            findings.append(item)
    return findings


def check_supply_reach(grid, instances, *, min_contact_um=None):
    """Raise PowerReachError naming every unreached instance/pin; else return findings."""
    findings = predict_supply_reach(grid, instances, min_contact_um=min_contact_um)
    if not findings:
        raise PowerReachError(
            'no supply pin geometry found to check; every macro needs POWER/GROUND pin shapes in its LEF'
        )
    bad = [f for f in findings if not f['reached']]
    if bad:
        lines = [f"{f['instance']}/{f['pin']} (net {f['net']}): {f['reason']}" for f in bad]
        raise PowerReachError(
            'macro supply pin(s) will not reach the top-level PDN before the flow starts: '
            + '; '.join(lines),
            bad,
        )
    return findings


#: Edge-bridge defaults, shared by the in-container bridge stage and its prediction.
BRIDGE_EDGE_UM = 25.0
BRIDGE_MIN_COLUMN_UM = 100.0
#: Keep-out around a bridge: other-net Metal4 must stay this far away (Metal4 spacing, rounded up),
#: and the bridge's Via4 must not overlap the Via4 of a same-net PDN strap crossing the same rail.
#: A native run with the via on top of a strap via gave a Magic/KLayout XOR difference (the two
#: tools resolve overlapping, offset cut arrays differently), although both DRC engines were clean.
BRIDGE_SPACING_UM = 0.5
BRIDGE_VIA_KEEPOUT_UM = 0.6


def _cut_interval(strap, cut):
    """Pieces of a Metal4 (vertical) or Metal5 (horizontal) strap left after a rectangular obstruction removes what it touches."""
    if not (
        cut[0] < strap[2] - _EPS
        and cut[2] > strap[0] + _EPS
        and cut[1] < strap[3] - _EPS
        and cut[3] > strap[1] + _EPS
    ):
        return [strap]
    pieces = []
    if strap[2] - strap[0] > strap[3] - strap[1]:  # horizontal strap: cut along x
        if cut[0] > strap[0] + _EPS:
            pieces.append([strap[0], strap[1], cut[0], strap[3]])
        if cut[2] < strap[2] - _EPS:
            pieces.append([cut[2], strap[1], strap[2], strap[3]])
        return pieces
    if cut[1] > strap[1] + _EPS:
        pieces.append([strap[0], strap[1], strap[2], cut[1]])
    if cut[3] < strap[3] - _EPS:
        pieces.append([strap[0], cut[3], strap[2], strap[3]])
    return pieces


def macro_layer_cuts(grid, instances, layer):
    """Placed macro shapes on `layer` (pins and obstructions) grown by the PDN halo: what pdngen removes from straps of that layer."""
    cuts = []
    for inst in instances:
        width, height = inst['lef']['size']
        shapes = [
            r
            for data in inst['lef']['pins'].values()
            for metal_name, r in data['shapes']
            if metal_name == layer
        ]
        shapes += [r for metal_name, r in inst['lef'].get('obs', []) if metal_name == layer]
        for rect in shapes:
            x0, y0, x1, y1 = place_rect(rect, width, height, inst['orientation'], inst['location'])
            cuts.append([x0 - grid.halo, y0 - grid.halo, x1 + grid.halo, y1 + grid.halo])
    return cuts


def supply_straps(grid, instances, layer, net=None):
    """[(net, rect)] of the straps of `layer` that survive the macro shapes on that layer.

    Metal5 straps are trimmed by macro Metal5 pin/obstruction shapes grown by the halo,
    exactly as the Metal4 straps are by Metal4 shapes. Shapes are taken one by one
    (never as one bounding box), so the model cuts no more than pdngen does.
    """
    cuts = macro_layer_cuts(grid, instances, layer)
    if (
        layer == _A['pin_layer']
    ):  # the PDN obstruction MG puts around every macro (macro_obstructions) removes Metal4 straps too
        cuts += [
            [
                b[0] - _A['obstruction_spacing_um'][1],
                b[1] - _A['obstruction_spacing_um'][1],
                b[2] + _A['obstruction_spacing_um'][1],
                b[3] + _A['obstruction_spacing_um'][1],
            ]
            for _, b in macro_obstructions(grid, instances)
        ]
    out = []
    for name, strap in grid.straps(layer, net):
        pieces = [list(strap)]
        for cut in cuts:
            pieces = [q for piece in pieces for q in _cut_interval(piece, cut)]
        out += [(name, q) for q in pieces]
    return out


def _touch(a, b, tol=1e-6):
    """Do two rectangles overlap or abut (share an edge or corner)?"""
    return a[0] <= b[2] + tol and b[0] <= a[2] + tol and a[1] <= b[3] + tol and b[1] <= a[3] + tol


def adopt_connected_metal(items):
    """Give macro obstruction metal the net of the supply pin it is part of.

    Only used when the technology setting `adopt_connected_obstructions` is on (sky130A; GF180 never adopts, see
    `active_settings`). `items` are the pin-layer shapes of ONE macro instance: dicts with `rect`, `kind` and `net`.
    `kind` is 'pin' for a supply pin shape (net = its top-level net), 'obs' for an obstruction shape of the macro LEF
    (net None) and 'signal' for a signal-pin shape (net None). Obstruction metal that overlaps or abuts a supply pin
    shape on the same layer is that pin's own metal (the sky130A exporter writes the plate around a supply band as pin
    halo plus obstruction strips), so it can never short a same-net bridge. Signal pins are never adopted and never
    connect anything: a signal pin touching a supply pin stays a conflict. Obstruction metal connected to the supply
    pins of two different nets keeps net None. Returns new dicts; the input is not modified.
    """
    n = len(items)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        if items[i].get('kind') == 'signal':
            continue
        for j in range(i + 1, n):
            if items[j].get('kind') != 'signal' and _touch(items[i]['rect'], items[j]['rect']):
                parent[find(i)] = find(j)
    nets = {}
    for i, item in enumerate(items):
        if item.get('kind') == 'pin' and item.get('net'):
            nets.setdefault(find(i), set()).add(item['net'])
    out = []
    for i, item in enumerate(items):
        owners = nets.get(find(i), set())
        if item.get('net') is None and item.get('kind') == 'obs' and len(owners) == 1:
            item = dict(item, net=next(iter(owners)))
        out.append(item)
    return out


def obstruction_items(items):
    """Per-instance pin-layer shapes as obstacles: adopted into supply nets only where the technology says so."""
    return adopt_connected_metal(items) if _A['adopt_connected_obstructions'] else list(items)


def power_obstacles(grid, instances):
    """Metal4 a bridge must not touch, by net: PDN straps that survive the macro obstructions, macro shapes.

    Metal4 straps are cut where a macro Metal4 shape grown by the PDN halo
    overlaps them. Shapes are taken one by one (never as one bounding box), so
    the model cuts no more than pdngen does and may only over-report conflicts.
    Macro supply pins carry their net (own-net shapes never conflict); signal-pin
    shapes are `kind` 'signal' and obstruction shapes `kind` 'obs', both with no net.
    """
    out = [
        dict(net=net, rect=list(q), kind='pdn') for net, q in supply_straps(grid, instances, _A['pin_layer'])
    ]
    for inst in instances:
        width, height = inst['lef']['size']
        local = []
        for pin, data in inst['lef']['pins'].items():
            net = inst['nets'].get(pin) if data['use'] in ('POWER', 'GROUND') else None
            local += [
                dict(
                    net=net,
                    kind='pin' if net else 'signal',
                    rect=place_rect(r, width, height, inst['orientation'], inst['location']),
                )
                for metal_name, r in data['shapes']
                if metal_name == _A['pin_layer']
            ]
        local += [
            dict(
                net=None, kind='obs', rect=place_rect(r, width, height, inst['orientation'], inst['location'])
            )
            for metal_name, r in inst['lef'].get('obs', [])
            if metal_name == _A['pin_layer']
        ]
        out += obstruction_items(local)
    return out


BRIDGE_STUB_UM = 2.0
BRIDGE_STUB_STEP_UM = 1.0
BRIDGE_STUB_MAX_TRIES = 24
#: Metal3 pins are tied up with a 2 x 2 array of the technology Via3 (0.26 um cut, array pitch 0.65 um so
#: that the 0.36 um array spacing rule holds) inside a 2 um overlap of the pin and the Metal4 extension.
VIA3_PITCH_UM = 0.65
M3_OVERLAP_UM = 2.0


def via3_array(region):
    """Centres of the 2 x 2 Via3 array inside the overlap `region` of a Metal3 pin and a Metal4 extension."""
    cx, cy = (region[0] + region[2]) / 2, (region[1] + region[3]) / 2
    h = _A['via3_pitch_um'] / 2
    return [(round(cx + dx, 6), round(cy + dy, 6)) for dy in (-h, h) for dx in (-h, h)]


def band_extensions(
    band, rails, *, origin_y, top_y, edge_um=BRIDGE_EDGE_UM, overlap_um=1, stub_um=BRIDGE_STUB_UM
):
    """Candidate vertical Metal4 stubs from a horizontal band to a same-net rail beyond it, nearest rail first.

    A band (a supply shape wider than twice its thickness) near the macro bottom or
    top is tied to a rail below or above it; the stub is `stub_um` wide, starts
    `overlap_um` inside the band and is tried at positions along the band from its
    middle outwards (BRIDGE_STUB_STEP_UM apart, at most BRIDGE_STUB_MAX_TRIES). Yields
    (rect, via centre, (rail bottom, rail top)).
    """
    x0, y0, x1, y1 = band
    if x1 - x0 < stub_um + 0.4:
        return
    mid = (x0 + x1) / 2
    starts = [
        x0 + 0.2 + i * BRIDGE_STUB_STEP_UM
        for i in range(int((x1 - x0 - stub_um - 0.4) / BRIDGE_STUB_STEP_UM) + 1)
    ]
    starts.sort(key=lambda sx: (abs(sx + stub_um / 2 - mid), sx))
    directions = []
    if y0 - origin_y <= edge_um:
        directions.append('down')
    if top_y - y1 <= edge_um:
        directions.append('up')
    for direction in directions:
        tries = 0
        for sx in starts:
            if tries >= BRIDGE_STUB_MAX_TRIES:
                break
            xa, xb = sx, sx + stub_um
            if direction == 'down':
                choices = [
                    r
                    for r in rails
                    if r[0] <= xa and xb <= r[2] and r[3] <= y0 and y0 + overlap_um - r[1] <= edge_um
                ]
                if not choices:
                    continue
                r = max(choices, key=lambda r: r[3])
                tries += 1
                yield (xa, r[1], xb, y0 + overlap_um), ((xa + xb) / 2, (r[1] + r[3]) / 2), (r[1], r[3])
            else:
                choices = [
                    r
                    for r in rails
                    if r[0] <= xa and xb <= r[2] and r[1] >= y1 and r[3] - (y1 - overlap_um) <= edge_um
                ]
                if not choices:
                    continue
                r = min(choices, key=lambda r: r[1])
                tries += 1
                yield (xa, y1 - overlap_um, xb, r[3]), ((xa + xb) / 2, (r[1] + r[3]) / 2), (r[1], r[3])


def _extension_reason(label, rect, rail_band, net, obstacles):
    """Why a Metal4 extension may not be used (other-net Metal4 too close, Via4 on a same-net strap via), or None."""
    conflict = power_conflict(rect, net, obstacles, _A['bridge_spacing_um'])
    if conflict:
        return (
            f"{label}: extension {[round(v, 3) for v in rect]} touches "
            f"{conflict['net'] or 'macro'} {_A['pin_layer']} {[round(v, 3) for v in conflict['rect']]}"
        )
    stacked = next(
        (
            o
            for o in obstacles
            if o['net'] == net
            and o.get('kind') == 'pdn'
            and o['rect'][0] - _A['bridge_via_keepout_um'] < rect[2]
            and o['rect'][2] + _A['bridge_via_keepout_um'] > rect[0]
            and o['rect'][1] < rail_band[1]
            and o['rect'][3] > rail_band[0]
        ),
        None,
    )
    if stacked:
        return (
            f"{label}: extension {[round(v, 3) for v in rect]} would put its {_A['pin_cut']} "
            f"on the {_A['pin_cut']} of a same-net {net} PDN {_A['pin_layer']} {[round(v, 3) for v in stacked['rect']]}"
        )
    return None


def bridge_options(
    rects,
    net,
    rails,
    obstacles,
    *,
    origin_y,
    top_y,
    min_column_um=BRIDGE_MIN_COLUMN_UM,
    edge_um=BRIDGE_EDGE_UM,
    pin_layer=None,
):
    """(bridges, reasons): the edge extensions the bridge stage will add for one supply pin.

    This is the single selection rule: the in-container stage calls it with
    database geometry, the prediction with the PDN model. `rects` are the placed
    pin rectangles (um) on `pin_layer` (Metal4, or Metal3 for a Via3 stack),
    `rails` same-net Metal5 rectangles, `obstacles` dicts from power_obstacles.
    A column qualifies when it is taller than `min_column_um` and starts or
    ends within `edge_um` of a macro edge (its extension runs along it to a rail
    between the column and that edge). A band (wider than twice its thickness,
    at least `min_column_um` long, 2 um thick or more) near the bottom or top
    edge is tied to a rail beyond it by a 2 um vertical stub placed where no
    other-net Metal4 is within 0.5 um (see band_extensions).
    """
    pin_layer = _A['pin_layer'] if pin_layer is None else pin_layer
    m3 = pin_layer == _A['lower_layer']
    overlap = _A['m3_overlap_um'] if m3 else 1
    rects = sorted({tuple(round(v, 6) for v in r) for r in rects})
    columns = [
        r
        for r in rects
        if r[3] - r[1] > min_column_um
        and (origin_y <= r[1] <= origin_y + edge_um or top_y - edge_um <= r[3] <= top_y)
    ]
    bands = [
        r
        for r in rects
        if r not in columns
        and r[2] - r[0] > 2 * (r[3] - r[1])
        and r[2] - r[0] >= min_column_um
        and r[3] - r[1] >= BRIDGE_STUB_UM - _EPS
        and (r[1] - origin_y <= edge_um or top_y - r[3] <= edge_um)
    ]
    # A band is usually drawn twice (the pin rectangle and a slightly larger polygon around it): bridge the
    # innermost shape only, so each band gets one stub (two stubs 0.4 um apart gave Via4 spacing violations).
    bands = [
        b
        for b in bands
        if not any(
            o != b
            and o[0] >= b[0] - _EPS
            and o[1] >= b[1] - _EPS
            and o[2] <= b[2] + _EPS
            and o[3] <= b[3] + _EPS
            for o in bands
        )
    ]
    reasons = []
    if not columns and not bands:
        reasons.append(
            f'no {pin_layer} supply column taller than {min_column_um:g} um or band longer than {min_column_um:g} um '
            f'at a macro bottom/top edge (within {edge_um:g} um)'
        )
    bridges = []

    def finish(shape, rect, center, rail):
        option = dict(
            column=list(shape),
            rect_um=[round(v, 6) for v in rect],
            via_xy_um=list(center),
            rail_um=[round(v, 6) for v in rail],
        )
        if m3:
            region = [
                max(shape[0], rect[0]),
                max(shape[1], rect[1]),
                min(shape[2], rect[2]),
                min(shape[3], rect[3]),
            ]
            option.update(stack=_A['lower_layer'], via3_um=via3_array(region))
        return option

    for column in columns:
        try:
            rect, center = edge_extension(
                column, rails, origin_y=origin_y, edge_um=edge_um, top_y=top_y, overlap_um=overlap
            )
        except ValueError as error:
            reasons.append(
                f'column x[{column[0]:.3f},{column[2]:.3f}] y[{column[1]:.3f},{column[3]:.3f}]: {error}'
            )
            continue
        label = f'column x[{column[0]:.3f},{column[2]:.3f}]'
        rail_band = (
            (rect[1], 2 * center[1] - rect[1]) if rect[1] < column[1] else (2 * center[1] - rect[3], rect[3])
        )
        reason = _extension_reason(label, rect, rail_band, net, obstacles)
        if reason:
            reasons.append(reason)
            continue
        bridges.append(finish(column, rect, center, rail_band))
    for band in bands:
        label = f'band x[{band[0]:.3f},{band[2]:.3f}] y[{band[1]:.3f},{band[3]:.3f}]'
        seen = 0
        first = None
        chosen = None
        for rect, center, rail in band_extensions(
            band, rails, origin_y=origin_y, top_y=top_y, edge_um=edge_um, overlap_um=overlap
        ):
            seen += 1
            reason = _extension_reason(label, rect, rail, net, obstacles)
            if reason is None:
                chosen = finish(band, rect, center, rail)
                break
            first = first or reason
        if chosen:
            bridges.append(chosen)
        else:
            reasons.append(
                first
                if seen
                else f'{label}: no same-net {_A["strap_layer"]} rail within {edge_um:g} um beyond the band'
            )
    return bridges, reasons


def plan_supply(grid, instances, *, bridges=None, min_contact_um=None):
    """Classify every supply pin: direct, bridged, unreachable (`unmodelled` stays empty).

    `bridges` is None when the flow has no bridge stage (then a pin without
    direct contact is unreachable) or a dict with `min_column_um` / `edge_um`.
    Macro Metal5 shapes are modelled (they trim the straps, see supply_straps),
    so every pin has an exact classification; a supply pin on Metal5 or any layer
    other than Metal4/Metal3 is `unreachable` with an `unsupported` reason.
    """
    findings = predict_supply_reach(grid, instances, min_contact_um=min_contact_um)
    by_name = {i['name']: i for i in instances}
    groups = dict(direct=[], bridged=[], unreachable=[], unmodelled=[])
    obstacles = None
    rails = {}
    for f in findings:
        item = dict(instance=f['instance'], pin=f['pin'], net=f['net'])
        inst = by_name[f['instance']]
        if f['reached']:
            groups['direct'].append(dict(item, contacts=len(f['contacts'])))
        elif (
            bridges is None
            or 'unsupported' in f.get('reason', '')
            or f.get('pdn0006')
            or f['net'] not in grid.nets
        ):
            groups['unreachable'].append(dict(f, **item))
        else:
            if obstacles is None:
                obstacles = power_obstacles(grid, instances)
            if f['net'] not in rails:
                rails[f['net']] = [
                    tuple(s) for _, s in supply_straps(grid, instances, _A['strap_layer'], f['net'])
                ]
            height = placed_size(inst['lef']['size'], inst['orientation'])[1]
            pin_layer = _A['pin_layer'] if f['pin_rects'] else _A['lower_layer']
            options, reasons = bridge_options(
                f['pin_rects'] or f['m3_rects'],
                f['net'],
                rails[f['net']],
                obstacles,
                origin_y=inst['location'][1],
                top_y=inst['location'][1] + height,
                min_column_um=bridges.get('min_column_um', BRIDGE_MIN_COLUMN_UM),
                edge_um=bridges.get('edge_um', BRIDGE_EDGE_UM),
                pin_layer=pin_layer,
            )
            if options:
                groups['bridged'].append(dict(item, direct_reason=f.get('reason'), bridges=options))
            else:
                groups['unreachable'].append(
                    dict(
                        f,
                        **item,
                        reason=f"no direct contact ({f.get('reason')}) and it cannot be bridged: "
                        + '; '.join(reasons),
                    )
                )
    # With the macro fence no Metal4 strap survives inside a macro, so a macro none of whose supply pins is contacted directly has an empty macro
    # grid: pdngen stops in GeneratePDN with PDN-0233 ("macro - uN does not contain any shapes or vias") before the bridge stage can run.
    # (the macro grid is non-empty as soon as some supply pin touches a same-net strap, even by 0.165 um in one direction: the native
    # quarter_bridge case, whose pins overlap by 0.165 um, passed; the native band_far case with no overlap at all did not)
    touching = {
        f['instance']
        for f in predict_supply_reach(grid, instances, min_contact_um=_A['macro_grid_min_overlap_um'])
        if f['reached']
    }
    direct_instances = {i['instance'] for i in groups['direct']} | touching
    for name in sorted({i['instance'] for i in groups['bridged']} - direct_instances):
        for item in [i for i in groups['bridged'] if i['instance'] == name]:
            groups['bridged'].remove(item)
            groups['unreachable'].append(
                dict(
                    instance=name,
                    pin=item['pin'],
                    net=item['net'],
                    reached=False,
                    reason=(
                        f"every supply pin of {name} needs a bridge: pdngen aborts GeneratePDN with PDN-0233 (the macro grid of {name} has no shapes) "
                        f"before the bridge stage runs; at least one pin must contact a same-net Metal5 strap directly"
                    ),
                )
            )
    return groups


def check_supply_plan(grid, instances, *, bridges=None, min_contact_um=None):
    """plan_supply, raising PowerReachError for the pins that neither reach nor can be bridged."""
    groups = plan_supply(grid, instances, bridges=bridges, min_contact_um=min_contact_um)
    if not any(groups.values()):
        raise PowerReachError(
            'no supply pin geometry found to check; every macro needs POWER/GROUND pin shapes in its LEF'
        )
    if groups['unreachable']:
        lines = [f"{f['instance']}/{f['pin']} (net {f['net']}): {f['reason']}" for f in groups['unreachable']]
        raise PowerReachError(
            'macro supply pin(s) will not reach the top-level PDN before the flow starts: '
            + '; '.join(lines),
            groups['unreachable'],
        )
    return groups


# ---------------------------------------------------------------------------
# Partial Via4 hazard (Magic/KLayout XOR slivers) and the macro fence.
#
# pdngen emits two partial Via4 arrays (cut rows 20 nm apart) next to each other where a vertical Metal4 strap piece ends
# 0.33 .. 0.36 um inside a same-net Metal5 strap AND the end lies inside pdngen's macro grid (instance bbox + halo), whose own Via4
# comes on top of the stdcell grid's. Magic merges the pair, KLayout keeps both, so the XOR of the two stream-outs reports slivers on
# layer 41/0 although both DRC engines are clean. It is not specific to quarter turns (unfenced, the upright N orientation shows it at
# 45 of 594 positions) and the end position cannot be predicted: pdngen cuts around each macro shape by the halo plus a per-shape
# spacing of 0.235 .. 0.68 um (not the 0.28 um of the technology file) and lets strap pieces survive in the gaps between the macro's
# own Metal4 shapes.
#
# MG therefore removes the cause. Every macro is fenced with one Metal4 PDN obstruction (`PDN_OBSTRUCTIONS`, macro_obstructions):
# the macro bounding box (united with its Metal4 extent) grown by halo + 0.6 um, which covers pdngen's macro grid and is 0.1 um more than
# the largest measured shape cut. No strap piece survives inside a macro; the pieces end at the fence plus 0.24 .. 0.28 um (measured).
# None of 1,002 fenced pdngen positions (N, W, E, FW, FE; every previously hazardous x and y included) produced the pair, although 258
# ends with an overlap in the 0.33 .. 0.375 um window occurred at the fence. Evidence: tests/test_pdn_via_hazards.py.
# ---------------------------------------------------------------------------
OBSTRUCTION_EXTRA_UM = 0.6
OBSTRUCTION_SPACING_UM = (0.23, 0.29)


def macro_obstructions(grid, instances):
    """[(instance name, [x0,y0,x1,y1])]: the Metal4 PDN obstruction around each macro.

    The macro's placed bounding box (united with its Metal4 extent) grown by halo + 0.6 um. It must cover the macro grid
    of pdngen (instance bbox + halo): strap pieces that end inside it get a second Via4 array from the macro grid.
    `grid` is a PdnGrid or just the macro halo in um."""
    out = []
    margin = (grid if isinstance(grid, (int, float)) else grid.halo) + _A['obstruction_extra_um']
    for inst in instances:
        width, height = placed_size(inst['lef']['size'], inst['orientation'])
        x0, y0 = inst['location']
        x1, y1 = x0 + width, y0 + height
        extent = metal4_extent(inst['lef'])
        if extent is not None:
            ex0, ey0, ex1, ey1 = place_rect(
                extent, *inst['lef']['size'], inst['orientation'], inst['location']
            )
            x0, y0, x1, y1 = min(x0, ex0), min(y0, ey0), max(x1, ex1), max(y1, ey1)
        out.append(
            (
                inst['name'],
                [round(x0 - margin, 6), round(y0 - margin, 6), round(x1 + margin, 6), round(y1 + margin, 6)],
            )
        )
    return out


def _snap(value, grid=LOCATION_GRID_UM):
    return round(round(value / grid) * grid, 6)


def _contact_score(findings, strap_height):
    """Weakest pin's best vertical Metal4/Metal5 overlap, capped at the strap height."""
    score = strap_height
    for f in findings:
        best = max((min(c['overlap_um'][1], strap_height) for c in f['contacts']), default=0.0)
        score = min(score, best)
    return score


def align_location(
    grid,
    instance,
    *,
    axis='y',
    search_um=None,
    step_um=LOCATION_GRID_UM,
    min_contact_um=None,
    tolerance_um=0.05,
    clearance_um=None,
    bridges=None,
    require_bridge=False,
):
    """Nearest placement along `axis` at which every supply pin of `instance` is reached.

    Horizontal Metal5 straps repeat in y with the PDN pitch, so only y can
    change reachability; the search covers one full pitch on both sides of the
    requested location. Candidates whose weakest pin overlaps a strap
    (nearly) as much as the best candidate does form feasible runs; the run
    nearest the request is chosen and its middle returned, so the result never
    sits on the rim of a feasible interval. Positions in the PDN-0179 danger
    zone of any core edge (see channel_findings) are skipped, so a returned
    location is also channel-safe. Returns the new [x,y] or raises PowerReachError when no
    position reaches every pin.
    """
    if axis != 'y':
        raise ValueError('only y alignment can change Metal5 strap contact')
    x, y = instance['location']
    span = search_um if search_um is not None else grid.hpitch
    steps = int(round(span / step_um))
    ladder = [_snap(y + d * step_um) for d in range(-steps, steps + 1)]
    ladder = [v for v in ladder if v >= 0]
    scores = []
    reachable = 0
    for candidate in ladder:
        trial = dict(instance, location=[x, candidate])
        findings = predict_supply_reach(grid, [trial], min_contact_um=min_contact_um)
        if bridges is None:
            ok = bool(findings) and all(f['reached'] for f in findings)
            score = _contact_score(findings, grid.hwidth) if ok else None
        else:
            groups = plan_supply(grid, [trial], bridges=bridges, min_contact_um=min_contact_um)
            ok = (
                any(groups.values())
                and not groups['unreachable']
                and not (require_bridge and not groups['bridged'])
            )
            score = _contact_score([f for f in findings if f['reached']], grid.hwidth) if ok else None
        if ok:
            reachable += 1
            clear = not channel_findings(grid, [trial], clearance_um=clearance_um)
            scores.append(score if clear else None)
        else:
            scores.append(None)
    best = max((v for v in scores if v is not None), default=None)
    if best is None and reachable:
        raise PowerReachError(
            f"every y position within {span} um of {y} that reaches the supply pins of {instance['name']} "
            f"puts a Metal4 shape in the PDN-0179 danger zone of a core edge (see channel_bounds: {[channel_bounds(grid, e) for e in ('left', 'right', 'bottom', 'top')]})"
        )
    if best is None:
        raise PowerReachError(
            f"no y position within {span} um of {y} reaches every supply pin of {instance['name']}"
        )
    ok = [v is not None and v >= best - tolerance_um for v in scores]
    order = sorted((i for i, good in enumerate(ok) if good), key=lambda i: (abs(ladder[i] - y), ladder[i]))
    i = order[0]
    lo = hi = i
    while lo > 0 and ok[lo - 1]:
        lo -= 1
    while hi < len(ok) - 1 and ok[hi + 1]:
        hi += 1
    # The middle of the feasible run keeps the most clearance on both sides.
    return [x, _snap((ladder[lo] + ladder[hi]) / 2)]


# ---------------------------------------------------------------------------
# Technology settings. The module is also copied into the OpenROAD container as a stand-alone
# program, so it cannot import mg.pdk_profile: the caller passes the profile's `integration`
# block (see `settings_from_integration`) and the container run receives it in its JSON config.
# The defaults below are the calibrated GF180 values (the constants above).
# ---------------------------------------------------------------------------
_DEFAULTS = dict(
    pin_layer=PIN_LAYER,
    strap_layer=STRAP_LAYER,
    lower_layer='Metal3',
    pin_cut='Via4',
    lower_cut='Via3',
    via_prefix='via4_5_',
    min_contact_um=MIN_CONTACT_UM,
    macro_grid_min_overlap_um=MACRO_GRID_MIN_OVERLAP_UM,
    obstruction_extra_um=OBSTRUCTION_EXTRA_UM,
    obstruction_spacing_um=OBSTRUCTION_SPACING_UM,
    bridge_spacing_um=BRIDGE_SPACING_UM,
    bridge_via_keepout_um=BRIDGE_VIA_KEEPOUT_UM,
    via3_pitch_um=VIA3_PITCH_UM,
    m3_overlap_um=M3_OVERLAP_UM,
    adopt_connected_obstructions=False,
    accept_degenerate_polygons=False,
)
_A = dict(_DEFAULTS)


def settings_from_integration(integration):
    """Flat technology settings from a PDK profile `integration` block (pdn_layers + bridge)."""
    layers = integration['pdn_layers']
    bridge = integration['bridge']
    return dict(
        pin_layer=layers['pin'],
        strap_layer=layers['strap'],
        lower_layer=layers['lower'],
        pin_cut=layers['pin_cut'],
        lower_cut=layers['lower_cut'],
        via_prefix=layers['via_prefix'],
        min_contact_um=float(bridge['min_contact_um']),
        macro_grid_min_overlap_um=float(bridge['macro_grid_min_overlap_um']),
        obstruction_extra_um=float(bridge['obstruction_extra_um']),
        obstruction_spacing_um=tuple(float(v) for v in bridge['obstruction_spacing_um']),
        bridge_spacing_um=float(bridge['spacing_um']),
        bridge_via_keepout_um=float(bridge['via_keepout_um']),
        via3_pitch_um=float(bridge['via3_pitch_um']),
        m3_overlap_um=float(bridge['m3_overlap_um']),
        adopt_connected_obstructions=bool(bridge.get('adopt_connected_obstructions', False)),
        accept_degenerate_polygons=bool(bridge.get('accept_degenerate_polygons', False)),
    )


def configure(settings=None):
    """Select the technology the geometry model and the bridge stage use; None restores GF180 (the default)."""
    _A.clear()
    _A.update(_DEFAULTS)
    if settings:
        unknown = set(settings) - set(_DEFAULTS)
        if unknown:
            raise ValueError('unknown PDN settings: ' + ', '.join(sorted(unknown)))
        _A.update(settings)
    return dict(_A)


def active_settings():
    """The technology settings currently in force (a copy)."""
    return dict(_A)


class configured:
    """Context manager: `with pdn_bridge.configured(settings): ...` restores the previous technology on exit."""

    def __init__(self, settings=None):
        self.settings = settings

    def __enter__(self):
        self.previous = dict(_A)
        configure(self.settings)
        return self

    def __exit__(self, *exc):
        _A.clear()
        _A.update(self.previous)
        return False


def run(config_path):
    import odb
    import subprocess

    cfg = json.loads(Path(config_path).read_text())
    if cfg.get('settings'):
        configure(cfg['settings'])
    pin_layer, strap_layer, lower_layer = _A['pin_layer'], _A['strap_layer'], _A['lower_layer']
    pin_cut, lower_cut = _A['pin_cut'], _A['lower_cut']
    # The stage runs with the run directory as working directory (docker -w); nothing outside it may be read or written.
    root = Path.cwd().resolve()

    def path(key, exists=False):
        p = Path(cfg[key]).resolve()
        if not p.is_relative_to(root):
            raise ValueError('bridge path outside worktree')
        if exists and not p.is_file():
            raise ValueError('bridge input missing')
        return p

    source = path('input_odb', True)
    dest = path('output_odb')
    definition = path('output_def')
    report = path('report')
    db = odb.dbDatabase.create()
    odb.read_db(db, str(source))
    block = db.getChip().getBlock()
    tech = db.getTech()
    unit = block.getDbUnitsPerMicron()
    bridges = []
    failures = []
    via_defs = {}
    via_sites = {}
    obstacles = []
    rejected = []
    power_nets = [n for n in block.getNets() if str(n.getSigType()) in ('POWER', 'GROUND')]
    for net in power_nets:
        for sw in net.getSWires():
            for box in sw.getWires():
                if not box.isVia():
                    if box.getTechLayer().getName() == pin_layer:
                        obstacles.append(
                            dict(
                                net=net.getName(),
                                kind='pdn',
                                rect=[v / unit for v in (box.xMin(), box.yMin(), box.xMax(), box.yMax())],
                            )
                        )
                    continue
                via = box.getBlockVia() or box.getTechVia()
                boxes = list(via.getBoxes())
                vx, vy = box.getViaXY()
                for metal in boxes:
                    if metal.getTechLayer().getName() == pin_layer:
                        obstacles.append(
                            dict(
                                net=net.getName(),
                                kind='pdn',
                                rect=[
                                    (metal.xMin() + vx) / unit,
                                    (metal.yMin() + vy) / unit,
                                    (metal.xMax() + vx) / unit,
                                    (metal.yMax() + vy) / unit,
                                ],
                            )
                        )
                if {b.getTechLayer().getName() for b in boxes} == {pin_layer, pin_cut, strap_layer}:
                    via_defs[via.getName()] = (via, boxes)
                    x, y = box.getViaXY()
                    via_sites[(net.getName(), x, y)] = via
    if not via_defs:
        raise ValueError(f'native parent {pin_cut} definitions missing')
    # Snapshot parent rails before adding any bridges.
    rails = {
        n.getName(): [
            r
            for sw in n.getSWires()
            for r in sw.getWires()
            if not r.isVia() and r.getTechLayer().getName() == strap_layer
        ]
        for n in power_nets
    }

    def placed(inst, box):
        bb = inst.getBBox()
        master = inst.getMaster()
        return placed_master_rect(
            [box.xMin(), box.yMin(), box.xMax(), box.yMax()],
            master.getWidth(),
            master.getHeight(),
            str(inst.getOrient()),
            (bb.xMin(), bb.yMin()),
        )

    for name in cfg['instances']:
        inst = block.findInst(name)
        if not inst:
            raise ValueError('edge bridge instance missing')
        local = []
        for terminal in inst.getITerms():
            supply = str(terminal.getMTerm().getSigType()) in ('POWER', 'GROUND')
            if supply and not terminal.getNet():
                raise ValueError('unconnected macro supply')
            owner = terminal.getNet().getName() if supply else None
            for port in terminal.getMTerm().getMPins():
                for box in port.getGeometry():
                    if not box.isVia() and box.getTechLayer().getName() == pin_layer:
                        local.append(
                            dict(
                                net=owner,
                                kind='pin' if supply else 'signal',
                                rect=[v / unit for v in placed(inst, box)],
                            )
                        )
        for box in inst.getMaster().getObstructions():
            if not box.isVia() and box.getTechLayer().getName() == pin_layer:
                local.append(dict(net=None, kind='obs', rect=[v / unit for v in placed(inst, box)]))
        obstacles += obstruction_items(local)
    min_column = float(cfg.get('min_column_um', BRIDGE_MIN_COLUMN_UM))
    edge_um = float(cfg.get('edge_um', BRIDGE_EDGE_UM))
    direct = []
    for instance_name in cfg['instances']:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', instance_name):
            raise ValueError('invalid macro instance')
        inst = block.findInst(instance_name)
        if not inst:
            raise ValueError('edge bridge instance missing')
        bb = inst.getBBox()
        oy = bb.yMin() / unit
        ty = bb.yMax() / unit
        for terminal in inst.getITerms():
            pin = terminal.getMTerm()
            if str(pin.getSigType()) not in ('POWER', 'GROUND'):
                continue
            net = terminal.getNet()
            if not net:
                raise ValueError('unconnected macro supply pin')
            rects = []
            rects3 = []
            other = set()
            for port in pin.getMPins():
                for box in port.getGeometry():
                    if box.isVia():
                        continue
                    layer = box.getTechLayer().getName()
                    if layer == pin_layer:
                        rects.append([round(v) / unit for v in placed(inst, box)])
                    elif layer == lower_layer:
                        rects3.append([round(v) / unit for v in placed(inst, box)])
                    else:
                        other.add(layer)
            if other:
                raise ValueError(
                    'unsupported supply pin layer(s) '
                    + ', '.join(sorted(other))
                    + ' on '
                    + instance_name
                    + '/'
                    + pin.getName()
                )
            parent = [
                (r.xMin() / unit, r.yMin() / unit, r.xMax() / unit, r.yMax() / unit)
                for r in rails[net.getName()]
            ]
            # The same rule as the prediction: a pin that a same-net rail already
            # overlaps is left alone; only the others receive an edge extension.
            if any(
                overlap(rect, rail)[0] >= _A['min_contact_um'] - _EPS
                and overlap(rect, rail)[1] >= _A['min_contact_um'] - _EPS
                for rect in rects
                for rail in parent
            ):
                direct.append(dict(instance=instance_name, pin=pin.getName(), net=net.getName()))
                continue
            options, reasons = bridge_options(
                rects or rects3,
                net.getName(),
                parent,
                obstacles,
                origin_y=oy,
                top_y=ty,
                min_column_um=min_column,
                edge_um=edge_um,
                pin_layer=pin_layer if rects else lower_layer,
            )
            for reason in reasons:
                if 'touches' in reason:
                    rejected.append(dict(instance=instance_name, pin=pin.getName(), reason=reason))
            if not options:
                raise ValueError(
                    'no safe parent rail reached for '
                    + instance_name
                    + '/'
                    + pin.getName()
                    + ': '
                    + '; '.join(reasons)
                )
            sw = odb.dbSWire.create(net, 'ROUTED')
            for option in options:
                rectangle = option['rect_um']
                center = option['via_xy_um']
                coords = [round(v * unit) for v in rectangle]
                xc, yc = [round(v * unit) for v in center]
                candidates = []
                rail_height = round((option['rail_um'][1] - option['rail_um'][0]) * unit)
                width = coords[2] - coords[0]
                for via, boxes in via_defs.values():
                    m4 = [b for b in boxes if b.getTechLayer().getName() == pin_layer]
                    m5 = [b for b in boxes if b.getTechLayer().getName() == strap_layer]
                    if (
                        m4
                        and m5
                        and max(b.xMax() for b in m4) - min(b.xMin() for b in m4) <= width
                        and max(b.yMax() for b in m5) - min(b.yMin() for b in m5) <= rail_height
                    ):
                        candidates.append(
                            (sum((b.xMax() - b.xMin()) * (b.yMax() - b.yMin()) for b in boxes), via)
                        )
                if not candidates:
                    raise ValueError(f'native {pin_cut} does not fit the edge bridge')
                existing = via_sites.get((net.getName(), xc, yc))
                via = existing or min(candidates, key=lambda p: p[0])[1]
                odb.dbSBox.create(sw, tech.findLayer(pin_layer), *coords, 'STRIPE')
                if existing is None:
                    odb.dbSBox.create(sw, via, xc, yc, 'STRIPE')
                    via_sites[(net.getName(), xc, yc)] = via
                record = dict(
                    instance=instance_name,
                    pin=pin.getName(),
                    net=net.getName(),
                    rect_um=rectangle,
                    via_xy_um=center,
                    via=via.getName(),
                    reused_via=existing is not None,
                )
                if option.get('stack') == lower_layer:
                    stack = [
                        v
                        for v in tech.getVias()
                        if {b.getTechLayer().getName() for b in v.getBoxes()}
                        == {lower_layer, lower_cut, pin_layer}
                    ]
                    if not stack:
                        raise ValueError(
                            f'technology {lower_cut} definition missing for the {lower_layer} supply stack'
                        )
                    via3 = min(
                        stack,
                        key=lambda v: sum(
                            (b.xMax() - b.xMin()) * (b.yMax() - b.yMin()) for b in v.getBoxes()
                        ),
                    )
                    for vx, vy in option['via3_um']:
                        odb.dbSBox.create(sw, via3, round(vx * unit), round(vy * unit), 'STRIPE')
                    record.update(stack=lower_layer, via3=via3.getName(), via3_um=option['via3_um'])
                bridges.append(record)
    # A fresh process checks the delivered DB without mixing embedded
    # Design/Tech ownership with this standalone OpenDB database.
    odb.write_db(db, str(dest))
    odb.write_def(block, str(definition))
    names = [net.getName() for net in power_nets]
    if not names or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', n) for n in names):
        raise ValueError('invalid/missing power net names')
    if any(c in str(dest) for c in '{}\\\n\r'):
        raise ValueError('unsafe bridge database path')
    check = report.with_suffix('.check.tcl')
    check.write_text(
        '\n'.join(
            [
                'read_db {' + str(dest) + '}',
                'set failures 0',
                'foreach net {' + ' '.join(names) + '} {',
                ' if {[catch {check_power_grid -net $net} error]} {',
                '  puts "MG_POWER_FAIL $net $error"',
                '  incr failures',
                ' } else { puts "MG_POWER_PASS $net" }',
                '}',
                'puts "MG_POWER_FAILURES $failures"',
                'if {$failures > 0} { exit 1 }',
                'exit 0',
                '',
            ]
        )
    )
    checked = subprocess.run(['openroad', '-exit', str(check)], capture_output=True, text=True, timeout=180)
    report.with_suffix('.check.log').write_text(checked.stdout + checked.stderr)
    if checked.returncode or 'MG_POWER_FAILURES 0' not in checked.stdout:
        failures.append(
            dict(error='actual emitted database failed power connectivity', returncode=checked.returncode)
        )
    record = dict(
        status='FAIL' if failures else 'PASS',
        input_odb_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        output_odb_sha256=hashlib.sha256(dest.read_bytes()).hexdigest(),
        bridges=bridges,
        direct=direct,
        failures=failures,
        checked_nets=names,
        rejected_bridges=rejected,
        scope='actual power connectivity; new edge geometry still requires final GDS DRC and LVS',
    )
    report.write_text(json.dumps(record, indent=2) + '\n')
    if failures:
        raise ValueError('edge bridge power connectivity failed')
    print(json.dumps(dict(status='PASS', bridges=len(bridges))))


if __name__ == '__main__':
    run(Path.cwd() / 'edge_bridge.json')

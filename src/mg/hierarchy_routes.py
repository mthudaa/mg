"""Short interconnect for adjacent active cells and their reusable parents."""

from collections import defaultdict
from itertools import pairwise

import klayout.db as db

from mg.component_layout import _ESCAPE_PITCH, _box, _grid

# 800 nm line plus 500 nm clearance at an offset landing.
_PITCH = _ESCAPE_PITCH
# Pad half-width plus metal keepout. All dimensions in nm.
_MARGIN = 800


def _elbow(x, y, u, v):
    if y == v:
        return [(x, y), (u, v)]
    mid = _grid((x + u) / 2)
    return [(x, y), (mid, y), (mid, v), (u, v)]


def _plan(fab, conventions, nested, *, align):
    """Propose routes without changing the fabric. Leave fanout to the channel router."""
    left, right = fab.placements
    a = left["origin_nm"][0]
    b = a + left["size_nm"][0]
    c = right["origin_nm"][0]
    if not nested:
        # Use the occupied metal edges instead of a fixed offset from the LEF.
        m2 = fab.top.bbox(fab.layout.layer(*fab.metals[2]))
        m3 = fab.top.bbox(fab.layout.layer(*fab.metals[3]))
        if m2.empty() or m3.empty():
            return
    rails = {n: 1 for n in conventions["supply_names"]}
    rails.update({n: -1 for n in conventions["ground_names"]})
    level = 2 if nested else 4
    # On a repeated master, align the facing signal pads so the next
    # level can connect them with a single straight M2 segment.
    signals = [drops[0][1] for drops in fab.columns.values() if len(drops) == 1]
    if align and (len(signals) != 2 or max(signals) - min(signals) < _PITCH):
        return
    paths = {}
    for net, drops in fab.columns.items():
        if not 1 <= len(drops) <= 2 or any(k != level for _, _, k in drops):
            return
        x, y, _ = min(drops)
        u, v, _ = max(drops)
        if len(drops) == 2 and not x < b < c < u:
            return
        pin = tap = None
        if net not in fab.ports:
            if len(drops) != 2:
                return
            path = _elbow(x, y, u, v) if nested else [(x, y), (x, min(y, v)), (u, min(y, v)), (u, v)]
        elif len(drops) == 1:
            if nested:
                # Re-export the actual M2 pad. No extra stack or escape stub.
                pin = (x, y)
                path = [pin, pin]
            else:
                if align and x < b:
                    # Launch inside the free left margin and export laterally.
                    tap = (_grid(min(m2.left - _MARGIN, a + _PITCH - 400)), y)
                    pin = (tap[0] - _PITCH, y)
                else:
                    edge = _grid(m3.left - _MARGIN if x < b else m3.right + _MARGIN)
                    tap = (edge, y)
                    if align and y == min(signals):
                        return
                    pin = (edge, min(signals) if align else y - _PITCH)
                path = [(x, y), tap]
        elif sign := rails.get(net.upper()):
            # Follow the outermost rail rather than descending to a common bus.
            height = max(y, v) if sign > 0 else min(y, v)
            if nested:
                height += sign * _PITCH
                pin = (x if sign > 0 else u, height)
            else:
                # Put the stack in the gap, leaving an offset M2 access
                # on the opposite side for each supply.
                tap = (_grid(b - 100), height)
                if not x < tap[0] < u:
                    return
                pin = (tap[0] + sign * _PITCH, height)
            path = [(x, y), (x, height), (u, height), (u, v)]
        else:
            return
        paths[net] = (path, pin, tap)
    if not any(len(drops) == 2 for drops in fab.columns.values()):
        return
    if not fab.ports or any(n not in paths for n in fab.ports):
        return
    return paths


def _clear(fab, paths, nested):
    """Test full footprints, including the pad and future M3 pin access."""
    masks = defaultdict(lambda: defaultdict(db.Region))
    layer = 2 if nested else 4
    for net, (path, pin, tap) in paths.items():
        for start, end in pairwise(path):
            masks[layer][net].insert(db.Box(*start, *end).enlarged(400))
        if tap:
            masks[3][net].insert(_box(*tap, 400))
            masks[2][net].insert(db.Box(*tap, *pin).enlarged(400))
        if pin:
            if pin[0] < 500 or pin[1] < fab.base:
                return False
            masks[3][net].insert(db.Box(pin[0], fab.base, *pin).enlarged(400))
    for k, regions in masks.items():
        idx = fab.layout.layer(*fab.metals[k])
        blocked = db.Region()
        for inst in fab.top.each_inst():
            blocked += db.Region(inst.cell.begin_shapes_rec(idx)).transformed(inst.trans)
        occupied = db.Region()
        for net, shape in regions.items():
            keepout = shape.sized(400)
            if not (keepout & occupied).is_empty():
                return False
            occupied += shape
            allowed = db.Region()
            if nested and k == 2:
                for n, _, window in fab.contacts:
                    if net == n:
                        allowed.insert(window)
            if not ((shape & blocked) - allowed).is_empty():
                return False
            if not ((keepout & blocked) - allowed.sized(400)).is_empty():
                return False
    return True


def route_adjacent(fab, conventions, *, nested):
    """Accept only a complete, unobstructed pair. Otherwise leave placement untouched."""
    if len(fab.placements) != 2 or fab.segments:
        return False
    for align in (False,) if nested else (True, False):
        paths = _plan(fab, conventions, nested, align=align)
        if paths and _clear(fab, paths, nested):
            break
    else:
        return False
    fab._lower(fab.base - 1000)
    paths = _plan(fab, conventions, nested, align=align)
    for net, (path, pin, tap) in paths.items():
        for start, end in pairwise(path):
            if start != end or len(path) == 2:
                fab.wire(net, 2 if nested else 4, *start, *end)
        if tap:
            fab.via(net, 2, 4, *tap)
            fab.wire(net, 2, *tap, *pin)
        if pin:
            fab.pin_boxes[net] = list(pin)
            fab.top.shapes(fab.layout.layer(*fab.port_layer)).insert(db.Text(net, db.Trans(*pin)))
        fab.topologies[net] = "edge_pin" if len(fab.columns[net]) == 1 else "direct_link"
    fab.tracks.clear()
    return True

"""Peripheral routing for an active core and generated metal components.

The routing fabric is kept outside the RF footprints. Treat each winding
as a multi-terminal device, never as an ideal digital short for LVS.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import json
import subprocess

import klayout.db as db

from mg import device_generator as devices
from mg.composition import digest
from mg.composite_bundle import lef_interface
from mg.unified_layout import ADAPTERS


def _stack(pdk):
    tech = ADAPTERS[pdk]
    metals = dict(tech.metals)
    cuts = {i: (layer, tech.via[i - 2]) for i, layer in enumerate(tech.vias, 2)}
    if pdk == devices.GF:
        metals[5], cuts[5] = (81, 0), ((41, 0), 260)
    elif pdk == devices.SKY:
        metals[5], cuts[5] = (72, 20), ((71, 44), 800)
    else:
        if pdk == devices.G2:
            metals.update({5: (67, 0), 6: (126, 0), 7: (134, 0)})
            cuts.update({5: ((66, 0), 190), 6: ((125, 0), 420), 7: ((133, 0), 900)})
        else:
            metals[5], cuts[5] = (126, 0), ((125, 0), 420)
    return metals, cuts


def _grid(value):
    return 5 * round(value / 5)


def _box(x, y, half):
    return db.Box(x - half, y - half, x + half, y + half)


# An 800 nm vertical strap plus a 350 nm gap between adjacent M4
# landings. Both DRC engines still check the resulting access geometry.
_CORE_PITCH = 1150
_ESCAPE_PITCH = 1300  # 800 nm strap and 500 nm clearance for a via landing
_CELL_GAP = 1300  # Separation between LEF edges or the outer pin escapes
_RF_GAP = 10000  # Retain the winding/line keepout on both faces


def component_slots(slots):
    """Validate absolute GDS instance origins in nm. MX is the facing south row."""
    if not isinstance(slots, dict) or not slots:
        raise ValueError("component_slots must name every RF instance and active core")
    for name, point in slots.items():
        if (not isinstance(point, list) or len(point) != 3
                or not all(type(x) is int and 0 <= x <= 2_000_000_000 and x % 5 == 0 for x in point[:2])
                or point[2] not in ("R0", "MX")):
            raise ValueError(f"{name}: expected [x_nm, y_nm, R0 or MX] on the 5 nm grid")
    north = [y for x, y, rot in slots.values() if rot == "R0"]
    south = [y for x, y, rot in slots.values() if rot == "MX"]
    if not north or (south and max(south) >= min(north)):
        raise ValueError("Keep a routing channel below the R0 row and above the MX row")
    return min(north)


class Fabric:
    """Place original child cells and draw only parent wiring in the top cell."""

    def __init__(self, circuit, pdk, *, library=None):
        self.pdk = pdk
        self.metals, self.cuts = _stack(pdk)
        self.port_layer = (self.metals[2][0], {devices.GF: 10, devices.SKY: 5}.get(pdk, 25))
        if library is None:
            self.layout = db.Layout()
            self.layout.dbu = 0.001
            self.children = {}
        else:
            self.layout, self.children = library
        self.top = self.layout.create_cell(circuit.cell)
        self.placements = []
        self.contacts = []
        self.routes = defaultdict(lambda: defaultdict(db.Region))
        self.columns = defaultdict(list)
        self.ports = circuit.ports
        self.slots = None
        self.current = 5000
        self.wide_rf_bus = False
        self.previous_rf = False
        self.south = False
        self.base = 0
        self.tracks = {}
        self.pin_boxes = {}
        self.landings = []
        self.segments = []
        self.transitions = []
        self.topologies = {}
        self.direct_access = set()

    def add(self, net, pair, shape):
        self.routes[net][pair].insert(shape)
        self.top.shapes(self.layout.layer(*pair)).insert(shape)

    def wire(self, net, level, x1, y1, x2, y2, half=400):
        if x1 != x2 and y1 != y2:
            raise ValueError("Expected Manhattan interconnect")
        self.add(net, self.metals[level], db.Box(x1, y1, x2, y2).enlarged(half))
        self.segments.append((net, level, x1, y1, x2, y2, 2 * half))

    def via(self, net, low, high, x, y):
        for upper in range(low + 1, high + 1):
            self.transitions.append((net, upper, x, y))
            pair, size = self.cuts[upper]
            half = {900: 1100, 800: 820, 420: 730}.get(size, 400)
            for level in (upper - 1, upper):
                self.add(net, self.metals[level], _box(x, y, half))
            self.add(net, pair, _box(x, y, size // 2))

    def _child(self, path, name, expected):
        if name not in self.children:
            source = db.Layout()
            source.read(str(path))
            cell = source.top_cell()
            if (
                cell.name.lower() != name.lower()
                or source.dbu != self.layout.dbu
                or digest(path) != expected
                or self.layout.cell(name) is not None
            ):
                raise ValueError(f"{name}: GDS name, units or digest mismatch")
            target = self.layout.create_cell(name)
            target.copy_tree(cell)
            self.children[name] = target
        return self.children[name]

    def place(
        self,
        instance,
        name,
        path,
        expected,
        interface,
        mapping,
        *,
        core=False,
        line=False,
        clamp=False,
        nested=False,
        contains_rf=False,
        defer_access=False,
    ):
        child = self._child(path, name, expected)
        width, height = (round(v * 1000) for v in interface["bounds"][2:])
        if not db.Box(0, 0, width, height).enlarged(1).contains(child.bbox().p1) or (
            child.bbox().right > width + 1 or child.bbox().top > height + 1
        ):
            raise ValueError(f"{name}: GDS exceeds LEF outline")
        # Resolve landing positions in master coordinates before reserving
        # space. A wide rail often accepts the via without any side escape.
        by_name = {k.lower(): v for k, v in mapping.items()}
        taps = []
        if set(by_name) != {pin["name"].lower() for pin in interface["pins"]}:
            raise ValueError(f"{name}: unbound physical terminal")
        for pin in interface["pins"]:
            net = by_name[pin["name"].lower()]
            shape = pin["shapes"][0]
            level = int(shape["layer"].removeprefix("met")) - int(self.pdk == devices.SKY)
            window = db.Box(*(round(1000 * v) for v in shape["rect"]))
            metal = self.layout.layer(*self.metals[level])
            if not (db.Region(window) - db.Region(child.begin_shapes_rec(metal))).is_empty():
                raise ValueError(f"{name}.{pin['name']}: LEF tap does not land on saved GDS")
            x = _grid(window.center().x)
            y = _grid(window.center().y)
            if nested:
                if level != 2:
                    raise ValueError("Hierarchical access must be on M2")
            elif core:
                # Select a distinct vertical landing on the wide supply ports.
                xs = sorted(range(window.left + 400, window.right - 399, 5), key=lambda v: abs(v - x))
                x = next((v for v in xs if all(abs(v - t[0]) >= 1600 for t in taps)), x)
                if not xs or level != 3:
                    raise ValueError(f"{net}: no independent Metal4 escape from the core")
            elif clamp:
                if level != 1 or self.pdk != devices.GF:
                    raise ValueError("Expected GF180 clamp terminals on Metal1")
                if pin["name"] == "A":
                    # Leave the thin substrate ring outwards before widening.
                    x, y = window.left + 400, window.bottom + 60
                else:
                    x = window.right - 450
                    if not window.enlarged(-400).contains(db.Point(x, y)):
                        raise ValueError("Clamp cathode too small for a via stack")
            elif not line:
                y = window.bottom + 400 if y <= height // 2 else window.top - 400
            taps.append((x, y, level, net, window, pin["name"]))

        # Side exits for transmission lines, opposite faces for coupled windings.
        # Bring the top-face nets around the right edge, outside the aperture.
        side_count = defaultdict(int)
        ordered = sorted(taps, reverse=True)
        escapes = {}
        if core:
            columns = []
            for x, _, _, _, _, pin in ordered:
                if any(abs(x - other) < _CORE_PITCH for other in columns):
                    side = "left" if x < width // 2 else "right"
                    side_count[side] += 1
                    delta = _ESCAPE_PITCH * side_count[side]
                    escapes[pin] = -delta if side == "left" else width + delta
                else:
                    columns.append(x)
        margin = 12000 if line else _ESCAPE_PITCH * side_count["left"]
        rf = contains_rf or not (core or nested)
        gap = _RF_GAP if rf or self.previous_rf else _CELL_GAP
        x0 = self.current + margin + (gap if self.placements else 0)
        sign = -1 if self.south else 1
        y0 = 0 if self.south else self.base
        if self.south:
            # Keep opposite-face drops (including wide top-metal cuts)
            # clear on every layer inside the shared channel.
            exits = [x for x, y, *_ in ordered if y <= height // 2]
            exits.extend(width + 4000 * i for i in range(1, len(taps) - len(exits) + 1))
            used = [x for ds in self.columns.values() for x, _, _ in ds]
            while any(abs(x0 + x - u) < 4000 for x in exits for u in used):
                x0 += 500
        if self.slots is not None:
            if instance not in self.slots:
                raise ValueError(f"Missing component slot for {instance}")
            x0, y0, orientation = self.slots[instance]
            if (orientation == "MX") != self.south:
                raise ValueError(f"{instance}: active core must face south from the R0 row")
            box = db.Box(x0, y0, x0 + width, y0 + sign * height)
            if box.enlarged(1).overlaps(self.top.bbox()):
                for previous in self.placements:
                    px, py = previous["origin_nm"]
                    pw, ph = previous["size_nm"]
                    if previous["mirrored"]:
                        py -= ph
                    if box.enlarged(1).overlaps(db.Box(px, py, px + pw, py + ph)):
                        raise ValueError(f"{instance} overlaps {previous['instance']}")
        self.previous_rf = rf
        transform = db.Trans(0, self.south, x0, y0)
        self.top.insert(db.CellInstArray(child.cell_index(), transform))
        self.placements.append(
            dict(
                instance=instance,
                cell=name,
                origin_nm=[x0, y0],
                mirrored=self.south,
                size_nm=[width, height],
                gds_sha256=expected,
                pins=mapping,
            )
        )
        for x, y, level, net, window, pin_name in ordered:
            x, y = x0 + x, y0 + sign * y
            window = window.transformed(transform)
            self.landings.append((instance, pin_name, net, level, x, y))
            self.contacts.append((net, level, window))
            if nested or core:
                self.direct_access.add((net, x, y))
            if nested:
                if not defer_access:
                    self.via(net, 2, 3, x, y)
                    level = 3
            elif core:
                if pin_name in escapes:
                    escape = x0 + escapes[pin_name]
                    self.wire(net, 3, x, y, escape, y, half=300)
                    x = escape
                self.via(net, 3, 4, x, y)
                level = 4
            elif clamp:
                if pin_name == "A":
                    self.wire(net, 1, x, y, x, y0 - 1100, half=160)
                    y = y0 - 1100
                self.via(net, 1, 3, x, y)
                level = 3
            elif line:
                side = "left" if x < x0 + width // 2 else "right"
                side_count[side] += 1
                offset = 4000 * side_count[side]
                exit_x = x0 - offset if side == "left" else x0 + width + offset
                self.wire(net, level, x, y, exit_x, y, half=1100)
                self.via(net, 3, level, exit_x, y)
                x, level = exit_x, 3
            elif sign * (y - y0) > height // 2:
                side_count["top"] += 1
                offset = 4000 * side_count["top"]
                exit_y, exit_x = y0 + sign * (height + offset), x0 + width + offset
                self.wire(net, level, x, y, x, exit_y, half=1100 if level >= 5 else 400)
                self.via(net, 2, level, x, exit_y)
                self.wire(net, 2, x, exit_y, exit_x, exit_y)
                self.via(net, 2, 3, exit_x, exit_y)
                x, y, level = exit_x, exit_y, 3
            self.columns[net].append((x, y, level))
        pitch = _ESCAPE_PITCH if core else 4000
        self.current = x0 + width + pitch * (side_count["top"] + side_count["right"])

    def _local_pins(self):
        """Keep an M3 escape corridor clear below each public M2 pin."""
        occupied = {x for drops in self.columns.values() for x, _, _ in drops}
        pins = {}
        for net in self.ports:
            drops = self.columns.get(net)
            if not drops:
                raise ValueError(f"{net}: missing physical terminal")
            xs = sorted(x for x, _, _ in drops)
            # Stay on the shortest path when possible. Do not add a
            # horizontal stub to a distant edge just to export a label.
            # A tightly packed last master can have no internal slot.
            # Include one free pitch beyond the rightmost reservation.
            limit = max(self.current, max(occupied)) + 3200
            choices = (x + sign * step for step in range(1600, limit, 400) for x in xs for sign in (1, -1))
            for candidate in choices:
                if candidate >= 1400 and all(abs(candidate - u) >= 1600 for u in occupied):
                    pins[net] = candidate
                    occupied.add(candidate)
                    break
            else:
                raise ValueError(f"{net}: no independent parent escape")
        return pins

    def _lower(self, amount):
        """Translate the placed references and the recorded RF/core escapes together."""
        if not amount:
            return
        move = db.Trans(0, -amount)
        self.top.transform(move)
        for layers in self.routes.values():
            for region in layers.values():
                region.transform(move)
        for item in self.placements:
            item["origin_nm"][1] -= amount
        self.contacts = [(n, k, b.transformed(move)) for n, k, b in self.contacts]
        self.landings = [(i, p, n, k, x, y - amount) for i, p, n, k, x, y in self.landings]
        self.transitions = [(n, k, x, y - amount) for n, k, x, y in self.transitions]
        self.segments = [(n, k, x, y - amount, u, v - amount, w) for n, k, x, y, u, v, w in self.segments]
        for n, drops in self.columns.items():
            self.columns[n] = [(x, y - amount, k) for x, y, k in drops]
        self.base -= amount

    def _pack(self, access):
        """Use private point-to-point bends and interval-pack their free space."""
        from mg.route_cost import assign_channels

        # Separate the wider
        # drops and via arrays with a uniform conservative centre pitch.
        spans = {}
        for n, drops in self.columns.items():
            if n in self.topologies:
                continue
            xs = [x for x, _, _ in drops]
            if n in access:
                xs.append(access[n])
            spans[n] = (min(xs), max(xs))
        # Reserve extra edge clearance on shared channels before drawing
        # the wider bus. The existing 4 um floorplan budget covers both.
        pitch = 4000 if self.wide_rf_bus else 2200
        count, assigned = assign_channels(spans, self.columns, clearance=max(3000, pitch))
        if self.slots is not None:
            boundary = max((y for x, y, rot in self.slots.values() if rot == "MX"), default=0)
            if count and self.base - boundary < 4000 + pitch * count:
                raise ValueError("Fixed channel too narrow for required parent tracks")
        elif not self.south:
            self._lower(max(0, self.base - (4000 + pitch * count)))
        self.tracks = {n: self.base - 3000 - pitch * i for n, i in assigned.items()}

    def _direct_link(self, net, drops):
        """Join two adjacent block pins on M4 before allocating a channel.

        Retain the vertical direction of active M4 escapes. A nested M3
        escape can reach this link through one via. Never run across a
        third block or the aperture of an RF winding.
        """
        (x, y, _), (u, v, _) = drops
        if x == u or any((net, px, py) not in self.direct_access for px, py, _ in drops):
            return False
        lo, hi = sorted((x, u))
        for block in self.placements:
            left = block["origin_nm"][0]
            if lo < left and left + block["size_nm"][0] < hi:
                return False
        # All other vertical M4 drops must remain reachable below the link.
        if any(
            lo - 1300 < xx < hi + 1300 and yy >= min(y, v) - 1300 and level >= 4
            for n, others in self.columns.items()
            if n != net
            for xx, yy, level in others
        ):
            return False
        layer = self.layout.layer(*self.metals[4])
        target = min(y, v)
        path = db.Region(db.Box(lo - 400, target - 400, hi + 400, target + 400))
        for px, py, level in drops:
            if level == 3 and py != target:
                return False
            path.insert(db.Box(px - 400, target - 400, px + 400, py + 400))
        keepout = path.sized(400)
        for inst in self.top.each_inst():
            if not (
                keepout & db.Region(inst.cell.begin_shapes_rec(layer)).transformed(inst.trans)
            ).is_empty():
                return False
        if any(
            not (keepout & layers[self.metals[4]]).is_empty() for n, layers in self.routes.items() if n != net
        ):
            return False
        for px, py, level in drops:
            if level == 3:
                self.via(net, 3, 4, px, py)
            if py != target:
                self.wire(net, 4, px, py, px, target)
        self.wire(net, 4, x, target, u, target)
        return True

    def route(self, access=None, *, compact=False):
        for net, drops in self.columns.items():
            if len(drops) == 2 and net not in self.ports and self._direct_link(net, drops):
                self.topologies[net] = "direct_link"
        if compact:
            access = self._local_pins() if access is not None else {}
            self._pack(access)
        for net, drops in self.columns.items():
            count = len(drops)
            if net in self.topologies:
                continue
            track = self.tracks[net]
            xs = []
            for x, y, level in drops:
                half = 820 if self.metals[level] == (126, 0) else 1100 if level >= 5 else 400
                self.wire(net, level, x, y, x, track, half=half)
                self.via(net, 2, level, x, track)
                xs.append(x)
            pin = access.get(net, min(xs)) if access else min(xs)
            if net in self.ports:
                xs.append(pin)
                point = db.Trans(pin, track)
                self.top.shapes(self.layout.layer(*self.port_layer)).insert(db.Text(net, point))
                self.pin_boxes[net] = [pin, track]
            if max(xs) > min(xs):
                # Keep short stubs narrow. Record actual widths for parent
                # resistance extraction. Coupling comes from the saved masks.
                wide = self.wide_rf_bus and max(xs) - min(xs) >= 50000
                self.wire(net, 2, min(xs), track, max(xs), track, half=1500 if wide else 400)
            self.topologies[net] = "shared" if count > 2 else "direct_bend" if count == 2 else "pin"
        if self.pin_boxes.keys() != set(self.ports):
            raise ValueError("Every external port needs a physical terminal, including the MOM substrate net")

    def _trace(self, saved, top):
        """Trace only parent polygons and real via cuts from the saved GDS.

        Each terminal must touch one conductor. Every conductor must reach
        exactly one net, including the tracks for single-terminal ports.
        """
        metals = {}
        parent = {}

        def root(node):
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def at(level, point):
            hits = [(level, i) for i, p in enumerate(metals[level]) if p.inside(point)]
            if len(hits) != 1:
                raise ValueError(f"Missing or ambiguous connection on Metal{level} at {point}")
            return hits[0]

        for level, layer in self.metals.items():
            polygons = db.Region(top.shapes(saved.layer(*layer))).merged()
            metals[level] = list(polygons.each())
            for i in range(len(metals[level])):
                parent[level, i] = (level, i)
        via_count = 0
        for upper, (pair, _) in self.cuts.items():
            for shape in top.shapes(saved.layer(*pair)).each():
                pt = shape.bbox().center()
                a, b = root(at(upper - 1, pt)), root(at(upper, pt))
                parent[a] = b
                via_count += 1

        nets = {}
        for net, level, window in self.contacts:
            hits = [
                (level, i)
                for i, p in enumerate(metals[level])
                if not (db.Region(p) & db.Region(window)).is_empty()
            ]
            if len(hits) != 1 or nets.setdefault(net, root(hits[0])) != root(hits[0]):
                raise ValueError(f"Open or ambiguous terminal for {net}")
        if len(set(nets.values())) != len(nets):
            raise ValueError("Short between top-level nets")
        if set(nets.values()) != {root(key) for key in parent}:
            raise ValueError("Parent routing contains disconnected metal")
        labels = {}
        for shape in top.shapes(saved.layer(*self.port_layer)).each():
            if not shape.is_text():
                continue
            label = shape.text
            port = label.string
            if port in labels or port not in nets:
                raise ValueError(f"Unexpected or repeated external port {port}")
            labels[port] = [label.x, label.y]
            if root(at(2, db.Point(label.x, label.y))) != nets[port]:
                raise ValueError(f"External port {port} is disconnected")
        if labels != self.pin_boxes:
            raise ValueError("Missing or displaced external port labels")
        return via_count

    def verify(self, path):
        """Read back the parent masks, excluding the intentional winding paths."""
        saved = db.Layout()
        saved.read(str(path))
        top = saved.top_cell()
        expected_cells = sorted(
            (p["cell"], p.get("mirrored", False), *p["origin_nm"]) for p in self.placements
        )
        actual_cells = []
        for inst in top.each_inst():
            if inst.is_complex() or inst.is_regular_array() or inst.trans.angle != 0:
                raise ValueError("Unexpected component transformation")
            actual_cells.append(
                (inst.cell.name, inst.trans.is_mirror(), inst.trans.disp.x, inst.trans.disp.y)
            )
        if top.name != self.top.name or sorted(actual_cells) != expected_cells:
            raise ValueError("Component placement readback mismatch")
        expected = defaultdict(db.Region)
        for net, layers in self.routes.items():
            for pair, region in layers.items():
                if not (expected[pair].sized(1) & region).is_empty():
                    raise ValueError(f"{net}: short between parent routes on {pair}")
                expected[pair] += region
        for pair, region in expected.items():
            actual = db.Region(top.shapes(saved.layer(*pair)))
            if not (region ^ actual).is_empty():
                raise ValueError(f"Parent mask readback mismatch on {pair}")
        for level, pair in self.metals.items():
            idx = saved.layer(*pair)
            child_shapes = db.Region()
            for inst in top.each_inst():
                child_shapes += db.Region(inst.cell.begin_shapes_rec(idx)).transformed(inst.trans)
            for net, layers in self.routes.items():
                if pair not in layers:
                    continue
                allowed = db.Region()
                for signal, pin_level, window in self.contacts:
                    if level != pin_level or signal != net:
                        continue
                    if (db.Region(window) & layers[pair]).is_empty():
                        raise ValueError(f"{net}: missing terminal access")
                    allowed.insert(window)
                if not ((child_shapes & layers[pair]) - allowed).is_empty():
                    raise ValueError(f"{net}: parent wire overlaps child outside terminal on {pair}")
        return dict(
            status="PASS",
            scope="parent metal and via connectivity between macro terminals",
            vias=self._trace(saved, top),
            nets=len(self.columns),
            terminals=len(self.contacts),
            labels=len(self.pin_boxes),
            child_instances=len(actual_cells),
            ports_m2_nm=self.pin_boxes,
            routing={
                n: dict(terminals=len(self.columns[n]), kind=kind) for n, kind in self.topologies.items()
            },
            wire_length_um=sum(abs(x - u) + abs(y - v) for _, _, x, y, u, v, _ in self.segments) / 1000,
        )


def _terminal_windows(fab, children):
    """Check the named electrode, even if DC extraction aliases both ends."""
    origins = {p["instance"]: db.Trans(0, p.get("mirrored", False), *p["origin_nm"]) for p in fab.placements}
    windows = {}
    for inst, child, _ in children:
        for pin in child.interface["pins"]:
            shape = pin["shapes"][0]
            layer = int(shape["layer"].removeprefix("met")) - int(fab.pdk == devices.SKY)
            rect = db.Box(*(round(v * 1000) for v in shape["rect"]))
            windows[inst, pin["name"].lower()] = layer, rect.transformed(origins[inst])
    for inst, pin, _, level, x, y in fab.landings:
        expected = windows.pop((inst, pin.lower()), None)
        if not expected or expected[0] != level or not expected[1].contains(db.Point(x, y)):
            raise ValueError(f"Landing outside named terminal {inst}.{pin}")
    if windows:
        raise ValueError("Unconnected physical child terminals")


def _terminal_lvs(circuit, parent, children, fab, profile, root):
    from mg.hierarchical_pex import projection
    from mg.planar_pex import compare

    _terminal_windows(fab, children)
    winding_checks = {}
    for item in circuit.instances:
        part = circuit.parts[item["model"]]
        if part.native or part.cell in winding_checks:
            continue
        leaf = root / "conductors" / part.cell
        leaf.mkdir(parents=True)
        if part.kind == "diode_n":
            from mg.checks import run_lvs

            with profile.env():
                result = run_lvs(
                    str(part.gds), netlist_content=part.model, cell_name=part.cell, workdir=str(leaf)
                )
            check = dict(
                scope="Netgen diode LVS",
                status=result["status"],
                match=result["match"] and not result["summary"]["property_errors"],
                gds_sha256=result["inputs"]["gds_sha256"],
            )
        else:
            check = compare({"kind": part.kind, "cell": part.cell}, profile, part.gds, leaf, {})
        if not check["match"] or check["gds_sha256"] != part.hashes["gds"]:
            raise ValueError(f"{part.cell}: winding evidence mismatch")
        winding_checks[part.cell] = check
    folder = root / "interconnect"
    folder.mkdir()
    checked = projection(parent, fab, profile, folder, children)
    return checked, winding_checks


_WINDINGS = ("spiral", "transformer", "balun", "center_tapped_inductor", "differential_inductor")


def _facing_rows(fab, items, parts):
    """Order RF masters and cut them into one or two facing rows.

    The SPICE order keeps matched neighbours together. Only windings may form
    the second row, so windings listed first force a single row. Try moving
    windings behind other parts when it reduces total area.
    """
    # Without an active core, one row is the default.
    cut, size = _best_cut(fab, items, parts, single=not fab.placements)
    if size:
        moved = sorted(items, key=lambda i: parts[i["model"]].kind in _WINDINGS)
        other, other_size = _best_cut(fab, moved, parts)
        if other_size[0] * other_size[1] < size[0] * size[1]:
            return moved, other
    return items, cut


def _best_cut(fab, items, parts, single=False):
    """Best first index of the second row and the estimated outline in nm."""
    from mg.outline import outline_cost

    if len(items) < 2:
        return len(items), None
    sizes = [tuple(round(1000 * v) for v in parts[i["model"]].interface["bounds"][2:]) for i in items]
    fixed = fab.current
    height = fab.placements[0]["size_nm"][1] if fab.placements else 0

    def outline(k):
        north = fixed + sum(w + _RF_GAP for w, _ in sizes[:k])
        south = sum(w + _RF_GAP for w, _ in sizes[k:])
        h = max([height, *(h for _, h in sizes[:k])]) + fab.base
        h += max((h for _, h in sizes[k:]), default=0)
        return max(north, south), h

    # Side-exiting transmission lines and protection diodes stay north.
    first = max(
        (j + 1 for j, i in enumerate(items) if parts[i["model"]].kind not in _WINDINGS),
        default=0,
    )
    first = len(items) if single else first
    cut = min(range(first, len(items) + 1), key=lambda k: outline_cost(outline(k)))
    return cut, outline(cut)


def assemble(circuit, profile, folder, *, wide_rf_bus=False, slots=None):
    from mg.pipeline import spice_to_gds_with_checks
    from mg.drc import run_dual_drc

    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    (root / (circuit.cell + ".spice")).write_text(circuit.source)
    from mg.hierarchical_pex import extract_projected
    from mg.physical_hierarchy import Cell

    fab = Fabric(circuit, profile.name)
    fab.wide_rf_bus = wide_rf_bus
    children = []
    nets = dict.fromkeys(circuit.core_ports)
    for item in circuit.instances:
        if not circuit.parts[item["model"]].native:
            nets.update(dict.fromkeys(item["pins"].values()))
    fab.tracks = {net: 3000 + 4000 * i for i, net in enumerate(nets)}
    fab.base = 4000 * (len(nets) + 1)
    if slots is not None:
        fab.base = component_slots(slots)
        fab.slots = slots
    report = circuit.report()
    if circuit.core:
        core_root = root / "core"
        core_root.mkdir(exist_ok=True)
        (core_root / "source.spice").write_text(circuit.core)
        result = spice_to_gds_with_checks(
            circuit.core,
            pdk=profile.name,
            outdir=str(core_root),
            placement_config={"routing_style": "hybrid", "core_access": True},
            pex_mode=3,
        )
        (core_root / "verification.json").write_text(json.dumps(result, default=str, indent=2))
        decks = result["drc"].get("magic_decks")
        if decks and not decks["installed"]["clean"]:
            raise ValueError(
                "Active core failed installed Magic DRC "
                f"({decks['installed']['error_count']} error tiles). "
                "Check the SKY130 poly resistor lengths and both reports in core/verification.json"
            )
        if not (
            result["all_pass"] and result["lvs"]["match"] and not result["lvs"]["summary"]["property_errors"]
        ):
            raise ValueError("Active core failed DRC, LVS or internal connectivity")
        interface = lef_interface((core_root / "mg_active_core.lef").read_text(), pdk=profile.name)
        instance = "Xmg_core"
        names = {item["name"].lower() for item in circuit.instances}
        while instance.lower() in names:
            instance += "_"
        core = Cell(
            "mg_active_core",
            circuit.core_ports,
            Path(result["gds_path"]),
            interface,
            "active",
            circuit.core,
            "",
        )
        children.append((instance, core, circuit.core_ports))
        fab.place(
            instance,
            "mg_active_core",
            result["gds_path"],
            result["verified_gds_sha256"],
            interface,
            {n: n for n in circuit.core_ports},
            core=True,
        )
        report["active_core"] = dict(
            status="PASS",
            lvs="PASS",
            gds_sha256=result["verified_gds_sha256"],
            pex_mode=3,
            pex_verified=bool(result.get("pex_evidence", {}).get("valid")),
        )
    leaves = [i for i in circuit.instances if not circuit.parts[i["model"]].native]
    leaves.sort(key=lambda item: circuit.parts[item["model"]].kind != "diode_n")
    if slots is None:
        leaves, cut = _facing_rows(fab, leaves, circuit.parts)
    else:
        names = {i["name"] for i in leaves} | {p["instance"] for p in fab.placements}
        if names != set(slots):
            raise ValueError(f"Component slot names differ: {sorted(names ^ set(slots))}")
        leaves.sort(key=lambda item: slots[item["name"]][2] == "MX")
        cut = sum(slots[i["name"]][2] == "R0" for i in leaves)
    for index, item in enumerate(leaves):
        if index == cut:
            fab.current, fab.south, fab.previous_rf = 5000, True, False
        part = circuit.parts[item["model"]]
        if not part.native:
            # Preserve SPICE order, including reference-only SUB terminals.
            pins = ["GND" if pin == "GND_REF" else pin for pin in part.formal]
            child = Cell(part.cell, pins, part.gds, part.interface, part.kind, part.model, part.model)
            children.append((item["name"], child, item["nodes"]))
            fab.place(
                item["name"],
                part.cell,
                part.gds,
                part.hashes["gds"],
                part.interface,
                item["pins"],
                line=part.kind.endswith("line"),
                clamp=part.kind == "diode_n",
            )
    if fab.south and slots is None:
        fab._lower(fab.top.bbox().bottom - 1000)
    fab.route(compact=True)
    box = fab.top.bbox()
    report["aspect_ratio"] = box.width() / box.height()
    report["facing_rows"] = fab.south
    if slots is not None:
        actual = {p["instance"]: [*p["origin_nm"], "MX" if p["mirrored"] else "R0"] for p in fab.placements}
        if actual != slots:
            raise ValueError("Parent routing changed locked instance origins")
        report["component_slots"] = actual
    if wide_rf_bus:
        report["wide_rf_bus"] = [
            dict(net=n, length_um=abs(u-x)/1000, width_um=w/1000)
            for n, level, x, y, u, v, w in fab.segments if level == 2 and w == 3000
        ]
    path = root / (circuit.cell + ".gds")
    fab.layout.write(str(path))
    report.update(placements=fab.placements, parent=fab.verify(path), gds_sha256=digest(path))
    # Check the actual parent metal independently of the in-memory router.
    # A winding is a device, so a flat DC continuity check would short its
    # two pins. Project the parent and compare each child terminal instead.
    parent = Cell(circuit.cell, circuit.ports, path, {}, "parent", "", "")
    scope = "Active core LVS, Magic winding groups and black-box terminal connectivity"
    failures = (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired)
    try:
        checked, leaves = _terminal_lvs(circuit, parent, children, fab, profile, root)
    except failures as exc:
        terminal = dict(status="FAIL", match=False, scope=scope, reason=str(exc))
        report["interconnect"] = dict(status="NOT RUN", reason="Terminal comparison failed")
    else:
        terminal = dict(
            status="PASS",
            match=True,
            scope=scope,
            conductors=leaves,
            groups=checked[1],
            labels=checked[0],
            gds_sha256=report["gds_sha256"],
        )
        try:
            evidence = extract_projected(parent, children, fab, profile, checked)
            report["interconnect"] = dict(status="PASS", **evidence)
        except failures as exc:
            report["interconnect"] = dict(status="FAIL", reason=str(exc))
    report["terminal_lvs"] = terminal
    from mg.rf_signoff import verify_devices, compose_pex

    device_lvs = dict(status="NOT AVAILABLE", match=False)
    pex = dict(status="NOT RUN")
    supported = all(
        part.kind == "diode_n"
        or (
            part.kind in ("spiral", "transformer", "balun", "center_tapped_inductor", "differential_inductor")
            and part.rc
            and part.spec
        )
        for part in circuit.parts.values()
        if not part.native
    )
    if supported and terminal["match"]:
        try:
            device_lvs = verify_devices(circuit, path, children, report)
        except failures as exc:
            device_lvs = dict(status="FAIL", match=False, reason=str(exc))
        if device_lvs["match"] and report["interconnect"]["status"] == "PASS":
            try:
                pex = compose_pex(circuit, profile, parent, children, report)
            except failures as exc:
                pex = dict(status="FAIL", reason=str(exc))
    report.update(device_lvs=device_lvs, hierarchical_pex=pex)
    (root / "device_lvs.json").write_text(json.dumps(device_lvs, indent=2) + "\n")
    (root / "terminal_lvs.json").write_text(json.dumps(terminal, indent=2) + "\n")
    import gdstk

    svg = root / (circuit.cell + ".svg")
    gdstk.read_gds(str(path)).top_level()[0].write_svg(str(svg))
    work = root / "drc"
    work.mkdir(exist_ok=True)
    with profile.env():
        drc = run_dual_drc(
            str(path),
            cell_name=circuit.cell,
            workdir=str(work),
            engines=profile.drc_engines,
            primary=profile.drc_primary,
        ).as_dict()
    (work / "result.json").write_text(json.dumps(drc, indent=2) + "\n")
    return dict(
        cell_name=circuit.cell,
        gds_path=str(path),
        svg_path=str(svg),
        metrics=report,
        drc_signoff=drc,
        verification=dict(clean=terminal["match"], scope=scope),
        all_pass=(
            drc["verdict"] == "PASS"
            and device_lvs["match"]
            and pex["status"] == "PASS"
        ),
        lvs=device_lvs,
        pex=pex,
    )

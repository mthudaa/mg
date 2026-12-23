"""Common physical layout policy. Only the mask adapter knows GDS numbers.

Coordinates are integer nm. All placement, matching and wiring use physical
metal numbers (LI is local to the SKY contact adapter).
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

import klayout.db as db

from mg.ihp_analog import recognize
from mg.ihp_cells import nm
from mg.ihp_layout import finish
from mg.route_cost import WireModel
from mg.netlist_check import validate_layout_netlist, _length_um


class IsolationUnavailable(ValueError):
    """The selected process lacks a mask required by this circuit."""


def requested(hints):
    return isinstance(hints, dict) and (
        hints.get("routing_style") in ("unified", "hybrid", "adaptive_hv")
        or (hints.get("placement_style") == "hybrid" and "routing_style" not in hints)
    )


def isolation_hints(profile, hints, isolation):
    """Select Hybrid for isolation hints or a bare policy on a non-GF backend."""
    if isinstance(hints, dict) and "resistor_matching" in hints and "routing_style" not in hints:
        return dict(hints, routing_style="hybrid")
    if isinstance(hints, dict) and set(hints) == {"isolation"}:
        return dict(hints, routing_style="hybrid")
    if (
        profile.name != "gf180mcuD"
        and isolation in ("auto", "dnwell", "unified_dnwell")
        and (hints is None or hints == {})
    ):
        return {"routing_style": "hybrid"}
    return hints


def with_isolation(hints, isolation):
    """Resolve the checked API keyword and the equivalent hybrid hint once."""
    if isolation is None:
        return hints
    if hints.get("isolation", isolation) != isolation:
        raise ValueError("Conflicting isolation selections")
    return dict(hints, isolation=isolation)


@dataclass(frozen=True)
class Tech:
    active: tuple
    tap: tuple
    poly: tuple
    implants: tuple
    nwell: tuple
    contact: tuple
    metals: dict
    vias: tuple
    pin: tuple
    label: tuple
    boundary: tuple
    lef: str
    cut: int
    via: tuple
    enclosure: int
    gap: int
    pitch: int
    models: tuple
    route_model: WireModel
    local: tuple = ()
    upper: tuple = ()
    fingers: str = "nf"
    slot_outer_tap: bool = False
    # Negative-input M3 half-width calibrated on the balanced 5T fixture.
    input_half: int = 275
    bjt_half: int = 230
    # M3 half-width for the lower gate track in reflected input banks.
    bank_input_half: int = 275
    # Left/right M3 input half-widths for the isolated differential bank.
    isolated_bank_input_half: tuple = (230, 395)
    # (drawn P-well or None for a derived well, buried N layer)
    isolation_masks: tuple = ()
    # P-tap centre to inner edge, overlap inside/outside buried N layer.
    well_collar_nm: tuple = ()
    isolation_restriction: str = ""
    # Buried well edge to outer P+ tap centre, independent of wire extent.
    substrate_tap_nm: int = 3000
    mim_m2m3_plate: tuple = ()
    res_marker: tuple = ()
    cap_marker: tuple = ()
    mom_marker: tuple = ()
    # Minimum island gap after reserving the implant enclosure on both sides.
    island_gap_nm: int = 600
    # Lower-gate M3 half-width for the compact reflected OTA.
    compact_input_half: int = 295
    # Device edge to contacted guard centreline, on the 10 nm placement grid.
    # Includes tap/implant overlap, poly end or gate stack, and M1 clearance.
    tap_reach_nm: int = 0
    passive_top_gap_nm: int = 3500
    active_guard_nm: int = 960
    gate_guard_nm: int = 1460
    poly_guard_nm: int = 680
    resistor_guard_nm: int = 1010
    substrate_guard_nm: int = 1550


GF = Tech(
    (22, 0),
    (22, 0),
    (30, 0),
    ((32, 0), (31, 0)),
    (21, 0),
    (33, 0),
    {1: (34, 0), 2: (36, 0), 3: (42, 0), 4: (46, 0)},
    ((35, 0), (38, 0), (40, 0)),
    (42, 10),
    (42, 10),
    (0, 0),
    "Metal",
    220,
    (260, 260, 260),
    350,
    570,
    2400,
    ("nfet_03v3", "pfet_03v3"),
    WireModel((90, 15.016, 33.938), (90, 10.094, 30.707), 4500),
    upper=(((81, 0), "Metal5"),),
    bjt_half=190,
    isolation_masks=((204, 0), (12, 0)),
    mim_m2m3_plate=(75, 0),
    passive_top_gap_nm=3700,
    res_marker=(110, 5),
    cap_marker=(75, 0),
)
SKY = Tech(
    (65, 20),
    (65, 44),
    (66, 20),
    ((93, 44), (94, 20)),
    (64, 20),
    (66, 44),
    {1: (68, 20), 2: (69, 20), 3: (70, 20), 4: (71, 20)},
    ((68, 44), (69, 44), (70, 44)),
    (70, 16),
    (70, 5),
    (235, 4),
    "met",
    170,
    (150, 200, 200),
    160,
    520,
    2100,
    ("sky130_fd_pr__nfet_01v8", "sky130_fd_pr__pfet_01v8"),
    WireModel((125, 18.430, 32.926), (47, 13.292, 36.470), 3410),
    ((67, 20), (67, 44), (95, 20), (89, 44)),
    isolation_masks=(None, (64, 18)),
    # DNW overlap and outside enclosure cover nwell.5/.6 and Magic.
    well_collar_nm=(950, 1100, 500),
    tap_reach_nm=15000,
    active_guard_nm=700,
    gate_guard_nm=1370,
    resistor_guard_nm=800,
    substrate_guard_nm=1450,
    island_gap_nm=700,
    input_half=490,
    bank_input_half=430,
    isolated_bank_input_half=(230, 575),
    res_marker=(66, 13),
    cap_marker=(89, 44),
)
SG = Tech(
    (1, 0),
    (1, 0),
    (5, 0),
    (None, (14, 0)),
    (31, 0),
    (6, 0),
    {1: (8, 0), 2: (10, 0), 3: (30, 0), 4: (50, 0)},
    ((19, 0), (29, 0), (49, 0)),
    (30, 2),
    (30, 25),
    (189, 4),
    "Metal",
    160,
    (190, 190, 190),
    180,
    470,
    1940,
    ("sg13_lv_nmos", "sg13_lv_pmos"),
    WireModel((88, 18.180, 34.798), (88, 11.994, 31.352), 9000),
    fingers="ng",
    active_guard_nm=670,  # 465 nm dual-via landing + 270 nm ring half-width, M1.b
    gate_guard_nm=1410,
    resistor_guard_nm=650,
    substrate_guard_nm=1500,
    slot_outer_tap=True,
    isolated_bank_input_half=(270, 450),
    res_marker=(111, 0),
    cap_marker=(36, 0),
    mom_marker=(99, 40),
    upper=(((67, 0), "Metal5"), ((126, 0), "TopMetal1")),
)
# Keep the buried edge away from active diffusion (nmosi.b/d) and leave
# enough N-well over nBuLay to avoid a parasitic PNP in Magic extraction.
SG_G2 = replace(SG, isolation_masks=(None, (32, 0)), well_collar_nm=(950, 2400, 400))
SG_CMOS5L = replace(
    SG,
    route_model=WireModel((88, 18.180, 35.540), (88, 11.994, 30.657), 9000),
    isolation_restriction=(
        "SG13CMOS5L forbids nBuLay (32/0) under layout rule 3.2. "
        "Use ordinary isolation or select SG13G2 for deep N-well."
    ),
)
ADAPTERS = {"gf180mcuD": GF, "sky130A": SKY, "ihp-sg13g2": SG_G2, "ihp-sg13cmos5l": SG_CMOS5L}


def transistor_sizes(checked, tech):
    from mg.design_context import Device
    from mg.placement_engine import drawn_geometry

    sizes = {}
    for d in checked["devices"]:
        if d["kind"] not in ("nmos", "pmos"):
            continue
        p = d["params"]
        fingers = tech.fingers
        if (
            d["model"].lower() != tech.models[int(d["kind"] == "pmos")]
            or set(p) - {"w", "l", fingers, "m"}
            or not p.get("m", "1").isdigit()
        ):
            raise ValueError("Unsupported unified device or parameters on " + d["name"])
        count = int(p.get(fingers, "1"))
        mult = int(p.get("m", "1"))
        w, length = (_length_um(p[key], bool(tech.local))[0] for key in ("w", "l"))
        if count < 1 or mult < 1 or not w or not length:
            raise ValueError("Invalid MOS dimensions")
        device = Device(
            d["name"],
            d["model"],
            d["kind"],
            width=w,
            length=length,
            fingers=count,
            multipliers=mult,
        )
        per_finger, fingers_per_row, rows = drawn_geometry(device)
        w, length = nm(per_finger), nm(length)
        if fingers_per_row * rows != count * mult or abs(w / 1000 * count - device.width) > 1e-8:
            raise ValueError(f"{d['name']}: folding changed the requested channel population or width")
        sizes[d["name"]] = (w / 1000, length / 1000, fingers_per_row * rows)
    return sizes


class Array:
    def __init__(self, tech, name):
        self.t = tech
        self.deep = self.domains = False
        self.hybrid = None
        self.islands = []
        self.layout = db.Layout()
        self.layout.dbu = 0.001
        self.cell = self.layout.create_cell(name)
        self.devices, self.pins = {}, {}
        self.terminals, self.shared, self.dummies = [], [], []
        self.routes, self.rings = [], []
        self.launches = defaultdict(dict)
        self.signal_shapes = defaultdict(list)
        self.signal_cuts = defaultdict(list)
        self.vias = Counter()
        self.length = defaultdict(Counter)

    def put(self, layer, shape):
        if layer:
            return self.cell.shapes(self.layout.layer(*layer)).insert(shape)

    def pad(self, layer, x, y, dx, dy):
        return self.put(layer, db.Box(x - dx, y - dy, x + dx, y + dy))

    def wire(self, net, level, x, y, end, half=230):
        vertical = level % 2 == 1
        x2, y2 = (x, end) if vertical else (end, y)
        # A short Metal3 via-to-via jog can be smaller than SKY met3.6
        # even with both enclosures present. Keep 0.25 µm² on the grid.
        if level == 3 and self.t.local and abs(end - y) < 65:
            half = max(half, 250)
        shape = self.put(
            self.t.metals[level],
            db.Box(
                min(x, x2) - half,
                min(y, y2) - half,
                max(x, x2) + half,
                max(y, y2) + half,
            ),
        )
        self.signal_shapes[net].append((level, shape))
        self.routes.append(dict(net=net, layer=level, start_nm=[x, y], end_nm=[x2, y2]))
        self.length[net][level] += abs(x2 - x) + abs(y2 - y)
        return self.routes[-1], shape

    def join(self, net, level, x, y, *, horizontal=False, single=False):
        """Bridge adjacent metals with a symmetric cut pair and continuous pads."""
        half = self.t.via[level - 1] // 2
        delta = 0 if single else half + 140
        dx, dy = (delta, 0) if horizontal else (0, delta)
        for side in (0,) if single else (-1, 1):
            cut = self.pad(self.t.vias[level - 1], x + side * dx, y + side * dy, half, half)
            if level >= 2:
                self.signal_shapes[net].append((0, cut))
                self.signal_cuts[net].append((x, y, not single))
            self.vias[net] += 1
        for index in (level, level + 1):
            pad = self.pad(self.t.metals[index], x, y, dx + 230, dy + 230)
            if level >= 2:
                self.signal_shapes[net].append((index, pad))
            elif index == 2:
                self.launches[net][x, y] = pad.bbox()

    def pin(self, net, x, y, direction="INPUT", use="SIGNAL", half=400):
        box = db.Box(x - half, y - 400, x + half, y + 400)
        self.put(self.t.metals[3], box)
        self.put(self.t.pin, box)
        self.put(self.t.label, db.Text(net, db.Trans(x, y)))
        self.terminals.append((net, net, 3, x, y))
        self.pins[net] = (direction, use, box)

    def contact(self, x, y, gate=False):
        h = self.t.cut // 2
        self.pad(self.t.contact, x, y, h, h)
        if self.t.local:
            li, mcon, npc, _ = self.t.local
            self.pad(li, x, y, 190, 190)
            self.pad(mcon, x, y, 85, 85)
            if gate:
                self.pad(npc, x, y, 250, 250)
        self.pad(self.t.metals[1], x, y, 200, 200)

    def supply_y(self, body_y, top, half=400):
        """Clear the 540 nm M1 body ring by 600 nm to the M3 bar edge."""
        if not self.hybrid:
            return body_y
        return body_y + (1 if top else -1) * (270 + 600 + half)

    def ring(self, net, box, nwell=False, perimeter=False, *, collar=False):
        """One contacted body loop per functional group."""
        for layer, half in (
            (self.t.tap, 260),
            (self.t.implants[not nwell], 260 + self.t.enclosure),
            (self.t.metals[1], 270),
        ):
            region = db.Region(box.enlarged(half)) - db.Region(box.enlarged(-half))
            # Keep the outer metal loop continuous. SG13 classifies a closed
            # substrate tap surrounding an N-well as a PNP collector.
            if perimeter and self.t.slot_outer_tap and layer == self.t.tap:
                region -= db.Region(db.Box(box.left + 790, box.top - 400, box.left + 1250, box.top + 400))
            self.put(layer, region)
        if self.t.local:
            self.put(
                self.t.local[0],
                db.Region(box.enlarged(210)) - db.Region(box.enlarged(-210)),
            )
        if nwell and not collar:
            self.put(self.t.nwell, box.enlarged(850))
        spacing = 520
        for x in (box.left, box.right):
            for y in range(box.bottom + 500, box.top - 480, spacing):
                self.contact(x, y)
        for y in (box.bottom, box.top):
            for x in range(box.left + 500, box.right - 480, spacing):
                if not (perimeter and self.t.slot_outer_tap and x == box.left + 1020 and y == box.top):
                    self.contact(x, y)
        self.rings.append(dict(net=net, bounds_nm=[box.left, box.bottom, box.right, box.top]))
        self.terminals.append((f"ring{len(self.rings)}", net, 1, box.left, box.bottom))

    def row(
        self,
        group,
        x,
        y,
        row,
        pitch,
        unit,
        body_y,
        *,
        dummy=False,
        lower=(),
        clearance=0,
        join_left=False,
    ):
        """Draw a single device or two gates sharing the middle source."""
        pair = len(group) == 2
        inst = group[0]
        w, length, _ = inst["size"]
        channel = getattr(self, "channels", {}).get((inst["kind"], nm(w), nm(length)))
        h, r = nm(w) // 2, nm(length) // 2
        # Include the contacted diffusion in the physical device bounds,
        # while keeping the exact channel dimensions for the gate.
        active_half = max(h, 250) if not self.t.local else h
        extent = pitch // 2 if pair else 0
        drain = extent + max(clearance, r + self.t.gap - 250)
        active = db.Box(x - drain - 250, y - h, x + drain + 250, y + h)
        self.put(self.t.active, active)
        self.put(
            self.t.implants[int(inst["kind"] == "pmos")],
            active.enlarged(self.t.enclosure),
        )
        gy = h + 730
        members = []
        for i, d in enumerate(group):
            side = 2 * i - 1
            g = x + side * extent
            start = unit[d["name"]] if isinstance(unit, dict) else unit
            index = start + i if pair and group[0]["name"] == group[1]["name"] else start
            uid = f"{d['name']}[{index}]"
            members.append(uid)
            if getattr(self, "hybrid", None) and channel is None:
                raise ValueError("Missing reference MOS PCell for " + uid)
            if channel is None:
                self.put(self.t.poly, db.Box(g - r, y - h - 350, g - r + nm(length), y + h + 350))
            else:
                self.put(self.t.poly, channel.enlarged(0, 350).transformed(db.Trans(g, y)))
            sign = -1 if d["nodes"][1] in lower else 1
            gate_y = y + sign * gy
            self.pad(self.t.poly, g, y + sign * (h + 470), r, 300)
            self.pad(self.t.poly, g, gate_y, max(240, r), 230)
            self.contact(g, gate_y, True)
            if self.hybrid and not dummy and r >= 5000:
                # Spread contacts over long poly landings without changing
                # the PCell channel. Stay inside the existing gate pad.
                pitch = 1000
                extent = (r - 300) // pitch * pitch
                self.pad(self.t.metals[1], g, gate_y, extent + 200, 200)
                for dx in range(pitch, extent + 1, pitch):
                    for offset in (-dx, dx):
                        self.contact(g + offset, gate_y, True)
            if d.get("dual_gate"):
                opposite = y - sign * gy
                self.pad(self.t.poly, g, y - sign * (h + 470), r, 300)
                self.pad(self.t.poly, g, opposite, max(240, r), 230)
                self.contact(g, opposite, True)
                self.terminals.append((uid + ".G2", d["nodes"][1], 1, g, opposite))
                self.wire(d["nodes"][1], 1, g, gate_y, opposite, 200)
            sx = x if pair else x + drain
            coords = [(x + side * drain, y), (g, gate_y), (sx, y), (x, body_y)]
            # Preserve schematic terminal names when a shared stripe uses
            # the drain as the physical source of a symmetric MOS device.
            labels = "SGDB" if d.get("swapped") else "DGSB"
            for key, net, (tx, ty) in zip(labels, d["nodes"], coords):
                self.terminals.append((uid + "." + key, net, 1, tx, ty))
            left, right = (
                (x if i else active.left),
                (x if pair and not i else active.right),
            )
            self.devices[uid] = dict(
                kind=d["kind"],
                model=d["model"],
                row=row,
                center_nm=[g, y],
                x=left / 1000,
                y=(y - active_half) / 1000,
                w=(right - left) / 1000,
                h=2 * active_half / 1000,
                orientation="MY" if bool(i) != bool(d.get("swapped")) else "R0",
                terminals=dict(zip(labels, d["nodes"])),
                dummy=dummy,
            )
            if d.get("dual_gate"):
                self.devices[uid]["dual_gate"] = True
            if channel is not None:
                self.devices[uid]["channel_nm"] = [channel.width(), channel.height()]
        if pair:
            self.shared.append(dict(members=members, net=inst["nodes"][2], center_nm=[x, y]))
        contacts = [x - drain, x, x + drain] if pair else [x - drain, x + drain]
        # A stitched drain has exactly one stack, emitted by the left group.
        for px in contacts[int(join_left) :]:
            # Even a minimum-width channel needs the central S/D contact.
            m = max(0, (h - 240) // 500)
            if active_half > h:
                # GF180 CO.4 and IHP Cnt.a: flare only at the contact. Keep the
                # channel under poly at the requested W for extraction.
                self.pad(self.t.active, px, y, 200, active_half)
                self.pad(
                    self.t.implants[int(inst["kind"] == "pmos")],
                    px,
                    y,
                    200 + self.t.enclosure,
                    active_half + self.t.enclosure,
                )
            self.pad(self.t.metals[1], px, y, 220, m * 500 + min(220, active_half))
            if self.t.local:
                self.pad(self.t.local[0], px, y, 190, m * 500 + 190)
            for dy in range(-m * 500, m * 500 + 1, 500):
                self.contact(px, y + dy)
        return drain, gy

    def edge_dummy(self, inst, x, y, row, side, body_y, edge, *, down=False):
        bulk = inst["nodes"][3]
        name = f"XDUMMY_{row}_{'R' if side > 0 else 'L'}"
        w, length, _ = inst["size"]
        self.dummies.append(
            dict(
                name=name,
                model=inst["model"],
                net=bulk,
                w=w,
                l=length,
                **{"for": inst["name"]},
            )
        )
        d = dict(inst, name=name, nodes=[bulk] * 4)
        dx, gy = self.row([d], x, y, row, 0, 0, body_y, dummy=True, lower=(bulk,) if down else ())
        if edge is not None:
            self.join(bulk, 1, x + side * dx, y, single=True)
            self.wire(bulk, 2, x + side * dx, y, edge)
            self.join(bulk, 1, edge, y, single=True)
        gate_y = y - gy if down else y + gy

        def strap(half, end):
            # The midpoint of an odd number of manufacturing steps is
            # off-grid. Derive both edges directly from the two contacts.
            self.put(self.t.metals[1], db.Box(x - half, min(y, gate_y) - end, x + half, max(y, gate_y) + end))

        # Overlap the native M1 gate contact without extending a wide
        # strap into the local ring's long-run spacing (IHP M1.e).
        if edge is None and dx >= 800:
            # For long channels use a T strap. A solid plate over the
            # whole gate can trigger wide-metal spacing to the ring.
            self.pad(self.t.metals[1], x, y, dx + 220, 220)
            strap(200, 170)
            return
        end = 170 if edge is None or self.deep else 200
        if edge is None and self.t.slot_outer_tap:
            # Flush with the 400 nm lateral guard feed to avoid an M1.b notch.
            # A narrow dummy can leave a sub-minimum slit between the
            # two same-net M1 diffusion stripes. Fill only that slit.
            stripe = max(0, (nm(w) // 2 - 240) // 500) * 500 + 220
            self.pad(self.t.metals[1], x, y, dx + 220, stripe if 2 * dx - 440 < 180 else 200)
        if edge is None and self.t.local:
            # Flush the SKY130 dummy strap with both 440 nm M1 contacts.
            # A recessed edge leaves a met1.2 notch at the body-ring feed.
            end = 220
        strap(dx + 220, end)


def _check_isolation(spec, profile, tech, deep):
    """Reject deep wells and separate bodies where the process has no mask for them."""
    if not tech.isolation_masks:
        ground = next(
            (n.upper() for n in spec["metrics"]["ports"] if n.upper() in profile.conventions["ground_names"]),
            None,
        )
        independent = any(
            d["kind"] == "nmos" and len(d["nodes"]) == 4 and ground and d["nodes"][3].upper() != ground
            for d in spec["devices"]
        )
        if deep or independent:
            raise IsolationUnavailable(tech.isolation_restriction or "Missing deep N-well mask")


def _mos_channels(spec, sizes, profile, tech, outdir):
    """One generated gLayout channel per distinct MOS kind, width and length."""
    from mg.device_generator import mos_channel

    channels, primitives = {}, []
    for dev in spec["devices"]:
        if dev["name"] not in sizes:
            continue
        w, length, _ = sizes[dev["name"]]
        key = dev["kind"], nm(w), nm(length)
        if key not in channels:
            loc = outdir / "mos_pcells" / str(len(primitives))
            channels[key], evidence = mos_channel(profile, tech, *key, loc)
            primitives.append(dict(evidence, source=str(loc.relative_to(outdir) / "primitive.gds")))
    return channels, primitives


def _trial_array(a, hybrid, **changes):
    """Empty array for another placement of the same devices, with changed options."""
    trial = Array(a.t, a.cell.name)
    trial.hybrid = dict(hybrid, **changes)
    trial.channels, trial.deep, trial.domains = a.channels, a.deep, a.domains
    return trial


def _unrotated_if_smaller(a, info, hybrid, place):
    """Keep passives in their native orientation when the finished outline is smaller.

    The beam search can discard the all-native solution before routing, so this
    compares complete outlines, including tracks, guards and substrate escapes.
    """
    from mg.outline import outline_cost

    native = _trial_array(a, hybrid, rotate_passives=False)
    control = place(native)
    trial = dict(
        native_um2=control[0][0] * control[0][1] / 1e6,
        adaptive_um2=info[0][0] * info[0][1] / 1e6,
    )
    if outline_cost(control[0]) <= outline_cost(info[0]):
        a, info = native, control
    return a, info, trial


def _refolded_if_smaller(a, info, hybrid, place):
    """Fold the rows the other way to compare actual routed areas.

    The first cost estimate lacks final route, guard and bridge spans, so real
    rows are tried before any macro access space is reserved.
    """
    from mg.outline import outline_cost

    tall = info[0][0] < info[0][1]
    trial = _trial_array(a, hybrid, ratio=2 if tall else 0.5, coalesce_levels=tall)
    try:
        folded = place(trial)
    except ValueError:
        return a, info
    return (trial, folded) if folded and outline_cost(folded[0]) < outline_cost(info[0]) else (a, info)


def _extend_input_landings(a, extensions, pairs):
    """Widen the input pins of a differential pair by the requested lengths."""
    nets = {p[k] for p in pairs for k in ("p", "n")}
    if not set(extensions) <= nets:
        raise ValueError("Input landing needs a dedicated differential pair")
    if hasattr(a, "floorplan"):
        a.floorplan["input_landing_nm"] = extensions
    else:
        # Add area on the existing vertical signal, never a free-ended
        # stub. Probe the resulting coupling through the checked PEX loop.
        for net, extra in extensions.items():
            _, _, pin = a.pins[net]
            c = pin.center()
            half = 400 + extra
            if not any(
                r["net"] == net
                and r["layer"] == 3
                and r["start_nm"][0] == c.x
                and min(r["start_nm"][1], r["end_nm"][1]) <= c.y - half
                and max(r["start_nm"][1], r["end_nm"][1]) >= c.y + half
                for r in a.routes
            ):
                raise ValueError("Balanced pin pad exceeds the routed trunk")
            a.pad(a.t.metals[3], c.x, c.y, 400 + extra // 100 * 20, half)


def _source_dummies(a):
    """Name the fully shorted MOS of the source netlist, apart from the placer's dummies."""
    # Count user-specified, fully shorted MOS independently of the extra
    # dummies inserted by the placer. Netgen compares both sets explicitly.
    tied = {
        uid.split("[", 1)[0]
        for uid, dev in a.devices.items()
        if dev.get("kind") in ("nmos", "pmos")
        and not dev.get("dummy")
        and set(dev.get("terminals", {})) == {"D", "G", "S", "B"}
        and len(set(dev["terminals"].values())) == 1
    }
    if tied:
        return dict(source_dummy_mos=sorted(tied))
    return {}


def _add_hybrid_metrics(metrics, a, spec, hybrid, matching, profile, primitives, packing, access):
    """Add centroid, generator and floorplan evidence of a Hybrid layout."""
    from mg.centroid import annotate
    from mg.hybrid import electrical_levels

    annotate(hybrid["plans"], matching)
    for bank in hybrid["capacitor_banks"]:
        if bank["status"] == "NOT AVAILABLE":
            continue
        group = next((g for g in matching if set(g["devices"]) == set(bank["members"])), None)
        if not group or not group["common_centroid"]:
            raise ValueError("Missing placement for inferred capacitor bank " + bank["common_plate"])
        group.update(role=bank["role"], common_plate=bank["common_plate"])
        bank.update(
            status="PASS",
            placed_grid=group["grid"],
            centroids_nm=group["centroids_nm"],
            rows=group["rows"],
            cols=group["cols"],
            filler_units=group["filler_units"],
            edge_dummies=group["edge_dummies"],
        )
    metrics["centroid_groups"] = hybrid["plans"] + hybrid["capacitor_banks"]
    metrics["placement_style"] = "hybrid"
    if packing:
        metrics["packing"] = packing
    metrics["device_generator"] = dict(
        mos="mg.glayout_devices.mos",
        provider="gLayout",
        sizing="mg.placement_engine.drawn_geometry",
        channels=primitives,
        row="unified",
        passives="ihp_cells" if profile.is_ihp else "passives/fixed_cells",
    )
    metrics["floorplan"] = getattr(
        a,
        "floorplan",
        {
            "strategy": metrics["placement_order"].get("structure", "matched_ota"),
        },
    )
    if hybrid["extensions"]:
        metrics["floorplan"]["input_landing_nm"] = hybrid["extensions"]
    rails = {use: n for n, (_, use, _) in a.pins.items()}
    plan = metrics["floorplan"]
    if hasattr(a, "column_slots"):
        plan["channels"] = a.column_slots
    if a.deep:
        plan["guard_scope"] = "devices"
    if plan["strategy"] in ("matched_ota", "complementary_columns", "differential_bank"):
        plan["power_rails"] = {
            n: dict(y_nm=box.center().y, use=use, half_width_nm=box.height() // 2)
            for n, (_, use, box) in a.pins.items()
            if use in ("POWER", "GROUND")
        }
    if access:
        metrics["composition_access"] = access
        if "core_rails" in access:
            plan["power_rails"] = access["core_rails"]
    plan["weights"] = electrical_levels(spec["devices"], rails.get("POWER"), rails.get("GROUND"))


def check_unit_centers(devices, expected):
    """Fail closed on drift from a manual floorplan, including dummies and fingers."""
    if set(expected) != set(devices):
        raise ValueError("unit_centers_nm must cover every physical unit exactly once")
    for name, device in devices.items():
        actual = device.get("center_nm")
        point = expected[name]
        if (not isinstance(point, list) or len(point) != 2
                or any(type(x) is not int for x in point) or point != list(actual or ())):
            raise ValueError(f"{name}: required center {point} nm, generated {actual} nm")


def compile_layout(
    text,
    profile,
    cell_name,
    outdir,
    gds_path,
    write_views,
    *,
    hints=None,
    plan_only=False,
    edits=None,
):
    from mg.hybrid import options

    if edits is not None or not requested(hints):
        raise ValueError("Unified requires routing hints without edits")
    spec = validate_layout_netlist(text, profile)
    hybrid = options(hints, spec["devices"])
    order = hints.get("placement_order", "connectivity" if hybrid else "source")
    if not isinstance(order, list) and order not in ("source", "connectivity"):
        raise ValueError("placement_order requires source, connectivity or a device sequence")
    delta = hints.get("pitch_delta_nm", 0)
    if type(delta) is not int or delta not in (0, 100, 200, 300):
        raise ValueError("pitch_delta_nm must be 0, 100, 200 or 300")
    if profile.name not in ADAPTERS:
        raise ValueError(f"No unified mask adapter for {profile.name}")
    tech = ADAPTERS[profile.name]
    sizes = transistor_sizes(spec, tech)
    isolation = hints.get("isolation")
    deep = isolation in ("dnwell", "unified_dnwell")
    _check_isolation(spec, profile, tech, deep)
    if deep and (
        len(sizes) != len(spec["devices"]) or {d["kind"] for d in spec["devices"]} != {"nmos", "pmos"}
    ):
        raise ValueError("Hybrid deep well requires a complementary MOS-only core")
    if hybrid:
        from mg.centroid import plan as plan_centroids

        hybrid["plans"] = plan_centroids(spec, sizes, profile, hybrid)
        reserved = {name for names, _, _ in hybrid["groups"] for name in names}
        hybrid["capacitor_banks"] = [
            dict(item)
            for item in spec["metrics"].get("centroid_candidates", [])
            if item["kind"] == "cap" and not reserved.intersection(item["members"] + item["termination"])
        ]
    ota = recognize(spec, sizes=sizes) if len(sizes) == len(spec["devices"]) else None
    a = Array(tech, cell_name)
    a.hybrid = hybrid
    a.passive_masks = {}
    from mg.body_domains import required

    a.domains = required(spec, profile)
    if a.domains and deep:
        raise ValueError("Independent body nets conflict with shared DNW. Select auto isolation.")
    if a.domains and not hybrid:
        raise ValueError("Independent body nets require Hybrid placement with auto isolation")
    a.deep = deep
    primitives = []
    if hybrid:
        a.channels, primitives = _mos_channels(spec, sizes, profile, tech, Path(outdir))

    def place(array):
        return route_rows(array, spec, sizes, profile, Path(outdir), delta, order)

    if (
        ota
        and not a.domains
        and not isinstance(order, list)
        and not hybrid
        and not ota.cascodes
        and ota.tail["size"][2] == 1
        and all(d["size"][2] == 2 for d in (*ota.inputs, *ota.mirror))
    ):
        info = route_ota(a, ota, delta)
    else:
        info = place(a)
    rotation_trial = None
    if hybrid and hybrid.get("resistor_orientation") != "prefer_R90" and getattr(a, "rotation_considered", False):
        a, info, rotation_trial = _unrotated_if_smaller(a, info, hybrid, place)
    original = info[0]
    if (
        hybrid
        and not hybrid.get("core_access")
        and not a.domains
        and not isinstance(order, list)
        and max(original) > 2 * min(original)  # try a fold, keep only real area gains
    ):
        a, info = _refolded_if_smaller(a, info, hybrid, place)
    dims, roles, matching, pairs = info
    from mg.direct_routes import shorten

    adaptive = hints.get("routing_style") == "adaptive_hv"
    point_routes = shorten(a, pairs, adaptive=adaptive)
    if getattr(a, "floorplan", {}).get("fitted_spines") and "composition_pins" not in hints:
        from mg.vertical_tracks import trim_outline

        dims = trim_outline(a, dims, matching)
    if hybrid and hybrid["extensions"]:
        _extend_input_landings(a, hybrid["extensions"], pairs)
    if hybrid and "composition_pins" not in hints:
        from mg.slot_compaction import compact

        dims = compact(a, dims, matching, pairs, point_routes)
    packing = None
    if (
        hybrid
        and hints.get("compact_placement", adaptive)
        and order == "connectivity"
        and not a.domains
        and not deep
        and not hybrid.get("core_access")
        and not hybrid["extensions"]
        and not {"composition_pins", "target_aspect_ratio", "rf_macros"} & hints.keys()
        and getattr(a, "floorplan", {}).get("strategy") == "weighted_channels"
        and not a.floorplan.get("power_banks")
        and 1 < len(sizes) <= 256
    ):
        from mg.compact_placement import choose

        if not hasattr(a, "passive_masks"):
            a.passive_masks = {}
        winner, packing = choose(
            (a, dims, roles, matching, pairs, point_routes),
            spec,
            sizes,
            profile,
            Path(outdir),
            delta,
            order,
        )
        a, dims, roles, matching, pairs, point_routes = winner
    if a.deep:
        from mg.hybrid_isolation import enclose

        dims, isolation_metrics = enclose(a, dims, matching)
    access = None
    if "composition_pins" in hints:
        if profile.name != "gf180mcuD":
            raise ValueError("composition_pins requires the GF180MCU-D Hybrid adapter")
        from mg.hybrid_access import add_access

        dims, access = add_access(
            a, dims, matching, hints["composition_pins"], isolation_metrics if a.deep else None
        )
    bridges = []
    if hybrid and "antenna_jump_layers" in hints:
        from mg.antenna import jump

        bridges = jump(a, spec, sizes, hints["antenna_jump_layers"])
    routed_size = tuple(dims)
    size = [v / 1000 for v in dims]
    metrics = dict(
        aspect_ratio=size[0] / size[1],
        outline=dict(
            initial_nm=original,
            routed_nm=routed_size,
            final_nm=dims,
            reserved_nm=[n - old for n, old in zip(dims, routed_size)],
            scope="internal" if hybrid and hybrid.get("core_access") else "macro",
        ),
        antenna_jumps=bridges,
        passive_area_trial=rotation_trial,
        passive_rotations={k: d["rotation_deg"] for k, d in a.devices.items() if d.get("rotation_deg")},
        routing_style="adaptive_hv" if adaptive else "unified",
        point_routes=point_routes,
        route_choices=a.route_choices,
        placement_order=getattr(a, "ordering", {"method": "matched_ota"}),
        topology="five_transistor" if roles[0] == "tail" else "functional_rows",
        width_um=size[0],
        height_um=size[1],
        rows=len(roles),
        units=len(a.devices),
        nets=len(a.length),
        vias=sum(a.vias.values()),
        dummy_count=len(a.dummies),
        shared_diffusions=len(a.shared),
        common_centroids=sum(bool(g.get("common_centroid")) for g in matching),
        diff_pairs=pairs,
        route_length_um={f"Metal{i}": sum(v[i] for v in a.length.values()) / 1000 for i in range(1, 5)},
    )
    metrics.update(_source_dummies(a))
    if a.domains:
        metrics["isolation"] = dict(
            requested=isolation or "auto",
            effective="body_domains",
            contains_dnwell=bool(a.islands),
            islands=a.islands,
            substrate=next(n for n, (_, use, _) in a.pins.items() if use == "GROUND"),
        )
    elif isolation:
        metrics["isolation"] = dict(
            requested=isolation,
            **(isolation_metrics if a.deep else dict(effective="auto", contains_dnwell=False)),
        )
    if hybrid:
        _add_hybrid_metrics(metrics, a, spec, hybrid, matching, profile, primitives, packing, access)
    from mg.resistor_matching import write_reference

    replacement = write_reference(text, matching, outdir, profile)
    if replacement:
        metrics["resistor_replacement"] = dict(
            instances=replacement[1],
            network="(R + R) || (R + R)",
            lvs_reference="expanded",
            nominal_ratio=1,
            linear_reduction="PASS",
            banks=[
                dict(members=g["parents"], order=g["order"], grid=g["class_grid"])
                for g in matching
                if g.get("role") == "matched_resistor"
            ],
        )
    if "unit_centers_nm" in hints:
        check_unit_centers(a.devices, hints["unit_centers_nm"])
        metrics["locked_unit_count"] = len(a.devices)
    snap = dict(
        backend="unified",
        pdk=profile.name,
        cell=cell_name,
        metrics=metrics,
        devices=a.devices,
        terminals=a.terminals,
        bbox=[0, 0, *size],
        size_um=size,
        matching=matching,
        shared_diffusion=a.shared,
        hints=hints,
        failures=[],
        routing=a.routes,
        dummy_instances=a.dummies,
        nets={n: dict(routed=None) for n in a.length},
        row_roles=roles,
        guard_rings=a.rings,
    )
    if "rf_macros" in hints:
        if not plan_only:
            raise ValueError("RF macros require layout plan. Assembly routing and EM are separate")
        from mg.hybrid_rf import plan

        try:
            plan(a, snap, hints["rf_macros"], Path(outdir))
        except (OSError, KeyError, TypeError, IndexError, RuntimeError) as exc:
            raise ValueError("RF macro evidence or interface is invalid") from exc
    result = finish(
        a.layout,
        a.cell,
        Path(outdir),
        gds_path,
        write_views,
        plan_only,
        a.pins,
        snap,
        tech=tech,
    )
    if replacement and not plan_only:
        from mg.resistor_array import array_svg

        result["macro_netlist"] = replacement[0]
        folder = Path(outdir)
        svg = folder / "resistor_array.svg"
        svg.write_text(array_svg(gds_path, snap, tech))
        result["views"].update(
            original_spice=str(folder / "original.spice"),
            resistor_units=str(folder / "resistor_units.spice"),
            array_svg=str(svg),
        )
    return result


def route_ota(a, ota, delta):
    tail, bias, vss, _ = ota.tail["nodes"]
    ref, _, vdd, _ = ota.mirror[0]["nodes"]
    out = ota.mirror[1]["nodes"][0]
    p, n = (d["nodes"][1] for d in ota.inputs)
    groups = [(ota.tail,), ota.inputs, ota.inputs, ota.mirror, ota.mirror]
    pitch = max(a.t.pitch, max(nm(g[0]["size"][1]) for g in groups) + 2 * a.t.gap + 650) + delta
    pitch += (-pitch) % 20
    edge = 3 * pitch // 2
    dx = pitch // 2 + max(nm(g[0]["size"][1]) for g in groups) // 2 + a.t.gap - 250
    rail, gate = dx + 1100, dx + 2400
    half = max(edge + pitch // 2 + 1100, gate + 1250)
    cx = half + 2300
    heights = [nm(g[0]["size"][0]) // 2 for g in groups]
    ys = []
    compact = bool(a.hybrid)
    gaps = (3620, 1100, 6900, 1700, 0) if compact else (3000, 2600, 5900, 2600, 0)
    top = 4400
    for i, h in enumerate(heights):
        ys.append(top + h)
        top += 2 * h + gaps[i]
    nb, nt = 2600, ys[2] + heights[2] + (3100 if compact else 2100)
    pb, pt = ys[3] - heights[3] - 1800, ys[4] + heights[4] + 2100
    if compact:
        nb = 3100
        pt = top + 1300
    height = pt + 2500
    if a.deep:
        # Keep the dummy straps on the device edges even when the gate
        # access tracks force a wider macro.
        dummy_half = max(nm(g[0]["size"][1]) // 2 for g in groups[1:])
        half = edge + dummy_half + a.t.gap + a.t.active_guard_nm
    else:
        a.ring(vss, db.Box(650, 650, 2 * cx - 650, height - 650), perimeter=True)
        a.ring(vss, db.Box(cx - half, nb, cx + half, nt))
        a.ring(vdd, db.Box(cx - half, pb, cx + half, pt), True)
    for net, y, use in ((vdd, pt, "POWER"), (vss, nb if compact else 650, "GROUND")):
        rail_y = a.supply_y(y, net == vdd)
        a.pin(net, cx, rail_y, "INOUT", use, cx - 650)
        for side in (-1, 1):
            x = cx + side * edge
            if net == vss and not a.deep:
                a.pad(a.t.metals[1], x, (650 + nb) // 2, 240, (nb - 650) // 2)
            for level in (1, 2):
                a.join(net, level, x, y, horizontal=True)
            if compact:
                a.wire(net, 3, x, y, rail_y, 300)
    for row, (group, y) in enumerate(zip(groups, ys)):
        cross = row in (1, 4)
        body_y = nb if row <= 2 else pt
        seq = group[::-1] if cross else group
        down = compact and row in (1, 3, 4)
        lower = tuple(d["nodes"][1] for d in seq) if down else (() if compact else (n,))
        d, gy = a.row(seq, cx, y, row, pitch, int(row in (2, 4)), body_y, lower=lower)
        if not row:
            a.pad(a.t.metals[1], cx + d, (nb + y) // 2, 200, (y - nb) // 2)
            if compact:
                for layer in (1, 2):
                    a.join(vss, layer, cx + d, nb)
                a.wire(vss, 3, cx + d, nb, a.supply_y(nb, False), 300)
            a.join(tail, 1, cx - d, y)
            a.wire(tail, 2, cx - d, y, cx)
            a.pad(a.t.metals[2], cx - d // 2, y, d // 2 + 230, 500)
            a.join(tail, 2, cx, y)
            a.join(bias, 1, cx, y + gy, horizontal=True)
            a.wire(bias, 2, cx, y + gy, cx + gate - 200)
            a.join(bias, 2, cx + gate - 200, y + gy)
            a.pin(bias, cx + gate - 200, y + gy)
            continue
        a.pad(
            a.t.implants[int(row >= 3)],
            cx,
            y,
            edge + d - pitch // 2 + 250 + a.t.enclosure,
            heights[row] + a.t.enclosure,
        )
        source = tail if row <= 2 else vdd
        for level in (1, 2):
            a.join(source, level, cx, y)
        for side, inst in zip((-1, 1), seq):
            a.edge_dummy(inst, cx + side * edge, y, row, side, body_y, cx + side * half, down=down)
            net, g = inst["nodes"][:2]
            x = cx + side * d
            trunk = cx + (-rail if net == ref else rail)
            a.join(net, 1, x, y)
            if cross:
                yy = y + side * 720
                if a.deep and row == 1:
                    # Move the drain crossover away from the input vias.
                    yy += 720
                if compact and row == 4:
                    yy = y - (1440 if side < 0 else 0)
                a.join(net, 2, x, y)
                a.wire(net, 3, x, y, yy)
                a.join(net, 3, x, yy)
                a.wire(net, 4, x, yy, trunk)
                a.join(net, 3, trunk, yy)
            else:
                a.wire(net, 2, x, y, trunk)
                a.join(net, 2, trunk, y)
            gx = cx + side * pitch // 2
            yy = y - gy if g in lower else y + gy
            far_gate = compact and ((row == 1 and g == p) or (row == 2 and g == n))
            if far_gate:
                # Opposite gates take the farther exterior track on each row.
                end = yy + (-1000 if down else 1000)
                if a.deep:
                    # Cross a close body ring on M3, leaving the M1
                    # contact inside it. The two inputs stay mirrored.
                    a.join(g, 1, gx, yy, horizontal=True)
                    a.join(g, 2, gx, yy, single=True)
                    a.wire(g, 3, gx, yy, end)
                    a.join(g, 2, gx, end, single=True)
                else:
                    a.wire(g, 1, gx, yy, end)
                yy = end
            if not (a.deep and far_gate):
                a.join(g, 1, gx, yy, horizontal=True)
            if row <= 2:
                trunk = cx + (-gate if g == p else gate)
                if a.deep and not far_gate:
                    # The inner track crosses the other gate's M2 landing.
                    for layer in (2, 3):
                        a.join(g, layer, gx, yy, single=True)
                    a.pad(a.t.metals[3], gx, yy, 250, 250)
                    a.wire(g, 4, gx, yy, trunk)
                    a.join(g, 3, trunk, yy, single=True)
                else:
                    a.wire(g, 2, gx, yy, trunk)
                    a.join(g, 2, trunk, yy)
        if row >= 3:
            yy = y - gy if down else y + gy
            a.wire(ref, 2, cx + pitch // 2, yy, cx - rail)
            a.join(ref, 2, cx - rail, yy)
    a.wire(tail, 3, cx, ys[0], ys[2])
    if compact:
        # Two aligned source stripes share parallel M1 and M3 feeds.
        a.wire(vdd, 1, cx, ys[3], pt)
        for layer in (1, 2):
            a.join(vdd, layer, cx, pt, horizontal=True)
    a.wire(vdd, 3, cx, ys[3], a.supply_y(pt, True), 360 if compact else 230)
    end = ys[4] if compact else ys[4] + gy
    cross_y = ys[1] + (720 if a.deep else 0)
    a.wire(ref, 3, cx - rail, cross_y + 720, end)
    a.wire(out, 3, cx + rail, cross_y - 720, ys[4] - (1440 if compact else 720))
    a.pin(out, cx + rail, (ys[2] + ys[3]) // 2, "OUTPUT")
    for side, net in zip((-1, 1), (p, n)):
        x = cx + side * gate
        half_width = a.t.input_half if net == n else 230
        if compact:
            half_width = a.t.compact_input_half if net == p else 230
        a.wire(
            net,
            3,
            x,
            ys[1] - heights[1] - 730 - (1000 if compact and net == p else 0),
            ys[2] + heights[1] + 730 + (1000 if compact and net == n else 0),
            half_width,
        )
        a.pin(net, x, (ys[1] + ys[2]) // 2)
    matching = []
    for group, rows in ((ota.inputs, (1, 2)), (ota.mirror, (3, 4))):
        names = [d["name"] for d in group]
        grid = [names[::-1] if row in (1, 4) else names for row in rows]
        centers = [
            [sum(a.devices[f"{k}[{i}]"]["center_nm"][j] for i in (0, 1)) / 2 for j in (0, 1)] for k in names
        ]
        if centers[0] != centers[1]:
            raise ValueError("Common-centroid placement mismatch")
        matching.append(
            dict(
                devices=names,
                grid=grid,
                pattern=sum(grid, []),
                centroids_nm=centers,
                common_centroid=True,
                pitch_nm=pitch,
            )
        )
    lp, ln = (sum(a.length[v].values()) / 1000 for v in (p, n))
    pairs = [
        dict(
            p=p,
            n=n,
            length_p_um=lp,
            length_n_um=ln,
            mismatch_um=abs(lp - ln),
            vias_p=a.vias[p],
            vias_n=a.vias[n],
        )
    ]
    return (
        (2 * cx, height),
        ["tail", "input", "input", "mirror", "mirror"],
        matching,
        pairs,
    )


def units(group):
    """Fold even devices, inserting matched partners in ABBA order."""
    done = set()
    for d in group:
        if d["name"] in done:
            continue
        done.add(d["name"])
        count = d["size"][2]
        partner = next(
            (
                m
                for m in group
                if m["name"] not in done
                and m["size"] == d["size"]
                and m["nodes"][2:] == d["nodes"][2:]
                and count % 2 == 0
                and m["nodes"][0] != d["nodes"][0]
            ),
            None,
        )
        if partner:
            done.add(partner["name"])
            for _ in range(count // 2):
                yield (d, partner)
                yield (partner, d)
        else:
            for _ in range(count // 2):
                yield (d, d)
            if count % 2:
                yield (d,)


def connectivity_order(devices, supplies):
    """Greedily cluster devices on shared signal nets, ignoring global rails.

    Compare both directions of the resulting walk and a deterministic
    reference order on the sum of signal spans. Keep names as tie breakers
    only. This is a placement estimate, not a post-route RC measurement.
    """
    by_name = {d["name"]: d for d in devices}
    nets = {name: set(d["nodes"]) - supplies for name, d in by_name.items()}
    fanout = Counter(n for group in nets.values() for n in group)

    def key(name):
        d = by_name[name]
        return (tuple(sorted(nets[name])), d["kind"], name)

    reference = sorted(by_name, key=key)
    if not reference:
        return [], 0, 0

    def span(order):
        ends = {}
        for i, name in enumerate(order):
            for net in nets[name]:
                ends.setdefault(net, [i, i])[1] = i
        return sum(b - a for a, b in ends.values())

    def walk(first):
        pending = set(reference)
        order = []
        weights = Counter()
        while pending:
            name = (
                first
                if not order
                else min(
                    pending,
                    key=lambda n: (
                        -sum(weights[net] for net in nets[n]),
                        -len(nets[n] & nets[order[-1]]),
                        key(n),
                    ),
                )
            )
            pending.remove(name)
            order.append(name)
            for net in nets[name]:
                weights[net] += 1024 // fanout[net]
            if len(order) > 4:
                for net in nets[order[-5]]:
                    weights[net] -= 1024 // fanout[net]
        return order

    candidates = [reference]
    if len(reference) <= 256:
        candidates.extend([walk(reference[0]), walk(reference[-1])])
    best = min(candidates, key=span)
    return [by_name[n] for n in best], span(reference), span(best)


def route_rows(a, spec, sizes, profile, folder, delta, order="source"):
    """One channel between polarity groups. Non-overlapping M3 columns
    give each terminal an unobstructed path to its assigned M2 track.
    """
    ports = {n.upper(): n for n in spec["metrics"]["ports"]}

    def canon(n):
        return ports.get(n.upper(), n.upper())

    vdd = next(
        (n for n in ports.values() if n.upper() in profile.conventions["supply_names"]),
        None,
    )
    vss = next(
        (n for n in ports.values() if n.upper() in profile.conventions["ground_names"]),
        None,
    )
    floating_cap = not vss and len(spec["devices"]) == 1 and spec["devices"][0]["kind"] == "cap"
    if not vss and not floating_cap:
        raise ValueError("Functional rows require a ground pin")
    groups = defaultdict(list)
    extras = []
    pins = defaultdict(set)
    devices = [dict(raw, nodes=tuple(map(canon, raw["nodes"]))) for raw in spec["devices"]]
    a.ordering = {"method": "source"}
    if isinstance(order, list):
        lookup = {d["name"].lower(): d for d in devices}
        if (
            not all(isinstance(n, str) for n in order)
            or len(order) != len(devices)
            or {n.lower() for n in order} != set(lookup)
        ):
            raise ValueError("placement_order must name every leaf exactly once")
        devices = [lookup[n.lower()] for n in order]
        a.ordering = {"method": "manual"}
    elif order == "connectivity":
        devices, before, after = connectivity_order(devices, {vdd, vss, "0"})
        a.ordering = {
            "method": "connectivity",
            "reference_span": before,
            "selected_span": after,
        }
    a.ordering["sequence"] = [d["name"] for d in devices]
    for raw in devices:
        name = raw["name"]
        d = raw
        if name not in sizes:
            extras.append(d)
            continue
        kind = d["kind"]
        d["size"] = sizes[name]
        groups[kind].append(d)
        for t, n in zip("DGSB", d["nodes"]):
            pins[n].add(t)
    nets = list(dict.fromkeys(n for d in devices for n in d["nodes"]))
    if set(ports.values()) - set(nets) - {vdd, vss}:
        raise ValueError("Unconnected signal pin")
    if a.domains:
        if any(d["kind"] not in ("res", "cap") for d in extras):
            raise ValueError("Independent MOS bodies support only R/C peripheral devices")
        from mg.hybrid import draw

        return draw(a, groups, extras, profile, folder, ports, pins, vdd, vss, delta)
    if order == "connectivity" and not extras and vdd and not (a.hybrid and a.hybrid["mos_groups"]):
        from mg.unified_groups import (
            complementary_columns,
            differential_bank,
            draw_bank,
            draw_columns,
        )

        bank = differential_bank(groups, set(ports.values()), vdd, vss)
        if bank:
            return draw_bank(a, bank, vdd, vss, delta)
        plan = complementary_columns(groups, set(ports.values()), vdd, vss)
        if plan:
            result = draw_columns(a, plan, set(ports.values()), vdd, vss, delta)
            if result:
                return result
    # A single series R driving a grounded C has an unambiguous signal flow.
    # Opposite edges and a ground track between ports limit feedthrough.
    passive_input = None
    if not sizes and len(extras) == 2 and {d["kind"] for d in extras} == {"res", "cap"}:
        by_kind = {d["kind"]: d for d in extras}
        resistor, capacitor = by_kind["res"], by_kind["cap"]
        series = set(resistor["nodes"][:2])
        shunt = set(capacitor["nodes"][:2])
        if (
            vss in shunt
            and vss not in series
            and len(series & shunt) == 1
            and len(series) == 2
            and set(nets) == series | shunt
        ):
            (passive_input,) = series - shunt
            (output,) = series & shunt
            nets = [passive_input, vss, output]
    if (
        a.hybrid
        and passive_input
        and a.hybrid["resistor_matching"] in ("auto", "off")
        and not a.hybrid["groups"]
        and len(a.hybrid["sides"]) == 4
        and order == "connectivity"
    ):
        # With no active devices, keep the two passives on one bank and
        # the grounded screen continuous from the input to the output.
        a.ordering["structure"] = "ground_shield"
        a.floorplan = dict(strategy="ground_shield", track_order=nets)
    elif a.hybrid and not floating_cap:
        from mg.hybrid import draw

        return draw(a, groups, extras, profile, folder, ports, pins, vdd, vss, delta)
    gate_pitch = 2150 + delta
    rows = [list(units(groups[k])) for k in ("nmos", "pmos")]
    slots = []
    for j, tiles in enumerate(rows):
        for i, tile in enumerate(tiles):
            slots.append((i, j, tile))
    slots.sort(key=lambda item: item[:2])
    heights = [max([nm(g[0]["size"][0]) // 2 for g in tiles] + [500]) for tiles in rows]
    h1, h2 = heights
    ys = [4900 + h1, 0]
    base = ys[0] + h1 + 3900
    tracks = {n: base + i * 1150 for i, n in enumerate(nets)}
    ys[1] = max(tracks.values()) + 3900 + h2
    nt, pb = base - 1500, max(tracks.values()) + 1500
    nb, pt = 2500, ys[1] + h2 + 2400
    drops = defaultdict(list)

    def drop(net, x, y, layer=1):
        if layer == 1:
            a.join(net, 1, x, y, single=True)
        if layer <= 2:
            a.join(net, 2, x, y, single=True)
        drops[net].append((x, y))

    x = 6000
    counts = Counter()
    matched = defaultdict(list)
    partners = {}
    for i, j, tile in slots:
        y = ys[j]
        w, length, _ = tile[0]["size"]
        pitch = max(gate_pitch, nm(length) + 1500)
        pitch += (-pitch) % 20
        dx = max(1050, nm(length) // 2 + 550)
        ext = pitch // 2 if len(tile) == 2 else 0
        x += dx + ext
        pair = len(tile) == 2
        if pair and tile[0]["name"] != tile[1]["name"]:
            names = tuple(sorted(inst["name"] for inst in tile))
            partners.setdefault(names, []).extend(inst["name"] for inst in tile)
        # Each physical gate has its own index, even on a self-shared device.
        k = counts[tile[0]["name"]]
        d, gy = a.row(
            tile,
            x,
            y,
            j,
            pitch,
            k,
            pt if j else nb,
            lower=([t["nodes"][1] for t in tile] if j else []),
            clearance=dx,
        )
        for side, inst in zip((-1, 1), tile):
            key = inst["name"]
            counts[key] += 1
            matched[key].append((x + side * ext, y))
            drop(inst["nodes"][0], x + side * d, y)
            drop(inst["nodes"][1], x + side * ext, y + (-gy if j else gy))
        drop(tile[0]["nodes"][2], x if pair else x + d, y)
        x += dx + ext + 2100
    active_end = x + 1000
    if extras:
        x = passive_bank(a, extras, profile, folder, x + 3500, max(tracks.values()), drop)
    width = x + 5500
    height = max(pt + 2600, a.cell.bbox().top + 2200)
    if floating_cap:
        a.ordering["structure"] = "floating_capacitor"
    else:
        a.ring(vss, db.Box(650, 650, width - 650, height - 650), perimeter=True)
    for j, net in enumerate((vss, vdd)):
        if not net:
            continue
        y = pt if j else 650
        if rows[j]:
            a.ring(net, db.Box(3000, pb if j else nb, active_end, pt if j else nt), bool(j))
        if not j and rows[0]:
            a.pad(a.t.metals[1], 4100, (nb + 650) // 2, 230, (nb - 650) // 2)
        if j and not rows[1]:
            a.pad(a.t.metals[1], 5000, y, 450, 300)
        span = active_end if j and extras else width
        a.pin(net, span // 2, y, "INOUT", "POWER" if j else "GROUND", span // 2 - 1800)
        for level in (1, 2):
            a.join(net, level, 4100 + 900 * j, y, horizontal=True)
        if net in tracks:
            drops[net].append((4100 + 900 * j, y))
    for i, net in enumerate(nets):
        y = tracks[net]
        if net in ports.values() and net not in (vdd, vss):
            direction = "INPUT" if pins[net] == {"G"} else "INOUT" if "S" in pins[net] else "OUTPUT"
            if net == passive_input:
                direction = "INPUT"
            if floating_cap:
                direction = "INOUT"
            px = 1700 if direction == "INPUT" else width - 1700
            a.pin(net, px, y, direction)
            drops[net].append((px, y))
        xs = [px for px, _ in drops[net]]
        if not xs:
            raise ValueError("Missing physical terminal on " + net)
        a.wire(net, 2, min(xs), y, max(xs))
        for px, py in drops[net]:
            if py != y:
                a.wire(net, 3, px, py, y)
        for px in sorted(set(xs)):
            a.join(net, 2, px, y, single=True)
    roles = [kind for kind, tiles in zip(("nmos", "pmos"), rows) if tiles]
    if extras:
        roles.append("passive")
    matching = []
    for names, pattern in partners.items():
        centers = [[sum(axis) / len(matched[name]) for axis in zip(*matched[name])] for name in names]
        if centers[0] != centers[1]:
            raise ValueError(f"Centroid mismatch on {names}")
        matching.append(
            dict(
                devices=list(names),
                pattern=pattern,
                grid=[pattern],
                centroids_nm=centers,
                common_centroid=True,
            )
        )
    return (width, height), roles, matching, []


def passive_bank(a, extras, profile, folder, x, base, drop, *, first=0, rotate=False, masks=None):
    """Reserve one side of the routing channel for native R/C and PNP.
    The footprint and terminal access vary, the M3 drop policy is common.
    """
    for i, inst in enumerate(extras, first):
        if rotate and inst["kind"] not in ("res", "cap"):
            raise ValueError("Only native R/C tiles may rotate")
        # A bank may contain hundreds of repeated IHP units. Generate each
        # distinct PCell once per candidate. Rotate copies of the regions,
        # preserving terminal remapping and per-instance connectivity.
        mask_key = i
        if profile.is_ihp and inst["kind"] in ("res", "cap"):
            from mg.ihp_cells import dimensions

            mask_key = (profile.name, inst["kind"], inst["model"].lower(), *dimensions(inst)[:2])
        if masks is not None and mask_key in masks:
            shapes, ports = masks[mask_key]
        elif profile.is_ihp:
            from mg.ihp_cells import build, dimensions

            w, length, _ = dimensions(inst)
            p = build(
                profile,
                dict(inst, model=inst["model"].lower(), size=(w, length)),
                1,
                folder / "pcells" / str(i),
            )
            shapes = {}
            for idx in p.layout.layer_indexes():
                info = p.layout.get_info(idx)
                if info.layer != 189:
                    shapes[(info.layer, info.datatype)] = db.Region(p.cell.shapes(idx)).merged()
            ports = {}
            for key, (layer, px, py, ex) in p.access.items():
                if inst["kind"] == "cap":
                    # The PDK stack includes the cut down to M2.
                    contact = min(
                        (q.bbox().center() for q in shapes[29, 0].each()),
                        key=lambda t: abs(t.x - ex),
                    )
                    ports[key] = (3, contact.x, contact.y)
                else:
                    ports[key] = (2, ex, py)
        else:
            shapes, ports = native_device(inst, profile, a.t)
        if masks is not None and inst["kind"] in ("res", "cap"):
            masks[mask_key] = masks[i] = shapes, ports
        if rotate:
            # Rotate the actual PCell, including body taps and markers. Never
            # exchange model W/L. Rebuild the local escape on its preferred axis.
            shapes = {k: region.transformed(db.Trans.R90) for k, region in shapes.items()}
            ports = {k: (layer, -py, px) for k, (layer, px, py) in ports.items()}
        box = db.Box()
        for region in shapes.values():
            box += region.bbox()
        # Keep the local terminal fanout above every bus.
        tx, ty = x - box.left, base + 3000 - box.bottom
        bounds = box.transformed(db.Trans(tx, ty))
        for mask, region in shapes.items():
            a.put(mask, region.transformed(db.Trans(tx, ty)))
        if profile.is_ihp and inst["kind"] == "bjt":
            for idx in p.layout.layer_indexes():
                info = p.layout.get_info(idx)
                if info.layer == 63:
                    for s in p.cell.shapes(idx).each():
                        if s.is_text():
                            a.put(
                                (info.layer, info.datatype),
                                s.text.transformed(db.Trans(tx, ty)),
                            )
        kind = inst["kind"]
        keys = {"cap": ["C1", "C2"], "res": ["R1", "R2", "BN"], "bjt": ["C", "B", "E"]}[kind]
        uid = inst["name"] + "[0]"
        a.devices[uid] = dict(
            kind=kind,
            model=inst["model"],
            row=2,
            rotation_deg=90 if rotate else 0,
            x=bounds.left / 1000,
            y=bounds.bottom / 1000,
            w=bounds.width() / 1000,
            h=bounds.height() / 1000,
            center_nm=[bounds.center().x, bounds.center().y],
            terminals=dict(zip(keys, inst["nodes"])),
        )
        for j, (term, n) in enumerate(zip(keys, inst["nodes"], strict=True)):
            if term == "BN" and term not in ports:
                if n.upper() not in profile.conventions["ground_names"]:
                    raise ValueError("Substrate resistor requires a ground tie")
                # The bulk is the common contacted substrate.
                a.terminals.append((uid + ".BN", n, 1, 650, 650))
                continue
            layer, px, py = ports[term]
            px += tx
            py += ty
            a.terminals.append((uid + "." + term, n, layer, px, py))
            if kind == "cap" and profile.is_ihp:
                a.pad(a.t.metals[2], px, py, 220, 220)
            if rotate and kind == "cap":
                # Stacked contacts line up after R90. Fan out on M2 before
                # rising onto distinct M3 columns outside the plate footprint.
                if a.t is GF:
                    a.join(n, 2, px, py, single=True)
                gap = 1900 if a.t is SKY else 1100
                ex = bounds.left - gap if j == 0 else bounds.right + gap
                a.wire(n, 2, px, py, ex)
                drop(n, ex, py, 2)
            elif rotate and profile.is_ihp and term == "BN":
                # The substrate contact is just below the low poly end in
                # R0. After R90 give it a separate, outboard vertical lane.
                ex = bounds.right + 950
                a.wire(n, 2, px, py, ex)
                drop(n, ex, py, 2)
            elif kind == "bjt" and profile.is_ihp and term == "B":
                a.wire(n, 2, px, py, px - 850, 180)
                drop(n, px - 850, py, 2)
            elif kind == "res" and not profile.is_ihp:
                a.join(n, 1, px, py, single=True)
                left = px < bounds.center().x if rotate else j == 0
                ex = px + (-1100 if left else 1100)
                a.wire(n, 2, px, py, ex)
                drop(n, ex, py, 2)
            elif kind == "bjt" and not profile.is_ihp:
                if layer == 1:
                    a.join(n, 1, px, py, single=True)
                ex = [bounds.left - 1100, bounds.right + 1100, px][j]
                # When C, B and E lie on one horizontal line the inner
                # contact must leave vertically. Never cross it on M2.
                if (
                    len(set(inst["nodes"][:3])) == 3
                    and max(pt[2] for pt in ports.values()) - min(pt[2] for pt in ports.values()) < 300
                ):
                    contacts = sorted(tx + pt[1] for pt in ports.values())
                    ex = {contacts[0]: bounds.left - 1100, contacts[-1]: bounds.right + 1100}.get(px, px)
                if j < 2 and inst["nodes"][0] == inst["nodes"][1]:
                    ex = bounds.right + 1100 if tx + ports["E"][1] < px else bounds.left - 1100
                if j == 1 and inst["nodes"][0] == inst["nodes"][1] and abs(py - ty - ports["C"][2]) < 300:
                    a.wire(n, 2, px, py, tx + ports["C"][1])
                    continue
                if ex != px:
                    a.wire(n, 2, px, py, ex, a.t.bjt_half)
                drop(n, ex, py, 2)
            else:
                drop(n, px, py, layer)
        x = bounds.right + 5000
    return x


def native_device(inst, profile, tech):
    from mg import passives
    from mg.fixed_cells import build_fixed_device
    from mg.glayout_devices import mapped_pdk

    mapped_pdk(profile).activate()
    kind, model, p = inst["kind"], inst["model"], inst["params"]
    if kind in ("res", "cap"):
        prefix = "" if tech is SKY else ("r_" if kind == "res" else "c_")
        w, length = (
            _length_um(p[prefix + k], tech is SKY)[0]
            for k in (("w", "l") if tech is SKY else ("width", "length"))
        )
    if kind == "res":
        c = (
            passives.poly_resistor(w, length, model)
            if tech is GF
            else passives.sky130_poly_resistor(profile, model, w, length)
        )
        keys = {"p": "R1", "n": "R2"}
    elif kind == "cap":
        stack = passives.mim_model_stack(model) if tech is GF else None
        if tech is GF and stack not in ("m4m5", "m2m3"):
            raise ValueError("Unsupported MIM option for unified routing")
        c = (
            passives.mim_cap(w, stack=stack, length=length, antenna_relief=inst.get("antenna_relief", False))
            if tech is GF
            else passives.sky130_mim_cap(profile, model, w, length)
        )
        keys = {"p": "C1", "n": "C2"}
    elif kind == "bjt" and "pnp" in model.lower():
        c = build_fixed_device(profile, model)
        keys = {"c": "C", "b": "B", "e": "E"}
    else:
        raise ValueError("Missing native device " + model)

    def point(x):
        return round(x * 200) * 5

    shapes = {}
    for mask, polygons in c.get_polygons(by_spec=True).items():
        region = db.Region()
        for polygon in polygons:
            region.insert(db.Polygon([db.Point(point(x), point(y)) for x, y in polygon]))
        shapes[mask] = region.merged()
    ports = {}
    for label, key in keys.items():
        port = next(v for n, v in c.ports.items() if n.lower().startswith(label + "_"))
        level = next(k for k, v in tech.metals.items() if v == tuple(port.layer))
        if kind == "cap" and tech is SKY:
            level = 3
        ports[key] = (level, *map(point, port.center))
    return shapes, ports

"""Shared MOS primitives from gLayout (OpenFASOC) and the SG13 layer adapter.

MG owns the electrical sizing and array intent. The same gLayout functions
build the contacted fingers on every supported process. The router has a
separate model of the available metal stack and access clearances.
"""

from functools import lru_cache
from typing import ClassVar

# SG13 has an implicit substrate and implicit n-type diffusion. gLayout
# needs construction layers for both to size the well and expose ports.
# They must never map to a physical implant, deep well or marker.
_IMPLICIT = {"pwell": (999, 0), "n+s/d": (999, 1)}


def sg13_layers(profile):
    """Physical gLayers shared by the router and the SG13 MappedPDK."""
    if profile.name not in ("ihp-sg13g2", "ihp-sg13cmos5l"):
        raise ValueError(f"No SG13 layer mapping for {profile.name}")
    masks = {
        "via1": (19, 0),
        "via2": (29, 0),
        "via3": (49, 0),
        "active_diff": (1, 0),
        "active_tap": (1, 0),
        "poly": (5, 0),
        "nwell": (31, 0),
        "p+s/d": (14, 0),
        "mcon": (6, 0),
    }
    for i in range(1, 5):
        key = f"met{i}"
        layer = profile.layer_gds(key)
        masks[key] = layer
        masks[key + "_pin"] = (layer[0], 2)
        masks[key + "_label"] = (layer[0], 25)
    return masks


def _sg13_rules():
    # Dimensions in um. Conservative contact enclosures and metal landing
    # sizes include spacing for neighbouring fingers and the well tie.
    rules = {
        "poly": {
            "poly": dict(min_width=0.13, min_separation=0.25),
            "active_diff": dict(overhang=0.35, min_separation=0.25),
            "mcon": dict(min_separation=0.20, min_enclosure=0.12),
        },
        "active_diff": {
            "active_diff": dict(min_width=0.15, min_separation=0.5),
            "active_tap": dict(min_separation=0.65),
            "mcon": dict(min_enclosure=0.07),
        },
        "active_tap": {
            "active_tap": dict(min_width=0.5, min_separation=0.5),
            "mcon": dict(min_enclosure=0.12),
            "pwell": dict(min_enclosure=0.0),
            "nwell": dict(min_enclosure=0.85),
        },
        "mcon": {"mcon": dict(width=0.16, min_separation=0.22)},
        "met1": {"mcon": dict(min_enclosure=0.08)},
    }
    for doping in ("p+s/d", "n+s/d"):
        rules[doping] = {
            doping: dict(min_separation=0.5),
            "active_diff": dict(min_enclosure=0.18),
            "active_tap": dict(min_enclosure=0.18),
        }
    for level in range(1, 5):
        metal = f"met{level}"
        rules.setdefault(metal, {})[metal] = dict(min_width=0.32, min_separation=0.32)
        if level < 4:
            via = f"via{level}"
            rules[via] = {
                via: dict(width=0.19, min_separation=0.23),
                metal: dict(min_enclosure=0.105),
                f"met{level + 1}": dict(min_enclosure=0.105),
            }
    return rules


@lru_cache(maxsize=2)
def sg13_mapped_pdk(name):
    from glayout import MappedPDK
    from mg.pdk_profile import resolve

    class SG13MappedPDK(MappedPDK):
        routing_metals: ClassVar[tuple] = ("met1", "met2", "met3", "met4")

        @property
        def grid_size(self):
            # Fabrication grid in um. Keep the GDS database unit at 1 nm.
            return 0.005

        def util_max_metal_seperation(self, metal_levels=range(1, 5)):
            return super().util_max_metal_seperation(metal_levels)

    masks = {**sg13_layers(resolve(name)), **_IMPLICIT}
    return SG13MappedPDK(
        name=name,
        layers=masks,
        glayers=masks,
        grules=_sg13_rules(),
        models={"nfet": "sg13_lv_nmos", "pfet": "sg13_lv_pmos", "mimcap": "cap_cmim"},
        pdk_files={},
    )


def mapped_pdk(profile):
    if profile.is_ihp:
        return sg13_mapped_pdk(profile.name)
    import glayout

    return getattr(glayout, profile.glayout_pdk)


def physical_cell(pdk, cell):
    """Strip implicit process markers only on a private, flattened instance."""
    if pdk.name not in ("ihp-sg13g2", "ihp-sg13cmos5l"):
        return cell
    if cell.references:
        cell = cell.flatten()
    cell.remove_layers(list(_IMPLICIT.values()), recursive=False)
    for name, port in list(cell.ports.items()):
        if tuple(port.layer) in _IMPLICIT.values():
            del cell.ports[name]
    return cell


def mos(pdk, kind, *, width, length, fingers=1, multipliers=1, with_dummy=False, with_tie=True, dnwell=False):
    """Build one electrically sized MOS cell. All dimensions are per finger."""
    import glayout

    if kind not in ("pmos", "nmos"):
        raise ValueError(f"Invalid MOS kind {kind}")
    if dnwell and (kind != "nmos" or "dnwell" not in pdk.glayers):
        raise ValueError(f"Unsupported deep well on {pdk.name} {kind}")
    if any(type(n) is not int or n < 1 for n in (fingers, multipliers)):
        raise ValueError("MOS finger and multiplier counts must be positive integers")
    width, length = channel_dimensions(pdk, width, length)
    drawn = landing_width(pdk, width)
    kwargs = dict(
        width=drawn,
        length=length,
        fingers=fingers,
        multipliers=multipliers,
        with_dummy=with_dummy,
        with_tie=with_tie,
        with_substrate_tap=dnwell,
    )
    if kind == "nmos":
        cell = glayout.nmos(pdk, with_dnwell=dnwell, **kwargs)
    else:
        cell = glayout.pmos(pdk, **kwargs)
    cell = physical_cell(pdk, cell)
    if drawn != width:
        cell = contacted_channel(pdk, cell, width, length, (fingers + 2 * int(with_dummy)) * multipliers)
    return strap_sources(pdk, fill_source_drain_contacts(pdk, cell))


def channel_dimensions(pdk, width, length):
    """Reject dimensions gLayout would silently snap or round up."""
    from mg.mos_rules import dimension_issue

    for key, value, layer in (("width", width, "active_diff"), ("length", length, "poly")):
        minimum = pdk.get_grule(layer)["min_width"]
        issue = dimension_issue(key, float(value), minimum, None, pdk.grid_size)
        if issue:
            raise ValueError(f"{pdk.name} {issue[1]}")
    return round(float(width), 9), round(float(length), 9)


def landing_width(pdk, width):
    """Reserve the height of one complete contact stack on narrow devices."""
    if pdk.name in ("gf180", "ihp-sg13g2", "ihp-sg13cmos5l"):
        return max(width, 0.5)
    return width


def _polygon(points):
    import klayout.db as db

    return db.Polygon([db.Point(round(x * 1000), round(y * 1000)) for x, y in points])


def contacted_channel(pdk, master, width, length, gates):
    """Trim the gate-bearing strip without trimming contact or metal landings."""
    from gdsfactory import Component
    import klayout.db as db

    layers = master.get_polygons(by_spec=True)
    active = pdk.get_glayer("active_diff")
    poly = db.Region()
    for points in layers[pdk.get_glayer("poly")]:
        poly.insert(_polygon(points))
    min_strip = 360 if active == (22, 0) else 300
    channels = db.Region()
    new = Component()
    for layer, polygons in layers.items():
        for points in polygons:
            if layer == active:
                shape = _polygon(points)
                if not (db.Region(shape) & poly).is_empty():
                    box = shape.bbox()
                    if not shape.is_box() or box.height() != 500:
                        raise ValueError("Unexpected gLayout active strip")
                    inset = (500 - round(width * 1000)) // 2
                    strip = db.Box(box.left, box.bottom + inset, box.right, box.top - inset)
                    region = db.Region(strip)
                    if strip.height() < min_strip:
                        # Keep the original diffusion around each contact.
                        # A straight neck spans the gate plus both shoulders.
                        region += db.Region(shape) - poly.sized(100, 0)
                    channels += region
                    for part in region.merged().each():
                        new.add_polygon(
                            [(pt.x / 1000, pt.y / 1000) for pt in part.each_point_hull()], layer=layer
                        )
                    continue
            new.add_polygon(points, layer=layer)
    drawn = list((channels & poly).merged().each())
    size = (round(length * 1000), round(width * 1000))
    if len(drawn) != gates or any(
        not p.is_box() or (p.bbox().width(), p.bbox().height()) != size for p in drawn
    ):
        raise ValueError("Contacted channel does not match requested dimensions")
    new.add_ports(master.ports)
    return new


def _finger_links(pdk, master):
    """Yield (finger, landing, bus, direct) for SKY130 fingers that reach their bus through li1.

    ``landing`` is the part of the bus above the finger: the bus of a stacked
    device is L-shaped, so its bounding box also covers foreign metal.
    ``direct`` tells that no other metal 1 lies between the finger and its bus.
    """
    import klayout.db as db

    layers = master.get_polygons(by_spec=True)

    def region(name):
        return db.Region([_polygon(points) for points in layers.get(pdk.get_glayer(name), ())]).merged()

    metal, local, cuts = region("met2"), region("met1"), region("via1")
    channels = region("active_diff").interacting(region("poly"))
    for finger in metal.interacting(channels).each():
        box = finger.bbox()
        if not finger.is_box():
            continue  # already joined to its bus
        for contact in local.interacting(db.Region(finger)).each():
            # The contact may pass under other buses. Its cuts mark its own bus.
            landed = metal.interacting(cuts & db.Region(contact))
            buses = [m for m in landed.each() if m.bbox().bottom > box.top]
            if len(buses) == 1:
                bus = db.Region(buses[0])
                above = db.Box(box.left, box.top, box.right, buses[0].bbox().top)
                landing = (bus & db.Region(above)).bbox()
                # sideways the bus extends beyond the finger, and a cut may use that metal
                full = buses[0].bbox()
                band = bus & db.Region(db.Box(full.left, landing.bottom, full.right, landing.top))
                landing = band.bbox()
                gap = db.Box(box.left, box.top, box.right, landing.bottom).enlarged(140, 0)
                between = (metal & db.Region(gap)) - bus - db.Region(finger)
                yield box, landing, buses[0].bbox(), between.is_empty()


def _with_boxes(pdk, master, drawn):
    """Copy ``master`` and add boxes, given in nm for each generic layer."""
    from gdsfactory import Component

    out = Component()
    for layer, polygons in master.get_polygons(by_spec=True).items():
        for points in polygons:
            out.add_polygon(points, layer=layer)
    for name, boxes in drawn.items():
        for b in boxes:
            out.add_polygon(_corners(b), layer=pdk.get_glayer(name))
    out.add_ports(master.ports)
    out.info.update(master.info)
    return out


def _corners(b):
    corners = ((b.left, b.bottom), (b.right, b.bottom), (b.right, b.top), (b.left, b.top))
    return [(x / 1000, y / 1000) for x, y in corners]


def strap_sources(pdk, master):
    """Join each SKY130 source finger to the source bus in metal 1.

    gLayout stops the finger short of the bus, so the current drops to local
    interconnect (12.8 ohm/sq) and returns through a single cut. The drain bus
    lies beyond the source bus and needs ``finger_bridges``. Rows of matched
    devices are not strapped, since only one of their devices could be.
    """
    if pdk.name != "sky130":
        return master
    import klayout.db as db

    straps = [
        db.Box(finger.left, finger.top, finger.right, landing.bottom)
        for finger, landing, _, direct in _finger_links(pdk, master)
        if direct
    ]
    return _with_boxes(pdk, master, {"met2": straps})


def finger_bridges(pdk, master, cuts_per_finger=2):
    """Metal 2 bridges, in nm, for the SKY130 fingers that metal 1 does not join.

    Returns (metal 2 box, via cuts, bus) for each finger, in the frame of ``master``.
    """
    bridges = []
    if pdk.name != "sky130":
        return bridges
    import klayout.db as db

    for finger, landing, bus, _ in _finger_links(pdk, master):
        cuts = _bridge_cuts(finger, landing, cuts_per_finger)
        bottom, top = min(c.bottom for c in cuts) - 85, max(c.top for c in cuts) + 85
        bridges.append((db.Box(finger.left, bottom, finger.right, top), cuts, bus))
    return bridges


def draw_bridges(pdk, master):
    """Add every finger bridge to a device that no router will cross."""
    bridges = finger_bridges(pdk, master)
    if not bridges:
        return master
    return _with_boxes(
        pdk, master, {"met3": [b[0] for b in bridges], "via2": [cut for b in bridges for cut in b[1]]}
    )


def bridge_routed(ctx, top, pdk):
    """Bridge fingers over their neighbouring bus where routing left metal 2 free.

    A lone device takes every finger that fits. In a matching group a terminal is
    bridged on all fingers of all devices or on none, so a pair never gets
    unequal wiring. Returns None for other processes.
    """
    if pdk.name != "sky130":
        return None
    wanted = _bridge_groups(ctx, pdk)
    space = _RoutedMetal(ctx, top, pdk)
    report = dict(bridged=[], partial=[], blocked=[])
    for names, options in wanted.values():
        total = len(options[1])
        if not total:
            continue
        done = total if space.add(options[2]) or space.add(options[1]) else 0
        if not done:
            parts = {}  # both lists hold one bridge per finger, in the same order
            for index, bridge in enumerate(options[1]):
                parts.setdefault(space.owner(bridge[2])[1] if len(names) > 1 else index, []).append(index)
            for part in parts.values():
                if any(space.add([options[count][i] for i in part]) for count in (2, 1)):
                    done += len(part)
        report["bridged" if done == total else "partial" if done else "blocked"] += names
    return {key: sorted(names) for key, names in report.items()}


def bridge_clearances(ctx, pdk):
    """Physical M2 corridors in microns for optional finger straps."""
    if pdk.name != "sky130":
        return ()
    from mg.design_context import BoundingBox

    return tuple(
        BoundingBox(box.left / 1000, box.bottom / 1000, box.right / 1000, box.top / 1000)
        for _, options in _bridge_groups(ctx, pdk).values()
        for box, _, _ in options[1]
    )


def _bridge_groups(ctx, pdk):
    """Match the same transformed finger sites before and after routing."""
    import klayout.db as db

    group = {name: name for name in ctx.references}

    def root(name):
        while group[name] != name:
            name = group[name]
        return name

    members = [g.devices for g in ctx.matching_groups.values()]
    by_reference = {}
    for name, ref in ctx.references.items():
        by_reference.setdefault(id(ref), []).append(name)
    for names in [*members, *by_reference.values()]:
        names = [n for n in names if n in group]
        for other in names[1:]:
            group[root(other)] = root(names[0])

    masters, wanted = {}, {}
    for names in by_reference.values():
        ref = ctx.references[names[0]]
        if not any(ctx.devices[n].is_mos for n in names):
            continue
        x, y = (round(float(v) * 1000) for v in ref.origin)
        move = db.ICplxTrans(1, float(ref.rotation or 0), bool(ref.x_reflection), x, y)
        entry = wanted.setdefault(root(names[0]), ([], {2: [], 1: []}))
        entry[0].extend(names)
        for count, bridges in entry[1].items():
            key = id(ref.parent), count
            if key not in masters:
                masters[key] = finger_bridges(pdk, ref.parent, count)
            bridges += [
                (box.transformed(move), [cut.transformed(move) for cut in cuts], bus.transformed(move))
                for box, cuts, bus in masters[key]
            ]
    return wanted


class _RoutedMetal:
    """Metal 2 of the routed SKY130 layout, split by net, with its via cuts."""

    def __init__(self, ctx, top, pdk):
        import klayout.db as db

        self.top, self.layers = top, (pdk.get_glayer("met3"), pdk.get_glayer("via2"))
        shapes = top.get_polygons(by_spec=True)
        self.drawn, self.cuts = (
            db.Region([_polygon(points) for points in shapes.get(layer, ())]).merged()
            for layer in self.layers
        )
        self.nets, known = {}, db.Region()
        for item in [*ctx.segments, *ctx.vias]:
            layers = (
                [item.layer] if hasattr(item, "layer") else ctx.rules.layers_traversed(item.lower, item.upper)
            )
            if "met3" in layers:
                b = item.bbox()
                box = db.Box(*(round(v * 1000) for v in (b.xmin, b.ymin, b.xmax, b.ymax)))
                self.nets.setdefault(item.net, db.Region()).insert(box)
                known.insert(box)
        # Metal that the router did not draw belongs to no known net. Template pins are drawn later.
        self.nets[None] = self.drawn - known
        for item in ctx.obstacles:
            if item.layer == "met3" and item.kind != "device_geometry":
                b = item.bbox
                self.nets[None].insert(db.Box(*(round(v * 1000) for v in (b.xmin, b.ymin, b.xmax, b.ymax))))
        self.buses = [
            (net, p.terminal, db.Point(round(p.x * 1000), round(p.y * 1000)))
            for net, points in ctx.net_to_access.items()
            for p in points
            if p.layer == "met2"
        ]

    def owner(self, bus):
        """The net and the terminal of a device bus, read from the access points on it."""
        found = {(net, terminal) for net, terminal, point in self.buses if bus.enlarged(5).contains(point)}
        return found.pop() if len(found) == 1 else (None, None)

    def add(self, bridges):
        """Draw all bridges when none of them breaks a metal 2 or via rule."""
        import klayout.db as db

        cuts = db.Region([cut for _, own, _ in bridges for cut in own])
        if not (cuts.sized(170) & self.cuts).is_empty():
            return False
        new = {}
        for box, _, bus in bridges:
            new.setdefault(self.owner(bus)[0], db.Region()).insert(box)
        for net, boxes in new.items():
            # Unnamed metal is foreign to every net, also to an unnamed bus.
            other = db.Region()
            for name, region in self.nets.items():
                if not net or name != net:
                    other += region
            wide = other.merged().sized(-1500).sized(1500)  # metal above 3 um needs 0.28 um
            if not ((boxes.sized(140) & other) + (boxes.sized(280) & wide)).is_empty():
                return False
        # The union must not leave a new narrow gap, also not inside one net.
        boxes = db.Region([box for box, _, _ in bridges])
        near = self.drawn & db.Region(boxes.bbox().enlarged(1000))
        gaps = (near + boxes).merged().space_check(140).polygons() - near.space_check(140).polygons()
        if not gaps.is_empty():
            return False
        self.drawn = (self.drawn + boxes).merged()
        self.cuts += cuts
        for net, boxes in new.items():
            self.nets[net] = self.nets.get(net, db.Region()) + boxes
        for box, own_cuts, _ in bridges:
            self.top.add_polygon(_corners(box), layer=self.layers[0])
            for cut in own_cuts:
                self.top.add_polygon(_corners(cut), layer=self.layers[1])
        return True


def _bridge_cuts(finger, landing, cuts_per_finger):
    """SKY130 via cuts (150 nm, 170 nm apart) on a finger top and on its bus.

    Each cut keeps 85 nm of metal on two opposite sides and 55 nm on the others.
    """
    import klayout.db as db

    if finger.width() < 260 or landing.height() < 260 or finger.height() < 320:
        raise ValueError("SKY130 finger or bus is too narrow for a via")
    left = finger.center().x - 75
    count = min(cuts_per_finger, 2 if finger.height() >= 640 else 1)
    cuts = [db.Box(left, y, left + 150, y + 150) for y in (finger.top - 235 - 320 * k for k in range(count))]
    # The bus can end at the finger edge, so its cut moves inwards.
    left = min(max(left, landing.left + 85), landing.right - 235)
    bottom = landing.center().y - 75
    return cuts + [db.Box(left, bottom, left + 150, bottom + 150)]


def align_gate_contacts(pdk, master, labels, fingers):
    """Connect matched gates at equal poly distance using the lower conductor.

    gLayout places taps on different horizontal buses. Keep those buses and
    all access ports fixed. Put the poly contacts halfway between the buses
    and span the half-step in LI (SKY130) or M1 (GF180). Work in nm.
    """
    if pdk.name not in ("sky130", "gf180", "gf180mcu") or len(labels) != 2:
        return master
    import klayout.db as db
    from gdsfactory import Component

    sky = pdk.name == "sky130"
    levels = {round(master.ports[f"{label}_gate_W"].center[1] * 1000) for label in labels}
    if len(levels) != 2:
        return master
    mid = round(sum(levels) / 10) * 5
    cut_layer, local_layer = pdk.get_glayer("mcon"), pdk.get_glayer("met1")
    npc_layer = (95, 20) if sky else None
    layers = master.get_polygons(by_spec=True)

    def region(layer):
        return db.Region([_polygon(points) for points in layers.get(layer, ())]).merged()

    poly = region(pdk.get_glayer("poly"))
    local = region(local_layer)
    npc = region(npc_layer)
    cuts = region(cut_layer)
    rules = pdk.get_grule("mcon")
    size = round(rules["width"] * 1000)
    space = round(rules["min_separation"] * 1000)
    half_pitch = ((size + space + 9) // 10) * 5
    gap = round(pdk.get_grule("met1")["min_separation"] * 1000)
    enclosure = 80 if sky else 70
    pads = {}
    for shape in cuts.interacting(poly).each():
        cut = shape.bbox()
        x, y = cut.center().x, cut.center().y
        if y not in levels:
            continue
        # Reject unknown contact stacks and leave multi-cut arrays intact.
        if not shape.is_box() or cut.width() != size or cut.height() != size or x in pads:
            return master
        pad = local.interacting(db.Region(cut))
        if not pad.is_box() or pad.bbox().center() != cut.center():
            return master
        if sky:
            cap = npc.interacting(db.Region(cut))
            if not cap.is_box() or cap.bbox().center() != cut.center() or cap.bbox().width() > 400:
                return master
        pads[x] = (cut, pad)
    if len(pads) != fingers:
        return master

    # Use the same number of contacts on every finger. Never change poly
    # geometry or move a dummy, diffusion contact, via or terminal.
    def plan(offsets):
        additions = {cut_layer: [], local_layer: []}
        if sky:
            additions[npc_layer] = []
        planned = db.Region()
        for cut, pad in pads.values():
            landing = db.Box()
            for dx in offsets:
                via = cut.moved(dx, mid - cut.center().y)
                if not (db.Region(via.enlarged(enclosure)) - poly).is_empty():
                    return None
                if not (db.Region(via.enlarged(space)) & (cuts - db.Region(cut))).is_empty():
                    return None
                landing += via
                additions[cut_layer].append(via)
            strap = pad.bbox() + landing.enlarged(enclosure)
            if not (db.Region(strap.enlarged(gap)) & ((local - pad) + planned)).is_empty():
                return None
            planned.insert(strap)
            additions[local_layer].append(strap)
            if sky:
                additions[npc_layer].append(landing.enlarged(100))
        return additions

    # A single centred cut can raise the faster terminal's resistance.
    # Keep the original contact pattern if a full pair will not fit.
    additions = plan((-half_pitch, half_pitch))
    if not additions:
        return master
    out = Component()
    for layer, polygons in layers.items():
        for points in polygons:
            if layer in (cut_layer, npc_layer):
                centre = _polygon(points).bbox().center()
                if centre.x in pads and centre == pads[centre.x][0].center():
                    continue
            out.add_polygon(points, layer=layer)
    for layer, boxes in additions.items():
        for box in boxes:
            out.add_polygon(_corners(box), layer=layer)
    out.add_ports(master.ports)
    out.info.update(master.info)
    out.info["aligned_gate_contacts"] = len(additions[cut_layer])
    return out


def fill_source_drain_contacts(pdk, master):
    """Use every legal cut in each SKY130 source and drain contact column.

    gLayout builds these columns with ``via_array(minus1=True)``, one cut short.
    SKY130 diffusion cuts are 185 (n+) or 585 (p+) ohm each, so a 1 um device
    with a single cut has an access resistance comparable to its channel.
    Other processes have cuts near 6 to 20 ohm and keep the gLayout drawing.
    Only cuts change. Diffusion, metal and ports stay as drawn.
    """
    if pdk.name != "sky130":
        return master
    from gdsfactory import Component
    import klayout.db as db

    mcon = pdk.get_glayer("mcon")
    layers = master.get_polygons(by_spec=True)

    def region(layer):
        out = db.Region()
        for points in layers.get(layer, ()):
            out.insert(_polygon(points))
        return out.merged()

    size, space = (round(1000 * pdk.get_grule("mcon")[k]) for k in ("width", "min_separation"))
    enclosure = round(1000 * pdk.get_grule("mcon", "active_diff")["min_enclosure"])
    pitch = size + space
    cuts = region(mcon)
    local = region(pdk.get_glayer("met1"))
    filled = db.Region()
    replaced = db.Region()
    for strip in region(pdk.get_glayer("active_diff")).interacting(region(pdk.get_glayer("poly"))).each():
        if not strip.is_box():
            raise ValueError("Unexpected gLayout active strip")
        box = strip.bbox()
        columns = {}
        for cut in cuts.interacting(db.Region(strip)).each():
            columns.setdefault(cut.bbox().left, []).append(cut.bbox())
        count = (box.height() - 2 * enclosure - size) // pitch + 1
        for left, old in columns.items():
            if count <= len(old):
                continue
            bottom = box.bottom + (box.height() - (count - 1) * pitch - size) // 10 * 5
            new = db.Region(
                [
                    db.Box(left, bottom + i * pitch, left + size, bottom + i * pitch + size)
                    for i in range(count)
                ]
            )
            if not (new - local).is_empty():
                raise ValueError("Source or drain metal does not cover its contact column")
            filled += new
            replaced += db.Region(old)
    if filled.is_empty():
        return master
    out = Component()
    for layer, polygons in layers.items():
        if layer != mcon:
            for points in polygons:
                out.add_polygon(points, layer=layer)
    for cut in ((cuts - replaced) + filled).each():
        out.add_polygon([(pt.x / 1000, pt.y / 1000) for pt in cut.each_point_hull()], layer=mcon)
    out.add_ports(master.ports)
    return out


def geometry(component, name):
    """Materialize the exact gLayout mask polygons at MG's 1 nm database unit."""
    import klayout.db as db

    layout = db.Layout()
    layout.dbu = 0.001
    cell = layout.create_cell(name)
    for layer, polygons in component.get_polygons(by_spec=True).items():
        shapes = cell.shapes(layout.layer(*layer))
        for points in polygons:
            shapes.insert(_polygon(points))
    return layout, cell


def clear_bridge_bends(ctx, plans):
    """Slide a free M2 corner onto a legal sub-track to clear a finger.

    The router's grid fits the widest via. A full grid step may jump over
    a perfectly usable wire channel. Keep both endpoints, the total length,
    every branch, and every via fixed. The normal polygon check still runs.
    """
    from mg.design_context import Segment

    metal = "met3"  # SKY130 glayer for M2
    spacing = ctx.rules.min_spacing(metal)
    grid = ctx.rules.manufacturing_grid()
    fixed = [ob.bbox for ob in ctx.obstacles if ob.layer == metal]
    fixed.extend(v.bbox() for p in plans.values() for v in p.vias
                 if metal in ctx.rules.layers_traversed(v.lower, v.upper))
    fixed.extend(ap.footprint(ctx.rules.min_width(metal))
                 for aps in ctx.net_to_access.values() for ap in aps if ap.layer == metal)
    fixed.extend(z.bbox for z in ctx.reserved_zones if metal in z.layers)
    sites = ctx.bridge_clearances
    shifted = 0

    def ends(seg):
        return (seg.x1, seg.y1), (seg.x2, seg.y2)

    for plan in plans.values():
        if plan.partial:
            continue
        for run in list(plan.segments):
            if run.layer != metal or run.pin_escape or run not in plan.segments:
                continue
            blocked = [b for b in sites if run.bbox().inflate(spacing).overlaps(b)]
            if not blocked:
                continue
            axis = int(run.y1 == run.y2)  # perpendicular to the run
            for turn in plan.segments:
                if turn.layer != metal or turn.width != run.width or turn.pin_escape:
                    continue
                if (turn.y1 == turn.y2) == bool(axis):
                    continue
                common = set(ends(run)).intersection(ends(turn))
                if len(common) != 1:
                    continue
                c = common.pop()
                start = next(point for point in ends(run) if point != c)
                end = next(point for point in ends(turn) if point != c)
                sign = 1 if end[axis] > c[axis] else -1
                clearance = spacing + run.width / 2 + grid
                limits = [((b.ymin, b.ymax) if axis else (b.xmin, b.xmax)) for b in blocked]
                edge = max(hi for _, hi in limits) if sign > 0 else min(lo for lo, _ in limits)
                # Start with a pitch and a half so a bend can fit between
                # staggered pads. Check the actual pad envelopes below.
                distance = max((edge - c[axis]) * sign + clearance, 1.5 * (run.width + spacing))
                offset = ctx.rules.snap(c[axis] + sign * distance)
                if min((offset - c[axis]) * sign, (end[axis] - offset) * sign) < run.width:
                    continue
                # A wire cannot move past a T junction, fixed port or a via.
                obstacles = fixed + [s.bbox() for p in plans.values() for s in p.segments
                                     if s is not run and s is not turn and s.layer == metal]
                def point(a):
                    return (a[0], offset) if axis else (offset, a[1])
                path = [start, point(start), point(c), end]
                segments = [Segment(plan.net, metal, *a, *b, run.width) for a, b in zip(path, path[1:])]
                # Allow pre-existing connections at the two unmodified ends only.
                def conflict(box):
                    for anchor in (start, end):
                        if box.contains_point(*anchor):
                            far = segments[-1] if anchor == start else segments[0]
                            return any(s.bbox().inflate(spacing).overlaps(box) for s in (segments[1], far))
                    return any(s.bbox().inflate(spacing).overlaps(box) for s in (*segments, run, turn))
                if any(conflict(box) for box in obstacles):
                    continue
                if any(s.bbox().inflate(spacing).overlaps(box) for s in segments for box in sites):
                    continue
                plan.segments.remove(run)
                plan.segments.remove(turn)
                plan.segments.extend(segments)
                shifted += 1
                break
    return shifted

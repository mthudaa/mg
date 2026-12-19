"""SG13 technology and primitive adapter for the standard MG DesignContext.

The placement engine owns finger sequences, positions and orientations. This
module draws local cells, body contacts and terminal straps in micrometres.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from decimal import Decimal


def explicit_native(profile, hints):
    """Keep the original SG13 slot grammar available for existing designs."""
    if not profile.is_ihp:
        return False
    hints = getattr(hints, "hints", hints) or {}
    return bool(
        set(hints) & {"routing_style", "shared_diffusion", "shared_drain", "common_centroid", "locked"}
    ) or any(isinstance(item, dict) and "common_centroid" in item for item in hints.get("array", []))


def config_for(text, profile):
    from mg.ihp_cells import dimensions
    from mg.netlist_check import validate_layout_netlist

    spec = validate_layout_netlist(text, profile)
    ports = spec["metrics"]["ports"]
    components = [dict(type="subcircuit", subcir=spec["metrics"]["cell"], port=ports)]
    canonical = {n.lower(): n for n in ports}
    for inst in spec["devices"]:
        kind = inst["kind"]
        dimensions(inst)
        if kind in ("nmos", "pmos"):
            terminals = ("drain", "gate", "source", "body")
        elif kind == "res":
            terminals = ("p", "n", "body")
        elif kind == "cap":
            terminals = ("p", "n")
        else:
            terminals = profile.device(inst["model"]).terminals
        params = dict(inst["params"])
        if "ng" in params:
            params["nf"] = params.pop("ng")
        nodes = [canonical.setdefault(n.lower(), n) for n in inst["nodes"]]
        components.append(
            dict(
                type="device",
                name=inst["name"],
                model=inst["model"],
                nodes=dict(zip(terminals, nodes, strict=True)),
                parameters=params,
            )
        )
    return dict(components=components, metadata=dict(pdk=profile.name))


class SG13Technology:
    """Routing stack shared by the two SG13 processes up to Metal4."""

    grid_size = 0.005
    explicit_cuts = True
    routing_metals = ("met1", "met2", "met3", "met4")

    def __init__(self, profile):
        self.name = profile.name
        self.profile = profile
        self.masks = {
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
            self.masks[key] = layer
            self.masks[key + "_pin"] = (layer[0], 2)
            self.masks[key + "_label"] = (layer[0], 25)

    def activate(self):
        from gdsfactory.pdk import Pdk

        Pdk(name=self.name, layers=self.masks).activate()

    def get_glayer(self, key):
        return self.masks[key]

    def layer_to_glayer(self, layer):
        return next(k for k, v in self.masks.items() if v == tuple(layer))

    def get_grule(self, a, b=None):
        if a == "mcon":
            return dict(width=0.16)
        if a == "active_tap" and b == "nwell":
            return dict(min_enclosure=0.5)
        if a == "dnwell":
            return dict(min_separation=2.0)
        if a.startswith("via"):
            return dict(width=0.19, min_separation=0.23, min_enclosure=0.105)
        if a.startswith("met"):
            return dict(min_width=0.32, min_separation=0.32, min_enclosure=0.105)
        if a == "nwell":
            return dict(min_width=0.86, min_separation=1.2, min_enclosure=0.85)
        return dict(min_width=0.32, min_separation=0.5, min_enclosure=0.18)

    def util_max_metal_seperation(self):
        return 0.32

    def snap_to_2xgrid(self, value, return_type="decimal"):
        val = round(float(value), 2)
        return Decimal(str(val)) if return_type == "decimal" else val

    def tapring(self, enclosed_rectangle, sdlayer):
        from gdsfactory import Component

        c = Component()
        x, y = [v / 2 + 0.26 for v in enclosed_rectangle]
        substrate = sdlayer == "p+s/d"
        for layer, half in [((1, 0), 0.26), ((8, 0), 0.27)] + ([((14, 0), 0.44)] if substrate else []):
            for side in (-x, x):
                rect(c, layer, side, 0, half, y + half)
            rect(c, layer, 0, -y, x + half, half)
            # Keep M1 closed. A closed P+ tap around an N-well would be
            # interpreted as a parasitic PNP collector by the SG13 deck.
            if substrate and layer == (1, 0):
                for side in (-1, 1):
                    rect(c, layer, side * (x + half + 0.32) / 2, y, (x + half - 0.32) / 2, half)
            else:
                rect(c, layer, 0, y, x + half, half)
        for side in (-x, x):
            for j in range(int((2 * y - 0.4) / 0.52)):
                rect(c, (6, 0), side, -y + 0.52 + j * 0.52, 0.08, 0.08)
        for side in (-y, y):
            for j in range(int((2 * x - 0.4) / 0.52)):
                px = -x + 0.52 + j * 0.52
                if not (side == y and substrate and abs(px) < 0.65):
                    rect(c, (6, 0), px, side, 0.08, 0.08)
        return c

    def via_component(self, lower, upper):
        from gdsfactory import Component
        from mg.pdk_rules import get_rules

        c = Component()
        rules = get_rules(self)
        for key in rules.layers_traversed(lower, upper):
            rect(c, self.masks[key], 0, 0, 0.20, 0.20)
        for cut in rules.via_stack_between(lower, upper):
            rect(c, self.masks[cut.name], 0, 0, 0.095, 0.095)
        return c

    def device(self, dev, dummy):
        if not dev.is_mos:
            return self.passive(dev)
        from mg.placement_engine import drawn_geometry

        _, count, rows = drawn_geometry(dev)
        if rows != 1:
            raise ValueError("SG13 device exceeds the single row folding limit")
        if "_hv_" in dev.model.lower():
            if dummy or count != 1:
                raise ValueError("Use native SG13 routing for high-voltage arrays")
            return self.passive(dev)
        return self.mos_row(dev, ["A"] * count, dummy, single=True)

    def mos_row(self, dev, sequence, dummy, single=False):
        from gdsfactory import Component
        from mg.matching.layout import _add_rect_ports

        c = Component()
        w, length = dev.finger_width, dev.length
        if min(w, length) <= 0 or w < 0.3 or length < 0.13 or "_lv_" not in dev.model.lower():
            raise ValueError("SG13 context arrays require nominal-voltage MOS")
        h = w / 2
        dx = length / 2 + 0.28
        pitch = round(length + 1.5, 3)
        labels = sorted(set(sequence))
        items = [None] + list(sequence) + [None] if dummy else list(sequence)
        end = pitch * (len(items) - 1) / 2
        outer = end + dx + 1.6
        top = h + 1.95 + 0.85 * len(labels)
        bottom = -h - 1.4 - 1.7 * len(labels)
        pmos = dev.kind == "pmos"
        if pmos:
            rect(c, (31, 0), 0, (top + bottom) / 2, outer + 0.85, (top - bottom) / 2 + 0.85)
        # Four sides form one strongly contacted body ring for the row.
        for layer, half in [((1, 0), 0.26), ((8, 0), 0.27)] + ([] if pmos else [((14, 0), 0.44)]):
            for side in (-outer, outer):
                rect(c, layer, side, (top + bottom) / 2, half, (top - bottom) / 2 + half)
            for y in (top, bottom):
                rect(c, layer, 0, y, outer + half, half)
        for side in (-outer, outer):
            for j in range(int((top - bottom - 0.4) / 0.5)):
                rect(c, (6, 0), side, bottom + 0.5 + j * 0.5, 0.08, 0.08)
        for y in (top, bottom):
            for j in range(int((outer * 2 - 0.4) / 0.5)):
                rect(c, (6, 0), -outer + 0.5 + j * 0.5, y, 0.08, 0.08)
        for name, x, y, angle in (
            ("W", -outer, 0, 180),
            ("E", outer, 0, 0),
            ("N", 0, top, 90),
            ("S", 0, bottom, 270),
        ):
            prefix = "tie" if single else "welltie"
            c.add_port(
                name=f"{prefix}_{name}_top_met_{name}",
                center=(x, y),
                width=0.5,
                orientation=angle,
                layer=(8, 0),
            )
        for i, label in enumerate(items):
            x = pitch * i - end
            rect(c, (1, 0), x, 0, dx + 0.22, h)
            if pmos:
                rect(c, (14, 0), x, 0, dx + 0.40, h + 0.18)
            rect(c, (5, 0), x, 0, length / 2, h + 0.35)
            gy = h + 0.73
            rect(c, (5, 0), x, h + 0.47, length / 2, 0.30)
            rect(c, (5, 0), x, gy, max(0.24, length / 2), 0.23)
            rect(c, (6, 0), x, gy, 0.08, 0.08)
            rect(c, (8, 0), x, gy, 0.2, 0.2)
            for x0 in (x - dx, x + dx):
                m = max(0, int((h - 0.17) / 0.44))
                for j in range(-m, m + 1):
                    rect(c, (6, 0), x0, j * 0.44, 0.08, 0.08)
                rect(c, (8, 0), x0, 0, 0.16, m * 0.44 + 0.16)
            if label is None:
                rect(c, (8, 0), x, gy / 2, dx + 0.16, gy / 2 + 0.18)
                rect(c, (8, 0), x, (top + gy) / 2, 0.16, (top - gy) / 2 + 0.15)
                continue
            k = labels.index(label)
            for px, y, yd in (
                (x, gy, h + 1.45 + k * 0.85),
                (x - dx, 0, -h - 0.7 - k * 1.7),
                (x + dx, 0, -h - 1.55 - k * 1.7),
            ):
                rect(c, (8, 0), px, (y + yd) / 2, 0.16, abs(y - yd) / 2 + 0.16)
                rect(c, (19, 0), px, yd, 0.095, 0.095)
        span = (len(sequence) - 1) * pitch / 2 + dx + 0.35
        for k, label in enumerate(labels):
            prefix = "multiplier_0" if single else label
            for term, y in (
                ("gate", h + 1.45 + k * 0.85),
                ("drain", -h - 0.7 - k * 1.7),
                ("source", -h - 1.55 - k * 1.7),
            ):
                rect(c, (10, 0), 0, y, span, 0.21)
                _add_rect_ports(c, prefix + "_" + term, -span, span, y, 0.42, (10, 0))
        c.info.update(unit_pitch=pitch, dummy_gates=2 * int(dummy), sequence=list(sequence), labels=labels)
        return c

    def passive(self, dev):
        from gdsfactory import Component
        from mg.ihp_cells import build, dimensions
        import klayout.db as db
        from mg.matching.layout import _add_rect_ports

        inst = dict(name=dev.name, kind=dev.kind, model=dev.model, params=dev.params)
        if dev.is_mos and "nf" in inst["params"]:
            inst["params"] = dict(inst["params"])
            inst["params"]["ng"] = inst["params"].pop("nf")
        inst["size"] = dimensions(inst)[:2]
        with TemporaryDirectory(prefix="mg-sg13-") as folder:
            prim = build(self.profile, inst, 1, Path(folder))
        c = Component()
        for idx in prim.layout.layer_indexes():
            info = prim.layout.get_info(idx)
            if info.layer == 189:
                continue
            layer = (info.layer, info.datatype)
            region = db.Region(prim.cell.shapes(idx)).merged()
            for polygon in region.each():
                c.add_polygon(
                    [(p.x / 1000, p.y / 1000) for p in polygon.resolved_holes().each_point_hull()],
                    layer=layer,
                )
            if info.layer == 63:
                for sh in prim.cell.shapes(idx).each():
                    if sh.is_text():
                        c.add_label(sh.text.string, (sh.text.x / 1000, sh.text.y / 1000), layer=layer)
        keys = {"R1": "p", "R2": "n", "C1": "p", "C2": "n", "BN": "body"}
        if dev.is_mos:
            keys.update(D="multiplier_0_drain", G="multiplier_0_gate", S="multiplier_0_source", B="body")
        for term, (_, _, y, x) in prim.access.items():
            name = keys.get(term, term.lower())
            x, y = x / 1000, y / 1000
            if dev.is_mos and term == "G":
                # The native HV gate pad sits 0.72 µm from the source stub.
                # Extend it outwards so the grid can fit independent via pads.
                offset = 0.32 if y >= 0 else -0.32
                rect(c, (10, 0), x, y + offset / 2, 0.16, abs(offset) / 2 + 0.14)
                y += offset
            rect(c, (10, 0), x, y, 0.2, 0.2)
            if name == "body":
                c.add_port(
                    name="tie_W_top_met_W",
                    center=(x - 0.2, y),
                    width=0.4,
                    orientation=180,
                    layer=(10, 0),
                )
            else:
                _add_rect_ports(c, name, x - 0.2, x + 0.2, y, 0.4, (10, 0))
        return c


def rect(c, layer, x, y, dx, dy):
    c.add_polygon([(x - dx, y - dy), (x + dx, y - dy), (x + dx, y + dy), (x - dx, y + dy)], layer=layer)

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
        from mg.glayout_devices import sg13_layers, sg13_mapped_pdk

        self.masks = sg13_layers(profile)
        self.mapped = sg13_mapped_pdk(profile.name)

    def activate(self):
        self.mapped.activate()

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

    @staticmethod
    def fold_columns(total, length):
        """Prefer complete, equal rows with a short device-local M2 bus."""
        limit = max(1, int(20 / (length + 1.5)))
        return next(n for n in range(min(total, limit), 0, -1) if total % n == 0)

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
        if dev.kind == "bjt":
            keys["BN"] = "bn"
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

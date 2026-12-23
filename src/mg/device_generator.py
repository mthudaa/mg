"""Standalone PDK device cells and planar structures, separate from placement."""

from __future__ import annotations

import math
import re
import subprocess

import klayout.db as db

from mg import inductor
from mg.macro import validate_identifier

GF = "gf180mcuD"
SKY = "sky130A"
PRE = "sky130_fd_pr__"
# PCell name and electrical model (the two differ for GF180 capacitors).
NATIVE = {
    GF: {
        "nmos_lv": ("nfet_03v3", "nfet_03v3"),
        "pmos_lv": ("pfet_03v3", "pfet_03v3"),
        "diode_n": ("diode_nd2ps_03v3", "diode_nd2ps_03v3"),
        "diode_p": ("diode_pd2nw_03v3", "diode_pd2nw_03v3"),
        "nmos_hv": ("nfet_06v0", "nfet_06v0"),
        "pmos_hv": ("pfet_06v0", "pfet_06v0"),
        "moscap_n": ("nmoscap_3p3", "cap_nmos_03v3"),
        "moscap_p": ("pmoscap_3p3", "cap_pmos_03v3"),
        "varactor_n": ("nvaractor_3p3", "cap_nmos_03v3_b"),
        "varactor_p": ("pvaractor_3p3", "cap_pmos_03v3_b"),
        "diff_res_n": ("nplus_u", "nplus_u"),
        "diff_res_p": ("pplus_u", "pplus_u"),
        "metal_res": ("rm3", "rm3"),
    },
    SKY: {
        key: (PRE + model, PRE + model)
        for key, model in {
            "nmos_lv": "nfet_01v8",
            "pmos_lv": "pfet_01v8",
            "diode_n": "diode_pw2nd_05v5",
            "diode_p": "diode_pd2nw_05v5",
            "nmos_hv": "nfet_g5v0d10v5",
            "pmos_hv": "pfet_g5v0d10v5",
            "nmos_lvt": "nfet_01v8_lvt",
            "pmos_lvt": "pfet_01v8_lvt",
            "moscap_n": "nfet_01v8",
            "moscap_p": "pfet_01v8",
            "varactor_lvt": "cap_var_lvt",
            "varactor_hvt": "cap_var_hvt",
            "diff_res_n": "res_generic_nd",
            "diff_res_p": "res_generic_pd",
            "metal_res": "res_generic_m3",
            "poly_0p35": "res_xhigh_po_0p35",
            "poly_0p69": "res_xhigh_po_0p69",
        }.items()
    },
}
NATIVE[SKY]["npn"] = (PRE + "rf_npn_05v5_W1p00L1p00", PRE + "npn_05v5_W1p00L1p00")
PLANAR = (
    "mom_cap",
    "spiral",
    "differential_inductor",
    "center_tapped_inductor",
    "transformer",
    "balun",
    "transmission_line",
    "coupled_line",
    "loop_antenna",
)
KINDS = sorted(set(NATIVE[GF]) | set(NATIVE[SKY]) | set(PLANAR))
METALS = {GF: [34, 36, 42, 46, 81], SKY: [68, 69, 70, 71, 72]}


# The planar geometry uses four consecutive conductors, numbered 2..5.
# On IHP align the stack to the two highest available winding layers.
G2, CMOS = "ihp-sg13g2", "ihp-sg13cmos5l"
PLANAR_PDKS = (*NATIVE, G2, CMOS)
IHP_VIAS = {
    G2: {3: ("Via4", 66, 190, 500, 200), 5: ("TopVia2", 133, 900, 2000, 600)},
    CMOS: {3: ("Via2", 29, 190, 500, 200), 5: ("TopVia1", 125, 420, 1000, 500)},
}


def native_catalog(pdk):
    if pdk in IHP_VIAS:
        return {f"{kind}_{v}": (f"sg13_{v}_{kind}",) * 2 for kind in ("nmos", "pmos") for v in ("lv", "hv")}
    return NATIVE[pdk]


def via_name(pdk, upper):
    if pdk in IHP_VIAS:
        return IHP_VIAS[pdk][upper][0]
    return ("Via" if pdk == GF else "via") + str(upper - 1)


def planar_level(pdk, name):
    for level in range(2, 6):
        if layer_name(pdk, level) == name:
            return level
    raise ValueError(f"Unknown planar layer {name}")


def _ihp_layer(pdk, level):
    # Standalone pins may reference a physical layer explicitly. Planar
    # indices 2..5 retain their established top-four-conductor convention.
    if isinstance(level, str):
        return level
    return f"met{level + 2 if pdk == G2 and level > 1 else level}"


def metal(pdk, level):
    if pdk in IHP_VIAS:
        from mg.pdk_profile import by_name

        return by_name(pdk).layer_gds(_ihp_layer(pdk, level))
    if level == 0 and pdk == SKY:
        return (67, 20)
    return (METALS[pdk][level - 1], 0 if pdk == GF else 20)


def layer_name(pdk, level):
    if pdk in IHP_VIAS:
        from mg.pdk_profile import by_name

        return by_name(pdk).lef_layer(_ihp_layer(pdk, level))
    if pdk == GF:
        return f"Metal{level}"
    return f"met{level}" if level else "li1"


def spec_for(args):
    pdk = args.get("pdk", GF)
    kind = args.get("kind")
    if pdk not in PLANAR_PDKS or kind not in (*native_catalog(pdk), *PLANAR):
        raise ValueError("choose an available kind for this PDK with device list")
    name = validate_identifier(args.get("name", f"mg_{kind}"), "device")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,31}", name):
        raise ValueError("use a simple cell name up to 32 characters")
    spec = dict(cell=name, pdk=pdk, kind=kind)
    allowed = {"pdk", "kind", "name", "preview_only", "wait_s"}
    if kind == "npn":
        pass
    elif kind in native_catalog(pdk) and kind.startswith(("nmos", "pmos")):
        allowed.update(("width_um", "length_um"))
        from mg.pdk_profile import by_name

        from mg.mos_rules import NATIVE_MIN_LENGTH, dimension_issue

        profile = by_name(pdk)
        model = native_catalog(pdk)[kind][1]
        device = profile.device(model)
        ihp = pdk in IHP_VIAS
        for key, default, low, high in (
            (
                "width_um",
                1.0 if ihp else 2.0,
                device.w_min_um if device else None,
                device.w_max_um if device else None,
            ),
            (
                "length_um",
                (0.5 if kind.endswith("hv") else 0.18) if ihp else 1.0,
                device.l_min_um if device else None,
                device.l_max_um if device else None,
            ),
        ):
            value = args.get(key, default)
            if type(value) not in (int, float):
                raise ValueError(f"{key} must be numeric")
            if key == "length_um" and low is None:
                low = NATIVE_MIN_LENGTH.get(model)
            issue = dimension_issue(key, value, low, high, profile.manufacturing_grid_um)
            if issue:
                raise ValueError(f"{model}: {issue[1]}")
            spec[key] = float(value)
    elif kind in native_catalog(pdk):
        allowed.update(("width_um", "length_um"))
        resistor = kind.startswith(("diff_res", "metal_res", "poly_"))
        for key, default in (("width_um", 2.0), ("length_um", 6.0 if resistor else 1.0)):
            if kind.startswith("poly_") and key == "width_um":
                spec[key] = float(kind.split("_")[1].replace("p", "."))
                if args.get(key, spec[key]) != spec[key]:
                    raise ValueError("fixed PDK poly resistor width")
                continue
            minimum = 1.0
            if key == "length_um" and kind.endswith(("_hv", "_lvt")):
                if pdk == GF:
                    minimum = 0.7 if kind == "nmos_hv" else 0.55
                else:
                    minimum = {"nmos_lvt": 0.15, "pmos_lvt": 0.35, "varactor_lvt": 0.18}.get(kind, 0.5)
            if key == "length_um" and kind == "varactor_hvt":
                minimum = 0.18
            maximum = 80 if resistor and key == "length_um" else 9.99
            spec[key] = inductor._units(args.get(key, default), key, minimum, maximum, even=True) / 200
    else:
        line = kind in ("transmission_line", "coupled_line")
        loop = kind == "loop_antenna"
        comb = kind == "mom_cap"
        allowed.update(("width_um", "spacing_um"))
        comb_min = 2 if pdk == G2 else 1
        spec["width_um"] = (
            inductor._units(
                args.get("width_um", comb_min if comb else 4 if pdk == G2 else 6),
                "width_um",
                comb_min if comb else 2,
                10,
                even=True,
            )
            / 200
        )
        spacing = comb_min if comb else 3 if pdk == G2 else 2
        # SG13G2 TM2.bR applies to wide parallel turns over long runs.
        # Respect explicit geometry; the DRC deck still checks custom gaps.
        if pdk == G2 and not (line or comb or loop) and spec["width_um"] > 5:
            spacing = 5.2
        spec["spacing_um"] = (
            inductor._units(
                args.get("spacing_um", spacing),
                "spacing_um",
                comb_min if comb else 2,
                25,
                even=True,
            )
            / 200
        )
        if line or comb:
            allowed.add("length_um")
            spec["length_um"] = (
                inductor._units(args.get("length_um", 30 if comb else 200), "length_um", 10, 1000, even=True)
                / 200
            )
            if comb:
                allowed.add("fingers")
                if spec["length_um"] <= spec["spacing_um"]:
                    raise ValueError("MOM finger length must exceed the gap")
                n = args.get("fingers", 12)
                if type(n) is not int or not 4 <= n <= 100 or n % 2:
                    raise ValueError("choose an even finger count between 4 and 100")
                spec["fingers"] = n
        else:
            allowed.update(("outer_um", "shape"))
            if not loop:
                allowed.add("turns")
            base = inductor.dimensions(
                dict(
                    width_um=spec["width_um"],
                    spacing_um=spec["spacing_um"],
                    outer_um=args.get("outer_um", 160),
                    turns=args.get("turns", 1 if loop else 3),
                    shape=args.get("shape", "octagon"),
                )
            )
            spec.update({k: base[k] for k in ("outer_um", "turns", "shape", "lead_um")})
    invalid = set(args) - allowed
    if invalid:
        raise ValueError("unsupported parameters for this device: " + ", ".join(sorted(invalid)))
    if kind in native_catalog(pdk):
        spec["pcell"], spec["model"] = native_catalog(pdk)[kind]
        if name.lower() in (spec["pcell"].lower(), spec["model"].lower()):
            raise ValueError("cell name must differ from PDK model")
    return spec


def _mim_coverage(width_um, length_um):
    """Keep SG13G2 TopMetal1 below Slt.c without perforating the active MIM.

    The PCell surrounds the contact with 0.2 um of MIM on either side.
    An unsigned percentage centers the contact. Reserve margin for grid
    rounding and the top metal enclosure added during stream-out.
    """
    if min(width_um, length_um) <= 30:
        return 100
    return max(1, math.floor(100 * 29 / (width_um - 0.4)))


def pcell(spec, profile, folder, *, gates=1):
    """Run only catalogue PCells, on Magic's internal manufacturing grid."""
    from mg.config import magic_bin

    pdk = profile.name
    layout = db.Layout()
    if spec["kind"] == "npn":
        layout.read(str(profile.path() / "libs.ref/sky130_fd_pr/gds/sky130_fd_pr.gds"))
        original = layout.cell(spec["pcell"])
        if original is None:
            raise ValueError("NPN primitive missing from local PDK")
        out = db.Layout()
        out.dbu = layout.dbu
        cell = out.create_cell(spec["cell"])
        cell.copy_tree(original)
        cell.flatten(True)
        return out, cell
    ns = profile.family if profile.is_ihp else "gf180mcu" if pdk == GF else "sky130"
    proc = f'{ns}::{spec["pcell"]}'
    extra = "dict set pars dev_sub_dist 0.48" if spec["kind"] == "varactor_lvt" else ""
    if profile.is_ihp:
        # M1 ports. The optional M2 stubs on short gates are below M2.d.
        extra = (
            "dict set pars guard 1\ndict set pars viasrc 0\ndict set pars viadrn 0\ndict set pars viagate 0"
        )
        if gates not in (1, 2):
            raise ValueError("IHP primitive supports one or two gates")
        if spec["kind"] in ("res", "cap", "bjt"):
            extra = "dict set pars vias 0" if spec["kind"] == "res" else ""
            if pdk == "ihp-sg13g2" and spec["pcell"] == "cap_cmim":
                coverage = _mim_coverage(spec["width_um"], spec["length_um"])
                extra = f"dict set pars ccov {coverage}"
        else:
            extra += f"\ndict set pars ng {gates}"
    script = folder / "pcell.tcl"
    script.write_text(f"""drc off
crashbackups stop
snap internal
load mg_primitive
box values 0 0 0 0
set pars [{proc}_defaults]
dict set pars doports 1
dict set pars w {spec['width_um']:.3f}
dict set pars l {spec['length_um']:.3f}
{extra}
{proc}_draw $pars
gds write primitive.gds
quit -noprompt
""")
    with profile.env():
        rc = profile.path() / f"libs.tech/magic/{pdk}.magicrc"
        with (folder / "magic.log").open("w") as log:
            result = subprocess.run(
                [magic_bin(), "-dnull", "-noconsole", "-rcfile", str(rc), script.name],
                cwd=folder,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=60,
            )
    path = folder / "primitive.gds"
    if result.returncode or not path.is_file():
        raise RuntimeError("Magic PCell failed, inspect source/magic.log")
    layout.read(str(path))
    cell = layout.top_cell()
    cell.name = spec["cell"]
    return layout, cell


def _rects(poly):
    return [x.bbox() for x in poly.decompose_trapezoids() if x.is_box()]


def _bottom(poly):
    boxes = _rects(poly)
    return min(boxes, key=lambda b: (b.bottom, -b.width()))


def native(spec, profile, folder):
    """Export a gLayout LV MOS or the process-specific device provider."""
    if spec["kind"] not in ("nmos_lv", "pmos_lv"):
        return magic_native(spec, profile, folder)
    from mg.glayout_devices import draw_bridges, geometry, mapped_pdk, mos

    pdk = mapped_pdk(profile)
    kind = spec["kind"].split("_")[0]
    master = draw_bridges(pdk, mos(pdk, kind, width=spec["width_um"], length=spec["length_um"]))
    layout, cell = geometry(master, spec["cell"])
    layout.write(str(folder / "primitive.gds"))
    # Use the physical bus carrying each gLayout terminal. The first
    # conductor on SKY130 is LI, whereas on SG13 and GF180 it is M1.
    pins = {}
    level = {SKY: 1, G2: "met2"}.get(profile.name, 2)
    pair = metal(profile.name, level)
    buses = db.Region(cell.shapes(layout.layer(*pair))).merged()
    for name, key in (("D", "drain"), ("G", "gate"), ("S", "source"), ("B", None)):
        port = master.ports[f"multiplier_0_{key}_E" if key else "tie_S_top_met_S"]
        if tuple(port.layer) != pair:
            raise ValueError(f"Unexpected {name} bus layer {port.layer} for {profile.name}")
        point = db.Point(*(round(1000 * coord) for coord in port.center))
        rects = [box for poly in buses.each() for box in _rects(poly) if box.contains(point)]
        if not rects:
            raise ValueError(f"Port {name} is outside the gLayout drawing")
        pins[name] = level, max(rects, key=lambda r: r.area())
    return layout, cell, pins


def magic_native(spec, profile, folder):
    """Process PCells, also used by the legacy M1-only SG13 interface."""
    pdk, kind = profile.name, spec["kind"]
    layout, cell = pcell(spec, profile, folder)
    if not math.isclose(layout.dbu, 0.001):
        raise ValueError("expected PCell GDS with 1 nm units")
    labels = {}
    for idx in layout.layer_indexes():
        shapes = cell.shapes(idx)
        for item in list(shapes.each()):
            if item.is_text():
                labels[item.text.string] = (item.text.x, item.text.y)
                shapes.erase(item)
    cell.shapes(layout.layer(0, 0)).clear()
    if profile.is_ihp:
        # Widen the two M1 gate landings horizontally for M1.d, retaining
        # their vertical clearance to the S/D contacts and the guard ring.
        m1 = cell.shapes(layout.layer(*metal(pdk, 1)))
        for poly in list(db.Region(m1).merged().each()):
            box = poly.bbox()
            if box.center().x == 0 and poly.is_box() and poly.area() < 90000:
                dx = 5 * math.ceil((90000 / box.height() - box.width()) / 10)
                m1.insert(box.enlarged(dx, 0))
    if pdk == GF and kind in ("pmos_hv", "moscap_p", "varactor_p"):
        # Keep the full implant overlap at the P-channel gate corners.
        implant = cell.shapes(layout.layer(31, 0))
        central = min(db.Region(implant).merged().each(), key=lambda p: p.bbox().area())
        implant.insert(central.bbox().enlarged(0, 10))
    if pdk == GF and kind == "pmos_hv":
        # A short gate can leave either 0.23 um high M1 landing below
        # 0.1444 um². Extend away from the source and drain contacts.
        m1 = cell.shapes(layout.layer(*metal(pdk, 1)))
        for poly in list(db.Region(m1).merged().each()):
            box = poly.bbox()
            if box.center().x == 0 and poly.is_box() and poly.area() < 144400:
                dy = 5 * math.ceil((144400 / box.width() - box.height()) / 5)
                m1.insert(box + box.moved(0, dy if box.center().y > 0 else -dy))
    if pdk == SKY and kind == "varactor_lvt":
        # varac.5: the well extends at least 0.15 um beyond the gate.
        well = cell.shapes(layout.layer(64, 20))
        well.insert(db.Region(well).bbox().enlarged(0, 220))
    if kind.startswith("poly_"):
        # The narrow fixed-width cells still require a 1.27 um URPM mask.
        marker = cell.shapes(layout.layer(79, 20))
        box = db.Region(marker).bbox()
        marker.insert(box.enlarged(max(0, (1270 - box.width()) // 2), 0))

    def islands(level):
        shapes = cell.shapes(layout.layer(*metal(pdk, level)))
        return sorted(db.Region(shapes).merged().each(), key=lambda p: p.bbox().area())

    li = 0 if pdk == SKY else 1
    pins = {}

    def pin(name, level, box):
        pins[name] = (level, box)

    def at(name, level, label):
        pt = db.Point(*labels[label])
        for poly in islands(level):
            for rect in _rects(poly):
                if rect.contains(pt):
                    pin(name, level, rect)
                    return
        raise ValueError(f"missing metal for {label}")

    if kind == "metal_res":
        box = islands(3)[0].bbox()
        half = round(spec["length_um"] * 500)
        pin("P", 3, db.Box(box.left, half, box.right, box.top))
        pin("N", 3, db.Box(box.left, box.bottom, box.right, -half))
    elif kind == "npn":
        emitter, base, collector = islands(1)
        for name, poly in zip("CBE", (collector, base, emitter)):
            pin(name, 1, _bottom(poly))
    elif kind.startswith("diode"):
        array = islands(li)
        inner, ring = array[:2]
        first, second = ("K", "A") if kind == "diode_n" else ("A", "K")
        pin(first, li, _bottom(inner))
        pin(second, li, _bottom(ring))
        if len(array) == 3:
            pin("SUB", li, _bottom(array[-1]))
    elif kind.startswith(("diff_res", "poly_")):
        array = islands(li)
        lower, upper = sorted(array[:2], key=lambda p: p.bbox().bottom)
        pin("P", li, _bottom(upper))
        pin("N", li, _bottom(lower))
        pin("B", li, _bottom(array[-1]))
    else:
        if kind.startswith("moscap") and pdk == SKY:
            x1, x2 = sorted([labels["D"][0], labels["S"][0]])
            cell.shapes(layout.layer(*metal(pdk, 1))).insert(db.Box(x1, -100, x2, 100))
        at("G", 1, "G")
        at("S", 1, "S")
        if kind.startswith(("nmos", "pmos")):
            at("D", 1, "D")
        pin("B", li, _bottom(islands(li)[-1]))
    if kind.startswith(("nmos", "pmos")):
        pins = {key: pins[key] for key in ("D", "G", "S", "B")}
    elif kind == "diode_n":
        pins = {key: pins[key] for key in ("A", "K")}
    return layout, cell, pins


def reference(spec, names, *, magic_units=False):
    """Create a schematic from the requested model and dimensions, independent of extraction."""
    kind, model, gf = spec["kind"], spec["model"], spec["pdk"] == GF
    w, length = spec.get("width_um"), spec.get("length_um")
    if kind == "npn":
        line = f"X1 C B E VSUBS {model}"
    elif kind.startswith("diode"):
        if gf:
            line = f"D1 A K {model} area={w * length:.12g}p pj={2 * (w + length):.12g}u"
        else:
            # Match sky130_fd_pr__model__r+c.model.spice and Magic's
            # a=area*1E12 p=perim*1E6 convention for micron dimensions.
            area = w * length * (1e12 if magic_units else 1)
            perimeter = 2 * (w + length) * (1e6 if magic_units else 1)
            line = f"X1 A K {model} area={area:.12g} perim={perimeter:.12g}"
    elif kind.startswith("poly_"):
        line = f"X1 P N B {model} l={length:g}"
    elif "res" in kind or kind.startswith("poly_"):
        pins = "P N" if kind == "metal_res" else "P N B"
        if gf:
            line = f"X1 {pins} {model} r_width={w:g}u r_length={length:g}u"
        else:
            prefix = "R" if kind == "metal_res" else "X"
            line = f"{prefix}1 {pins} {model} w={w:g} l={length:g}"
    elif kind.startswith(("moscap", "varactor")) and gf:
        line = f"X1 G S {model} c_width={w:g}u c_length={length:g}u"
    else:
        pins = (
            "G S B" if kind.startswith("varactor") else "S G S B" if kind.startswith("moscap") else "D G S B"
        )
        unit = "" if spec["pdk"] == SKY else "u"
        line = f"X1 {pins} {model} w={w:g}{unit} l={length:g}{unit}"
    return f".subckt {spec['cell']} {' '.join(names)}\n{line}\n.ends {spec['cell']}\n"


def export(spec, data, root, files):
    """Normalize to a zero-origin cell. Bind every abstract pin to saved metal."""
    from mg.composite_bundle import check_interface_geometry

    layout, cell, pins = data
    pdk = spec["pdk"]
    bounds = cell.bbox()
    shift = db.Trans(-bounds.left, -bounds.bottom)
    cell.transform(shift)
    interface = dict(bounds=[0, 0, bounds.width() / 1000, bounds.height() / 1000], pins=[])
    layers = {}
    lef = [
        "VERSION 5.8 ;",
        'BUSBITCHARS "[]" ;',
        'DIVIDERCHAR "/" ;',
        f"MACRO {cell.name}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {bounds.width() / 1000:.3f} BY {bounds.height() / 1000:.3f} ;",
    ]
    windows = {}
    for name, (level, rect) in pins.items():
        rect = rect.transformed(shift)
        pair = metal(pdk, level)
        layer = layer_name(pdk, level)
        layers[layer] = pair
        if rect.width() <= 0 or rect.height() <= 0:
            raise ValueError(f"empty terminal {name}")
        xy = rect.center()
        xy = db.Point(5 * round(xy.x / 5), 5 * round(xy.y / 5))
        if pdk in IHP_VIAS:
            cell.shapes(layout.layer(pair[0], 2)).insert(rect)
        label = layout.layer(pair[0], 25 if pdk in IHP_VIAS else 10 if pdk == GF else 16)
        cell.shapes(label).insert(db.Text(name, db.Trans(xy.x, xy.y)))
        windows.setdefault(level, db.Region()).insert(rect)
        coords = [v / 1000 for v in (rect.left, rect.bottom, rect.right, rect.top)]
        interface["pins"].append(
            dict(name=name, direction="inout", kind="analog", shapes=[dict(layer=layer, rect=coords)])
        )
        lef.extend(
            [
                f"  PIN {name}",
                "    DIRECTION INOUT ;",
                "    USE ANALOG ;",
                "    PORT",
                f"      LAYER {layer} ;",
                "      RECT " + " ".join(f"{v:.3f}" for v in coords) + " ;",
                "    END",
                f"  END {name}",
            ]
        )
    lef.append("  OBS")
    levels = list(range(0 if pdk == SKY else 1, 6))
    if pdk == G2:
        levels.extend(["met2", "met3"])
    for level in levels:
        if not cell.shapes(layout.layer(*metal(pdk, level))).size():
            continue
        block = db.Region(cell.bbox()) - windows.get(level, db.Region())
        if block.is_empty():
            continue
        lef.append(f"    LAYER {layer_name(pdk, level)} ;")
        for poly in block.decompose_trapezoids_to_region().each():
            rect = poly.bbox()
            lef.append(
                f"      RECT {rect.left / 1000:.3f} {rect.bottom / 1000:.3f} "
                f"{rect.right / 1000:.3f} {rect.top / 1000:.3f} ;"
            )
    lef.extend(["  END", f"END {cell.name}", "END LIBRARY"])
    for suffix in ("gds", "lef"):
        path = root / "views" / suffix / f"{cell.name}.{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        files[suffix] = path
    layout.write(str(files["gds"]))
    files["preview"] = root / "preview.svg"
    write_preview(files["gds"], pdk, files["preview"])
    files["lef"].write_text("\n".join(lef) + "\n")
    coverage = check_interface_geometry(files["gds"], cell.name, interface, layers=layers, pdk=pdk)
    if spec.get("model"):
        path = root / "views/spice" / f"{cell.name}.spice"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(reference(spec, pins))
        files["spice"] = path
        if pdk == SKY and spec["kind"].startswith("diode"):
            compare = root / "views/lvs" / f"{cell.name}.spice"
            compare.parent.mkdir(parents=True, exist_ok=True)
            compare.write_text(
                "* Magic comparison units only. Use views/spice for ngspice.\n"
                + reference(spec, pins, magic_units=True)
            )
            files["lvs_reference"] = compare
    return interface, coverage


def write_preview(gds, pdk, path):
    """Read back final GDS mask contours. Preserve holes with even-odd fill."""
    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    w, h = cell.bbox().width(), cell.bbox().height()
    colors = ("#75a7af", "#73c9a5", "#628cda", "#e08280", "#54ced3", "#fdb959")
    layers = {metal(pdk, i): colors[i] for i in range(int(pdk != SKY), 6)}
    layers.update({via_layer(pdk, i): "#192f48" for i in (3, 5)})
    layers.update({(33, 0): "#192f48", (67, 44): "#192f48"})
    scale = min(700 / w, 390 / h)
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="510" viewBox="0 0 800 510">',
        '<rect width="800" height="510" fill="#0d1b2a"/>',
        f'<text x="30" y="35" font-family="sans-serif" fill="white" font-size="21">{cell.name}</text>',
        f'<text x="30" y="485" font-family="sans-serif" fill="#bed0e4" font-size="15">{pdk} · {w / 1000:g} × {h / 1000:g} µm</text>',
        f'<g transform="translate({400 - w * scale / 2:.5f},{252 + h * scale / 2:.5f}) scale({scale:.10f},{-scale:.10f})">',
    ]

    def pair(idx):
        info = layout.get_info(idx)
        return info.layer, info.datatype

    ranks = {pair: rank for rank, pair in enumerate(layers)}
    order = sorted(layout.layer_indexes(), key=lambda i: ranks.get(pair(i), -1))
    for i in order:
        color = layers.get(pair(i), "#b89add")
        opacity = 0.94 if pair(i) in layers else 0.18
        for polygon in db.Region(cell.shapes(i)).merged().each():
            rings = [polygon.each_point_hull()] + [polygon.each_point_hole(j) for j in range(polygon.holes())]
            data = "".join("M" + " ".join(f"{p.x},{p.y}" for p in ring) + "Z" for ring in rings)
            lines.append(f'<path d="{data}" fill="{color}" fill-opacity="{opacity}" fill-rule="evenodd"/>')
    path.write_text("\n".join(lines + ["</g></svg>", ""]))


def via_layer(pdk, upper):
    if pdk in IHP_VIAS:
        return (IHP_VIAS[pdk][upper][1], 0)
    if pdk == GF:
        return {3: (38, 0), 5: (41, 0)}[upper]
    return (66 + upper, 44)


def planar(spec):
    """Build metal structures in integer nanometres with dedicated return paths."""
    pdk, kind = spec["pdk"], spec["kind"]
    layout = db.Layout()
    layout.dbu = 0.001
    cell = layout.create_cell(spec["cell"])
    pins = {}
    w, gap = [round(1000 * spec[key]) for key in ("width_um", "spacing_um")]
    half = w // 2

    def draw(level, shape):
        cell.shapes(layout.layer(*metal(pdk, level))).insert(shape)

    def pad(x, y):
        return db.Box(x - half, y - half, x + half, y + half)

    def via(level, x, y):
        cut, pitch, edge = (
            (260, 640, 350) if pdk == GF else (800, 1700, 400) if level == 5 else (200, 520, 250)
        )
        if pdk in IHP_VIAS:
            cut, pitch, edge = IHP_VIAS[pdk][level][2:]
        n = 1 + (w - cut - 2 * edge) // pitch
        if n < 1:
            raise ValueError("Conductor too narrow for an enclosed via")
        origin = -((n - 1) * pitch + cut) // 2
        for i in range(n):
            for j in range(n):
                x0, y0 = x + origin + i * pitch, y + origin + j * pitch
                cell.shapes(layout.layer(*via_layer(pdk, level))).insert(db.Box(x0, y0, x0 + cut, y0 + cut))

    if kind == "mom_cap":
        length, count = round(spec["length_um"] * 1000), spec["fingers"]
        height = count * (w + gap) - gap
        right = w + length + gap
        for i in range(count):
            x = 0 if i % 2 == 0 else w + gap
            draw(4, db.Box(x, i * (w + gap), x + w + length, i * (w + gap) + w))
        for name, x in (("P", 0), ("N", right)):
            draw(4, db.Box(x, 0, x + w, height))
            pins[name] = (4, db.Box(x, 0, x + w, height))
    elif kind in ("transmission_line", "coupled_line"):
        length = round(spec["length_um"] * 1000)
        if length < 3 * w:
            raise ValueError("line length must be at least three track widths")
        channels = ("",) if kind == "transmission_line" else ("1", "2")
        rail = (len(channels) + 1) * (w + gap)
        for y in (0, rail):
            draw(5, db.Box(0, y, length, y + w))
            via(5, half, y + half)
        draw(4, db.Box(0, 0, w, rail + w))
        pins["GND"] = (5, pad(half, half))
        for index, suffix in enumerate(channels, 1):
            y = index * (w + gap)
            draw(5, db.Box(0, y, length, y + w))
            pins["IN" + suffix] = (5, pad(half, y + half))
            pins["OUT" + suffix] = (5, pad(length - half, y + half))
    else:
        d = round(spec["outer_um"] * 1000)
        height = d + round(spec["lead_um"] * 1000)
        _, raw, inside = inductor._winding(spec)

        # Snap 45-degree joins in 5 nm units before converting to GDS DBU.
        def track(level, pts):
            shape = db.Path(
                [db.Point(x // 5, y // 5) for x, y in pts], w // 5, half // 5, half // 5
            ).polygon()
            draw(level, shape.transformed(db.ICplxTrans(5, 0, False, 0, 0)))

        def winding(level, mirror=False, flip=False):
            def place(point):
                x, y = point[0] * 5, point[1] * 5
                return (2 * d + gap - x if mirror else x, height - y if flip else y)

            points = [place(pt) for pt in raw]
            end, landing = points[-1], place(inside)
            track(level, points)
            draw(level, pad(*landing))
            draw(level - 1, pad(*landing) + pad(*end))
            for pt in (end, landing):
                via(level, *pt)
            return points[0], landing

        def pair(level, names, flip=False, tap=None):
            a, b = winding(level, False, flip)
            c, e = winding(level, True, flip)
            draw(level, pad(*b) + pad(*e))
            pins[names[0]] = (level, pad(*a))
            pins[names[1]] = (level, pad(*c))
            if tap:
                pins[tap] = (level, pad(d + gap // 2, b[1]))

        if kind == "loop_antenna":
            # Single split loop, with both sides of the gap facing the bottom.
            points = [(x * 5, y * 5) for x, y in raw[1:-1]]
            a, b = (d // 2 - (w + gap) // 2, half), (d // 2 + (w + gap) // 2, half)
            if points[0][0] >= a[0] or points[-1][0] <= b[0]:
                raise ValueError("increase loop diameter for the requested feed")
            track(5, [a, (a[0], points[0][1]), *points, (b[0], points[-1][1]), b])
            pins.update(P=(5, pad(*a)), N=(5, pad(*b)))
        elif kind == "spiral":
            a, b = winding(5)
            pins.update(P=(5, pad(*a)), N=(5, pad(*b)))
        elif kind == "transformer":
            for level, prefix in ((5, "P"), (3, "S")):
                a, b = winding(level, flip=level == 3)
                pins[prefix + "1"] = (level, pad(*a))
                pins[prefix + "2"] = (level, pad(*b))
        elif kind == "balun":
            pair(5, ("P1", "P2"))
            pair(3, ("S1", "S2"), flip=True, tap="CT")
        else:
            pair(5, ("P", "N"), tap="CT" if kind == "center_tapped_inductor" else None)
    return layout, cell, pins


def planar_groups(kind):
    """Schematic conductor groups, independent of the GDS and extraction."""
    return {
        "mom_cap": [{"P"}, {"N"}],
        "spiral": [{"P", "N"}],
        "differential_inductor": [{"P", "N"}],
        "loop_antenna": [{"P", "N"}],
        "center_tapped_inductor": [{"P", "N", "CT"}],
        "transformer": [{"P1", "P2"}, {"S1", "S2"}],
        "balun": [{"P1", "P2"}, {"S1", "S2", "CT"}],
        "transmission_line": [{"IN", "OUT"}, {"GND"}],
        "coupled_line": [{"IN1", "OUT1"}, {"IN2", "OUT2"}, {"GND"}],
    }[kind]


def verify_planar(path, spec, interface):
    """Read back masks, join only through actual cuts, check terminal partitions."""
    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    pdk, kind = spec["pdk"], spec["kind"]
    if top.name != spec["cell"] or not math.isclose(layout.dbu, 0.001):
        raise ValueError("wrong planar top cell or units")

    def shapes(pair):
        return list(db.Region(top.shapes(layout.layer(*pair))).merged().each())

    conductors = {level: shapes(metal(pdk, level)) for level in range(2, 6)}
    components = [{(level, i)} for level, polys in conductors.items() for i in range(len(polys))]
    if any(poly.holes() for polys in conductors.values() for poly in polys):
        raise ValueError("possible turn short in planar metal")

    def component(level, rect):
        matches = [i for i, p in enumerate(conductors[level]) if p.inside(rect.center())]
        if len(matches) != 1:
            raise ValueError("floating or ambiguous via or terminal")
        return next(group for group in components if (level, matches[0]) in group)

    cuts = 0
    for upper in (3, 5):
        for via in shapes(via_layer(pdk, upper)):
            a, b = component(upper, via.bbox()), component(upper - 1, via.bbox())
            if a is not b:
                a.update(b)
                components.remove(b)
            cuts += 1
    groups = {id(c): set() for c in components}
    for pin in interface["pins"]:
        shape = pin["shapes"][0]
        level = planar_level(pdk, shape["layer"])
        rect = db.Box(*(round(u * 1000) for u in shape["rect"]))
        groups[id(component(level, rect))].add(pin["name"])
    expected = planar_groups(kind)
    if sorted(map(sorted, groups.values())) != sorted(map(sorted, expected)):
        raise ValueError("planar terminal open, short or floating conductor")
    return dict(status="PASS", groups=list(map(sorted, expected)), via_count=cuts)


def simulate(spec, interface, profile, root, files):
    """Screen one independently generated schematic at a nominal bias."""
    from mg.simulation import run_spice

    kind = spec["kind"]
    models = profile.model_file()
    lines = ["* MG nominal device screen at 27 C", ".temp 27"]
    pins = [port["name"] for port in interface["pins"]]
    voltages = dict.fromkeys(pins, 0.0)
    ac = kind.startswith(("varactor", "moscap"))
    if kind.startswith("diode"):
        section, probe = "diode_typical", "A"
        voltages["A"] = 0.6
    elif ac:
        section, probe = "moscap_typical", "G"
        voltages["G"] = -0.5 if kind.endswith("_p") else 0.5
    elif kind == "npn":
        section, probe = "bjt_typical", "C"
        voltages.update(C=1.2, B=0.7)
    elif kind.startswith(("nmos", "pmos")):
        section, probe = "typical", "D"
        supply = 3.3 if profile.is_ihp and kind.endswith("_hv") else profile.supply_v
        if kind.startswith("pmos"):
            voltages.update(S=supply, B=supply, D=supply - 0.1)
        else:
            voltages.update(G=supply, D=0.1)
    else:
        section, probe = "res_typical", "P"
        voltages["P"] = 0.0001 if kind == "metal_res" else 0.1
        if kind == "diff_res_p":
            voltages["B"] = 1.8
    if profile.is_ihp:
        section = "mos_tt"
        models = models.with_name("cornerMOShv.lib" if kind.endswith("_hv") else "cornerMOSlv.lib")
        lines.append(f".lib '{models}' {section}")
    elif profile.name == GF:
        lines.append(f".include '{profile.design_file()}'")
        lines.append(f".lib '{models}' {section}")
    else:
        lines.append(f".lib '{models}' tt")
    lines.extend([files["spice"].read_text(), f"XDUT {' '.join(pins)} {spec['cell']}"])
    for pin, dc in voltages.items():
        source = "Vtest" if pin == probe else "Vbias" + pin
        lines.append(f"{source} {pin} 0 DC {dc:g}" + (" AC 1" if pin == probe else ""))
    lines += [".control", "set numdgt=12"]
    if ac:
        lines += ["ac lin 1 1e6 1e6", "let response=-imag(i(vtest))/(6.283185307179586e6)"]
    else:
        lines += ["op", "let response=abs(i(vtest))"]
    lines += ["print response", "quit", ".endc", ".end"]
    wd = root / "sim"
    wd.mkdir(parents=True, exist_ok=True)
    if profile.spiceinit:
        (wd / ".spiceinit").write_text("\n".join(profile.spiceinit) + "\n")
    result = run_spice("\n".join(lines) + "\n", workdir=wd, timeout=45)
    files["testbench"] = wd / "input.spice"
    files["simulation_log"] = wd / "ngspice.log"
    text = result["stdout"] + "\n" + result["stderr"]
    files["simulation_log"].write_text(text)
    match = re.search(r"(?im)^\s*response\s*=\s*([+\-0-9.e]+)", text)
    value = float(match[1]) if match else None
    ok = (
        not result["returncode"]
        and value is not None
        and math.isfinite(value)
        and 0 < value < (1e-9 if ac else 1)
        and not re.search(r"(?im)^\s*(?:fatal|error:|simulation interrupted)", text)
    )
    return dict(
        status="PASS" if ok else "FAIL",
        metric="capacitance_f" if ac else "current_a",
        value=value,
        temperature_c=27,
        bias_v=voltages,
        scope="nominal schematic response",
    )


def mom_caps(text, name):
    """Separate interdigitated coupling and substrate parasitics in a Magic C deck."""
    from mg.checks import _spice_value

    rows = [
        x.lower().split()
        for x in text.splitlines()
        if x.strip() and not x.lstrip().startswith(("*", ".option "))
    ]
    if (
        len(rows) < 3
        or rows[0][:2] != [".subckt", name.lower()]
        or rows[-1] not in ([".ends"], [".ends", name.lower()])
    ):
        raise ValueError("invalid MOM extraction")
    caps = {"np": 0.0, "ns": 0.0, "ps": 0.0}
    for row in rows[1:-1]:
        if len(row) != 4 or not row[0].startswith("c"):
            raise ValueError("unexpected element in MOM network")
        nodes = "".join(sorted("s" if n in ("0", "vsubs", "w_0_0#", "sub") else n for n in row[1:3]))
        value = _spice_value(row[3])
        if nodes not in caps or not math.isfinite(value) or value <= 0:
            raise ValueError("invalid MOM coupling element")
        caps[nodes] += value
    if not caps["np"]:
        raise ValueError("missing inter-finger capacitance")
    return caps


def mos_channel(profile, tech, kind, width_nm, length_nm, folder):
    """Extract the channel of the same gLayout master used for fixed slots.

    Hybrid owns the row diffusion, body ring and terminal straps. Bind the
    measured channel to its actual source GDS for later geometric audits.
    """
    import hashlib
    from mg.glayout_devices import mapped_pdk, mos, geometry

    model = tech.models[("nmos", "pmos").index(kind)]
    folder.mkdir(parents=True, exist_ok=True)
    pdk = mapped_pdk(profile)
    master = mos(pdk, kind, width=width_nm / 1000, length=length_nm / 1000)
    layout, cell = geometry(master, "unit")
    layout.write(str(folder / "primitive.gds"))
    active, poly = [
        db.Region(cell.begin_shapes_rec(layout.layer(*mask))) for mask in (tech.active, tech.poly)
    ]
    gates = list((active & poly).merged().each())
    if len(gates) != 1 or not gates[0].is_box():
        raise ValueError(f"Expected one rectangular channel in {model} PCell")
    box = gates[0].bbox()
    if (box.width(), box.height()) != (length_nm, width_nm):
        raise ValueError(
            f"{model} PCell channel {box.width()} x {box.height()} nm "
            f"differs from L x W {length_nm} x {width_nm} nm"
        )
    center = box.center()
    return box.transformed(db.Trans(-center.x, -center.y)), dict(
        model=model,
        kind=kind,
        provider="gLayout",
        mapped_pdk=pdk.name,
        width_nm=width_nm,
        length_nm=length_nm,
        gds_sha256=hashlib.sha256((folder / "primitive.gds").read_bytes()).hexdigest(),
    )

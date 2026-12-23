"""Build guarded IHP primitives, terminal access and shared active regions."""

from dataclasses import dataclass
import math
import re

import klayout.db as db

from mg import device_generator as dev
from mg.netlist_check import _length_um

MOS = ("nmos", "pmos")
HBT = {"npn13g2": (0.07, 0.9, 0.9), "npn13g2l": (0.07, 1.0, 2.5), "npn13g2v": (0.12, 1.0, 5.0)}


def nm(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or value > 100000:
        raise ValueError("expected a finite nonnegative coordinate in microns")
    if abs(value * 200 - round(value * 200)) > 1e-6:
        raise ValueError("coordinate must lie on the 5 nm grid")
    return round(value * 1000)


def dimensions(inst):
    """Return PCell dimensions per physical unit in µm, plus the repeat count."""
    params, kind = inst["params"], inst["kind"]
    model = inst["model"].lower()
    if not inst["name"].upper().startswith("X"):
        raise ValueError("IHP devices require X subcircuits")

    def length(key):
        value, suffix = _length_um(params[key], False)
        if not suffix or value is None or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{inst['name']} requires positive literal {key} with SI suffix")
        return value

    if kind in MOS or kind in ("res", "cap"):
        allowed = {"w", "l", "ng", "m"} if kind in MOS else {"w", "l"}
        if set(params) - allowed or not {"w", "l"} <= params.keys():
            raise ValueError(f"{inst['name']} requires literal W and L, optional ng/m for MOS only")
        if any(not re.fullmatch("[1-9][0-9]*", params.get(key, "1")) for key in ("m", "ng")):
            raise ValueError("IHP m and ng must be positive integers")
        ng, mult = int(params.get("ng", 1)), int(params.get("m", 1))
        w, length_um = (length(k) for k in ("w", "l"))
        w /= ng
        if kind not in MOS:
            lo = 0.5 if kind == "res" else 2.0
            # rhigh is a continuous poly strip. The PCell has no 100 um
            # length limit. Keep the original L and both end contacts.
            if min(w, length_um) < lo - 1e-9 or nm(w) % 10 or nm(length_um) % 10:
                raise ValueError(f"{model} requires W/L >= {lo} um on a 10 nm grid")
            if w > 100 or (model != "rhigh" and length_um > 100):
                raise ValueError(f"{model} exceeds the supported PCell dimensions")
        return round(w, 9), round(length_um, 9), ng * mult
    if model == "pnpmpa":
        if not params:
            return 2.0, 1.0, 1
        if set(params) == {"a", "p"}:
            a, p = (length(k) for k in ("a", "p"))
            if math.isclose(a * 1e6, 1.4) and math.isclose(p, 5.4):
                return 2.0, 0.7, 1
            if math.isclose(a * 1e6, 2.0) and math.isclose(p, 6.0):
                return 2.0, 1.0, 1
        raise ValueError("pnpMPA supports a=1.4p p=5.4u or a=2p p=6u")
    if model in HBT and set(params) == {"we", "le"}:
        w, length_um = (length(k) for k in ("we", "le"))
        width, lo, hi = HBT[model]
        if math.isclose(w, width) and lo - 1e-9 <= length_um <= hi + 1e-9 and not nm(length_um) % 10:
            return width, round(length_um, 9), 1
    raise ValueError(f"Unsupported {model} dimensions, specify physical we and le for an HBT")


@dataclass
class Primitive:
    layout: db.Layout
    cell: db.Cell
    # terminal (D/G/S/B, etc.), electrode layer, contact x/y, M2 escape x
    access: dict
    gates: list


def build(profile, inst, gates, folder, *, resistor_array=False):
    kind, model = inst["kind"], inst["model"].lower()
    w, length = inst["size"]
    if kind in MOS:
        spec = dev.spec_for(
            dict(pdk=profile.name, kind=kind + "_" + model.split("_")[1], width_um=w, length_um=length)
        )
    else:
        # The Magic fringe MOM generator measures w along the axis
        # KLayout extracts as l. Adapt at generation, never at LVS.
        if model == "cap_cmomf":
            w, length = length, w
        spec = dict(
            kind=kind,
            pcell="pnpMPA" if model == "pnpmpa" else model,
            width_um=w,
            length_um=length,
            cell="unit",
        )
    folder.mkdir(parents=True, exist_ok=True)
    if kind in MOS and gates == 1:
        # This explicit native interface extends individual M1 contact pads.
        # The gLayout interface exports already strapped terminals on M2.
        layout, cell, pins = dev.magic_native(spec, profile, folder)
        points = {k: v[1].center() for k, v in pins.items()}
    else:
        layout, cell = dev.pcell(spec, profile, folder, gates=gates)
        cell.flatten(True)
        if not math.isclose(layout.dbu, 0.001):
            raise ValueError("expected a 1 nm PCell database")
        points = {}
        for idx in layout.layer_indexes():
            shapes = cell.shapes(idx)
            for s in list(shapes.each()):
                if s.is_text() and layout.get_info(idx).layer != 63:
                    points[s.text.string.upper()] = db.Point(s.text.x, s.text.y)
                    shapes.erase(s)
            info = layout.get_info(idx)
            if info.layer == 0 or info.datatype == 2:
                shapes.clear()
    box = cell.bbox()
    access, centers = {}, []

    def rect(layer, x1, y1, x2, y2):
        cell.shapes(layout.layer(layer, 0)).insert(db.Box(x1, y1, x2, y2))

    def pad(layer, x, y, dx, dy):
        rect(layer, x - dx, y - dy, x + dx, y + dy)

    def via(key, x, y, ex=None, *, dx=150, dy=150):
        ex = x if ex is None else ex
        access[key] = (8, x, y, ex)
        pad(8, x, y, dx, dy)
        pad(19, x, y, 95, 95)
        rect(10, min(x, ex) - 140, y - 145, max(x, ex) + 140, y + 145)

    def body(key, y):
        x = box.left - 850
        rect(8, x, y - 80, 0, y + 80)
        via(key, x, y, dx=170, dy=170)
        access[key] = (8, 0, y, x)

    if kind in MOS:
        body("B", points["B"].y)
        # Derive the channel centres from the actual poly/active overlap.
        active, poly = [db.Region(cell.shapes(layout.layer(i, 0))) for i in (1, 5)]
        centers = sorted(p.bbox().center().x for p in (active & poly).merged().each())
        if len(centers) != gates:
            raise ValueError("IHP PCell gate count mismatch")
        if gates == 1:
            for key in ("D", "S"):
                pt = points[key]
                via(key, pt.x, pt.y, (1 if pt.x > 0 else -1) * max(720, abs(pt.x)), dx=130, dy=105)
            pt = points["G"]
            via("G", pt.x, pt.y, dx=165, dy=105)
        else:
            outer = abs(points["D0"].x)
            for i, sign in enumerate((-1, 1)):
                pt = points[f"G{i}"]
                gx = sign * (outer + 60)
                # Extend the small upper and lower pads away from the other gate.
                for y in (pt.y, -pt.y):
                    rect(8, pt.x - sign * 130, y - 80, pt.x + sign * 450, y + 80)
                via(f"G{i}", gx, pt.y, dx=165, dy=105)
                via(f"X{i}", sign * outer, 0, sign * (outer + 750), dx=130, dy=105)
            via("MID", 0, 0, dx=130, dy=105)
    elif kind == "res":
        if resistor_array:
            access["BN"] = (8, points["B"].x, points["B"].y, points["B"].x)
        else:
            body("BN", points["B"].y)
        for name, sign in (("R1", -1), ("R2", 1)):
            pt = points[name]
            # Enclose the complete ContBar, including the CMOS5L bar ends.
            pad(8, pt.x, pt.y, round(w * 500) - 20, 130)
            if resistor_array:
                access[name] = (8, pt.x, pt.y, pt.x)
            else:
                via(name, pt.x, pt.y, sign * 550, dx=150, dy=130)
    elif model == "pnpmpa":
        for key, sign in (("C", 1), ("B", -1)):
            ring = next(
                p for p in db.Region(cell.shapes(layout.layer(8, 0))).merged().each() if p.inside(points[key])
            )
            x = sign * (ring.bbox().right - (105 if key == "C" else 80))
            via(key, x, 0)
        access["E"] = (10, 0, 0, 0)
    elif model in HBT:
        ring = max(db.Region(cell.shapes(layout.layer(8, 0))).merged().each(), key=lambda p: p.bbox().area())
        body("BN", ring.bbox().bottom + 80)
        for key, sign in (("C", 1), ("B", -1)):
            x = sign * (600 if model == "npn13g2" else (550 if key == "C" else 300))
            if model == "npn13g2":
                # Collector diffusion lies below the emitter. PDK label
                # positions on this generator are reversed on GDS import.
                key = "B" if key == "C" else "C"
                via(key, x, 1140 if key == "B" else -1130, sign * 2000, dy=115)
            else:
                via(key, x, points[key].y, sign * 2000)
        if model == "npn13g2":
            # The fixed G2 PCell has a cutout in TRANS above the base.
            # Use the continuous TRANS marker specified by the IHP PyCell.
            rect(26, -960, 860, 960, 1420)
            pad(8, 0, -1130, 970, 130)
            pad(8, 0, 1140, 975, 130)
        if model != "npn13g2":
            # Recover the single rectangular TRANS recognition layer of the IHP PyCell.
            trans = cell.shapes(layout.layer(26, 0))
            trans.insert(db.Region(trans).bbox())
            # Discrete cuts on the two base fingers instead of an
            # undersized continuous contact bar.
            layer = layout.layer(6, 0)
            for s in list(cell.shapes(layer).each()):
                b = s.bbox()
                if b.height() > 1000 and 300 < abs(b.center().x) < 600:
                    cell.shapes(layer).erase(s)
                    for y in range(-340, 341, 340):
                        pad(6, b.center().x, y, 80, 80)
                    pad(8, b.center().x, 0, 125, 600)
        access["E"] = (10, 0, 0, 0)
    elif model in ("cap_cmim", "cap_cmomf"):
        if model == "cap_cmomf":
            cell.shapes(layout.layer(99, 40)).insert(box)
        for key, sign in (("C1", -1), ("C2", 1)):
            x = box.left - 2250 if sign < 0 else box.right + 2250
            if model == "cap_cmim":
                layer, y = (126 if sign < 0 else 67), 0
                if sign < 0:
                    rect(126, x - 950, -950, 0, 950)
                    pad(125, x, 0, 210, 210)
                    pad(67, x, 0, 600, 600)
                else:
                    rect(67, 0, -300, x + 300, 300)
                pad(66, x, y, 95, 95)
            else:
                layer = 50
                y = box.bottom + 100 if sign < 0 else box.top - 100
                cell.shapes(layout.layer(50, 2)).insert(
                    db.Box(box.center().x - 100, y - 90, box.center().x + 100, y + 90)
                )
                rect(50, x, y - 100, box.center().x, y + 100)
            for metal in (50, 30):
                pad(metal, x, y, 300, 300)
            for cut in (49, 29):
                pad(cut, x, y, 95, 95)
            access[key] = (layer, points[key].x, points[key].y, x)
            # Both electrodes start at y or within 1 um of the landing.
            rect(10, x - 150, min(y, points[key].y) - 170, x + 150, max(y, points[key].y) + 170)
    else:
        raise ValueError("unsupported IHP primitive")
    return Primitive(layout, cell, access, centers)

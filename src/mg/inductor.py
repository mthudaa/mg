"""Two-terminal planar spiral generator for the GF180MCU-D five-metal stack.

All layout coordinates use integer manufacturing-grid units. The analytical
model is a first-pass sizing aid, independent of the physical verification.
"""

from __future__ import annotations

import math
import re

from mg.macro import validate_identifier

PDK = "gf180mcuD"
GRID = 0.005
M5, M4, VIA4, LABEL = (81, 0), (46, 0), (41, 0), (81, 10)
# Mohan et al. current-sheet coefficients, using the flat-to-flat diameter.
COEFFICIENTS = {"square": (1.27, 2.07, 0.18, 0.13), "octagon": (1.07, 2.29, 0.0, 0.19)}


def _number(value, name, low, high):
    if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be finite and in [{low}, {high}]")
    return value


def _units(value, name, low, high, *, even=False):
    ticks = round(_number(value, name, low, high) / GRID)
    if abs(value - ticks * GRID) > 1e-8 or (even and ticks % 2):
        raise ValueError(f"{name} must be a multiple of {2 * GRID if even else GRID} um")
    return ticks


def estimate_nh(shape, turns, outer_um, inner_um):
    """Current-sheet estimate for a uniform planar winding, excluding leads."""
    if not 0 < inner_um < outer_um:
        raise ValueError("inner diameter must be between zero and the outer diameter")
    c1, c2, c3, c4 = COEFFICIENTS[shape]
    avg = (outer_um + inner_um) / 2
    rho = (outer_um - inner_um) / (outer_um + inner_um)
    return 4 * math.pi * 1e-7 * turns**2 * avg * 1e3 * c1 / 2 * (math.log(c2 / rho) + c3 * rho + c4 * rho**2)


def _chamfer(radius, shape):
    return round((2 - math.sqrt(2)) * radius) if shape == "octagon" else 0


def dimensions(args):
    name = validate_identifier(args.get("name", "spiral_inductor"), "inductor")
    if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,31}", name):
        raise ValueError("use a simple cell name up to 32 characters")
    if args.get("pdk", PDK) != PDK:
        raise ValueError("inductor generation currently requires gf180mcuD")
    shape = args.get("shape", "octagon")
    if not isinstance(shape, str) or shape not in COEFFICIENTS:
        raise ValueError("shape must be square or octagon")
    turns = args.get("turns", 3)
    if type(turns) is not int or not 1 <= turns <= 20:
        raise ValueError("turns must be an integer from 1 to 20")
    w = _units(args.get("width_um", 6), "width_um", 2, 10, even=True)
    gap = _units(args.get("spacing_um", 2), "spacing_um", 0.6, 50)
    pitch = w + gap
    # Keep the exit straight clear of both the final chamfer and prior turn.
    build = turns * w + (turns - 1) * gap
    min_radius = pitch
    if shape == "octagon":
        # The final square end cap faces the diagonal entry into the last
        # turn. Project the cap and half the track onto the bevel normal.
        clearance = w + math.ceil(math.sqrt(2) * (w / 2 + gap)) if turns > 1 else pitch
        min_radius = math.ceil(clearance / (math.sqrt(2) - 1))
    minimum = 2 * (min_radius + (turns - 1) * pitch) + w
    maximum = round(1000 / GRID)
    if minimum > maximum:
        raise ValueError("winding exceeds the supported 1000 um outer diameter")

    def inductance(d):
        return estimate_nh(shape, turns, d * GRID, (d - 2 * build) * GRID)

    target = args.get("target_nh")
    if target is not None:
        if "outer_um" in args:
            raise ValueError("choose either outer_um or target_nh")
        _number(target, "target_nh", 1e-6, 1e6)
        if not inductance(minimum) <= target <= inductance(maximum):
            raise ValueError(
                f"target outside estimated range {inductance(minimum):.6g}.."
                f"{inductance(maximum):.6g} nH for this winding"
            )
        lo, hi = minimum, maximum
        while hi - lo > 2:
            mid = 2 * ((lo + hi) // 4)
            if inductance(mid) < target:
                lo = mid
            else:
                hi = mid
        outer = min((lo, hi), key=lambda d: abs(inductance(d) - target))
    else:
        outer = _units(args.get("outer_um", 160), "outer_um", round(minimum * GRID, 3), 1000, even=True)
    return dict(
        cell=name,
        shape=shape,
        turns=turns,
        width_um=w * GRID,
        spacing_um=gap * GRID,
        outer_um=outer * GRID,
        inner_um=(outer - 2 * build) * GRID,
        lead_um=(2 * w + gap) * GRID,
        target_nh=target,
        estimated_nh=inductance(outer),
        frequency_ghz=_number(args.get("frequency_ghz", 1), "frequency_ghz", 0.001, 100),
    )


def _winding(spec):
    w, pitch, d, lead = [
        round(v / GRID)
        for v in (spec["width_um"], spec["width_um"] + spec["spacing_um"], spec["outer_um"], spec["lead_um"])
    ]
    center = d // 2
    points = []

    def add(x, y):
        pt = (center + x, center + lead + y)
        if not points or points[-1] != pt:
            points.append(pt)

    for i in range(spec["turns"]):
        r = center - w // 2 - i * pitch
        k = _chamfer(r, spec["shape"])
        if i == 0:
            add(-r + k, -r - lead)
            add(-r + k, -r)
        else:
            # Continue the lower-left bevel to the preceding bottom track.
            # Its normal spacing remains one pitch across adjacent turns.
            add(-r + k + pitch if k else -r, -r - pitch)
        add(-r, -r + k)
        add(-r, r - k)
        add(-r + k, r)
        add(r - k, r)
        add(r, r - k)
        add(r, -r + k)
        add(r - k, -r)
    add(0, -r)
    return w, points, (center, w // 2)


def _array(center, width):
    cut, pitch, enclosure = 52, 128, 70  # GF180 Via4 in 5 nm units
    count = 1 + (width - 2 * enclosure - cut) // pitch
    offset = ((count - 1) * pitch + cut) // 2
    for i in range(count):
        for j in range(count):
            x = center[0] - offset + i * pitch
            y = center[1] - offset + j * pitch
            yield (x, y, x + cut, y + cut)


def draw(spec, gds):
    """Write a winding on Metal5 with an insulated Metal4 radial underpass."""
    import klayout.db as db

    layout = db.Layout()
    layout.dbu = GRID
    cell = layout.create_cell(spec["cell"])
    w, pts, exit_pin = _winding(spec)
    half = w // 2
    pins = {"P": pts[0], "N": exit_pin}
    winding = db.Path([db.Point(*pt) for pt in pts], w, half, half).polygon()
    cell.shapes(layout.layer(*M5)).insert(winding)
    for pin, (x, y) in pins.items():
        if pin == "N":
            cell.shapes(layout.layer(*M5)).insert(db.Box(x - half, y - half, x + half, y + half))
        cell.shapes(layout.layer(*LABEL)).insert(db.Text(pin, db.Trans(x, y)))
    x, y = exit_pin
    cell.shapes(layout.layer(*M4)).insert(db.Box(x - half, y - half, x + half, pts[-1][1] + half))
    for center in (pts[-1], exit_pin):
        for box in _array(center, w):
            cell.shapes(layout.layer(*VIA4)).insert(db.Box(*box))
    options = db.SaveLayoutOptions()
    options.dbu = 0.001
    layout.write(str(gds), options)
    return dict(
        pins={k: [v * GRID for v in pt] for k, pt in pins.items()},
        bounds=[v * GRID for v in (0, 0, cell.bbox().right, cell.bbox().top)],
        winding_length_um=sum(math.dist(a, b) for a, b in zip(pts, pts[1:])) * GRID,
        underpass_length_um=(pts[-1][1] - y) * GRID,
        vias_per_terminal=len(list(_array(exit_pin, w))),
    )


def check_geometry(spec, gds):
    """Check the saved GDS, including the isolation at every crossover."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    if not math.isclose(layout.dbu, 0.001) or cell.name != spec["cell"]:
        raise ValueError("unexpected GDS units or top cell")
    w, points, exit_pin = _winding(spec)
    scale = round(GRID / layout.dbu)

    def region(pair):
        return db.Region(cell.begin_shapes_rec(layout.layer(*pair))).merged()

    top, under, vias = map(region, (M5, M4, VIA4))
    conductors = list(top.each())
    if len(conductors) != 2 or any(p.holes() for p in conductors):
        raise ValueError("Metal5 winding open or shorted across turns")
    if under.count() != 1 or any(p.holes() for p in under.each()):
        raise ValueError("Metal4 underpass is not continuous")
    expected_labels = {"P": points[0], "N": exit_pin}
    labels = [
        (s.text.string, s.text.x, s.text.y) for s in cell.shapes(layout.layer(*LABEL)).each() if s.is_text()
    ]
    if sorted(labels) != sorted((name, x * scale, y * scale) for name, (x, y) in expected_labels.items()):
        raise ValueError("terminal labels missing or displaced")
    for poly in list(top.each()) + list(under.each()) + list(vias.each()):
        if any(p.x % scale or p.y % scale for p in poly.each_point_hull()):
            raise ValueError("off-grid metal or via")
    expected = db.Region()
    for center in (points[-1], exit_pin):
        for rect in _array(center, w):
            expected.insert(db.Box(*(v * scale for v in rect)))
    if not (expected ^ vias).is_empty():
        raise ValueError("missing, misplaced or extra Via4 at the spiral crossover")
    if not (vias - (top & under)).is_empty():
        raise ValueError("Via4 array does not land on both metal layers")
    terminal_islands = set()
    for name, center in expected_labels.items():
        pin = db.Point(*(v * scale for v in center))
        landing = points[-1] if name == "P" else exit_pin
        pad = db.Point(*(v * scale for v in landing))
        islands = {i for i, p in enumerate(conductors) if p.inside(pin) and p.inside(pad)}
        if len(islands) != 1:
            raise ValueError(f"{name} is disconnected from its via array")
        terminal_islands.update(islands)
    if len(terminal_islands) != 2:
        raise ValueError("Metal5 bypasses the underpass")
    return dict(
        status="PASS", via_count=vias.count(), scope="GDS conductor continuity and crossover geometry"
    )


def sheet_parameters(profile, layers):
    """Load nominal sheet and cut resistances for a specific PDK stack."""
    if getattr(profile, "is_ihp", False):
        tech = profile.path() / "libs.tech/parasitics/itf" / (profile.family + "_typ.itf")
        values = {
            name: float(value)
            for name, value in re.findall(
                r"(?m)^(?:VIA|CONDUCTOR)\s+(\w+)\s+.*?\b(?:RPSQ|RPV)=([\d.]+)", tech.read_text()
            )
        }
        if any(not values.get(layer, 0) > 0 for layer in layers):
            raise ValueError("missing nominal IHP conductor or via resistance")
        return tech, {k: values[k] for k in layers}
    lib = profile.std_cell_library
    tech = profile.path() / "libs.ref" / lib / "techlef" / f"{lib}__nom.tlef"
    text = tech.read_text()

    def resistance(layer):
        block = re.search(rf"^LAYER[ \t]+{layer}\s+(.*?)^END[ \t]+{layer}\b", text, re.M | re.S)
        match = block and re.search(r"\bRESISTANCE\s+(?:RPERSQ\s+)?([\d.]+)\s*;", block[1])
        if not match or not float(match[1]) > 0:
            raise ValueError(f"missing {layer} nominal resistance in {tech.name}")
        return float(match[1])

    return tech, {layer: resistance(layer) for layer in layers}


def electrical(spec, geometry, profile):
    """Low-frequency sheet resistance, with two identical parallel cut arrays."""
    from mg.composition import digest

    tech, values = sheet_parameters(profile, ("Metal5", "Metal4", "Via4"))
    parts = dict(
        winding=values["Metal5"] * geometry["winding_length_um"] / spec["width_um"],
        underpass=values["Metal4"] * geometry["underpass_length_um"] / spec["width_um"],
        vias=2 * values["Via4"] / geometry["vias_per_terminal"],
    )
    series = sum(parts.values())
    reactance = math.tau * spec["frequency_ghz"] * spec["estimated_nh"]
    return dict(
        series_resistance_ohm=series,
        resistance_parts_ohm=parts,
        reactance_ohm=reactance,
        series_rl_q=reactance / series,
        nominal_tlef=tech.name,
        nominal_tlef_sha256=digest(tech),
        nominal_sheet_and_cut_ohms=values,
        method="Mohan current sheet and nominal sheet resistance with ideal parallel vias",
        limitations="No EM extraction, substrate, skin/proximity effects or self-resonance model",
    )


def write_model(spec, model, folder):
    """Write the reusable two-terminal model and a stand-alone impedance test."""
    cell = spec["cell"]
    source = folder / (cell + ".spice")
    source.write_text(
        "* Geometry-estimated series RL model. No RF or self-resonance sign-off.\n"
        f".subckt {cell} P N\n"
        f"Rseries P mid {model['series_resistance_ohm']:.12g}\n"
        f"Lcoil mid N {spec['estimated_nh']:.12g}n\n.ends {cell}\n"
    )
    bench = folder / "impedance.cir"
    bench.write_text(
        f"* Unit AC current into {cell}\n.include {source.name}\n"
        f"Xcoil p 0 {cell}\nIprobe 0 p AC 1\n.control\n"
        f"ac lin 1 {spec['frequency_ghz'] * 1e9:.12g} {spec['frequency_ghz'] * 1e9:.12g}\n"
        "set numdgt=12\nprint real(v(p)) imag(v(p))\nquit\n.endc\n.end\n"
    )
    return source, bench


def simulate(bench, model):
    import shutil
    import subprocess

    exe = shutil.which("ngspice")
    if not exe:
        return dict(status="NOT AVAILABLE", reason="ngspice is unavailable")
    proc = subprocess.run(
        [exe, "-n", "-b", bench.name],
        cwd=bench.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )
    (bench.parent / "ngspice.log").write_text(proc.stdout)
    measured = {}
    for part, key in (("real", "series_resistance_ohm"), ("imag", "reactance_ohm")):
        match = re.search(rf"{part}\(v\(p\)\)\s*=\s*([+\-0-9.eE]+)", proc.stdout)
        if proc.returncode or not match or not math.isclose(float(match[1]), model[key], rel_tol=1e-5):
            return dict(status="FAIL", reason=f"AC impedance check failed for {part} part")
        measured[key] = float(match[1])
    return dict(status="PASS", scope="series RL netlist consistency only", **measured)


def write_lef(spec, geometry, path):
    """Protect the coil aperture from parent routing. Expose only two M5 pins."""
    name = spec["cell"]
    _, _, dx, dy = geometry["bounds"]
    half = spec["width_um"] / 2
    lines = [
        "VERSION 5.8 ;",
        'BUSBITCHARS "[]" ;',
        'DIVIDERCHAR "/" ;',
        f"MACRO {name}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {dx:.3f} BY {dy:.3f} ;",
    ]
    intervals = []
    for pin, (x, y) in geometry["pins"].items():
        intervals.append((x - half, x + half))
        lines.extend(
            [
                f"  PIN {pin}",
                "    DIRECTION INOUT ;",
                "    USE ANALOG ;",
                "    PORT",
                "      LAYER Metal5 ;",
                f"      RECT {x - half:.3f} 0 {x + half:.3f} {y + half:.3f} ;",
                "    END",
                f"  END {pin}",
            ]
        )
    lines.append("  OBS")
    for i in range(1, 5):
        lines += [f"    LAYER Metal{i} ;", f"      RECT 0 0 {dx:.3f} {dy:.3f} ;"]
    w = spec["width_um"]
    lines += ["    LAYER Metal5 ;", f"      RECT 0 {w:.3f} {dx:.3f} {dy:.3f} ;"]
    end = 0
    for lo, hi in sorted(intervals) + [(dx, dx)]:
        if lo - end > GRID / 2:
            lines.append(f"      RECT {end:.3f} 0 {lo:.3f} {w:.3f} ;")
        end = hi
    lines += ["  END", f"END {name}", "END LIBRARY"]
    path.write_text("\n".join(lines) + "\n")


def write_preview(spec, geometry, model, gds, path):
    """Scale the actual GDS contours into a labelled, layer-coloured SVG."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    _, _, width, height = geometry["bounds"]
    scale = 600 / height
    left = 400 - width * scale / 2
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 920" width="800" height="920">',
        f'<title>{spec["cell"]} · GF180MCU-D spiral</title>',
        '<rect width="800" height="920" fill="#0d1b2a"/>',
        '<g font-family="DejaVu Sans, sans-serif" fill="#eff5f9">',
        f'<text x="42" y="50" font-size="26" font-weight="bold">{spec["cell"]}</text>',
        f'<text x="42" y="83" font-size="17" fill="#acbfd3">GF180MCU-D · {spec["shape"]} · '
        f'{spec["turns"]} turns · width {spec["width_um"]:g} µm · gap {spec["spacing_um"]:g} µm</text>',
        f'<g transform="translate({left:.5f},720) scale({scale * layout.dbu:.9f},{-scale * layout.dbu:.9f})">',
    ]
    for layer, color in ((M4, "#44ced1"), (M5, "#ffba63"), (VIA4, "#0d1b2a")):
        for poly in db.Region(cell.shapes(layout.layer(*layer))).each():
            coords = " ".join(f"{pt.x},{pt.y}" for pt in poly.each_point_hull())
            lines.append(f'<polygon fill="{color}" points="{coords}"/>')
    lines.append('</g>')
    for name, (x, _) in geometry["pins"].items():
        at = left + x * scale
        label = at + (-16 if name == "P" else 16)
        lines += [
            f'<path d="M {at} 722 L {label} 740" stroke="#a3b5c9" fill="none"/>',
            f'<text x="{label}" y="761" font-size="18" text-anchor="middle">{name}</text>',
        ]
    lines += [
        '<path d="M42 785 H758" stroke="#375066"/>',
        f'<text x="42" y="821" font-size="19">Estimated {spec["estimated_nh"]:.3f} nH · '
        f'{model["series_resistance_ohm"]:.3f} Ω series · {width:g} × {height:g} µm</text>',
        '<text x="42" y="859" font-size="17" fill="#ffba63">Metal5 winding</text>',
        '<text x="222" y="859" font-size="17" fill="#44ced1">Metal4 underpass</text>',
        f'<text x="450" y="859" font-size="17">Via4 · 2 × {geometry["vias_per_terminal"]} cuts</text>',
        '<text x="42" y="893" font-size="15" fill="#acbfd3">Analytical series RL model · see inductor.json for separate PEX and EM checks</text>',
        '</g></svg>',
    ]
    path.write_text("\n".join(lines) + "\n")

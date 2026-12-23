"""Multiport openEMS screening of physical planar devices with explicit fixtures."""

import json
import math
from pathlib import Path
import re
import shutil
import subprocess

import klayout.db as db
import numpy as np

from mg import device_generator as dev
from mg import inductor_em
from mg.composition import digest
from mg.inductor import _number, sheet_parameters
from mg.openems_worker import axis


def stack(profile, *, physical=False):
    tech = profile.path() / "libs.tech/magic" / f"{profile.name}-extract.tech"
    if profile.is_ihp:
        tech = profile.path() / "libs.ref" / profile.std_cell_library / "lef" / (profile.family + "_tech.lef")
    data = tech.read_text()
    layers = {}
    last = 0.0
    for i in range(2, 8 if physical and profile.name == dev.G2 else 6):
        match = re.search(rf"(?m)^\s*height\s+allm{i}\s+([\d.]+)\s+([\d.]+)", data)
        if profile.is_ihp:
            layer = profile.lef_layer(f"met{i}") if physical else dev.layer_name(profile.name, i)
            match = re.search(
                rf"(?ms)^LAYER +{layer}\s+(?:(?!^END ).)*?HEIGHT\s+([\d.]+)\s*;"
                rf"(?:(?!^END ).)*?THICKNESS\s+([\d.]+)\s*;",
                data,
            )
        if not match:
            raise ValueError(f"missing stack height for metal {i}")
        z, t = map(float, match.groups())
        if not last < z < 100 or not 0 < t < 20:
            raise ValueError("invalid stack")
        layers[i] = dict(center_um=z + t / 2, thickness_um=t)
        last = z + t
    return layers, digest(tech)


def fixture(kind, pins, w, width, height, layers, receiver="coaxial"):
    """Excite signal relative to return. Preserve polarity for reversed probes."""
    ports, feeds = [], []
    z5 = layers[5]["center_um"]

    def add(label, a, b, direction="x", sign=1):
        if b["xy".index(direction)] <= a["xy".index(direction)]:
            raise ValueError("port gap must be positive")
        ports.append(dict(name=label, start=a, stop=b, axis=direction, sign=sign))

    if kind in ("transmission_line", "coupled_line"):
        for suffix in ["1", "2"] if kind == "coupled_line" else [""]:
            for end in ("IN", "OUT"):
                name = end + suffix
                x, y, right, top = pins[name]
                if suffix == "2":
                    add(name, [x, top, z5], [right, height - w, z5], "y")
                else:
                    add(name, [x, w, z5], [right, y, z5], "y", -1)
        return ports, feeds

    def single(a, b, z, name):
        left, right = pins[a], pins[b]
        add(name, [left[2], left[1], z], [right[0], right[3], z])

    def pair(a, b, z, top=False, tapped=False):
        # A port directly across the ends would short the centre bus.
        # Extend the terminals out of the GDS by two trace widths, keeping
        # the fixture electrically isolated from the central conductor.
        y0, y1 = (height + w, height + 2 * w) if top else (-2 * w, -w)
        low, high = (height, y1) if top else (y0, 0.0)
        mid = width / 2
        left, right = pins[a], pins[b]
        for pin in [left, right, pins["CT"]] if tapped else [left, right]:
            feeds.append(([pin[0], low, z], [pin[2], high, z]))
        gap = 1.5 * w if tapped else 0.5 * w
        if mid - gap <= left[2] or mid + gap >= right[0]:
            raise ValueError("insufficient room for differential feed")
        feeds.extend([([left[0], y0, z], [mid - gap, y1, z]), ([mid + gap, y0, z], [right[2], y1, z])])
        if tapped:
            add(a + "-CT", [mid - gap, y0, z], [pins["CT"][0], y1, z])
            add(b + "-CT", [pins["CT"][2], y0, z], [mid + gap, y1, z], sign=-1)
        else:
            add(a + "-" + b, [mid - gap, y0, z], [mid + gap, y1, z])

    if kind in ("spiral", "loop_antenna"):
        single("P", "N", z5, "P-N")
        if kind == "loop_antenna":
            if receiver == "coaxial":
                single("P", "N", z5 + 25, "RX")
            else:
                single("P", "N", z5, "RX")
                for end in ("start", "stop"):
                    ports[-1][end][0] += width + 10
    elif kind == "transformer":
        single("P1", "P2", z5, "P1-P2")
        single("S1", "S2", layers[3]["center_um"], "S1-S2")
    elif kind == "balun":
        pair("P1", "P2", z5)
        pair("S1", "S2", layers[3]["center_um"], True, True)
    else:
        pair("P", "N", z5, tapped=kind == "center_tapped_inductor")
    return ports, feeds


def deck(spec, interface, profile, gds, args):
    kind, pdk, w = spec["kind"], spec["pdk"], spec["width_um"]
    freq, steps, dx, si, end, excite = inductor_em.settings(args, spec)
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    if top.name != spec["cell"] or layout.dbu != 0.001:
        raise ValueError("unexpected GDS source")
    levels, tech_hash = stack(profile)

    def region(pair):
        return db.Region(top.begin_shapes_rec(layout.layer(*pair))).merged()

    sheets, vias = {}, []
    metals = {i: dev.layer_name(pdk, i) for i in range(2, 6)}
    via_names = {i: dev.via_name(pdk, i) for i in (3, 5)}
    tech, ohms = sheet_parameters(profile, [*metals.values(), *via_names.values()])
    for i, name in metals.items():
        polys = [
            [[p.x * 0.001, p.y * 0.001] for p in poly.each_point_hull()]
            for poly in region(dev.metal(pdk, i)).each()
        ]
        if polys:
            sheets[name] = dict(**levels[i], polygons=polys, ohms=ohms[name])
    receiver = args.get("receiver", "coplanar") if kind == "loop_antenna" else None
    if receiver == "coaxial":
        sheets["receiver"] = dict(sheets[metals[5]], center_um=levels[5]["center_um"] + 25)
    elif receiver == "coplanar":
        offset = interface["bounds"][2] + 10
        polygons = sheets[metals[5]]["polygons"]
        polygons.extend([[[x + offset, y] for x, y in poly] for poly in polygons])
    for upper, name in via_names.items():
        cuts = region(dev.via_layer(pdk, upper))
        # Merge cuts of one via farm and retain its total nominal conductance.
        for cluster in cuts.sized(500).merged().each():
            array = cuts.inside(db.Region(cluster))
            box = array.bbox()
            zmin, zmax = [levels[k]["center_um"] for k in (upper - 1, upper)]
            if box.empty() or box.width() > w * 1000 or box.height() > w * 1000:
                raise ValueError("bad via array bounds")
            kappa = (zmax - zmin) * 1e6 * array.count() / (ohms[name] * box.area() * 1e-6)
            vias.append(
                dict(
                    start=[box.left * 0.001, box.bottom * 0.001, zmin],
                    stop=[box.right * 0.001, box.top * 0.001, zmax],
                    kappa=kappa,
                )
            )
    width, height = interface["bounds"][2:]
    pins = {p["name"]: p["shapes"][0]["rect"] for p in interface["pins"]}
    ports, feeds = fixture(kind, pins, w, width, height, levels, receiver)
    if receiver == "coplanar":
        width = 2 * width + 10
    mesh = []
    pad = max(40, width * 0.6)
    for idx, length in enumerate((width, height)):
        edges = [0.0, length]
        for p in ports:
            edges.extend([p["start"][idx], p["stop"][idx]])
        for a, b in feeds:
            edges.extend([a[idx], b[idx]])
        if kind == "spiral" and idx == 1:
            for cut in vias:
                yc = (cut["start"][1] + cut["stop"][1]) / 2
                edges.extend([yc - w / 2, yc + w / 2])
        edges = sorted({round(e, 6) for e in edges})
        lower = edges[0]
        mesh.append([a + lower for a in axis(edges[-1] - lower, [v - lower for v in edges], dx, pad)])
    oxide_top = levels[5]["center_um"] + 2.0
    z = sorted({0.0, oxide_top, *(s["center_um"] for s in sheets.values())})
    z.insert(1, z[1] / 2)
    if receiver == "coaxial":
        z[-1:-1] = np.linspace(oxide_top, z[-1], 10)[1:-1].tolist()
    step = 2.0
    while z[0] > -100 or z[-1] < pad + oxide_top:
        if z[0] > -100:
            z.insert(0, z[0] - step)
        if z[-1] < pad + oxide_top:
            z.append(z[-1] + step)
        step *= 1.45
    z[0] = -100.0
    mesh.append(z)
    if math.prod(map(len, mesh)) > 3000000 or any(min(np.diff(v)) < 0.05 for v in mesh):
        raise ValueError("invalid or oversized EM mesh")
    load = 50 if kind.endswith("line") or kind == "loop_antenna" else 350
    load = _number(args.get("em_port_ohm", load), "em_port_ohm", 25, 500)
    return dict(
        kind=kind,
        pdk=pdk,
        receiver=receiver,
        gds_sha256=digest(gds),
        stack_sha256=tech_hash,
        tlef_sha256=digest(tech),
        mesh_um=mesh,
        sheets=sheets,
        vias=vias,
        feeds=feeds,
        ports=ports,
        load_ohm=load,
        oxide_top=oxide_top,
        si_s_m=si,
        grid_um=dx,
        frequencies_hz=freq.tolist(),
        frequency_hz=spec["frequency_ghz"] * 1e9,
        fixed_window=args.get("em_fixed_window", False),
        pulse=args.get("em_pulse", "baseband"),
        steps=steps,
        end_criteria=10 ** (end / 10),
        excitation_hz=excite * 1e9,
    )


def solve(folder, cfg, files):
    runtimes = []
    for drive in range(len(cfg["ports"])):
        wd = folder / f"drive{drive + 1}"
        wd.mkdir()
        (wd / "input.json").write_text(json.dumps(dict(cfg, drive=drive), indent=2) + "\n")
        shutil.copyfile(Path(__file__).with_name("planar_em_worker.py"), wd / "worker.py")
        cmd, runtime = inductor_em._command(wd)
        with (wd / "solver.log").open("w") as out:
            result = subprocess.run(cmd, cwd=wd, stdout=out, stderr=subprocess.STDOUT, timeout=1830)
        if result.returncode:
            raise RuntimeError(f"openEMS exited {result.returncode} at drive {drive + 1}")
        runtimes.append(runtime)
        paths = [
            "worker.py",
            "input.json",
            "openems.xml",
            "solver.log",
            "port.csv",
            "openEMS_stats.txt",
            "openEMS_run_stats.txt",
            "solver.json",
        ]
        paths += [f"port_{key}t_{j + 1}" for j in range(len(cfg["ports"])) for key in "ui"]
        for name in paths:
            files[f"drive{drive + 1}/{name}"] = wd / name
    return runtimes


def benchmark(kind, pdk):
    """Geometry and measurement points for the standalone functional matrix."""
    if kind == "mom_cap":
        return {}
    if kind == "spiral":
        size = {"target_nh": 3.0} if pdk == dev.GF else {"outer_um": 153.63}
        # Early energy cutoff can leave a window-sensitive 1 GHz impedance.
        # Keep the tail and residual tests active on the longer record.
        if pdk in (dev.GF, dev.CMOS):
            size.update(
                em_fixed_window=True,
                em_steps=48000,
                em_end_db=-36.0,
                em_pulse="offset" if pdk == dev.GF else "baseband",
            )
        return dict(turns=4, frequency_ghz=1.0, **size)
    if kind in ("transmission_line", "coupled_line", "loop_antenna"):
        settings = dict(spacing_um=4.0, frequency_ghz=10.0, em_start_ghz=2.0, em_stop_ghz=20.0)
        if kind == "loop_antenna":
            return dict(settings, receiver="coplanar", outer_um=80.0, em_end_db=-38.0)
        if kind == "coupled_line":
            settings.update(em_grid_um=1.6, em_end_db=-38.0)
        return dict(settings, length_um=160.0)
    if kind not in dev.PLANAR:
        raise ValueError("unknown planar device")
    settings = dict(
        outer_um=110.0, turns=2, spacing_um=4.0, frequency_ghz=5.0, em_start_ghz=1.0, em_stop_ghz=10.0
    )
    if kind in ("balun", "center_tapped_inductor"):
        settings.update(em_fixed_window=True, em_steps=50000, em_end_db=-36.0)
        if kind == "balun":
            settings["em_pulse"] = "offset"
    elif kind != "transformer":
        settings.update(em_end_db=-40.0)
    return settings

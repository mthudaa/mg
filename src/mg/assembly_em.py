"""Joint openEMS simulation of a saved hierarchical BEOL network."""

import math
from pathlib import Path
import re

import klayout.db as db
import numpy as np

from mg import planar_em, planar_response
from mg.component_layout import _stack
from mg.composition import digest
from mg.inductor import sheet_parameters
from mg.openems_worker import axis


def names(profile):
    if profile.is_ihp:
        return (
            {i: profile.lef_layer(f"met{i}") for i in _stack(profile.name)[0] if i >= 2},
            {
                i: "Via" + str(i - 1)
                if not profile.lef_layer(f"met{i}").startswith("Top")
                else profile.lef_layer(f"met{i}").replace("Metal", "Via")
                for i in _stack(profile.name)[1]
                if i >= 3
            },
        )
    from mg.device_generator import layer_name, via_name

    return (
        {i: layer_name(profile.name, i) for i in range(2, 6)},
        {i: via_name(profile.name, i) for i in range(3, 6)},
    )


def fixtures(pairs, locations, z):
    if not isinstance(pairs, dict) or not pairs:
        raise ValueError("Specify differential ports as a map of names to terminal pairs")
    ports, feeds, used = [], [], set()
    for name, pair in pairs.items():
        if (
            not re.fullmatch("[A-Za-z][A-Za-z0-9_]*", name)
            or not isinstance(pair, list)
            or len(pair) != 2
            or not all(isinstance(p, str) and p in locations for p in pair)
            or used.intersection(pair)
        ):
            raise ValueError(f"{name}: use two distinct, available external terminals")
        used.update(pair)
        a, b = [locations[k] for k in pair]
        if abs(a[1] - b[1]) != 4000:
            raise ValueError(f"{name}: ports must occupy adjacent M2 tracks")
        lo, hi = sorted([a[1] / 1000, b[1] / 1000])
        for x, y in (a, b):
            feeds.append(([0, y / 1000 - 0.4, z], [x / 1000, y / 1000 + 0.4, z]))
        ports.append(
            dict(
                name=name,
                start=[0, lo + 0.4, z],
                stop=[1.6, hi - 0.4, z],
                axis="y",
                sign=1 if a[1] < b[1] else -1,
            )
        )
    return ports, feeds


def deck(profile, gds, locations, pairs):
    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    metals, cuts = _stack(profile.name)
    metal_names, cut_names = names(profile)
    levels, tech_hash = planar_em.stack(profile, physical=True)
    tech, res = sheet_parameters(profile, [*metal_names.values(), *cut_names.values()])

    def region(layer):
        return db.Region(cell.begin_shapes_rec(layout.layer(*layer))).merged()

    if not region(metals[1]).is_empty() or layout.dbu != 0.001:
        raise ValueError("Joint EM requires a metal-only M2 and above hierarchy")
    ports, feeds = fixtures(pairs, locations, levels[2]["center_um"])
    edges = [{0.0, 1.6}, {0.0}]
    for a, b in feeds:
        for idx in range(2):
            edges[idx].update([a[idx], b[idx]])
    sheets, vias = {}, []
    for i, name in metal_names.items():
        polygons = []
        for polygon in region(metals[i]).each():
            for part in polygon.decompose_trapezoids() if polygon.holes() else [polygon]:
                polygons.append([[p.x / 1000, p.y / 1000] for p in part.each_point_hull()])
                if part.is_box():
                    box = part.bbox()
                    if max(box.width(), box.height()) <= 2400:
                        edges[0].update([box.left / 1000, box.right / 1000])
                    if box.width() <= 2400:
                        edges[0].add(box.center().x / 1000)
                    if box.height() <= 2400:
                        edges[1].add(box.center().y / 1000)
        if polygons:
            sheets[name] = dict(**levels[i], polygons=polygons, ohms=res[name])
            if name.startswith("TopMetal"):
                # Thick IHP upper metals can make the dispersive thin-sheet
                # fit diverge. Preserve the physical centre and nominal sheet
                # resistance. This approximation changes the skin effect.
                if profile.name == "ihp-sg13g2":
                    # The two thick, coupled SG13G2 layers remain unstable
                    # with the sheet fit. Only screen coupling in this mode.
                    sheets[name]["perfect_conductor"] = True
                else:
                    sheets[name]["sheet_thickness_um"] = 0.8
    for upper, name in cut_names.items():
        r = region(cuts[upper][0])
        # Use the parallel resistance at the original via farm coordinates.
        for cluster in r.sized(500).merged().each():
            array = r.inside(db.Region(cluster))
            box = array.bbox()
            if box.empty() or any(
                not (db.Region(box) - region(metals[k])).is_empty() for k in (upper - 1, upper)
            ):
                raise ValueError("A via group spans a gap in a conductor")
            z0, z1 = [levels[k]["center_um"] for k in (upper - 1, upper)]
            edges[0].add(box.center().x / 1000)
            edges[1].add(box.center().y / 1000)
            resistance = res[name] / array.count()
            vias.append(
                dict(
                    start=[box.left / 1000, box.bottom / 1000, z0],
                    stop=[box.right / 1000, box.top / 1000, z1],
                    ohms=resistance,
                )
            )
    size = [cell.bbox().right / 1000, cell.bbox().top / 1000]
    dx = 2.5
    pad = max(40, max(size) * 0.6)
    mesh = [axis(length, sorted(lines), dx, pad) for length, lines in zip(size, edges)]
    oxide_top = max(v["center_um"] for v in levels.values()) + 2
    z = [0, levels[2]["center_um"] / 2, *[v["center_um"] for v in levels.values()], oxide_top]
    step = 2.0
    while z[0] > -100 or z[-1] < pad + oxide_top:
        if z[0] > -100:
            z.insert(0, max(-100, z[0] - step))
        if z[-1] < pad + oxide_top:
            z.append(z[-1] + step)
        step *= 1.45
    mesh.append(z)
    if math.prod(map(len, mesh)) > 3000000 or any(min(np.diff(v)) < 0.05 for v in mesh):
        raise ValueError("Invalid or oversized combined EM mesh")
    return dict(
        kind="assembly",
        pdk=profile.name,
        gds_sha256=digest(gds),
        stack_sha256=tech_hash,
        tlef_sha256=digest(tech),
        sheets=sheets,
        vias=vias,
        ports=ports,
        feeds=feeds,
        mesh_um=mesh,
        oxide_top=oxide_top,
        grid_um=dx,
        load_ohm=150,
        si_s_m=10,
        frequency_hz=1e9,
        frequencies_hz=(np.arange(1, 51) * 1e8).tolist(),
        steps=155000,
        conductor_model="sheet_with_lumped_vias",
        excitation_hz=450e9,
        end_criteria=10 ** (-3.6),
        fixed_window=False,
    )


def simulate(folder, profile, gds, locations, pairs):
    from mg.physical_hierarchy import save

    folder = Path(folder)
    folder.mkdir(exist_ok=False)
    cfg = deck(profile, gds, locations, pairs)
    save(folder / "assembly.json", cfg)
    files = {}
    runtimes = planar_em.solve(folder, cfg, files)
    report = planar_response.analyze(folder, cfg, files)
    report.update(
        pdk=profile.name,
        gds_sha256=cfg["gds_sha256"],
        runtimes=runtimes,
        terminals=pairs,
        scope="Joint M2 and upper metal model, fixture included, nominal 10 S/m silicon",
        ideal_metals=[n for n, s in cfg["sheets"].items() if s.get("perfect_conductor")],
        equivalent_sheet_um={
            n: s["sheet_thickness_um"] for n, s in cfg["sheets"].items() if "sheet_thickness_um" in s
        },
        touchstone=str(files["touchstone"]),
    )
    if report["ideal_metals"]:
        report["status"] = "PARTIAL"
        report["reasons"].append(
            "Ideal top conductors omit winding losses. Do not use for Q or insertion loss."
        )
    save(folder / "report.json", report)
    return report

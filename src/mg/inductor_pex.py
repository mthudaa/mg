"""Standalone spiral PEX: sheet conduction on GDS and Magic substrate C.

Magic treats this metal-only device as a single net. Keep that original
extraction and resolve the terminal resistance independently on the polygons.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import subprocess

import numpy as np

from mg import inductor as coil
from mg.composition import digest


def substrate_capacitance(text, cell):
    """Accept only a complete single winding net and a single substrate."""
    from mg.checks import _spice_value

    rows = [
        line.lower().split()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith(("*", ".option "))
    ]
    if (
        len(rows) < 3
        or rows[0][:2] != [".subckt", cell.lower()]
        or rows[0][2:] not in (["p"], ["n"], ["p", "n"], ["n", "p"])
        or rows[-1] not in ([".ends"], [".ends", cell.lower()])
    ):
        raise ValueError("incomplete Magic winding subcircuit")
    caps = {}
    for row in rows[1:-1]:
        if (
            len(row) != 4
            or not row[0].startswith("c")
            or row[0] in caps
            or not set(row[1:3]) & set(rows[0][2:])
            or not set(row[1:3]) & {"vsubs", "0", "w_0_0#"}
        ):
            raise ValueError("unexpected Magic winding capacitance topology")
        value = _spice_value(row[3])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("invalid Magic capacitance")
        caps[row[0]] = value
    return sum(caps.values())


def _sheet(region, width, density, sheet_ohm):
    """Linear triangular elements. Return coordinates, mass weights and Laplacian."""
    from scipy.sparse import coo_matrix

    if not hasattr(region, "delaunay"):
        raise RuntimeError("spiral sheet extraction requires klayout.db >= 0.29")
    mesh = region.delaunay(width**2 / density, 1.0)
    points = np.array([[(p.x, p.y) for p in tri.each_point_hull()] for tri in mesh.each()], dtype=float)
    xy, indices = np.unique(points.reshape(-1, 2), axis=0, return_inverse=True)
    ids = indices.reshape(-1, 3)
    edge = np.roll(points, 1, axis=1) - np.roll(points, -1, axis=1)
    area2 = abs(edge[:, 0, 0] * edge[:, 1, 1] - edge[:, 1, 0] * edge[:, 0, 1])
    if np.any(area2 <= 0) or not math.isclose(area2.sum() / 2, region.area(), rel_tol=0.001):
        raise ValueError("invalid or incomplete GDS sheet triangulation")
    matrices = (edge @ edge.transpose(0, 2, 1)) / (2 * sheet_ohm * area2[:, None, None])
    rows = np.repeat(ids, 3, axis=1).ravel()
    cols = np.tile(ids, (1, 3)).ravel()
    lap = coo_matrix((matrices.ravel(), (rows, cols)), shape=(len(xy), len(xy)))
    areas = np.bincount(indices, weights=np.repeat(area2 / 6, 3))
    return xy, areas, lap


def solve_dc(spec, geometry, model, gds, density):
    """Dirichlet P=1, N=0. Connect each cut to its nearest sheet vertices."""
    import klayout.db as db
    from scipy.sparse import block_diag, coo_matrix
    from scipy.sparse.linalg import spsolve
    from scipy.spatial import cKDTree

    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    if cell.name != spec["cell"]:
        raise ValueError("wrong GDS top cell for PEX")

    def layer(pair):
        return db.Region(cell.begin_shapes_rec(layout.layer(*pair))).merged()

    width = spec["width_um"] / layout.dbu
    m5, m4, vias = map(layer, (coil.M5, coil.M4, coil.VIA4))
    if vias.count() != 2 * geometry["vias_per_terminal"] or not (vias - (m5 & m4)).is_empty():
        raise ValueError("PEX via coverage mismatch")
    values = model["nominal_sheet_and_cut_ohms"]
    xy, areas, a = _sheet(m5, width, density, values["Metal5"])
    lower, areas4, b = _sheet(m4, width, density, values["Metal4"])
    lap = block_diag((a, b), format="csr")
    cuts = np.array([(p.bbox().center().x, p.bbox().center().y) for p in vias.each()])
    top_ids = cKDTree(xy).query(cuts)[1]
    bottom_ids = cKDTree(lower).query(cuts)[1] + len(xy)
    links = coo_matrix(
        (
            np.tile([1.0, -1.0], len(cuts)),
            (np.repeat(np.arange(len(cuts)), 2), np.column_stack((top_ids, bottom_ids)).ravel()),
        ),
        shape=(len(cuts), lap.shape[0]),
    ).tocsr()
    lap = lap + (links.T @ links) / values["Via4"]
    potential = np.full(lap.shape[0], np.nan)
    for pin, value in (("P", 1), ("N", 0)):
        center = np.array(geometry["pins"][pin]) / layout.dbu
        ids = np.flatnonzero(np.max(abs(xy - center), axis=1) <= width / 2 + 0.01)
        if not len(ids):
            raise ValueError("empty PEX contact window")
        potential[ids] = value
    free = np.isnan(potential)
    potential[free] = spsolve(lap[free][:, free], -(lap[free][:, ~free] @ potential[~free]))
    current = lap @ potential
    conductance = np.sum(potential * current)
    if not np.isfinite(conductance) or conductance <= 0 or np.max(abs(current[free])) > conductance * 1e-5:
        raise ValueError("sheet DC solve failed continuity or current balance")
    # Map substrate capacitance by metal area to an equipotential RC ladder.
    bins = np.clip(np.rint((1 - potential) * 16), 0, 16).astype(int)
    weights = np.bincount(bins, weights=np.r_[areas, areas4], minlength=17)
    return 1 / float(conductance), weights / weights.sum(), len(potential)


def _ladder(folder, spec, resistance, capacitance, weights, files):
    name = spec["cell"]
    nodes = ["P"] + [f"x{i}" for i in range(1, 16)] + ["N"]
    lines = ["* GDS sheet FEM and Magic substrate C, reduced RC only", f".subckt {name}_rc P N SUB"]
    for i, node in enumerate(nodes):
        if i:
            lines.append(f"R{i} {nodes[i - 1]} {node} {resistance / 16:.14g}")
        if weights[i] > 0:
            lines.append(f"C{i} {node} SUB {capacitance * weights[i]:.14g}")
    rc = folder / f"{name}.rc.spice"
    rc.write_text("\n".join(lines + [f".ends {name}_rc", ""]))
    files["pex_spice"] = rc
    freq = spec["frequency_ghz"] * 1e9
    bench = folder / "post_layout.cir"
    bench.write_text(
        f"* Grounded substrate, unit current\n.include {rc.name}\n"
        f"Xcoil p 0 0 {name}_rc\nItest 0 p DC 1 AC 1\n.control\n"
        f"set numdgt=14\nop\nprint v(p)\nac lin 1 {freq:.14g} {freq:.14g}\n"
        "print real(v(p)) imag(v(p))\nquit\n.endc\n.end\n"
    )
    files["pex_testbench"] = bench
    if not shutil.which("ngspice"):
        raise FileNotFoundError("ngspice missing for RC check")
    run = subprocess.run(
        ["ngspice", "-n", "-b", bench.name],
        cwd=folder,
        timeout=30,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    log = folder / "ngspice.log"
    log.write_text(run.stdout)
    files["pex_simulation_log"] = log
    measurements = []
    for expr in ("v(p)", "real(v(p))", "imag(v(p))"):
        match = re.search(rf"(?m)^\s*{re.escape(expr)}\s*=\s*([+\-0-9.eE]+)", run.stdout)
        if run.returncode or not match:
            raise ValueError("missing RC simulation data")
        measurements.append(float(match[1]))
    dc, real, imag = measurements
    # Independent driving-point recursion for the grounded ladder.
    z = 0j
    for fraction in weights[-2::-1]:
        z = 1 / (1 / (z + resistance / 16) + 1j * math.tau * freq * capacitance * fraction)
    if not np.allclose([dc, real, imag], [resistance, z.real, z.imag], rtol=1e-5, atol=1e-10):
        raise ValueError("ngspice and extracted RC ladder disagree")
    return dict(status="PASS", dc_ohm=dc, real_ohm=real, imag_ohm=imag, frequency_hz=freq)


def extract(spec, geometry, model, profile, folder, files):
    from mg.checks import run_pex

    folder.mkdir(parents=True, exist_ok=True)
    gds = files["gds"]
    name = spec["cell"]
    with profile.env():
        raw = run_pex(str(gds), cell_name=name, mode=2, workdir=str(folder), permute_sd=False, timeout=120)
    if not raw.get("pex_path"):
        raise RuntimeError(raw.get("summary", "Magic C extraction failed"))
    path = Path(raw["pex_path"])
    evidence_path = folder / "pex_provenance.json"
    if not path.is_file() or not evidence_path.is_file():
        raise ValueError("Magic winding extraction missing netlist or provenance")
    files["magic_capacitance"] = path
    files["pex_provenance"] = evidence_path
    evidence = json.loads(evidence_path.read_text())
    if (
        evidence.get("cell") != name
        or evidence.get("gds_sha256") != digest(gds)
        or evidence.get("mode") != "C-coupled"
    ):
        raise ValueError("Magic winding extraction provenance mismatch")
    cap = substrate_capacitance(files["magic_capacitance"].read_text(), name)
    # Bound triangulation memory on long, narrow windings.
    squares = geometry["winding_length_um"] / spec["width_um"]
    density = min(16.0, max(1.0, 90000 / squares))
    coarse, _, _ = solve_dc(spec, geometry, model, gds, density / 2)
    resistance, weights, vertices = solve_dc(spec, geometry, model, gds, density)
    delta = abs(coarse / resistance - 1)
    if delta > 0.05:
        raise ValueError(f"sheet resistance mesh change {delta:.2%} exceeds 5%")
    simulation = _ladder(folder, spec, resistance, cap, weights, files)
    return dict(
        status="PASS",
        method="GDS triangular sheet FEM + Magic total substrate C",
        gds_sha256=digest(gds),
        resistance_ohm=resistance,
        capacitance_ff=cap * 1e15,
        vertices=vertices,
        relative_mesh_change=delta,
        sections=16,
        simulation=simulation,
        limitations="Area-weighted C reduction. No interturn C or L.",
    )

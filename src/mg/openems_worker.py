"""Isolated openEMS Python entry point. Reads only the local simulation deck."""

import json
import os
from pathlib import Path

import numpy as np


def axis(length, lines, step, pad):
    """Preserve port/landing edges, grow outer cells into the absorbing boundary."""
    edges = sorted(set([0.0, length, *lines]))
    result = [0.0]
    for a, b in zip(edges, edges[1:]):
        if b > a + 1e-6:
            result.extend(np.linspace(a, b, int(np.ceil((b - a) / step)) + 1)[1:])
    distance, spacing = 0, step
    while distance < pad:
        distance += spacing
        result = [-distance, *result, length + distance]
        spacing *= 1.4
    return result


def run():
    import openEMS
    from CSXCAD import ContinuousStructure
    from openEMS import openEMS as Solver

    cfg = json.loads(Path("input.json").read_text())
    width, height = cfg["size_um"]
    p, n = cfg["pins"]["P"], cfg["pins"]["N"]
    w = cfg["width_um"]
    pad = max(width * 0.6, 30)
    dx = cfg["grid_um"]
    layers = cfg["layers"]
    z4, z5 = [layers[key]["center_um"] for key in ("Metal4", "Metal5")]
    x = axis(width, [p[0] - w / 2, p[0] + w / 2, n[0] - w / 2, n[0] + w / 2], dx, pad)
    y = axis(height, [w, cfg["via_centers"][1][1] - w / 2, cfg["via_centers"][1][1] + w / 2], dx, pad)
    z = [0.0, z4 / 2, z4, z5, z5 + 2.0]
    spacing = 2.0
    while z[0] > -cfg["substrate_um"] or z[-1] < pad + z5:
        if z[0] > -cfg["substrate_um"]:
            z.insert(0, z[0] - spacing)
        if z[-1] < pad + z5:
            z.append(z[-1] + spacing)
        spacing *= 1.45
    z[0] = -cfg["substrate_um"]
    cells = len(x) * len(y) * len(z)
    if cells > 3000000:
        raise ValueError(f"mesh requires {cells} cells, above the local 3000000 cell limit")
    print("openEMS", openEMS.__version__, "grid", len(x), len(y), len(z), flush=True)
    # A baseband pulse leaves a static energy floor on the floating winding.
    # Keep the full record and check sustained decay independently.
    solver = Solver(NrTS=cfg["steps"], EndCriteria=0 if cfg.get("fixed_window") else cfg["end_criteria"])
    center = cfg.get("center_hz", 0.0)
    solver.SetGaussExcite(center, cfg["excitation_hz"] - center)
    solver.SetBoundaryCond(["MUR"] * 4 + ["PEC", "MUR"])
    csx = ContinuousStructure()
    solver.SetCSX(csx)
    grid = csx.GetGrid()
    grid.SetDeltaUnit(1e-6)
    for label, lines in zip("xyz", (x, y, z)):
        grid.AddLine(label, lines)
    si = csx.AddMaterial("silicon", epsilon=cfg["si_epsilon"], kappa=cfg["si_s_m"])
    si.AddBox([x[0], y[0], z[0]], [x[-1], y[-1], 0], priority=1)
    oxide = csx.AddMaterial("dielectric", epsilon=cfg["oxide_epsilon"])
    oxide.AddBox([x[0], y[0], 0], [x[-1], y[-1], z5 + 2], priority=2)
    for key in ("Metal4", "Metal5"):
        layer = layers[key]
        thick = layer["thickness_um"] * 1e-6
        sheet = csx.AddConductingSheet(key, conductivity=1 / (cfg["ohms"][key] * thick), thickness=thick)
        for polygon in cfg["polygons"][key]:
            sheet.AddPolygon(
                points=np.asarray(polygon).T, norm_dir="z", elevation=layer["center_um"], priority=10
            )
    span = cfg["via_span_um"]
    via = csx.AddMaterial(
        "via_array", kappa=(z5 - z4) * 1e6 * cfg["via_count"] / (cfg["ohms"]["Via4"] * span**2)
    )
    for xc, yc in cfg["via_centers"]:
        via.AddBox([xc - span / 2, yc - span / 2, z4], [xc + span / 2, yc + span / 2, z5], priority=6)
    port = solver.AddLumpedPort(
        1, cfg["port_ohm"], [p[0] + w / 2, 0, z5], [n[0] - w / 2, w, z5], "x", excite=1, priority=20
    )
    solver.Write2XML("openems.xml")
    solver.Run(os.getcwd(), cleanup=False, numThreads=cfg["threads"], dump_statistics=True)
    freq = np.asarray(cfg["frequencies_hz"])
    port.CalcPort(os.getcwd(), freq, ref_impedance=50)
    values = np.column_stack((freq, port.uf_tot.real, port.uf_tot.imag, port.if_tot.real, port.if_tot.imag))
    np.savetxt("port.csv", values, delimiter=",", header="hz,u_real,u_imag,i_real,i_imag")
    Path("solver.json").write_text(
        json.dumps(
            dict(
                version=openEMS.__version__,
                cells=cells,
                dimensions=[len(x), len(y), len(z)],
                substrate_um=-z[0],
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    run()

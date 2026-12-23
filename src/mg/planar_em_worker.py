"""Isolated openEMS multiport worker. No repository or PDK access required."""

import json
import os
from pathlib import Path

import numpy as np


def run():
    import openEMS
    from CSXCAD import ContinuousStructure
    from openEMS import openEMS as Solver

    cfg = json.loads(Path("input.json").read_text())
    x, y, z = cfg["mesh_um"]
    # In fixed-window mode we evaluate the residual from the energy
    # history independently. Disable the first-crossing stop in openEMS.
    threshold = 0.0 if cfg.get("fixed_window") else cfg["end_criteria"]
    solver = Solver(NrTS=cfg["steps"], EndCriteria=threshold)
    fraction = {"baseband": 0.0, "modulated": 0.5, "offset": 0.55}[cfg.get("pulse", "baseband")]
    center = cfg["excitation_hz"] * fraction
    solver.SetGaussExcite(center, cfg["excitation_hz"] - center)
    solver.SetBoundaryCond(["MUR"] * 4 + ["PEC", "MUR"])
    csx = ContinuousStructure()
    solver.SetCSX(csx)
    grid = csx.GetGrid()
    grid.SetDeltaUnit(1e-6)
    for label, lines in zip("xyz", (x, y, z)):
        grid.AddLine(label, lines)
    si = csx.AddMaterial("silicon", epsilon=11.9, kappa=cfg["si_s_m"])
    si.AddBox([x[0], y[0], z[0]], [x[-1], y[-1], 0], priority=1)
    oxide = csx.AddMaterial("dielectric", epsilon=3.9)
    oxide.AddBox([x[0], y[0], 0], [x[-1], y[-1], cfg["oxide_top"]], priority=2)
    for name, layer in cfg["sheets"].items():
        thick = layer.get("sheet_thickness_um", layer["thickness_um"]) * 1e-6
        if layer.get("perfect_conductor"):
            sheet = csx.AddMetal(name)
        else:
            sheet = csx.AddConductingSheet(name, conductivity=1 / (layer["ohms"] * thick), thickness=thick)
        for polygon in layer["polygons"]:
            sheet.AddPolygon(
                points=np.asarray(polygon).T, norm_dir="z", elevation=layer["center_um"], priority=10
            )
    for index, cut in enumerate(cfg["vias"]):
        if "ohms" in cut:
            # The connection must survive when the cut is narrower than
            # the enclosing FDTD cells. Terminate it on both metal planes.
            via = csx.AddLumpedElement("via_" + str(index), ny="z", caps=True, R=cut["ohms"])
        else:
            via = csx.AddMaterial("via_" + str(index), kappa=cut["kappa"])
        via.AddBox(cut["start"], cut["stop"], priority=6)
    if cfg["feeds"]:
        metal = csx.AddMetal("fixture")
        for a, b in cfg["feeds"]:
            metal.AddBox(a, b, priority=11)
    # A fresh process is used for every source.
    drive = cfg["drive"]
    ports = [
        solver.AddLumpedPort(
            i + 1, cfg["load_ohm"], p["start"], p["stop"], p["axis"], excite=int(i == drive), priority=20
        )
        for i, p in enumerate(cfg["ports"])
    ]
    solver.Write2XML("openems.xml")
    solver.Run(os.getcwd(), cleanup=False, numThreads=2, dump_statistics=True)
    freq = np.asarray(cfg["frequencies_hz"])
    data = [freq]
    for port in ports:
        port.CalcPort(os.getcwd(), freq, ref_impedance=50)
        data.extend([port.uf_tot.real, port.uf_tot.imag, port.if_tot.real, port.if_tot.imag])
    np.savetxt("port.csv", np.column_stack(data), delimiter=",")
    Path("solver.json").write_text(
        json.dumps(
            dict(
                version=openEMS.__version__,
                drive=drive,
                cells=len(x) * len(y) * len(z),
                dimensions=[len(x), len(y), len(z)],
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    run()

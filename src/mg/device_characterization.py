"""Standalone device characterization on fresh, source-bound extractions."""

import json
import math
from pathlib import Path
import re

import numpy as np

from mg.checks import _spice_value, run_pex
from mg.composition import digest
from mg.device_generator import GF, SKY
from mg.simulation import run_spice


def extract(spec, profile, gds, wd, files):
    native = "model" in spec
    with profile.env():
        raw = run_pex(
            str(gds),
            cell_name=spec["cell"],
            mode=3 if native else 2,
            workdir=str(wd),
            timeout=120,
            permute_sd=False,
        )
    (wd / "magic.log").write_text(raw["log"])
    if not raw.get("pex_path"):
        raise ValueError("Magic did not produce a fresh extraction")
    path = Path(raw["pex_path"])
    provenance = wd / "pex_provenance.json"
    proof = json.loads(provenance.read_text())
    if (
        proof.get("cell") != spec["cell"]
        or proof.get("gds_sha256") != digest(gds)
        or proof.get("mode") != ("full-RC" if native else "C-coupled")
    ):
        raise ValueError("Magic provenance does not match GDS, cell or requested mode")
    files.update(raw_pex=path, provenance=provenance)
    rows = [
        line.split()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith(("*", ".option "))
    ]
    if (
        len(rows) < 3
        or rows[0][:2] != [".subckt", spec["cell"]]
        or rows[-1] not in ([".ends"], [".ends", spec["cell"]])
    ):
        raise ValueError("incomplete Magic subcircuit")
    return rows[0][2:], rows[1:-1]


def passive_value(row):
    if len(row) != 4 or row[1] == row[2]:
        raise ValueError("malformed or shorted parasitic")
    value = _spice_value(row[3])
    if not math.isfinite(value) or value <= 0:
        raise ValueError("nonpositive or nonfinite parasitic")
    return value


def native_rc(spec, pins, ports, rows):
    if sorted(pins) != sorted(ports):
        raise ValueError("PEX port mismatch")
    counts = {"R": 0, "C": 0}
    total_c = 0.0
    devices = skipped_zero_caps = 0
    body = []
    for row in rows:
        if spec["model"] in row:
            devices += 1
            if spec["pdk"] == SKY and spec["kind"].startswith("diode"):
                # Magic uses the LVS representation in ext2spice. The PDK
                # ngspice wrapper itself performs the micron conversion.
                w, length_um = spec["width_um"], spec["length_um"]
                for key, scale, target in (
                    ("area", 1e12, w * length_um),
                    ("perim", 1e6, 2 * (w + length_um)),
                ):
                    fields = [i for i, item in enumerate(row) if item.startswith(key + "=")]
                    if len(fields) != 1:
                        raise ValueError("missing or duplicate diode geometry")
                    value = _spice_value(row[fields[0]].split("=")[1]) / scale
                    if not math.isclose(value, target, rel_tol=1e-5):
                        raise ValueError("unexpected diode geometry or units")
                    row[fields[0]] = f"{key}={value:.12g}"
        elif row[0][0] in counts:
            # Magic may print a substrate capacitance rounded to exactly zero.
            if row[0].startswith("C") and len(row) == 4 and _spice_value(row[3]) == 0:
                skipped_zero_caps += 1
                continue
            value = passive_value(row)
            counts[row[0][0]] += 1
            if row[0].startswith("C"):
                total_c += value
        else:
            raise ValueError("unexpected device in extracted network")
        body.append(" ".join("0" if word in ("VSUBS", "w_0_0#") else word for word in row))
    if devices != 1 or not all(counts.values()):
        raise ValueError("need one requested device and both parasitic R and C")
    text = [".subckt mg_post " + " ".join(ports), *body, ".ends mg_post"]
    return "\n".join(text) + "\n", dict(
        scope="Magic full-RC",
        resistors=counts["R"],
        capacitors=counts["C"],
        total_c_ff=total_c * 1e15,
        skipped_zero_caps=skipped_zero_caps,
    )


def simulate(wd, lines, files, profile=None):
    if profile and profile.spiceinit:
        files["spiceinit"] = wd / ".spiceinit"
        files["spiceinit"].write_text("\n".join(profile.spiceinit) + "\n")
    run = run_spice("\n".join(lines + ["quit", ".endc", ".end"]) + "\n", workdir=wd, timeout=120)
    files.update(bench=wd / "input.spice", log=wd / "ngspice.log")
    log = run["stdout"] + "\n" + run["stderr"]
    files["log"].write_text(log)
    if run["returncode"] or re.search(
        r"(?im)^\s*(?:fatal|error|.*simulation interrupted|.*simulation\(s\) aborted)", log
    ):
        raise ValueError("ngspice failed, review ngspice.log")


def curve(wd, files, header, values):
    if not np.isfinite(values).all():
        raise ValueError("nonfinite sweep")
    files["curve"] = wd / "curve.csv"
    np.savetxt(files["curve"], values, delimiter=",", header=header, fmt="%.12g", comments="")


def native_sweep(spec, pins, ports, profile, reference, wd, files):
    kind = spec["kind"]
    supply = (
        3.3 if spec["pdk"] == GF or kind.endswith("_hv") else 1.8 if spec["pdk"] == SKY else profile.supply_v
    )
    ac = kind.startswith(("moscap", "varactor"))
    mos = kind.startswith(("nmos", "pmos"))
    bias = dict.fromkeys(pins, 0.0)
    start = 0.0
    if ac:
        section, drive, sense, stop = "moscap_typical", "G", "G", supply
        if kind.endswith("_p"):
            stop *= -1
    elif mos:
        section, drive, sense, stop = "typical", "G", "D", supply
        bias["D"] = 0.1
        if kind.startswith("pmos"):
            bias.update(S=supply, B=supply, D=supply - 0.1)
            start, stop = supply, 0.0
    elif kind == "npn":
        section, drive, sense, start, stop = "bjt_typical", "B", "C", 0.4, 0.8
        bias["C"] = 1.2
    elif kind.startswith("diode"):
        section, drive, sense, stop = "diode_typical", "A", "A", 0.7
    else:
        section, drive, sense = "res_typical", "P", "P"
        stop = 0.0001 if kind == "metal_res" else 0.1
        if kind == "diff_res_p":
            bias["B"] = 1.8
    lines = ["* MG nominal paired sweep", ".temp 27"]
    models = profile.model_file()
    if spec["pdk"] not in (GF, SKY):
        section = "mos_tt"
        models = models.with_name("cornerMOShv.lib" if kind.endswith("_hv") else "cornerMOSlv.lib")
    elif profile.name == GF:
        lines.append(f".include '{profile.design_file()}'")
    else:
        section = "tt"
    lines += [f".lib '{models}' {section}", reference.read_text(), files["network"].read_text()]
    for pin, dc in bias.items():
        lines.append(f"V_{pin} {pin} 0 DC {dc:g}" + (" AC 1" if pin == drive else ""))
    for tag, names, cell in (("pre", pins, spec["cell"]), ("post", ports, "mg_post")):
        nodes = [tag if name == sense else name for name in names]
        lines.extend([f"V{tag} {sense} {tag} 0", f"X{tag} {' '.join(nodes)} {cell}"])
    lines += [".control", "set numdgt=14", "set wr_singlescale"]
    grid = np.linspace(start, stop, 21)
    if ac:
        for i, v in enumerate(grid):
            lines += [
                f"alter V_{drive} = {v:.12g}",
                "ac lin 1 1e6 1e6",
                f"wrdata point{i} imag(i(vpre)) imag(i(vpost))",
            ]
    else:
        lines += [
            f"dc V_{drive} {start:g} {stop:g} {(stop - start) / 20:.12g}",
            "wrdata points i(vpre) i(vpost)",
        ]
    simulate(wd, lines, files, profile)
    if ac:
        samples = np.array([np.loadtxt(wd / f"point{i}") for i in range(len(grid))])
    else:
        samples = np.loadtxt(wd / "points")
    if samples.shape != (len(grid), 3) or not np.allclose(samples[:, 0], 1e6 if ac else grid):
        raise ValueError("incomplete or misaligned ngspice sweep")
    y = samples[:, 1:].copy()
    if ac:
        y *= 1e15 / (2 * np.pi * 1e6)
    elif kind.startswith("pmos"):
        y *= -1
    unit = "ff" if ac else "a"
    curve(wd, files, f"v_{drive}_v,pre_{unit},post_{unit}", np.column_stack((grid, y)))
    if ac and np.min(y) <= 0 or not ac and np.any(y[-1] <= np.maximum(0.0, y[0])):
        raise ValueError("nonphysical C or missing forward response")
    if np.any(np.ptp(y, axis=0) == 0):
        raise ValueError("flat sweep")
    result = dict(
        corner=section,
        points=len(grid),
        temperature_c=27,
        sweep=drive,
        sense=sense,
        start_v=start,
        stop_v=stop,
        unit=unit,
        max_delta_pct_of_peak=float(100 * np.max(abs(y[:, 1] - y[:, 0])) / np.max(abs(y[:, 0]))),
    )
    for tag, values in zip(("pre", "post"), y.T):
        metrics = dict(end=float(values[-1]), minimum=float(values.min()), maximum=float(values.max()))
        if mos or kind == "npn":
            metrics["peak_gm_s"] = float(np.max(abs(np.gradient(values, grid))))
        elif section == "res_typical" or sense == "P":
            metrics["r_ohm"] = float(stop / values[-1])
        result[tag] = metrics
    return result

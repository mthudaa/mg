"""GDS to openEMS FDTD and one-port response analysis."""

from __future__ import annotations

import csv
import math
import re

import numpy as np

from mg import inductor as coil
from mg.composition import digest


def sweep(args, frequency):
    """Logarithmic GHz samples plus the exact requested operating frequency."""
    start = coil._number(args.get("em_start_ghz", max(0.001, frequency / 10)), "em_start_ghz", 0.001, 100)
    stop = coil._number(args.get("em_stop_ghz", min(100, frequency * 10)), "em_stop_ghz", 0.001, 100)
    count = args.get("em_points", 21)
    if type(count) is not int or not 2 <= count <= 401:
        raise ValueError("em_points must be an integer from 2 to 401")
    if start >= stop or not start <= frequency <= stop:
        raise ValueError("increasing EM frequency range must include frequency_ghz")
    samples = np.geomspace(start, stop, count)
    samples = samples[~np.isclose(samples, frequency, rtol=1e-12, atol=0)]
    return np.sort(np.append(samples, frequency)) * 1e9


def stack_info(profile):
    tech = profile.path() / "libs.tech/magic" / f"{coil.PDK}-extract.tech"
    text = tech.read_text()
    layers = {}
    for key, name in (("allm4", "Metal4"), ("allm5", "Metal5")):
        match = re.search(rf"(?m)^\s*height\s+{key}\s+([\d.]+)\s+([\d.]+)", text)
        if not match:
            raise ValueError(f"missing {name} stack geometry in {tech.name}")
        z, thickness = map(float, match.groups())
        if not 0 < z < 100 or not 0 < thickness < 20:
            raise ValueError("invalid stack dimensions")
        layers[name] = dict(bottom_um=z, thickness_um=thickness, center_um=z + thickness / 2)
    if layers["Metal4"]["bottom_um"] + layers["Metal4"]["thickness_um"] >= layers["Metal5"]["bottom_um"]:
        raise ValueError("metal layers overlap in stack definition")
    return dict(source=tech.name, sha256=digest(tech), layers=layers)


def deck(spec, geometry, model, profile, gds, frequencies, steps=90000, grid=None):
    import klayout.db as db

    coil.check_geometry(spec, gds)
    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()

    def region(pair):
        return db.Region(cell.begin_shapes_rec(layout.layer(*pair))).merged()

    polys = {}
    for key, pair in (("Metal4", coil.M4), ("Metal5", coil.M5)):
        polys[key] = [
            [[p.x * layout.dbu, p.y * layout.dbu] for p in poly.each_point_hull()]
            for poly in region(pair).each()
        ]
    vias = sorted([p.bbox() for p in region(coil.VIA4).each()], key=lambda b: b.bottom)
    count = geometry["vias_per_terminal"]
    centers = []
    for array in [vias[:count], vias[count:]]:
        bounds = db.Box()
        for box in array:
            bounds += box
        centers.append([bounds.center().x * layout.dbu, bounds.center().y * layout.dbu])
    stack = stack_info(profile)
    return dict(
        gds_sha256=digest(gds),
        layers=stack["layers"],
        stack=stack,
        polygons=polys,
        size_um=geometry["bounds"][2:],
        pins=geometry["pins"],
        width_um=spec["width_um"],
        via_count=count,
        via_span_um=bounds.width() * layout.dbu,
        via_centers=centers,
        grid_um=grid or min(spec["width_um"] / 3, spec["spacing_um"] / 1.6),
        substrate_um=100.0,
        si_epsilon=11.9,
        si_s_m=10.0,
        oxide_epsilon=3.9,
        ohms=model["nominal_sheet_and_cut_ohms"],
        frequencies_hz=frequencies.tolist(),
        port_ohm=350.0,
        excitation_hz=max(200e9, 2 * float(frequencies[-1])),
        steps=steps,
        threads=4,
    )


def settings(args, spec):
    frequency = spec["frequency_ghz"]
    frequencies = sweep(args, frequency)
    steps = args.get("em_steps", 90000)
    if type(steps) is not int or not 1000 <= steps <= 1000000:
        raise ValueError("em_steps must be an integer from 1000 to 1000000")
    limit = min(spec["width_um"] / 3, spec["spacing_um"] / 1.6)
    mesh = coil._number(args.get("em_grid_um", limit), "em_grid_um", 0.1, limit)
    conductivity = coil._number(args.get("substrate_s_m", 10), "substrate_s_m", 0, 10000)
    end_db = coil._number(args.get("em_end_db", -36), "em_end_db", -80, -30)
    excitation = coil._number(
        args.get("em_excitation_ghz", 200),
        "em_excitation_ghz",
        max(20.0, 2 * float(frequencies[-1]) / 1e9),
        500.0,
    )
    return frequencies, steps, mesh, conductivity, end_db, excitation


def _command(folder):
    """Only a native interpreter or a previously installed local container."""
    import importlib.util
    import os
    import sys
    import subprocess
    from mg.integrate import _local_container_image

    # The IIC image supplies the bindings for system Python, independently
    # of the Python and NumPy versions required by gLayout.
    interpreter = os.environ.get("MG_OPENEMS_PYTHON")
    if interpreter:
        if not os.path.isabs(interpreter) or not os.access(interpreter, os.X_OK):
            raise ValueError("MG_OPENEMS_PYTHON must point to an executable")
        return [interpreter, "worker.py"], "native"
    if all(importlib.util.find_spec(m) is not None for m in ("openEMS", "CSXCAD")):
        return [sys.executable, "worker.py"], "native"
    image = os.environ.get("MG_OPENEMS_IMAGE", "hpretl/iic-osic-tools:chipathon26-fixed")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_/.:@-]*", image):
        raise ValueError("invalid local openEMS image name")
    available, _ = _local_container_image(image)
    if not available:
        raise FileNotFoundError(
            "Install openEMS and CSXCAD Python bindings or supply a local MG_OPENEMS_IMAGE"
        )
    identity = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], text=True, timeout=15
    ).strip()
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--security-opt=no-new-privileges",
        "-e",
        "HOME=/work",
        "-v",
        f"{folder}:/work:Z",
        "-w",
        "/work",
        "--entrypoint",
        "bash",
        identity,
        "-lc",
        "cd /work && timeout 1800 python3 worker.py",
    ], identity


def _trace(folder, key):
    values = np.loadtxt(folder / f"port_{key}t_1", comments="%", ndmin=2)
    if (
        len(values) < 16
        or values.shape[1] != 2
        or not np.isfinite(values).all()
        or (np.diff(values[:, 0]) <= 0).any()
    ):
        raise ValueError("invalid openEMS time trace")
    return values.T


def _spectrum(trace, frequencies, fraction):
    time, signal = trace
    count = int(len(time) * fraction)
    return np.array([np.sum(signal[:count] * np.exp(-2j * np.pi * f * time[:count])) for f in frequencies])


def analyze(folder, cfg, spec, files):
    """Verify port spectra and preserve signed reactance even above resonance."""
    import json

    meta = json.loads((folder / "solver.json").read_text())
    stats = np.loadtxt(folder / "openEMS_stats.txt", comments="%")
    data = np.loadtxt(folder / "port.csv", delimiter=",", ndmin=2)
    if (
        stats.ndim != 1
        or len(stats) < 4
        or not np.isfinite(stats).all()
        or not np.all(stats[:4] > 0)
        or int(stats[0]) != meta.get("cells")
    ):
        raise ValueError("incomplete openEMS solver statistics")
    if (
        data.shape != (len(cfg["frequencies_hz"]), 5)
        or not np.isfinite(data).all()
        or not np.array_equal(data[:, 0], cfg["frequencies_hz"])
    ):
        raise ValueError("incomplete openEMS sweep")
    freq, u, i = data[:, 0], data[:, 1] + 1j * data[:, 2], data[:, 3] + 1j * data[:, 4]
    if np.any(abs(i) <= max(abs(i)) * 1e-10):
        raise ValueError("openEMS port current is too small")
    z = u / i
    voltage, current = _trace(folder, "u"), _trace(folder, "i")
    with np.errstate(divide="raise", invalid="raise"):
        full = _spectrum(voltage, freq, 1) / _spectrum(current, freq, 1)
        short = _spectrum(voltage, freq, 0.9) / _spectrum(current, freq, 0.9)
        tail = float(np.max(abs((short - full) / full)))
    if not np.allclose(z, full, rtol=1e-4, atol=1e-6):
        raise ValueError("port impedance is inconsistent with the openEMS time traces")
    index = int(np.argmin(abs(freq - spec["frequency_ghz"] * 1e9)))
    x = z.imag
    active = (x > 0) & (z.real > 0)
    s11 = (z - 50) / (z + 50)
    table = folder / "impedance.csv"
    with table.open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["frequency_hz", "r_ac_ohm", "x_ohm", "l_nh", "q_series", "s11_real", "s11_imag"])
        for k, f in enumerate(freq):
            writer.writerow(
                [
                    f,
                    z.real[k],
                    x[k],
                    x[k] / (math.tau * f) * 1e9 if active[k] else "",
                    x[k] / z.real[k] if active[k] else "",
                    s11.real[k],
                    s11.imag[k],
                ]
            )
    files["em_csv"] = table
    touchstone = folder / (spec["cell"] + ".s1p")
    with touchstone.open("w") as out:
        out.write("! openEMS FDTD, differential P to N, no feed de-embedding\n# Hz S RI R 50\n")
        for f, s in zip(freq, s11):
            out.write(f"{f:.15g} {s.real:.15g} {s.imag:.15g}\n")
    files["em_s1p"] = touchstone
    reasons = []
    log = (folder / "solver.log").read_text()
    residual_db = None
    if cfg.get("fixed_window"):
        from mg.planar_response import sustained_decay

        history = np.loadtxt(folder / "openEMS_run_stats.txt", comments="%", ndmin=2)
        residual = sustained_decay(history, cfg["steps"])
        residual_db = 10 * math.log10(residual)
        if int(stats[2]) != cfg["steps"] or residual > cfg["end_criteria"]:
            reasons.append("fixed-window duration or energy criterion not reached")
    elif int(stats[2]) >= cfg["steps"] or "before the end-criteria" in log:
        reasons.append("energy criterion not reached")
    if "unused primitive" in log.lower():
        reasons.append("openEMS reported unused geometry")
    if tail > 0.03:
        reasons.append("over 3% impedance change with the last 10% of the trace")
    if not (z.real > 0).all():
        reasons.append("non-positive resistance in sweep")
    if not active[index]:
        reasons.append("operating point is not inductive")
    files["em_plot"] = folder / "response.svg"
    _plot(files["em_plot"], spec["cell"], freq, z, s11, index, "PARTIAL" if reasons else "PASS")
    return dict(
        status="PARTIAL" if reasons else "PASS",
        reasons=reasons,
        solver="openEMS FDTD",
        version=meta["version"],
        cells=meta["cells"],
        grid_um=cfg["grid_um"],
        steps=int(stats[2]),
        duration_s=float(stats[3]),
        end_criterion_db=10 * math.log10(cfg["end_criteria"]),
        residual_db=residual_db,
        fixed_window=bool(cfg.get("fixed_window")),
        center_hz=cfg.get("center_hz", 0.0),
        trace_change=tail,
        gds_sha256=cfg["gds_sha256"],
        points=len(freq),
        sweep_hz=[float(freq[0]), float(freq[-1])],
        frequency_hz=float(freq[index]),
        resistance_ac_ohm=float(z.real[index]),
        reactance_ohm=float(x[index]),
        inductance_nh=float(x[index] / (math.tau * freq[index]) * 1e9) if active[index] else None,
        series_q=float(x[index] / z.real[index]) if active[index] else None,
        reference_ohm=50,
        limitations="Assumed dielectric and silicon stack. No feed de-embedding or spatial convergence proof.",
    )


def simulate(spec, geometry, model, profile, settings, folder, files):
    import json
    from pathlib import Path
    import shutil
    import subprocess

    folder.mkdir(parents=True, exist_ok=True)
    frequencies, steps, mesh, conductivity, end_db, excitation = settings
    cfg = deck(spec, geometry, model, profile, files["gds"], frequencies, steps, mesh)
    cfg["si_s_m"] = conductivity
    cfg["excitation_hz"] = excitation * 1e9
    cfg["end_criteria"] = 10 ** (end_db / 10)
    # A strict energy limit needs less DC charge on the floating winding.
    # Keep the upper cutoff fixed, and bound the shift so the low frequency
    # port response remains measurable. Always check the measured spectrum.
    center_fraction = 0.61 if end_db < -42 else 0.55
    cfg.update(fixed_window=True, center_hz=center_fraction * cfg["excitation_hz"])
    files["em_input"] = folder / "input.json"
    files["em_input"].write_text(json.dumps(cfg, indent=2) + "\n")
    files["em_worker"] = folder / "worker.py"
    shutil.copyfile(Path(__file__).with_name("openems_worker.py"), files["em_worker"])
    cmd, runtime = _command(folder)
    files["em_log"] = folder / "solver.log"
    with files["em_log"].open("w") as log:
        result = subprocess.run(cmd, cwd=folder, stdout=log, stderr=subprocess.STDOUT, timeout=1830)
    for key, name in (
        ("xml", "openems.xml"),
        ("voltage", "port_ut_1"),
        ("current", "port_it_1"),
        ("statistics", "openEMS_stats.txt"),
        ("energy", "openEMS_run_stats.txt"),
        ("solver", "solver.json"),
        ("port", "port.csv"),
    ):
        if (folder / name).is_file():
            files["em_" + key] = folder / name
    if result.returncode:
        raise RuntimeError(f"openEMS exited with {result.returncode}. Inspect em/solver.log")
    return dict(analyze(folder, cfg, spec, files), runtime=runtime)


def _plot(path, cell, freq, z, s11, index, status):
    """Compact, dependency-free overview of the same samples as the CSV."""
    x = (np.log(freq) - np.log(freq[0])) / math.log(freq[-1] / freq[0])
    active = (z.imag > 0) & (z.real > 0)
    q = np.divide(z.imag, z.real, out=np.full_like(freq, np.nan), where=active)
    inductance = np.where(active, z.imag / (math.tau * freq) * 1e9, np.nan)
    series = [
        ("Series inductance · nH", inductance, "#07786f"),
        ("AC resistance · Ω", z.real, "#ad5311"),
        ("Series Q", q, "#344bb0"),
        ("Reflection magnitude · |S11|", abs(s11), "#88408a"),
    ]
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="682" viewBox="0 0 1000 682">',
        '<rect width="1000" height="682" fill="#f7f9fc"/>',
        '<g font-family="DejaVu Sans, sans-serif" fill="#16273d">',
        f'<text x="38" y="44" font-size="24" font-weight="bold">{cell} · openEMS</text>',
        f'<text x="962" y="44" font-size="18" text-anchor="end">{status}</text>',
        f'<text x="38" y="74" font-size="15">P to N  ·  50 Ω reference  ·  marker at {freq[index] / 1e9:g} GHz  ·  no feed de-embedding</text>',
    ]
    for k, (label, values, color) in enumerate(series):
        left, top = 102 + 482 * (k % 2), 143 + 268 * (k // 2)
        lines.append(f'<text x="{left}" y="{top - 18}" font-weight="bold" font-size="16">{label}</text>')
        valid = values[np.isfinite(values)]
        if not len(valid):
            lines.append(f'<text x="{left}" y="{top + 80}">No inductive samples</text>')
            continue
        low, high = valid.min(), valid.max()
        pad = max((high - low) * 0.08, abs(high) * 0.001, 1e-9)
        low, high = low - pad, high + pad
        for j in range(5):
            y = top + 40 * j
            text = f"{high - (high - low) * j / 4:.5g}"
            lines += [
                f'<path d="M{left} {y}h360" stroke="#d3dae4"/>',
                f'<text x="{left - 8}" y="{y + 4}" font-size="12" text-anchor="end">{text}</text>',
            ]
        for j in range(3):
            f = freq[0] * (freq[-1] / freq[0]) ** (j / 2) / 1e9
            lines.append(
                f'<text x="{left + 180 * j}" y="{top + 184}" font-size="13" text-anchor="middle">{f:.4g}</text>'
            )
        points = []
        move = True
        for j, value in enumerate(values):
            if not math.isfinite(value):
                move = True
                continue
            px = left + 360 * x[j]
            py = top + 160 * (high - value) / (high - low)
            points.append(f'{"M" if move else "L"}{px:.2f} {py:.2f}')
            move = False
            if j == index:
                lines.append(f'<circle cx="{px:.2f}" cy="{py:.2f}" r="5" fill="{color}"/>')
        lines.append(f'<path d="{" ".join(points)}" stroke="{color}" stroke-width="2.6" fill="none"/>')
    lines += [
        '<text x="500" y="649" text-anchor="middle" font-size="15">Frequency in GHz · logarithmic scale</text>',
        '</g></svg>',
    ]
    path.write_text("\n".join(lines) + "\n")

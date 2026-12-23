"""Extract multiport responses from independent openEMS time-domain solves."""

import csv
import json
import math
import re

import numpy as np

from mg.inductor_em import _spectrum


def mom_response(checks, path):
    """Check extracted mutual capacitance against a grounded-return AC measurement."""
    mutual = checks["rc"]["coupling_ff"]
    shunt = 0.0
    for line in path.read_text().splitlines():
        if line.startswith("C"):
            _, a, b, value = line.split()
            if {a, b} == {"P_plate", "0"}:
                shunt += float(value) * 1e15
    point = checks["sweep"]["ports"]["P-N"]
    measured = -1e15 / (math.tau * 1e6 * point["imag_1mhz_ohm"])
    ok = mutual > 0 and shunt > 0 and math.isclose(mutual + shunt, measured, rel_tol=0.01)
    return dict(
        status="PASS" if ok else "FAIL",
        solver="Magic + ngspice",
        coupling_ff=mutual,
        grounded_input_ff=measured,
        esr_ohm=point["real_1mhz_ohm"],
        frequency_hz=1e6,
        reasons=[] if ok else ["AC capacitance inconsistent with extraction"],
    )


def matrices(u, i):
    """Columns correspond to separate excitations, rows to physical ports."""
    if (
        not np.isfinite(u).all()
        or not np.isfinite(i).all()
        or np.any(np.linalg.cond(i) > 1e8)
        or np.any(np.linalg.cond(u + 50 * i) > 1e8)
    ):
        raise ValueError("rank-deficient port excitation or invalid measurements")
    z = u @ np.linalg.inv(i)
    s = (u - 50 * i) @ np.linalg.inv(u + 50 * i)
    return z, s


def sustained_decay(history, steps):
    """Conservative energy ratio using the sampled peak and the final two samples."""
    if (
        history.ndim != 2
        or history.shape[1] != 4
        or len(history) < 4
        or not np.isfinite(history).all()
        or np.any(np.diff(history[:, 1]) <= 0)
        or history[-1, 1] > steps
        or history[-1, 1] < 0.85 * steps
        or history[-2, 1] < 0.7 * steps
        or np.any(history[:, 3] <= 0)
    ):
        raise ValueError("insufficient openEMS energy history for fixed-window check")
    return float(max(history[-2:, 3]) / max(history[:, 3]))


def read_drive(path, cfg, drive):
    meta = json.loads((path / "solver.json").read_text())
    stats = np.loadtxt(path / "openEMS_stats.txt", comments="%")
    freq = np.array(cfg["frequencies_hz"])
    n = len(cfg["ports"])
    data = np.loadtxt(path / "port.csv", delimiter=",", ndmin=2)
    if (
        stats.ndim != 1
        or len(stats) < 4
        or not np.isfinite(stats).all()
        or min(stats[:4]) <= 0
        or meta["drive"] != drive
        or int(stats[0]) != math.prod(map(len, cfg["mesh_um"]))
        or data.shape != (len(freq), 1 + 4 * n)
        or not np.array_equal(data[:, 0], freq)
    ):
        raise ValueError("invalid solver metadata or frequency grid")
    log = (path / "solver.log").read_text().lower()
    if re.search(r"energy:\s*~?\s*[+-]?(?:inf|nan)", log):
        raise ValueError("Non-finite openEMS energy history")
    issues = []
    summary = dict(steps=int(stats[2]), cells=meta["cells"], version=meta["version"])
    if cfg.get("fixed_window"):
        history = np.loadtxt(path / "openEMS_run_stats.txt", comments="%", ndmin=2)
        residual = sustained_decay(history, cfg["steps"])
        summary["residual_db"] = 10 * math.log10(residual)
        if int(stats[2]) != cfg["steps"] or residual > cfg["end_criteria"]:
            issues.append(f"drive {drive + 1} failed fixed-window duration or energy criterion")
    elif int(stats[2]) >= cfg["steps"] or "before the end-criteria" in log:
        issues.append(f"drive {drive + 1} did not reach energy criterion")
    if "unused primitive" in log:
        issues.append(f"drive {drive + 1} has unused geometry")
    columns = np.empty((2, 2, len(freq), n), complex)
    for j, port in enumerate(cfg["ports"]):
        for t, key in enumerate("ui"):
            trace = np.loadtxt(path / f"port_{key}t_{j + 1}", comments="%", ndmin=2)
            if (
                len(trace) < 16
                or trace.shape[1] != 2
                or not np.isfinite(trace).all()
                or np.any(np.diff(trace[:, 0]) <= 0)
            ):
                raise ValueError("invalid openEMS trace")
            pos = 1 + 4 * j + 2 * t
            measured = data[:, pos] + 1j * data[:, pos + 1]
            full = _spectrum(trace.T, freq, 1)
            if not np.allclose(measured, full * (2 * np.diff(trace[:2, 0])[0]), rtol=1e-4, atol=1e-32):
                raise ValueError("openEMS port spectrum disagrees with time-domain data")
            if np.any(abs(full) < 1e-30):
                raise ValueError("missing port response")
            columns[0, t, :, j] = measured * port["sign"]
            columns[1, t, :, j] = measured * port["sign"] * _spectrum(trace.T, freq, 0.9) / full
    return columns, issues, summary


def db(value):
    return 20 * math.log10(max(float(abs(value)), 1e-20))


def line_impedance(z):
    # Reciprocal uniform line equivalent. B/C = determinant of the Z matrix.
    return np.sqrt(np.linalg.det(z))


def evaluate(kind, f, z, s, receiver="coaxial"):
    """Physical metrics and screening limits at the selected frequency."""
    reasons = []
    metrics = {}
    omega = math.tau * f
    if kind == "assembly":
        for j in range(len(s)):
            for k in range(len(s)):
                metrics[f"s{j + 1}_{k + 1}_db"] = db(s[j, k])
        return metrics, reasons

    def require(condition, why):
        if not condition:
            reasons.append(why)

    def winding(name, value):
        require(value.real > 0 and value.imag > 0, name + " not inductive")
        metrics[name] = dict(
            l_nh=float(value.imag / omega * 1e9),
            r_ohm=float(value.real),
            q=float(value.imag / value.real) if value.real else None,
        )

    def coupled(a, b, m):
        winding("primary", a)
        winding("secondary", b)
        norm = math.sqrt(abs(a.imag * b.imag))
        k = float(m.imag / norm) if norm else 0.0
        metrics.update(mutual_nh=float(m.imag / omega * 1e9), k=k)
        require(0.01 <= abs(k) <= 1, "weak or nonphysical magnetic coupling")

    if kind in ("spiral", "differential_inductor"):
        winding("differential" if kind.startswith("diff") else "series", z[0, 0])
    elif kind == "center_tapped_inductor":
        winding("p_ct", z[0, 0])
        winding("n_ct", z[1, 1])
        winding("differential", z[0, 0] + z[1, 1] - z[1, 0] - z[0, 1])
        imbalance = abs(z[0, 0].imag - z[1, 1].imag) / max(abs(z[0, 0].imag), abs(z[1, 1].imag), 1e-15)
        metrics["branch_mismatch_pct"] = 100 * float(imbalance)
        require(imbalance <= 0.1, "branch L mismatch above 10%")
    elif kind == "balun":
        coupled(z[0, 0], z[1, 1] + z[2, 2] - z[1, 2] - z[2, 1], z[1, 0] - z[2, 0])
        left, right = s[1, 0], s[2, 0]
        phase = abs(float(np.angle(left * np.conj(right), deg=True)))
        imbalance = abs(db(left) - db(right))
        metrics.update(
            phase_difference_deg=phase, amplitude_imbalance_db=imbalance, s21_db=db(left), s31_db=db(right)
        )
        require(
            phase >= 170 and imbalance <= 1 and min(db(left), db(right)) >= -40,
            "balun requires 180 +/- 10 deg, <=1 dB imbalance and both outputs >= -40 dB",
        )
    elif kind in ("transformer", "loop_antenna"):
        coupled(z[0, 0], z[1, 1], (z[1, 0] + z[0, 1]) / 2)
        metrics.update(s21_db=db(s[1, 0]), s12_db=db(s[0, 1]))
        require(min(metrics["s21_db"], metrics["s12_db"]) >= -50, "insufficient forward or reverse transfer")
        if kind == "loop_antenna":
            metrics.update(
                rx_spacing_um=10 if receiver == "coplanar" else 25,
                scope=f"{receiver} loop pair, near-field transfer only",
                received_power_fraction=float(abs(s[1, 0]) ** 2),
            )
    elif kind in ("transmission_line", "coupled_line"):

        def impedance(name, value):
            require(value.real > 0 and abs(value) < 1e4, "nonphysical line impedance")
            metrics[name] = dict(
                real_ohm=float(value.real), imag_ohm=float(value.imag), magnitude_ohm=float(abs(value))
            )

        metrics.update(s21_db=db(s[1, 0]), s11_db=db(s[0, 0]))
        require(metrics["s21_db"] > -6, "through attenuation exceeds 6 dB")
        if kind == "transmission_line":
            impedance("z0", line_impedance(z))
        else:
            for sign, name in ((1, "even"), (-1, "odd")):
                t = np.hstack((np.eye(2), sign * np.eye(2))) / math.sqrt(2)
                impedance(name, line_impedance(t @ z @ t.T))
            metrics.update(near_end_db=db(s[2, 0]), far_end_db=db(s[3, 0]), s43_db=db(s[3, 2]))
            require(
                metrics["s43_db"] > -6 and max(metrics["near_end_db"], metrics["far_end_db"]) > -80,
                "second path or cross coupling below measurement threshold",
            )
    else:
        raise ValueError("unknown RF benchmark")
    return metrics, reasons


def analyze(folder, cfg, files):
    freq = np.array(cfg["frequencies_hz"])
    n = len(cfg["ports"])
    details, issues, columns = [], [], []
    for j in range(n):
        column, problems, stats = read_drive(folder / f"drive{j + 1}", cfg, j)
        details.append(stats)
        issues.extend(problems)
        columns.append(column)
    spectra = np.stack(columns, axis=-1)
    z, s = matrices(*spectra[0])
    early_z, early_s = matrices(*spectra[1])
    index = int(np.argmin(abs(freq - cfg["frequency_hz"])))
    if not math.isclose(freq[index], cfg["frequency_hz"]):
        raise ValueError("missing operating frequency")
    metrics, reasons = evaluate(cfg["kind"], freq[index], z[index], s[index], cfg.get("receiver", "coaxial"))
    issues.extend(reasons)
    reciprocal = np.max(abs(s - s.transpose(0, 2, 1)), axis=(1, 2))
    gain = np.linalg.svd(s, compute_uv=False)[:, 0]
    tail = np.max(abs(early_s - s), axis=(1, 2))
    ztail = np.max(abs(early_z - z), axis=(1, 2)) / np.max(abs(z), axis=(1, 2))
    # A small transfer must be distinguishable from the change caused by
    # dropping the final 10% of the record, even when absolute errors pass.
    probes = {
        "assembly": [(a, b) for a in range(n) for b in range(n) if a != b],
        "loop_antenna": [(0, 1), (1, 0)],
        "transformer": [(0, 1), (1, 0)],
        "balun": [(1, 0), (2, 0)],
        "coupled_line": [(2, 0), (3, 0)],
    }
    for a, b in probes.get(cfg["kind"], []):
        signal = s[index, a, b]
        if abs(signal) <= 3 * abs(signal - early_s[index, a, b]):
            issues.append(f"S{a + 1}{b + 1} too small relative to truncation sensitivity")
    if np.max(reciprocal) > 0.05:
        issues.append("S reciprocity error exceeds 0.05")
    if np.max(gain) > 1.01:
        issues.append("S passivity error exceeds 1%")
    if np.max(tail) > 0.03 or ztail[index] > 0.05:
        issues.append("sensitive to final 10% of recorded traces")
    names = [p["name"] for p in cfg["ports"]]
    files["touchstone"] = folder / f"network.s{n}p"
    files["impedance"] = folder / "impedance.csv"
    with files["touchstone"].open("w") as out, files["impedance"].open("w", newline="") as table:
        out.write("! openEMS, fixture included, ports: " + " ".join(names) + "\n# Hz S RI R 50\n")
        writer = csv.writer(table)
        writer.writerow(
            ["frequency_hz", "max_singular_value", "reciprocity_error", "tail_s", "tail_z"]
            + [f"z{a + 1}{b + 1}_{k}_ohm" for a in range(n) for b in range(n) for k in ("re", "im")]
        )
        for k, f in enumerate(freq):
            writer.writerow(
                [f, gain[k], reciprocal[k], tail[k], ztail[k]]
                + [x for value in z[k].flat for x in (value.real, value.imag)]
            )
            # Touchstone 1.x uses column order only for two ports.
            rows = [s[k].T.ravel()] if n == 2 else s[k]
            for row, values in enumerate(rows):
                prefix = f"{f:.14g}" if row == 0 else " "
                out.write(prefix + " " + " ".join(f"{v.real:.14g} {v.imag:.14g}" for v in values) + "\n")
    files["response"] = folder / "response.csv"
    with files["response"].open("w", newline="") as out:
        for idx, hz in enumerate(freq):
            values, problems = evaluate(cfg["kind"], hz, z[idx], s[idx], cfg.get("receiver", "coaxial"))
            row = {"frequency_hz": hz, "metric_issues": " / ".join(problems)}
            for key, value in values.items():
                if isinstance(value, dict):
                    row.update({key + "_" + k: v for k, v in value.items()})
                else:
                    row[key] = value
            if idx == 0:
                sweep = csv.DictWriter(out, fieldnames=list(row))
                sweep.writeheader()
            sweep.writerow(row)
    return dict(
        status="PARTIAL" if issues else "PASS",
        reasons=issues,
        solver="openEMS FDTD",
        fixed_window=cfg.get("fixed_window", False),
        end_db=10 * math.log10(cfg["end_criteria"]),
        pulse=cfg.get("pulse", "baseband"),
        excitation_hz=cfg["excitation_hz"],
        reference_ohm=50,
        points=len(freq),
        ports=names,
        drives=details,
        frequency_hz=cfg["frequency_hz"],
        grid_um=cfg["grid_um"],
        max_reciprocity_error=float(max(reciprocal)),
        max_singular_value=float(max(gain)),
        max_tail_s=float(max(tail)),
        relative_tail_z=float(ztail[index]),
        metrics=metrics,
        limitations="Assumed substrate and oxide, feed fixtures included, no RF sign-off",
    )

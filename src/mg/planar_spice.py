"""Standalone, passive SPICE views for metal-only devices.

The generator pairs mask-derived RC with a quasi-static inductance estimate.
A separate, optional view fits openEMS port data at one frequency. The two
models are alternatives, never summed.
"""

from itertools import combinations
import json
import math

import numpy as np

from mg import device_generator as dev
from mg import device_characterization as char
from mg import inductor, planar_em, planar_pex
from mg.composition import digest


def branches(kind):
    """Branch orientation defines the inductor dots and the EM reference."""
    return {
        "center_tapped_inductor": [("P", "CT"), ("N", "CT")],
        "transformer": [("P1", "P2"), ("S1", "S2")],
        "balun": [("P1", "P2"), ("S1", "CT"), ("S2", "CT")],
        "transmission_line": [("IN", "OUT")],
        "coupled_line": [("IN1", "OUT1"), ("IN2", "OUT2")],
    }.get(kind, [("P", "N")])


def _partial(a, b, radius):
    """Regularized Neumann integral, micron centerlines to henries.

    Integrate analytically along each source segment and by Gauss quadrature
    along each observation segment. A common finite radius regularizes the
    self term and prevents coincident filament singularities.
    """
    delta = np.diff(b, axis=0)
    length = np.linalg.norm(delta, axis=1)
    unit = delta / length[:, None]
    step = np.diff(a, axis=0)
    nodes, weights = np.polynomial.legendre.leggauss(12)
    total = 0.0
    dot = step @ unit.T
    for t, weight in zip((nodes + 1) / 2, weights / 2):
        offset = (a[:-1] + t * step)[:, None, :] - b[None, :-1, :]
        x = np.einsum("ijk,jk->ij", offset, unit)
        normal = offset - x[:, :, None] * unit
        h = np.sqrt(np.sum(normal**2, axis=2) + radius**2)
        total += weight * np.sum(dot * (np.arcsinh(x / h) + np.arcsinh((length - x) / h)))
    return total * 1e-13  # mu0 / (4 pi) times 1 um


def inductance(spec, profile):
    """Partial L including the returns. Line returns share the two outer rails."""
    kind = spec["kind"]
    w, gap = spec["width_um"], spec["spacing_um"]
    layers, _ = planar_em.stack(profile)
    z = layers[5]["center_um"]
    if kind.endswith("line"):
        n = len(branches(kind))
        paths = [
            np.array([[w / 2, j * (w + gap), z], [spec["length_um"] - w / 2, j * (w + gap), z]])
            for j in range(n + 2)
        ]
        split = np.arange(1, n + 1) / (n + 1)
        projection = np.column_stack((split - 1, np.eye(n), -split))
    else:
        _, raw, exit_pin = inductor._winding(spec)
        points = np.array(raw) * inductor.GRID
        width = 2 * spec["outer_um"] + gap
        height = spec["outer_um"] + spec["lead_um"]

        def coil(level, mirror=False, tap=False):
            upper, lower = [layers[i]["center_um"] for i in (level, level - 1)]
            lead = np.array(exit_pin) * inductor.GRID
            pts = [(*p, upper) for p in points]
            pts += [(*points[-1], lower), (*lead, lower), (*lead, upper)]
            if tap:
                pts.append((width / 2, lead[1], upper))
            path = np.array(pts)
            if mirror:
                path[:, 0] = width - path[:, 0]
            if level == 3:
                path[:, 1] = height - path[:, 1]
            return path

        if kind == "loop_antenna":
            left, right = (spec["outer_um"] - w - gap) / 2, (spec["outer_um"] + w + gap) / 2
            loop = [
                (left, w / 2),
                (left, points[1, 1]),
                *points[1:-1],
                (right, points[-2, 1]),
                (right, w / 2),
            ]
            paths = [np.array([(*p, z) for p in loop])]
        elif kind in ("spiral", "transformer"):
            paths = [coil(5)] + ([coil(3)] if kind == "transformer" else [])
        else:
            paths = [coil(5, tap=True), coil(5, mirror=True, tap=True)]
            if kind != "center_tapped_inductor":
                paths = [np.vstack((paths[0], paths[1][-2::-1]))]
            if kind == "balun":
                paths += [coil(3, tap=True), coil(3, mirror=True, tap=True)]
        projection = np.eye(len(paths))
    matrix = np.array([[_partial(a, b, w / 4) for b in paths] for a in paths])
    return projection @ ((matrix + matrix.T) / 2) @ projection.T


def _rl(pairs, resistances, matrix):
    if (
        matrix.shape != (len(pairs), len(pairs))
        or not np.isfinite(matrix).all()
        or not np.allclose(matrix, matrix.T, atol=1e-22)
        or np.min(np.linalg.eigvalsh(matrix)) <= 0
        or len(resistances) != len(pairs)
        or not np.isfinite(resistances).all()
        or min(resistances) <= 0
    ):
        raise ValueError("non-passive or incomplete R/L model")
    lines = []
    for i, (a, b) in enumerate(pairs):
        lines += [f"Rw{i} {a} mid{i} {resistances[i]:.12g}", f"Lw{i} mid{i} {b} {matrix[i, i]:.12g}"]
    for i, j in combinations(range(len(pairs)), 2):
        k = matrix[i, j] / math.sqrt(matrix[i, i] * matrix[j, j])
        if k:
            lines.append(f"K{i}_{j} Lw{i} Lw{j} {k:.12g}")
    return lines


def geometry_model(spec, profile, rc):
    """Retain the measured sheet paths and insert inductors in series."""
    records = [line.split() for line in rc.splitlines() if line.startswith(("R", "C"))]
    if spec["kind"] == "mom_cap":
        return [" ".join("SUB" if x == "0" else x for x in row) for row in records]
    pairs = branches(spec["kind"])
    paths = {frozenset(row[1:3]): float(row[3]) for row in records if row[0].startswith("R")}
    if any(frozenset(p) not in paths for p in pairs):
        raise ValueError("missing winding or line resistance")
    r = [paths.pop(frozenset(p)) for p in pairs]
    lines = _rl(pairs, r, inductance(spec, profile))
    for row in records:
        if row[0].startswith("C") or frozenset(row[1:3]) in paths:
            lines.append(" ".join(row))
    return lines


def _inverse(matrix):
    try:
        return np.linalg.inv(matrix)
    except np.linalg.LinAlgError as exc:
        raise ValueError("singular port matrix") from exc


def em_model(kind, z, hz):
    """Narrowband fit. Ignore transfer resistance and dielectric loss."""
    omega = math.tau * hz
    pairs = branches(kind)
    if kind == "loop_antenna":
        pairs += [("RP", "RN")]
    if not kind.endswith("line"):
        return _rl(pairs, z.real.diagonal(), (z.imag + z.imag.T) / (2 * omega))
    # Y of a symmetric pi section. Decompose the pair into even/odd modes,
    # then transform the series inductance and shunt C back to conductor space.
    modes = (
        [np.eye(2)]
        if len(pairs) == 1
        else [np.hstack((np.eye(2), sign * np.eye(2))) / math.sqrt(2) for sign in (1, -1)]
    )
    series, shunt = [], []
    for t in modes:
        y = _inverse(t @ z @ t.T)
        series.append(-2 / (y[0, 1] + y[1, 0]))
        shunt.append(y.sum().imag / (2 * omega))
    if min(shunt) <= 0 or not np.isfinite(shunt).all() or shunt[-1] < shunt[0]:
        raise ValueError("nonphysical line shunt capacitance")
    diag = np.mean(series)
    mutual = (series[0] - series[-1]) / 2
    matrix = np.full((len(pairs), len(pairs)), mutual.imag / omega)
    np.fill_diagonal(matrix, diag.imag / omega)
    lines = _rl(pairs, [diag.real] * len(pairs), matrix)
    for side in (0, 1):
        for i, pair in enumerate(pairs):
            lines.append(f"Cs{i}_{side} {pair[side]} GND {shunt[0]:.12g}")
        if len(pairs) == 2 and shunt[1] > shunt[0]:
            lines.append(f"Cx{side} {pairs[0][side]} {pairs[1][side]} {(shunt[1] - shunt[0]) / 2:.12g}")
    return lines


def write_and_check(root, files, spec, pins, body, hz, reference=None):
    """Exercise the exact exported include. A 2 V source with a 50 ohm series
    resistor gives unit incident voltage. Terminate every undriven port.
    """
    kind = spec["kind"]
    fitted = reference is not None
    name = spec["cell"] + ("_em" if fitted else "")
    key = "spice_em" if fitted else "spice"
    folder = root / "views" / key
    folder.mkdir(parents=True, exist_ok=True)
    ports = branches(kind)
    if kind.endswith("line"):
        # ngspice aliases a literal GND to node 0 even inside a subcircuit.
        # Leave the physical GND pin in its original position, independently drivable.
        def formal(node):
            return "GND_REF" if node == "GND" else node

        pins = [formal(pin) for pin in pins]
        body = [" ".join(map(formal, line.split())) for line in body]
        ports = [(p, "GND_REF") for pair in ports for p in pair]
    elif kind == "mom_cap":
        pins = [*pins, "SUB"]
    elif fitted and kind == "loop_antenna":
        pins = [*pins, "RP", "RN"]
        ports.append(("RP", "RN"))
    path = folder / ("input_model.spice" if name.lower() == "input" else name + ".spice")
    scope = (
        f"openEMS equivalent at {hz:.12g} Hz, fixtures included, single-frequency fit"
        if fitted
        else "Magic coupled capacitance and sheet resistance"
        + ("" if kind == "mom_cap" else ", quasi-static filament inductance")
    )
    lines = [
        f"* {spec['pdk']} {kind} | {scope}",
        "* Nominal approximation. No RF sign-off.",
        f".subckt {name} {' '.join(pins)}",
        *body,
        f".ends {name}",
    ]
    path.write_text("\n".join(lines) + "\n")
    files[key] = path
    n = len(ports)
    bench = ["* Run ngspice -b check.cir from this folder", f'.include "{path.name}"']
    probes = []
    for drive in range(n):
        nodes = dict.fromkeys(pins, "0")
        for i, (a, b) in enumerate(ports):
            pin = nodes[a] = f"p{drive}_{i}"
            if nodes[b] != "0":
                raise ValueError("invalid port reference")
            if i == drive:
                bench += [f"V{drive} src{drive} 0 DC 0 AC 2", f"R{pin} src{drive} {pin} 50"]
            else:
                bench.append(f"R{pin} {pin} 0 50")
            probes += [f"real(v({pin}))", f"imag(v({pin}))"]
        bench.append(f"Xdut{drive} {' '.join(nodes[p] for p in pins)} {name}")
    bench += [
        ".control",
        "set wr_singlescale",
        "set numdgt=14",
        f"ac lin 1 {hz:.14g} {hz:.14g}",
        "wrdata response.dat " + " ".join(probes),
    ]
    outputs = {}
    char.simulate(folder, bench, outputs)
    outputs["bench"] = outputs["bench"].rename(folder / "check.cir")
    files.update({key + "_" + k: v for k, v in outputs.items()})
    data = np.loadtxt(folder / "response.dat")
    files[key + "_response"] = folder / "response.dat"
    if data.shape != (1 + 2 * n * n,) or not np.isfinite(data).all() or not math.isclose(data[0], hz):
        raise ValueError("missing or invalid ngspice response")
    s = (data[1::2] + 1j * data[2::2]).reshape(n, n).T - np.eye(n)
    if np.linalg.norm(s, 2) > 1.00001 or not np.allclose(s, s.T, atol=1e-6):
        raise ValueError("nonpassive or nonreciprocal SPICE response")
    result = dict(
        status="PASS",
        subckt=name,
        pins=pins,
        scope=scope,
        frequency_hz=hz,
        example=f"XU1 {' '.join(pins)} {name}",
        ports=ports,
    )
    if fitted:
        error = float(np.max(abs(s - reference)))
        result["max_abs_s_error"] = error
        if not math.isfinite(error) or error > 0.05:
            raise ValueError(f"SPICE/openEMS max absolute S error {error:.5g} exceeds 0.05")
    else:
        z = 50 * (np.eye(n) + s) @ _inverse(np.eye(n) - s)
        if kind == "mom_cap":
            if z[0, 0].imag >= 0:
                raise ValueError("MOM response must be capacitive")
        elif kind.endswith("line"):
            if any(abs(s[j + 1, j]) < 0.1 for j in range(0, n, 2)):
                raise ValueError("line model has no through path")
        elif np.any(z.diagonal().imag <= 0):
            raise ValueError("non-inductive winding model")
        if kind in ("transformer", "balun") and abs(s[1, 0]) < 1e-9:
            raise ValueError("missing winding coupling")
    return result


def extract_rc(spec, interface, profile, root, files):
    folder = root / "pex"
    folder.mkdir()
    ports, rows = char.extract(spec, profile, files["gds"], folder, files)
    files["pex"] = files.pop("raw_pex")
    files["pex_provenance"] = files.pop("provenance")
    network, metrics = planar_pex.reduce_rc(spec, interface, profile, files["gds"], ports, rows)
    if spec["kind"] == "mom_cap":
        caps = dev.mom_caps(files["pex"].read_text(), spec["cell"])
        metrics.update(p_sub_ff=caps["ps"] * 1e15, n_sub_ff=caps["ns"] * 1e15)
    files["rc_network"] = folder / "reduced.spice"
    files["rc_network"].write_text(network)
    return dict(status="PASS", **metrics)


def export_model(spec, interface, profile, root, files):
    net = files["rc_network"].read_text()
    body = geometry_model(spec, profile, net)
    pins = [pin["name"] for pin in interface["pins"]]
    hz = 1e6 if spec["kind"] == "mom_cap" else 1e8
    return write_and_check(root, files, spec, pins, body, hz)


def export_em(spec, interface, root, files):
    """Fit only a qualified layout's operating point. Never modify its base view."""
    hz = spec["frequency_ghz"] * 1e9
    data = np.loadtxt(files["impedance"], delimiter=",", skiprows=1, ndmin=2)
    point = data[np.isclose(data[:, 0], hz, rtol=1e-12)]
    n = len(branches(spec["kind"]))
    if spec["kind"].endswith("line") or spec["kind"] == "loop_antenna":
        n *= 2
    if point.shape != (1, 5 + 2 * n * n) or not np.isfinite(point).all():
        raise ValueError("invalid or missing EM operating point")
    z = (point[0, 5::2] + 1j * point[0, 6::2]).reshape(n, n)
    identity = np.eye(n)
    ref = (z - 50 * identity) @ _inverse(z + 50 * identity)
    body = em_model(spec["kind"], z, hz)
    pins = [pin["name"] for pin in interface["pins"]]
    return write_and_check(root, files, spec, pins, body, hz, reference=ref)


def combine(root, pdk, *, em=False):
    """Package one verified PDK build. Keep the EM library additive to the base."""
    key = "spice_em" if em else "spice"
    tag = "em" if em else "planar"
    version = None
    texts = []
    for kind in dev.PLANAR:
        folder = root / kind
        doc = json.loads((folder / "device.json").read_text())
        if version is None:
            version = doc["pdk_version"]
        if (
            doc["status"] != "PASS"
            or doc["pdk"] != pdk
            or doc["spec"]["kind"] != kind
            or doc["pdk_version"] != version
        ):
            raise ValueError(f"unverified {kind} device or inconsistent PDK")
        if em:
            if kind == "mom_cap":
                continue  # No EM fit. Its subcircuit is in the base library.
            report = json.loads((folder / "functional.json").read_text())
            if (
                report["status"] != "PASS"
                or report["functional"]["status"] != "PASS"
                or report["pdk_version"] != version
                or report["spec"]["pdk"] != pdk
                or report["spec"]["kind"] != kind
                or report["gds_sha256"] != doc["hashes"]["gds"]
            ):
                raise ValueError(f"unverified {kind} EM measurement")
            test = report["functional"]["spice_model"]
        else:
            report = doc
            test = doc["checks"]["simulation"]
        name = "mg_" + kind + ("_em" if em else "")
        path = folder / "views" / key / (name + ".spice")
        if test["status"] != "PASS" or test["subckt"] != name or digest(path) != report["hashes"][key]:
            raise ValueError(f"unverified {kind} SPICE model")
        texts.extend(["* " + test["example"], path.read_text().rstrip()])
    dest = root / "views" / key / f"mg_{pdk}_{tag}.spice"
    dest.parent.mkdir(parents=True, exist_ok=True)
    texts.insert(0, f"* MG {tag} subcircuits | {pdk} | {version}")
    dest.write_text("\n\n".join(texts) + "\n")
    return dest


def export_spiral(spec, report, root, files):
    """Fit the separate, one-port GF180 inductor generator's EM result."""
    if report["status"] != "PASS" or report["gds_sha256"] != digest(files["gds"]):
        raise ValueError("unqualified spiral measurement")
    z = np.array([[complex(report["resistance_ac_ohm"], report["reactance_ohm"])]])
    hz = report["frequency_hz"]
    source = dict(spec, kind="spiral", pdk=dev.GF)
    return write_and_check(
        root, files, source, ["P", "N"], em_model("spiral", z, hz), hz, reference=(z - 50) / (z + 50)
    )

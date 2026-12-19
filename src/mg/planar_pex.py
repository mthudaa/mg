"""Wire LVS and low-frequency sheet-R / coupled-C models for metal-only devices."""

from itertools import combinations
import json
import re
import subprocess

import klayout.db as db
import numpy as np
from scipy.sparse import block_diag, coo_matrix
from scipy.sparse.linalg import splu
from scipy.spatial import cKDTree

from mg import config, device_generator as dev
from mg.composition import digest
from mg.device_characterization import curve, passive_value, simulate
from mg.inductor import sheet_parameters
from mg.inductor_pex import _sheet


def terminal_nets(ext):
    """Recover named ports and aliases before ext2spice collapses conductors."""
    ports = re.findall(r'^port "([^"]+)"', ext, re.M)
    nodes = re.findall(r'^node "([^"]+)"', ext, re.M)
    groups = {node: [node] for node in nodes}
    if len(nodes) != len(groups) or re.search(r"^(device|fet|subckt|use) ", ext, re.M):
        raise ValueError("unexpected hierarchy or device in metal extraction")
    for root, alias in re.findall(r'^equiv "([^"]+)" "([^"]+)"', ext, re.M):
        if root not in groups:
            raise ValueError("unknown Magic port alias")
        groups[root].append(alias)
    if not ports or sorted(ports) != sorted(name for group in groups.values() for name in group):
        raise ValueError("missing port or unlabelled metal")
    return sorted(sorted(group) for group in groups.values())


def compare(spec, profile, gds, wd, files):
    # Use only the local, freshly generated GDS. A metal-only .ext has no
    # primitive, so ext2spice device LVS would discard the relevant aliases.
    # iic-pex cleans *.ext in its working directory. Keep the independent
    # LVS extraction in its own directory to retain the original aliases.
    wd = wd / "terminal_lvs"
    wd.mkdir()
    (wd / "layout.gds").write_bytes(gds.read_bytes())
    cell = spec["cell"]
    with profile.env():
        result = subprocess.run(
            [config.magic_bin(), "-dnull", "-noconsole", "-rcfile", str(config.pdk_config().magicrc)],
            cwd=wd,
            text=True,
            timeout=120,
            input=f"drc off\ngds read layout.gds\nload {cell}\nextract all\nquit -noprompt\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    (wd / "terminal_lvs.log").write_text(result.stdout)
    files["magic_ext"] = wd / f"{cell}.ext"
    if result.returncode or not files["magic_ext"].exists():
        raise ValueError("Magic terminal extraction failed")
    actual = terminal_nets(files["magic_ext"].read_text())
    expected = sorted(sorted(group) for group in dev.planar_groups(spec["kind"]))
    report = dict(
        scope="Magic interconnect only",
        schematic=expected,
        layout=actual,
        match=actual == expected,
        gds_sha256=digest(gds),
    )
    files["terminal_lvs"] = wd / "terminal_lvs.json"
    files["terminal_lvs"].write_text(json.dumps(report, indent=2) + "\n")
    if not report["match"]:
        raise ValueError("Magic terminal nets differ from schematic")
    return dict(status="PASS", **report)


def sheet_network(spec, interface, profile, gds, density):
    """Kron-reduce multi-metal sheet conductance to equipotential contact windows."""
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    pdk = profile.name
    width = spec["width_um"] / layout.dbu

    def region(pair):
        return db.Region(top.begin_shapes_rec(layout.layer(*pair))).merged()

    metals = {i: region(dev.metal(pdk, i)) for i in range(2, 6)}
    vias = {i: region(dev.via_layer(pdk, i)) for i in (3, 5)}
    layers = {i: dev.layer_name(pdk, i) for i, reg in metals.items() if not reg.is_empty()}
    cuts = {i: dev.via_name(pdk, i) for i, reg in vias.items() if not reg.is_empty()}
    tech, values = sheet_parameters(profile, [*layers.values(), *cuts.values()])
    offsets, xy, mats, weights = {}, {}, [], []
    size = 0
    for level, layer in layers.items():
        points, areas, lap = _sheet(metals[level], width, density, values[layer])
        offsets[level] = size
        xy[level] = points
        size += len(points)
        weights.append(areas)
        mats.append(lap)
    lap = block_diag(mats, format="csc")
    for upper, layer in cuts.items():
        centers = [[p.bbox().center().x, p.bbox().center().y] for p in vias[upper].each()]
        ids = [cKDTree(xy[i]).query(centers)[1] + offsets[i] for i in (upper, upper - 1)]
        n = len(centers)
        links = coo_matrix(
            (np.tile([1.0, -1.0], n), (np.repeat(np.arange(n), 2), np.column_stack(ids).ravel())),
            shape=(n, size),
        ).tocsc()
        lap = lap + links.T @ links / values[layer]
    pins = interface["pins"]
    potentials = np.zeros((size, len(pins)))
    for i, pin in enumerate(pins):
        shape = pin["shapes"][0]
        level = dev.planar_level(pdk, shape["layer"])
        lo, hi = np.array(shape["rect"]).reshape(2, 2) / layout.dbu
        nodes = np.flatnonzero(((xy[level] >= lo - 0.01) & (xy[level] <= hi + 0.01)).all(axis=1))
        if not len(nodes) or potentials[nodes + offsets[level]].any():
            raise ValueError("missing or overlapping sheet contact")
        potentials[nodes + offsets[level], i] = 1.0
    free = ~potentials.any(axis=1)
    solve = splu(lap[free][:, free].tocsc()).solve
    potentials[free] = solve(-(lap @ potentials)[free])
    current = lap @ potentials
    y = potentials.T @ current
    if (
        not np.isfinite(y).all()
        or not np.allclose(y.sum(axis=0), 0, atol=1e-7)
        or np.max(abs(current[free])) > 1e-7
    ):
        raise ValueError("unbalanced sheet currents")
    names = [pin["name"] for pin in pins]
    branches = {}
    for group in dev.planar_groups(spec["kind"]):
        if len(group) == 1:
            # Effective series R of a plate/return for uniform charging per area.
            # Unit total current flows from distributed sources into the pin.
            (name,) = group
            weight = np.concatenate(weights) * (potentials[:, names.index(name)] > 0.999999)
            load = (weight / weight.sum())[free]
            branches[name, name + "_plate"] = float(load @ solve(load))
        else:
            for a, b in combinations(sorted(group), 2):
                g = -y[names.index(a), names.index(b)]
                if g > 1e-8:
                    branches[a, b] = float(1 / g)
            if any(not any(pin in pair for pair in branches) for pin in group):
                raise ValueError("disconnected sheet terminals")
    if not branches or any(not np.isfinite(r) or r <= 0 for r in branches.values()):
        raise ValueError("invalid sheet resistance")
    return branches, dict(tlef=tech.name, tlef_sha256=digest(tech), sheet_and_cut_ohm=values, vertices=size)


def reduce_rc(spec, interface, profile, gds, ports, rows):
    groups = dev.planar_groups(spec["kind"])
    if len(groups) != len(ports) or any(len(group.intersection(ports)) != 1 for group in groups):
        raise ValueError("missing or merged Magic conductor")
    # Use a charge-preserving pi approximation. With a centre tap, each half
    # contributes half its capacitance to CT. Single-port plates use their ESR.
    weights = {name: {"0": 1.0} for name in ("VSUBS", "w_0_0#", "0")}
    if profile.is_ihp:
        weights["sub"] = {"0": 1.0}
    for group in groups:
        (port,) = group.intersection(ports)
        if len(group) == 1:
            weights[port] = {port + "_plate": 1.0}
        elif len(group) == 2:
            weights[port] = {pin: 0.5 for pin in sorted(group)}
        else:
            weights[port] = {pin: 0.5 if pin == "CT" else 0.25 for pin in sorted(group)}
    caps = []
    coupling = substrate = 0.0
    seen = set()
    for row in rows:
        value = passive_value(row)
        a, b = row[1:3]
        if not row[0].startswith("C") or a not in weights or b not in weights:
            raise ValueError("unexpected Magic capacitance matrix")
        if a in ports and b in ports:
            coupling += value
        else:
            substrate += value
        seen.update((a, b))
        for x, wx in weights[a].items():
            for y, wy in weights[b].items():
                caps.append((x, y, wx * wy * value))
    if not set(ports) <= seen or substrate <= 0 or (len(groups) > 1 and coupling <= 0):
        raise ValueError("incomplete substrate or inter-conductor capacitance")
    coarse, _ = sheet_network(spec, interface, profile, gds, 5)
    branches, info = sheet_network(spec, interface, profile, gds, 12)
    if coarse.keys() != branches.keys():
        raise ValueError("inconsistent sheet topology between meshes")
    delta = max(abs(coarse[pair] / r - 1) for pair, r in branches.items())
    if delta > 0.1:
        raise ValueError(f"sheet resistance changed by {delta:.2%} between meshes")
    names = " ".join(pin["name"] for pin in interface["pins"])
    lines = ["* Terminal RC approximation, substrate at 0, no inductance or EM", ".subckt mg_post " + names]
    for i, ((a, b), r) in enumerate(branches.items()):
        lines.append(f"R{i} {a} {b} {r:.12g}")
    for i, (a, b, c) in enumerate(caps):
        lines.append(f"C{i} {a} {b} {c:.12g}")
    lines.append(".ends mg_post")
    return "\n".join(lines) + "\n", dict(
        scope="GDS sheet R and Magic coupled C, reduced pi, no RF model",
        resistors=len(branches),
        capacitors=len(caps),
        total_c_ff=(substrate + coupling) * 1e15,
        substrate_ff=substrate * 1e15,
        coupling_ff=coupling * 1e15,
        branch_ohm={"-".join(pair): r for pair, r in branches.items()},
        mesh_delta_pct=100 * delta,
        **info,
    )


def sweep(spec, pins, wd, files):
    """One AC experiment per winding or line. All other loops are open."""
    kind = spec["kind"]
    pairs = {
        "transformer": [("P1", "P2"), ("S1", "S2")],
        "balun": [("P1", "P2"), ("S1", "S2")],
        "transmission_line": [("IN", "OUT")],
        "coupled_line": [("IN1", "OUT1"), ("IN2", "OUT2")],
    }.get(kind, [("P", "N")])
    grounded = {b for a, b in pairs} | {"GND"}
    network = files["network"].read_text()
    lines = ["* AC port impedance of extracted RC network", ".temp 27", network]
    outputs = []
    headers = ["frequency_hz"]
    for i, (a, b) in enumerate(pairs):
        nodes = ["0" if p in grounded else f"n{i}_{p}" for p in pins]
        port = nodes[pins.index(a)]
        lines.append(f"X{i} {' '.join(nodes)} mg_post")
        real_z = f"real(v({port}))"
        imag_z = f"imag(v({port}))"
        if kind == "mom_cap":
            # A voltage drive provides a DC reference even when the two
            # plates are isolated. An AC-only current source floats at DC.
            lines.append(f"Vdrive {port} 0 DC 0 AC 1")
            # Direct Re(V) loses precision for a small C with |X| >> ESR.
            # Divide the dissipation in both plates by |Iin| squared.
            # The driven plate carries Iin. The return current depends on
            # the substrate shunts and is measured via its voltage drop.
            r = {
                row[1]: float(row[3])
                for row in map(str.split, network.splitlines())
                if row and row[0].startswith("R")
            }
            if set(r) != {"P", "N"}:
                raise ValueError("missing MOM plate resistances")
            real_z = f"{r['P']}+mag(v(x0.n_plate)/i(vdrive))^2/{r['N']}"
            imag_z = "imag(-1/i(vdrive))"
        else:
            lines.append(f"I{i} 0 {port} AC 1")
        outputs.extend([real_z, imag_z])
        headers.extend([f"{a}_{b}_real_ohm", f"{a}_{b}_imag_ohm"])
    lines.extend(
        [
            ".control",
            "set numdgt=14",
            "set wr_singlescale",
            "ac dec 10 1e6 1e9",
            "wrdata points " + " ".join(outputs),
        ]
    )
    simulate(wd, lines, files)
    data = np.loadtxt(wd / "points")
    if (
        data.shape != (31, len(headers))
        or not np.allclose(data[:, 0], np.logspace(6, 9, 31))
        or np.any(data[:, 1::2] <= 0)
        or np.any(data[:, 2::2] >= 0)
    ):
        raise ValueError("incomplete or nonpassive AC response")
    curve(wd, files, ",".join(headers), data)
    measurements = {}
    for i, (a, b) in enumerate(pairs):
        real, imag = data[:, 1 + 2 * i : 3 + 2 * i].T
        measurements[a + "-" + b] = dict(
            real_1mhz_ohm=float(real[0]),
            imag_1mhz_ohm=float(imag[0]),
            real_1ghz_ohm=float(real[-1]),
            imag_1ghz_ohm=float(imag[-1]),
        )
    return dict(
        temperature_c=27,
        points=len(data),
        corner="nominal",
        ports=measurements,
        grounded=sorted(grounded.intersection(pins)),
        start_hz=1e6,
        stop_hz=1e9,
    )

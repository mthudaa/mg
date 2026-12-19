"""Resistance mesh and Magic capacitance for grounded, equal SG13CMOS5L MOM units."""

from collections import defaultdict
from itertools import combinations
from pathlib import Path
import json

import klayout.db as db
import numpy as np

from mg.composition import digest
from mg.inductor import sheet_parameters
from mg.inductor_pex import _sheet
from mg.ihp_rc import _number


def eligible(snapshot):
    snap = json.loads(Path(snapshot).read_text())
    units = list(snap["devices"].values())
    return (
        len(units) >= 2
        and all(d["model"].lower() == "cap_cmomf" and d["terminals"]["C2"] == "VSS" for d in units)
        and len({d["terminals"]["C1"] for d in units}) >= 2
    )


def reduce_mesh(layout, tech, contacts, values, density):
    """Kron reduction onto actual ports and individual M4 electrode contacts."""
    from scipy.sparse import block_diag, coo_matrix
    from scipy.sparse.linalg import splu
    from scipy.spatial import cKDTree

    def polygons(mask):
        return db.Region(layout.top_cell().begin_shapes_rec(layout.layer(*mask))).merged()

    offsets, trees, blocks = {}, {}, []
    size = 0
    for level, mask in tech.metals.items():
        xy, _, block = _sheet(polygons(mask), 500, density, values[f"Metal{level}"])
        offsets[level] = size
        trees[level] = cKDTree(xy)
        blocks.append(block)
        size += len(xy)
    lap = block_diag(blocks, format="csc")
    for i, mask in enumerate(tech.vias, 1):
        cuts = [p.bbox().center() for p in polygons(mask).each()]
        xy = [(pt.x, pt.y) for pt in cuts]
        ids = [trees[k].query(xy)[1] + offsets[k] for k in (i, i + 1)]
        n = len(xy)
        links = coo_matrix(
            (
                np.tile([1.0, -1.0], n),
                (np.repeat(np.arange(n), 2), np.column_stack(ids).ravel()),
            ),
            shape=(n, size),
        ).tocsc()
        lap += links.T @ links / values[f"Via{i}"]

    active = np.full(size, -1, dtype=int)
    for index, (_, _, layer, x, y) in enumerate(contacts):
        vertices = trees[layer].query_ball_point([x, y], 180, p=np.inf)
        if not vertices:
            distance, closest = trees[layer].query([x, y])
            if distance > 340:
                raise ValueError("No mesh vertex near terminal")
            vertices = [closest]
        nodes = np.asarray(vertices) + offsets[layer]
        if (active[nodes] >= 0).any():
            raise ValueError("Overlapping extraction electrodes")
        active[nodes] = index

    mask = active >= 0
    basis = coo_matrix(
        (np.ones(mask.sum()), (np.flatnonzero(mask), active[mask])),
        shape=(size, len(contacts)),
    ).tocsc()
    drive = lap @ basis
    rhs = drive[~mask].tocsc()
    solve = splu(lap[~mask][:, ~mask].tocsc()).solve
    y = (basis.T @ drive).toarray()
    for j in range(len(contacts)):
        y[:, j] -= rhs.T @ solve(rhs[:, j].toarray().ravel())
    if not np.isfinite(y).all() or np.max(abs(y.sum(axis=0))) > 1e-7:
        raise ValueError("Unbalanced MOM mesh")
    branches = {}
    for i, j in combinations(range(len(contacts)), 2):
        a, net = contacts[i][:2]
        b, other = contacts[j][:2]
        if net != other and abs(y[i, j]) > 1e-8:
            raise ValueError("MOM mesh short")
        if -y[i, j] > 1e-8:
            branches[a, b] = float(-1 / y[i, j])
    return branches, size


def extract(profile, tech, gds, snapshot, raw, cell):
    """Keep the original Magic deck. Replace wire R once and partition ground C."""
    from mg.ihp_rc import extracted_rc

    snap = json.loads(Path(snapshot).read_text())
    units = snap["devices"]
    if (
        not units
        or any(d["model"].lower() != "cap_cmomf" or d["terminals"]["C2"] != "VSS" for d in units.values())
        or len({(round(d["w"], 5), round(d["h"], 5)) for d in units.values()}) != 1
    ):
        raise ValueError("Expected equal grounded MOM units")
    # Both terminals of an edge dummy are grounded. Keep its GDS metal in
    # the resistance mesh and its Magic coupling, without a signal excitation.
    for uid, d in units.items():
        if d.get("dummy") and d["terminals"]["C1"] != "VSS":
            raise ValueError("Ungrounded MOM dummy " + uid)
    units = {uid: d for uid, d in units.items() if not d.get("dummy")}
    by_signal = defaultdict(list)
    contacts = []
    plates = []
    for uid, d in units.items():
        signal = d["terminals"]["C1"]
        by_signal[signal].append(uid)
    pins = {*by_signal, "VSS"}
    for name, net, layer, x, y in snap["terminals"]:
        if name in pins:
            contacts.append((name, net, layer, x, y))
        elif name.rsplit(".", 1)[0] in units:
            # M3 access is exactly under the PCell's M4 electrode landing.
            plates.append(name)
            contacts.append((name, net, 4, x, y))
    if len(plates) != 2 * len(units) or len(contacts) != len(plates) + len(pins):
        raise ValueError("Missing MOM contact")
    layout = db.Layout()
    layout.read(str(gds))
    if layout.dbu != 0.001:
        raise ValueError("Expected nm units")
    itf, values = sheet_parameters(
        profile, [f"Metal{i}" for i in tech.metals] + [f"Via{i}" for i in (1, 2, 3)]
    )
    grounds = defaultdict(float)
    coupling = []
    for line in Path(raw).read_text().splitlines():
        f = line.split()
        if not f or f[0].startswith("*"):
            continue
        if f[0].lower() == ".subckt":
            if f[1] != cell or set(f[2:]) != pins:
                raise ValueError("MOM port mismatch")
            header = line
        elif f[0][0].lower() == "c":
            if len(f) != 4 or not set(f[1:3]) <= pins:
                raise ValueError("Unexpected internal Magic capacitor")
            _, a, b, v = f
            if "VSS" in (a, b):
                grounds[b if a == "VSS" else a] += _number(v)
            else:
                coupling.append(line)
    if set(grounds) != set(by_signal):
        raise ValueError("Missing MOM capacitance")
    paths = []
    samples = []
    for density in (2, 5):
        branches, vertices = reduce_mesh(layout, tech, contacts, values, density)
        data = [
            "* GDS sheet/via R, Magic coupled C. Equal-unit ground C partition.",
            header,
        ]
        for i, ((a, b), value) in enumerate(branches.items()):
            data.append(f"Rmesh{i} {a} {b} {value:.12g}")
        data.extend(coupling)
        for signal, members in by_signal.items():
            for uid in members:
                data.append(f"Cunit{uid} {uid}.C1 {uid}.C2 {grounds[signal] / len(members):.12g}")
        path = Path(raw).with_name(f"{cell}.mesh{density}.spice")
        path.write_text("\n".join(data + [".ends", ""]))
        metrics = extracted_rc(path, plate_nodes=plates)
        if metrics["unresolved_ports"]:
            raise ValueError("Unresolved mesh terminal")
        samples.append(dict(vertices=vertices, port_r=metrics["max_port_to_terminal_ohm"]))
        paths.append(path)
    coarse, fine = (s["port_r"] for s in samples)
    delta = max(abs(coarse[n] / fine[n] - 1) for n in pins)
    if delta > 0.05:
        raise ValueError(f"Unconverged MOM mesh ({delta:.2%})")
    final = paths[-1]
    loads = {signal: metrics["port_capacitance_ff"][signal] for signal in by_signal}
    sweep = ac_sweep(final, cell, header.split()[2:], loads)
    return str(final), dict(
        samples=samples,
        mesh_delta=delta,
        plate_nodes=plates,
        ac=sweep,
        gds_sha256=digest(gds),
        itf_sha256=digest(itf),
        raw_sha256=digest(raw),
        sha256=digest(final),
        raw_path=str(raw),
        sheet_and_cut_ohm=values,
        scope="M1-M4 routing to M4 contacts, equal unit C, coupling at ports",
    )


def ac_sweep(deck, cell, pins, ground_ff):
    """Drive each signal against AC-grounded neighbors, preserving coupling."""
    from mg.device_characterization import simulate, curve

    wd = deck.parent / "mom_ac"
    wd.mkdir(exist_ok=True)
    files = {}
    signals = list(ground_ff)
    lines = ["* Extracted MOM port impedances", ".temp 27", deck.read_text()]
    outputs = []
    columns = ["frequency_hz"]
    for i, pin in enumerate(signals):
        nodes = [f"in{i}" if n == pin else "0" for n in pins]
        lines.extend([f"X{i} {' '.join(nodes)} {cell}", f"I{i} 0 in{i} AC 1"])
        outputs.extend([f"real(v(in{i}))", f"imag(v(in{i}))"])
        columns.extend([pin + "_real_ohm", pin + "_imag_ohm"])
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
        data.shape != (31, len(columns))
        or not np.allclose(data[:, 0], np.logspace(6, 9, 31))
        or np.any(data[:, 1::2] <= 0)
        or np.any(data[:, 2::2] >= 0)
    ):
        raise ValueError("Incomplete or nonpassive MOM AC response")
    curve(wd, files, ",".join(columns), data)
    effective = {
        net: float(-1e15 / (2 * np.pi * data[0, 0] * data[0, 2 * i + 2])) for i, net in enumerate(signals)
    }
    if any(abs(effective[n] / ground_ff[n] - 1) > 0.05 for n in signals):
        raise ValueError("Extracted AC load disagrees with coupled port capacitance")
    return dict(
        points=len(data),
        temperature_c=27,
        load_ff_at_1mhz=effective,
        hashes={k: digest(v) for k, v in files.items()},
    )

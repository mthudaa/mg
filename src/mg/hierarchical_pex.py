"""Independent terminal extraction and compositional RC for routed parents.

Project the saved parent masks into Magic with labelled access points at
the child boundaries. Winding current paths and child parasitics are left
inside the leaf models. Parent conductance uses verified wire centre lines.
"""

from collections import defaultdict
import math
import re
import subprocess

import klayout.db as db

from mg import config
from mg.assembly_em import names
from mg.checks import _spice_value
from mg.composition import digest
from mg.inductor import sheet_parameters


def terminal_groups(text):
    groups = {node: [node] for node in re.findall(r'^node "([^"]+)"', text, re.M)}
    for node, alias in re.findall(r'^equiv "([^"]+)" "([^"]+)"', text, re.M):
        if node not in groups:
            raise ValueError("Unknown parent terminal alias")
        groups[node].append(alias)
    if not groups or re.search(r"^(device|fet|subckt|use) ", text, re.M):
        raise ValueError("Unexpected device or empty parent metal projection")
    return sorted(sorted(group) for group in groups.values())


def projection(cell, fab, profile, folder, items):
    layout = db.Layout()
    layout.read(str(cell.path))
    top = layout.top_cell()
    top.clear_insts()
    labels = {net: net for net in cell.ports}
    expected = {n: [n] for n in cell.ports}
    by_pin = {
        (inst, pin.lower()): signal
        for inst, child, actual in items
        for pin, signal in zip(child.ports, actual)
        if pin.lower() in child.mapping
    }
    for index, (inst, pin, net, level, x, y) in enumerate(fab.landings):
        if net != by_pin.pop((inst, pin.lower()), None):
            raise ValueError(f"Child terminal mismatch at {inst}.{pin}")
        label = f"mgpin{index}"
        if label in labels:
            raise ValueError("Conflicting hierarchy terminal name")
        labels[label] = net
        expected.setdefault(net, []).append(label)
        pair = (fab.metals[level][0], fab.port_layer[1])
        top.shapes(layout.layer(*pair)).insert(db.Text(label, db.Trans(x, y)))
    if by_pin:
        raise ValueError("Missing child terminals in parent projection")
    top.write(str(folder / "parent.gds"))
    with profile.env():
        result = subprocess.run(
            [config.magic_bin(), "-dnull", "-noconsole", "-rcfile", str(config.pdk_config().magicrc)],
            cwd=folder,
            text=True,
            timeout=120,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            input=f"crashbackups stop\ndrc off\ngds read parent.gds\nload {cell.cell}\nextract all\next2spice lvs\next2spice cthresh 0\next2spice -o parent.spice\nquit -noprompt\n",
        )
    (folder / "magic.log").write_text(result.stdout)
    if result.returncode:
        raise ValueError(f"{cell.cell}: parent Magic extraction failed")
    actual = terminal_groups((folder / f"{cell.cell}.ext").read_text())
    expected = sorted(sorted(v) for v in expected.values())
    if actual != expected:
        raise ValueError(f"{cell.cell}: Magic terminal connectivity differs from schematic, see {folder}")
    return labels, actual


def network(fab, profile):
    """Split tracks at each via. A physical junction has one SPICE node."""
    metal, cut = names(profile)
    if any(level == 1 for _, _, _, level, _, _ in fab.landings):
        from mg.device_generator import layer_name, via_name

        metal[1] = layer_name(profile.name, 1)
        cut[2] = via_name(profile.name, 2)
    tech, res = sheet_parameters(profile, [*metal.values(), *cut.values()])
    points = defaultdict(set)
    nodes = {}
    branches = []

    def node(net, key):
        points[net, key[0]].add(key)
        return nodes.setdefault((net, key), f"mgwire{len(nodes)}")

    for net, (x, y) in fab.pin_boxes.items():
        nodes[net, (2, x, y)] = net
        node(net, (2, x, y))
    for _, _, net, level, x, y in fab.landings:
        node(net, (level, x, y))
    for net, upper, x, y in fab.transitions:
        branches.append((node(net, (upper - 1, x, y)), node(net, (upper, x, y)), res[cut[upper]]))
    for net, level, x, y, u, v, width in fab.segments:
        node(net, (level, x, y))
        node(net, (level, u, v))
    for net, level, x, y, u, v, width in fab.segments:
        lo, hi = sorted([(level, x, y), (level, u, v)])
        path = sorted(p for p in points[net, level] if lo <= p <= hi and (p[1] == x if x == u else p[2] == y))
        for a, b in zip(path, path[1:]):
            length = abs(a[1] - b[1]) + abs(a[2] - b[2])
            branches.append((node(net, a), node(net, b), length / width * res[metal[level]]))
    if not branches or any(not math.isfinite(r) or r <= 0 for _, _, r in branches):
        raise ValueError("Invalid parent resistor network")
    # Prove that the resistor graph reaches exactly the same terminals as
    # the independently extracted conductor groups.
    adjacency = defaultdict(set)
    for a, b, _ in branches:
        adjacency[a].add(b)
        adjacency[b].add(a)
    by_net = defaultdict(set)
    for (net, _), value in nodes.items():
        by_net[net].add(value)
    if len(set(nodes.values())) != len(nodes):
        raise ValueError("Generated RC node conflicts with an external port")
    for net, target in by_net.items():
        seen = set()
        stack = [next(iter(target))]
        while stack:
            key = stack.pop()
            if key not in seen:
                seen.add(key)
                stack.extend(adjacency[key] - seen)
        if seen != target:
            raise ValueError(f"Parent RC open or short on {net}")
    return nodes, branches, digest(tech)


def extract(cell, items, fab, profile):
    folder = cell.path.parent / "interconnect"
    folder.mkdir()
    checked = projection(cell, fab, profile, folder, items)
    return extract_projected(cell, items, fab, profile, checked)


def extract_projected(cell, items, fab, profile, checked):
    """RC is optional after the independent parent terminal comparison."""
    from mg.physical_hierarchy import save

    folder = cell.path.parent / "interconnect"
    labels, groups = checked
    nodes, branches, tech = network(fab, profile)
    taps = {(inst, pin.lower()): nodes[net, (level, x, y)] for inst, pin, net, level, x, y in fab.landings}
    lines = [f".subckt {cell.cell} {' '.join(cell.ports)}"]
    for inst, child, actual in items:
        args = [
            taps[inst, pin.lower()] if pin.lower() in child.mapping else net
            for pin, net in zip(child.ports, actual)
        ]
        lines.append(" ".join([inst, *args, child.cell]))
    for i, (a, b, r) in enumerate(branches):
        lines.append(f"Rwire{i} {a} {b} {r:.12g}")
    anchors = {
        net: nodes[net, (2, min(x for x, _, _ in drops), fab.tracks[net])]
        for net, drops in fab.columns.items()
        if net not in cell.ports and fab.topologies[net] != "direct_link"
    }
    for net, kind in fab.topologies.items():
        if kind == "direct_link":
            x, y, level = fab.columns[net][0]
            anchors[net] = nodes[net, (level, x, y)]
    anchors.update({n: n for n in cell.ports})
    reference = next((p for p in cell.ports if p.lower() in ("vss", "gnd")), "0")

    def endpoint(label):
        if label in labels:
            return anchors[labels[label]]
        if label.lower() in {"vsubs", "sub", "0", "w_0_0#"}:
            return reference
        raise ValueError(f"Unexpected node {label} in parent capacitance extraction")

    nc = 0
    zero_caps = 0
    for raw in (folder / "parent.spice").read_text().splitlines():
        tokens = raw.split(";")[0].split()
        if not tokens or not tokens[0].lower().startswith("c"):
            continue
        _, a, b, value = tokens
        a, b = endpoint(a), endpoint(b)
        if a == b:
            continue
        capacitance = _spice_value(value)
        if capacitance == 0:
            # Magic writes explicit zero-valued fringe terms at cthresh 0.
            zero_caps += 1
            continue
        if not math.isfinite(capacitance) or capacitance < 0:
            raise ValueError("Invalid parent capacitance")
        lines.append(f"Cwire{nc} {a} {b} {value}")
        nc += 1
    if not nc:
        raise ValueError("Missing parent capacitances")
    lines.append(f".ends {cell.cell}")
    cell.pex = "\n".join(lines) + "\n"
    (folder / "hier.pex.spice").write_text(cell.pex)
    info = dict(
        cell=cell.cell,
        match=True,
        groups=groups,
        resistors=len(branches),
        capacitors=nc,
        zero_capacitances_omitted=zero_caps,
        gds_sha256=digest(cell.path),
        sheet_source_sha256=tech,
        substrate_reference=reference,
        scope="Magic parent terminal aliases and coupled capacitances, centerline sheet and via R",
    )
    save(folder / "interconnect.json", info)
    return info

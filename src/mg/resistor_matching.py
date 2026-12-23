"""Map matching resistor instances to symmetric two-branch poly banks.

Each original P--N path becomes two parallel P--R--R--N paths with
private midpoints. Reusing the original PCell retains its end corrections.
Only the nominal linear resistance is invariant. Area and RC change.
"""

from collections import defaultdict
from pathlib import Path
import re


def _key(d, vss):
    if (
        d["kind"] != "res"
        or len(d["nodes"]) != 3
        or d["nodes"][2] != vss
        or d["nodes"][0] == d["nodes"][1]
        or not d["name"].upper().startswith("X")
    ):
        return None
    # A unit reference can be imported again (for instance by IP generation).
    # Never recursively unitize a branch already emitted by this generator.
    tag = re.fullmatch(r"XRM(\d+_\d+_[01])_[01]X*", d["name"], re.I)
    if tag and any(re.fullmatch("MBGRM" + tag[1] + "X*", net, re.I) for net in d["nodes"][:2]):
        return None
    from mg.netlist_check import _length_um

    model = d["model"].lower()
    params = dict(d["params"])
    for key in ("w", "l", "r_width", "r_length"):
        if key in params:
            value, _ = _length_um(params[key], model.startswith("sky130_"))
            if value is not None:
                # Ignore suffix notation and floating-point conversions far
                # below the database grid. Retain other model parameters.
                params[key] = round(value, 9)
    return model, tuple(sorted(params.items()))


def banks(devices, vss, policy, arrays, pending):
    """Keep explicit LAB4 strings and already paralleled banks unchanged."""
    mode = policy["resistor_matching"]
    if mode not in ("auto", "matched"):
        return arrays, pending
    by_name = {d["name"]: d for d in devices}
    claimed = {d["name"] for a in arrays for chain in a["segments"] for d, _, _ in chain}
    free = defaultdict(list)
    for names, _, _ in pending:
        claimed.update(names)
    for d in devices:
        key = _key(d, vss)
        if key and d["name"] not in claimed:
            free[key].append(d)
    candidates = []
    keep = []

    def add(members, side, strict):
        if not members or (len(members) == 1 and (mode != "matched" or strict)):
            return False
        keys = {_key(d, vss) for d in members}
        if None in keys or len(keys) != 1:
            return False
        counts = defaultdict(int)
        for d in members:
            counts[tuple(d["nodes"][:2])] += 1
        # The existing parallel generator can place these exact units.
        if mode == "auto" and (
            len(counts) == 1 or (max(counts.values()) > 1 and sum(c % 2 for c in counts.values()) <= 1)
        ):
            return False
        if len(members) > 32:
            if strict or mode == "matched":
                raise ValueError("Select at most 32 matched resistors per bank")
            return False
        candidates.append((members, side))
        return True

    for names, side, strict in pending:
        if not add([by_name[n] for n in names], side, strict):
            keep.append((names, side, strict))
    for members in free.values():
        add(members, None, False)
    if mode == "matched" and any(by_name[name]["kind"] == "res" for names, _, _ in keep for name in names):
        raise ValueError(
            "A matched bank requires at least two identical resistors per explicit matching group"
        )
    if mode == "matched" and not candidates and not arrays:
        raise ValueError("No compatible resistors for replacement. Check model, W/L and substrate")
    used = {n.upper() for d in devices for n in [d["name"], *d["nodes"]]}

    def unique(prefix):
        while prefix.upper() in used:
            prefix += "X"
        used.add(prefix.upper())
        return prefix

    for i, (members, side) in enumerate(candidates):
        segments = []
        for j, d in enumerate(members):
            p, n, b = d["nodes"]
            cells = []
            for branch in range(2):
                tag = f"{i}_{j}_{branch}"
                mid = unique("MBGRM" + tag)
                for k, (src, dst) in enumerate(((p, mid), (mid, n))):
                    name = unique(f"XRM{tag}_{k}")
                    cell = dict(d, name=name, nodes=(src, dst, b))
                    cells.append((cell, src, dst))
            segments.append(cells)
        arrays.append(
            dict(
                segments=segments,
                region=side,
                parents=members,
                taps=list(dict.fromkeys(n for d in members for n in d["nodes"][:2])),
            )
        )
    return arrays, keep


def validate_replacement(before, after, mapping):
    """Prove exact two-series by two-parallel reduction in the linear R model."""
    original = {d["name"]: d for d in before["devices"]}
    expanded = {d["name"]: d for d in after["devices"]}
    if (
        len(expanded) != len(after["devices"])
        or len(original) != len(before["devices"])
        or after["metrics"]["ports"] != before["metrics"]["ports"]
    ):
        raise ValueError("Duplicate instance or changed port list in resistor replacement")
    used = {n.upper() for d in original.values() for n in d["nodes"]}
    used.update(n.upper() for n in before["metrics"]["ports"])
    if mapping.keys() - original.keys():
        raise ValueError("Unknown parent resistor")
    for name, d in original.items():
        if name not in mapping:
            if expanded.pop(name, None) != d:
                raise ValueError("Changed unselected component " + name)
            continue
        m = mapping[name]
        if d["kind"] != "res" or len(m["units"]) != 4 or len(m["midpoints"]) != 2:
            raise ValueError("Invalid resistor branch count")
        p, n, b = d["nodes"]
        for j, mid in enumerate(m["midpoints"]):
            if mid.upper() in used:
                raise ValueError("Resistor midpoint is not private")
            used.add(mid.upper())
            for k, nodes in enumerate(([p, mid, b], [mid, n, b])):
                uid = m["units"][2 * j + k]
                if expanded.pop(uid, None) != dict(d, name=uid, nodes=nodes):
                    raise ValueError("Resistor unit does not preserve the parent " + name)
    if expanded:
        raise ValueError("Unaccounted devices in resistor replacement")


def write_reference(text, matches, folder, profile):
    """Derive the LVS schematic from original terminals, independent of routing."""
    from mg.netlist_check import validate_layout_netlist
    from mg.spice_parser import _logical_lines

    replacements = {}
    for m in matches:
        if m.get("role") != "matched_resistor":
            continue
        for parent, names, mids in zip(m["parents"], m["unit_groups"], m["midpoints"]):
            replacements[parent] = dict(units=names, midpoints=mids)
    if not replacements:
        return
    lines = []
    seen = set()
    for line in _logical_lines(text):
        name, *rest = line.split()
        if name not in replacements:
            lines.append(line)
            continue
        p, n, b, *params = rest
        row = replacements[name]
        row.update(nodes=[p, n, b], model=params[0])
        for j, mid in enumerate(row["midpoints"]):
            for k, (src, dst) in enumerate(((p, mid), (mid, n))):
                lines.append(" ".join([row["units"][2 * j + k], src, dst, b, *params]))
        seen.add(name)
    if seen != replacements.keys():
        raise ValueError("Incomplete resistor transformation")
    reference = "\n".join(lines) + "\n"
    validate_replacement(
        validate_layout_netlist(text, profile), validate_layout_netlist(reference, profile), replacements
    )
    folder = Path(folder)
    (folder / "original.spice").write_text(text)
    (folder / "resistor_units.spice").write_text(reference)
    return reference, replacements


def crossovers(a, ends, n, head):
    """Equal M2/M3 length and via count for both paths of each ABBA pair."""
    for c in range(1, 2 * n + 1):
        # Swap adjacent classes in each half. An odd trailing class uses
        # a direct vertical connection in both halves.
        mirrored = c > n
        k = 2 * n - c if mirrored else c - 1
        other = k ^ 1
        if other >= n:
            other = k
        col = 2 * n - other if mirrored else other + 1
        x, _, y, _, net = ends[0, c]
        xx, yy, _, mate, _ = ends[1, col]
        if mate != net:
            raise ValueError("Unmatched branch midpoint")
        if head == 1:
            for px, py in ((x, y), (xx, yy)):
                a.join(net, 1, px, py, horizontal=True)
        if x == xx:
            for py in (y, yy):
                a.join(net, 2, x, py, horizontal=True)
            a.wire(net, 3, x, y, yy)
            continue
        sign = 1 if x < xx else -1
        shift = 500 * sign
        mid = (y + yy) // 2 + sign * 520
        for px, py in ((x, y), (xx, yy)):
            a.wire(net, 2, px, py, px + shift)
            a.join(net, 2, px + shift, py, single=True)
            a.wire(net, 3, px + shift, py, mid)
            a.join(net, 2, px + shift, mid, single=True)
        a.wire(net, 2, x + shift, mid, xx + shift)


def fanout(a, ends, ring, head, n, vss, standalone, exposed=None):
    """Collect mirrored terminals on two outer M2 buses. M3 rises in free gaps."""
    top, bottom = defaultdict(list), defaultdict(list)
    for c in range(1, 2 * n + 1):
        x, yt, _, p, _ = ends[0, c]
        _, _, yb, _, q = ends[1, c]
        top[p].append((x, yt))
        bottom[q].append((x, yb))
    top[vss].append((ring.left, ring.top))
    # Internal taps close on their local bus. Only take a vertical exit
    # through the bank if another block or a port actually needs it.
    external_nets = standalone or (set(top) | set(bottom) if exposed is None else exposed)
    lifts = {}
    for i, (net, pts) in enumerate(bottom.items()):
        y = ring.bottom - 1050 - i * 1200
        x = pts[0][0] - 1500
        needs_lift = net in top or net in external_nets
        if needs_lift:
            lifts[net] = x, y
        else:
            x = pts[0][0]
        for px, py in pts:
            for level in range(head, 3):
                a.join(net, level, px, py, horizontal=True)
            a.wire(net, 3, px, py, y)
            a.join(net, 2, px, y, horizontal=True)
        a.wire(net, 2, x, y, pts[-1][0])
        if needs_lift:
            a.join(net, 2, x, y, single=True)
    edge = ring.top + 1200 * len(top) + 1150
    access = []
    for i, net in enumerate(dict.fromkeys([*top, *lifts])):
        y = ring.top + 1050 + i * 1200
        points = top.get(net, [])
        if net in lifts:
            x, start = lifts[net]
        else:
            x, start = points[0]
        external = net in external_nets
        a.wire(net, 3, x, start, edge if external else y)
        if points:
            xs = [x]
            if net in lifts:
                a.join(net, 2, x, y, single=True)
            for px, py in points:
                for level in range(1 if px == ring.left else head, 3):
                    a.join(net, level, px, py, horizontal=True)
                if px != x:
                    a.wire(net, 3, px, py, y)
                if len(points) > 1 or net in lifts:
                    a.join(net, 2, px, y, single=True)
                xs.append(px)
            if max(xs) != min(xs):
                a.wire(net, 2, min(xs), y, max(xs))
        if standalone and net in standalone:
            a.pin(net, x, edge, "INOUT", "GROUND" if net == vss else "SIGNAL")
        if external:
            access.append((net, x, edge, 3))
    return access, edge + 850

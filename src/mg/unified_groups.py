"""Signal-driven groups for Unified. All geometry is in integer nanometres."""

from collections import Counter, defaultdict
from dataclasses import dataclass

import klayout.db as db

from mg.ihp_cells import nm


@dataclass(frozen=True)
class DifferentialBank:
    outputs: tuple
    loads: tuple
    branches: tuple


def differential_bank(groups, ports, vdd, vss):
    """Find current-steering pairs feeding a shared diode-connected load pair.

    Consume the entire graph or defer to the general channel planner. Internal
    sources must have exactly two inputs and one grounded current sink.
    """
    loads = groups.get("pmos", [])
    if len(loads) != 2 or loads[0]["size"] != loads[1]["size"]:
        return
    if any(d["nodes"] != (d["nodes"][0], d["nodes"][0], vdd, vdd) for d in loads):
        return
    outputs = tuple(sorted(d["nodes"][0] for d in loads))
    if len(set(outputs)) != 2 or not set(outputs) <= ports - {vdd, vss}:
        return
    tails = {}
    sources = defaultdict(list)
    for d in groups.get("nmos", []):
        drain, gate, source, body = d["nodes"]
        if body != vss or gate not in ports - {vdd, vss, *outputs}:
            return
        if source == vss:
            if drain in ports or drain in tails or d["size"][2] not in (1, 2):
                return
            tails[drain] = d
        elif drain in outputs:
            sources[source].append(d)
        else:
            return
    if not sources or tails.keys() != sources.keys():
        return
    branches = []
    occupied = set()
    for net, devices in sources.items():
        pair = tuple(sorted(devices, key=lambda d: d["nodes"][0]))
        if tuple(d["nodes"][0] for d in pair) != outputs or pair[0]["size"] != pair[1]["size"]:
            return
        gates = {d["nodes"][1] for d in pair}
        if len(gates) != 2 or gates & occupied:
            return
        occupied.update(gates)
        branches.append((tails[net], pair))
    biases = {d["nodes"][1] for d in tails.values()}
    if len(biases) != len(tails) or biases & occupied:
        return
    if ports != {vdd, vss, *outputs, *occupied, *biases}:
        return
    # The vertical stack needs an even number of reflected rows per pair.
    for d in [*loads, *groups["nmos"]]:
        w, length, count = d["size"]
        if w < 1 or length > 1 or (d["nodes"][0] in outputs and count % 2):
            return
    branches.sort(key=lambda b: (b[1][0]["size"][2], b[1][0]["nodes"][1]))
    return DifferentialBank(outputs, tuple(sorted(loads, key=lambda d: d["nodes"][0])), tuple(branches))


def _pair_lengths(a, pair):
    p, n = pair
    lp, ln = (sum(a.length[v].values()) / 1000 for v in pair)
    return dict(
        p=p,
        n=n,
        length_p_um=lp,
        length_n_um=ln,
        mismatch_um=abs(lp - ln),
        vias_p=a.vias[p],
        vias_n=a.vias[n],
    )


def _body_loops(a, width, height, left, nb, nt, pb, pt, vdd, vss, tap, *, feed_half=230):
    """Connect both sides of each body ring to its corresponding power rail."""
    if not a.deep:
        a.ring(vss, db.Box(650, 650, width - 650, height - 650), perimeter=True)
        a.ring(vss, db.Box(left, nb, width - left, nt))
        a.ring(vdd, db.Box(left, pb, width - left, pt), True)
    for net, y, use in ((vdd, pt, "POWER"), (vss, nb if a.hybrid else 650, "GROUND")):
        rail_y = a.supply_y(y, net == vdd)
        a.pin(net, width // 2, rail_y, "INOUT", use, width // 2 - 650)
        for x in (tap, width - tap):
            if net == vss and not a.deep:
                a.wire(net, 1, x, 650, nb, feed_half)
            for level in (1, 2):
                a.join(net, level, x, y, horizontal=True)
            if a.hybrid:
                a.wire(net, 3, x, y, rail_y, 300)


def draw_bank(a, bank, vdd, vss, delta):
    """Center all groups on one axis. Cross alternate rows on M4."""
    stack = []
    for foot, pair in bank.branches:
        stack.append(("sink", (foot,) * foot["size"][2], 0))
        stack.extend(("input", pair, k) for k in range(pair[0]["size"][2]))
    split = len(stack)
    stack.extend(("load", bank.loads, k) for k in range(bank.loads[0]["size"][2]))
    pitch = max(a.t.pitch, max(nm(ds[0]["size"][1]) for _, ds, _ in stack) + 2 * a.t.gap + 650) + delta
    pitch += (-pitch) % 20
    edge = 3 * pitch // 2
    dx = (
        pitch // 2 + max(nm(ds[0]["size"][1]) for role, ds, _ in stack if role != "sink") // 2 + a.t.gap - 250
    )
    rail, gate = dx + 1100, dx + 2450
    half = max(2 * pitch + 1100, gate + 1250)
    cx = half + 2300
    ys = []
    top = 4850
    for i, (role, ds, _) in enumerate(stack):
        h = nm(ds[0]["size"][0]) // 2
        if i:
            top += 6100 if i == split else 3550 if role == "sink" else 3000
        if a.hybrid and i == len(stack) - 1:
            top += 1400
        ys.append(top + h)
        top += 2 * h
        if i == split - 1:
            nt = top + 2100
    nb, pb, pt = 2600, nt + 1900, top + 2100
    if a.hybrid:
        nb, pt = 3550, top + 1300
    height = pt + 2500
    _body_loops(a, 2 * cx, height, cx - half, nb, nt, pb, pt, vdd, vss, cx - edge, feed_half=240)

    if a.deep:
        half = (
            edge
            + max(nm(ds[0]["size"][1]) // 2 for role, ds, _ in stack if role != "sink")
            + a.t.gap
            + a.t.active_guard_nm
        )
    matches = []
    pairs = []
    for i, (role, group, k) in enumerate(stack):
        y = ys[i]
        if role == "sink":
            foot = group[0]
            tail, bias = foot["nodes"][:2]
            d, gy = a.row(group, cx, y, i, pitch, 0, nb, clearance=1000)
            # One or two fingers. The middle stripe of a doublet is its source.
            source = cx if len(group) == 2 else cx + d
            sy = y - 1040
            a.wire(vss, 1, source, y, sy)
            a.join(vss, 1, source, sy, single=True)
            if a.hybrid and not i:
                a.join(vss, 2, source, sy, single=True)
                a.wire(vss, 3, source, sy, a.supply_y(nb, False), 330)
            a.wire(vss, 2, cx - half, sy, cx + half)
            for sign in (-1, 1):
                a.join(vss, 1, cx + sign * half, sy, single=True)
            a.join(tail, 1, cx - d, y, single=True)
            end = cx + d if len(group) == 2 else cx
            if end != cx:
                a.join(tail, 1, end, y, single=True)
            a.wire(tail, 2, cx - d, y, end)
            a.join(tail, 2, cx, y, single=True)
            last = i + stack[i + 1][1][0]["size"][2]
            a.wire(tail, 3, cx, y, ys[last])
            for x in [cx] if len(group) == 1 else [cx - pitch // 2, cx + pitch // 2]:
                a.join(bias, 1, x, y + gy, single=True)
            # Bias access sits outside the input trunks.
            x = cx + gate
            a.wire(bias, 2, cx - (pitch // 2 if len(group) == 2 else 0), y + gy, x)
            a.join(bias, 2, x, y + gy, single=True)
            a.pin(bias, x, y + gy)
            continue

        load = role == "load"
        first, second = [d["nodes"][1] for d in group]
        seq = group[::-1] if k % 2 else group
        body = pt if load else nb
        last_load = a.hybrid and i == len(stack) - 1
        d, gy = a.row(seq, cx, y, i, pitch, k, body, lower=(first, second) if last_load else (second,))
        a.pad(
            a.t.implants[int(load)],
            cx,
            y,
            edge + d - pitch // 2 + 250 + a.t.enclosure,
            gy - 730 + a.t.enclosure,
        )
        for level in (1, 2):
            a.join(group[0]["nodes"][2], level, cx, y)
        for sign, inst in zip((-1, 1), seq):
            a.edge_dummy(inst, cx + sign * edge, y, i, sign, body, cx + sign * half, down=bool(last_load))
            out, g = inst["nodes"][:2]
            x = cx + sign * d
            tx = cx + (-rail if out == bank.outputs[0] else rail)
            a.join(out, 1, x, y)
            if k % 2:
                yy = y + sign * 720
                if last_load:
                    yy = y - (1440 if sign < 0 else 0)
                a.join(out, 2, x, y)
                a.wire(out, 3, x, y, yy)
                a.join(out, 3, x, yy)
                a.wire(out, 4, x, yy, tx)
                a.join(out, 3, tx, yy)
            else:
                a.wire(out, 2, x, y, tx)
                a.join(out, 2, tx, y)
            gx = cx + sign * pitch // 2
            yy = y + (gy if g == first else -gy)
            if last_load:
                # Separate the two crossing M2 tracks by 1 um. Split the
                # offset equally at the gate contacts so both branches
                # use the same M1 length, with no open-ended compensation.
                contact_y = y - gy
                yy = contact_y + (-500 if g == first else 500)
                a.wire(g, 1, gx, contact_y, yy)
            trunk = tx if load else cx + (-gate if g == first else gate)
            a.join(g, 1, gx, yy, horizontal=True)
            a.wire(g, 2, gx, yy, trunk)
            a.join(g, 2, trunk, yy)
        if k == 0:
            grid = []
        grid.append([inst["name"] for inst in seq])
        if k + 1 != group[0]["size"][2]:
            continue
        if not load:
            widths = a.t.isolated_bank_input_half if a.deep else (230, a.t.bank_input_half)
            for side, g, half_width in ((-1, first, widths[0]), (1, second, widths[1])):
                x = cx + side * gate
                # End each trunk at its outermost gate cuts and centre the
                # port between those cuts. Mirrored inputs escape oppositely.
                offset = -side * gy
                a.wire(g, 3, x, ys[i - k] + offset, y + offset, half_width)
                a.pin(g, x, (ys[i - k] + y) // 2 + offset)
            pairs.append(_pair_lengths(a, (first, second)))
        centers = []
        for inst in group:
            points = [a.devices[f"{inst['name']}[{n}]"]["center_nm"] for n in range(k + 1)]
            centers.append([sum(coords) / len(points) for coords in zip(*points)])
        if centers[0] != centers[1] or centers[0][0] != cx:
            raise ValueError("Global common centroid mismatch")
        matches.append(
            dict(
                devices=[inst["name"] for inst in group],
                grid=grid,
                pattern=sum(grid, []),
                centroids_nm=centers,
                common_centroid=True,
                pitch_nm=pitch,
            )
        )
    # A direct tap on axis reduces the series resistance to the body loop.
    for level in (1, 2):
        a.join(vdd, level, cx, pt, horizontal=True)
    if a.hybrid:
        a.wire(vdd, 1, cx, ys[split], pt)
    a.wire(vdd, 3, cx, ys[split], a.supply_y(pt, True), 360 if a.hybrid else 230)
    for side, net in zip((-1, 1), bank.outputs):
        x = cx + side * rail
        # Stop at the actual cross-over cut. A dangling extension of the
        # lower output would couple asymmetrically to the nearby supply.
        end = ys[-1] + gy
        if a.hybrid:
            end = ys[-1] - (1440 if side > 0 else 0)
        a.wire(net, 3, x, ys[1], end)
        a.pin(net, x, (nt + pb) // 2, "OUTPUT")
    pairs.append(_pair_lengths(a, bank.outputs))
    a.ordering.update(axis_nm=cx, structure="differential_bank")
    return (2 * cx, height), [s[0] for s in stack], matches, pairs


def _networks(devices, outputs, supply):
    """Separate pull networks at the supply and index each by its output."""
    by_net = defaultdict(list)
    for device in devices:
        d, g, s, b = device["nodes"]
        if d == s or b != supply or device["size"][2] != 1:
            return
        for n in {d, s} - {supply}:
            by_net[n].append(device)
    networks = {}
    seen = set()
    for out in sorted(outputs):
        gates = {}
        pending = [out]
        while pending:
            n = pending.pop()
            if n in seen:
                continue
            seen.add(n)
            for device in by_net[n]:
                d, g, s, _ = device["nodes"]
                if g in gates and gates[g] is not device:
                    return
                gates[g] = device
                pending.extend({d, s} - {supply})
        if not gates or not any(supply in dev["nodes"][::2] for dev in gates.values()):
            return
        networks[out] = gates
    if seen == by_net.keys():
        return networks


def _orient(device, center):
    d, g, s, b = device["nodes"]
    if s == center:
        return device
    return dict(device, nodes=(s, g, d, b), swapped=True)


def _share(left, right, outputs, supply):
    common = set(left["nodes"][::2]) & set(right["nodes"][::2])
    if not common or left["size"] != right["size"]:
        return
    # Prefer internal series nodes so that they need no channel track.
    center = min(common, key=lambda n: (n == supply, n in outputs, n))
    return _orient(left, center), _orient(right, center)


def _mirror(group):
    if len(group) == 2:
        return group[::-1]
    return (_orient(group[0], group[0]["nodes"][0]),)


def complementary_columns(groups, ports, vdd, vss):
    """Pair gates only within a complete complementary pull-up/pull-down network."""
    rows = [groups.get(k, []) for k in ("nmos", "pmos")]
    if not all(rows):
        return
    nets = [{n for d in row for n in d["nodes"][::2]} for row in rows]
    outputs = nets[0] & nets[1]
    gates = {d["nodes"][1] for row in rows for d in row}
    internal = (nets[0] ^ nets[1]) - {vdd, vss}
    if (
        not outputs
        or vdd in nets[0]
        or vss in nets[1]
        or gates & {vdd, vss}
        or gates - ports - outputs
        or ports - gates - outputs - {vdd, vss}
        or (gates | ports) & internal
    ):
        return
    networks = [_networks(row, outputs, rail) for row, rail in zip(rows, (vss, vdd))]
    if not all(networks):
        return
    tiles = []
    for i, out in enumerate(sorted(outputs)):
        n, p = [network[out] for network in networks]
        if n.keys() != p.keys():
            return
        remaining = set(n)
        branch = []
        for gate in sorted(n):
            if gate not in remaining:
                continue
            remaining.remove(gate)
            for other in sorted(remaining):
                ng = _share(n[gate], n[other], outputs, vss)
                pg = _share(p[gate], p[other], outputs, vdd)
                if ng and pg:
                    remaining.remove(other)
                    branch.append((ng, pg))
                    break
            else:
                branch.append(((n[gate],), (p[gate],)))
        branch.sort(key=lambda t: -len(t[0]))
        if i % 2:
            branch = [(_mirror(ng), _mirror(pg)) for ng, pg in reversed(branch)]
        tiles.extend(branch)
    return tiles, outputs


def _channel(columns, ports, vdd, vss, width):
    """Order tracks so two different nets can safely use opposite ends of M3."""
    drops = defaultdict(dict)
    for x, pitch, clearance, tile in columns:
        for row, group in enumerate(tile):
            dx = pitch // 2 if len(group) == 2 else 0
            for side, dev in zip((-1, 1), group):
                d, g, s, _ = dev["nodes"]
                for xx, net in (
                    (x + side * (dx + clearance), d),
                    (x + side * dx, g),
                    (x if dx else x + clearance, s),
                ):
                    drops[xx][row] = net
    locations = defaultdict(list)
    for x, column in drops.items():
        for net in column.values():
            locations[net].append(x)
    deps = {
        net: set() for net, n in locations.items() if net not in (vdd, vss) and (len(n) > 1 or net in ports)
    }
    for column in drops.values():
        lo, hi = column.get(0), column.get(1)
        if lo in deps and hi in deps and lo != hi:
            deps[hi].add(lo)
    # Reserve the entire horizontal span, including pin access, before
    # assigning disjoint signal runs to a common M2 track.
    tracks = {}
    occupied = defaultdict(list)
    minimum = defaultdict(int)
    while deps:
        ready = sorted(net for net, needs in deps.items() if not needs)
        if not ready:
            return
        for net in ready:
            left, right = min(locations[net]), max(locations[net])
            if net in ports:
                if left + right < width:
                    left = 1700
                else:
                    right = width - 1700
            index = minimum[net]
            while any(left < b + 1100 and a < right + 1100 for a, b in occupied[index]):
                index += 1
            occupied[index].append((left, right))
            tracks[net] = index
            del deps[net]
            for other, needs in deps.items():
                if net in needs:
                    minimum[other] = max(minimum[other], index + 1)
                    needs.remove(net)
    return tracks


def draw_columns(a, plan, ports, vdd, vss, delta):
    """Align opposite gates on the same track and mirror adjacent networks."""
    tiles, outputs = plan
    columns = []
    cursor = 5000
    h = [0, 0]
    for tile in tiles:
        for row, group in enumerate(tile):
            h[row] = max(h[row], nm(group[0]["size"][0]) // 2)
        length = max(nm(group[0]["size"][1]) for group in tile)
        pitch = max(2200, a.t.pitch, length + 2 * a.t.gap + 650) + delta
        pitch += (-pitch) % 20
        clearance = max(1100, length // 2 + a.t.gap - 250)
        radius = clearance + (pitch // 2 if len(tile[0]) == 2 else 0)
        columns.append((cursor + radius, pitch, clearance, tile))
        cursor += 2 * radius + 2000
    width = cursor + 3000
    tracks = _channel(columns, ports, vdd, vss, width)
    if not tracks:
        return
    nb, nt = 2500, 6500 + 2 * h[0]
    channel = {net: nt + 1300 + 1100 * i for net, i in tracks.items()}
    pb = max(channel.values()) + 1300
    pt = pb + 4000 + 2 * h[1]
    height = pt + 2500
    if a.hybrid:
        nb += 700
        pt -= 700
    tap = 3700 if a.hybrid else 4000
    if a.deep:
        # Centre each via stack between the local ring edge and first
        # diffusion column, clear of the M3 drain drop.
        tap = 3900
    _body_loops(a, width, height, 3000, nb, nt, pb, pt, vdd, vss, tap)
    gate_sites = set()
    compact_sites = set()
    drops = defaultdict(lambda: defaultdict(list))
    for x, pitch, clearance, tile in columns:
        for row, group in enumerate(tile):
            y = (pb + pt) // 2 if row else (nb + nt) // 2
            if a.hybrid:
                y += 350 if row else -350
            body = pt if row else nb
            start = len(a.terminals)
            lower = [d["nodes"][1] for d in group] if row else []
            a.row(group, x, y, row, pitch, 0, body, lower=lower, clearance=clearance)
            for d in group:
                if d.get("swapped"):
                    a.devices[d["name"] + "[0]"]["source_drain_swapped"] = True
            for terminal, net, _, xx, yy in a.terminals[start:]:
                if terminal.endswith(".G"):
                    gate_sites.add((xx, yy))
                elif terminal.endswith((".D", ".S")) and net not in (vdd, vss) and a.hybrid and h[row] < 500:
                    # Keep the signal stack inside the outer diffusion edge.
                    # A vertical cut pair would project into the supply channel.
                    yy += (-1 if row else 1) * max(0, 230 - h[row])
                    compact_sites.add((xx, yy))
                if not terminal.endswith(".B"):
                    drops[net][xx].append(yy)
    for net, by_x in drops.items():
        # A shared internal diffusion can be complete without a wire.
        a.length.setdefault(net, Counter())
        for x, ys in by_x.items():
            if net in (vss, vdd):
                rail = pt if net == vdd else nb
                a.wire(net, 1, x, ys[0], rail, 200)
                if a.hybrid:
                    # Bring each supply stripe up to the rail at its own x.
                    for level in (1, 2):
                        a.join(net, level, x, rail)
                    a.wire(net, 3, x, rail, a.supply_y(rail, net == vdd), 300)
            elif net in channel:
                ty = channel[net]
                for yy in sorted(set(ys)):
                    for level in (1, 2):
                        a.join(
                            net,
                            level,
                            x,
                            yy,
                            single=(x, yy) in compact_sites,
                            horizontal=a.deep and (x, yy) in gate_sites,
                        )
                a.wire(net, 3, x, min(ty, *ys), max(ty, *ys))
                a.join(net, 2, x, ty, single=True)
        if net in channel:
            ty = channel[net]
            left, right = min(by_x), max(by_x)
            if net in ports:
                px = 1700 if left + right < width else width - 1700
                a.pin(net, px, ty, "OUTPUT" if net in outputs else "INPUT")
                a.join(net, 2, px, ty, single=True)
                left, right = min(left, px), max(right, px)
            if left != right:
                a.wire(net, 2, left, ty, right)
    if a.hybrid:
        # The central channel is common to both polarities. Retain each
        # row's own nets so that a replacement stays on its allowed side.
        a.column_slots = []
        for row, polarity in enumerate(("nmos", "pmos")):
            units = [d for d in a.devices.values() if d["row"] == row]
            terminals = {n for d in units for n in d["terminals"].values()}
            a.column_slots.append(
                dict(
                    row=row,
                    region="center",
                    polarity=polarity,
                    slot_side="below" if row else "above",
                    unit_y_nm=[min(nm(d["y"]) for d in units), max(nm(d["y"] + d["h"]) for d in units)],
                    tracks_nm={n: y for n, y in channel.items() if n in terminals},
                )
            )
    a.ordering.update(structure="complementary_columns", axis_nm=width // 2)
    return (width, height), ["nmos", "pmos"], [], []

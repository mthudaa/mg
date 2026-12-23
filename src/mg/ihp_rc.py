"""Magic full-RC diagnostics for the flat X-device flow."""

from collections import defaultdict
from pathlib import Path
import math
import re


def _number(value):
    scale = {
        "a": 1e-18,
        "f": 1e-15,
        "p": 1e-12,
        "n": 1e-9,
        "u": 1e-6,
        "m": 1e-3,
        "k": 1e3,
        "meg": 1e6,
        "g": 1e9,
    }
    match = re.fullmatch(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)([a-z]*)", value.lower())
    if not match or match[2] not in ("", *scale):
        raise ValueError("Unsupported IHP RC element value")
    x = float(match[1]) * scale.get(match[2], 1)
    if not math.isfinite(x) or x < 0:
        raise ValueError("Invalid IHP RC element value")
    return x


def _distributed_load(port, graph, index, factor, taps):
    """Drive 1 mA split equally among conducting D/S terminals.

    Conductances are in siemens. Solving with mA gives mV directly. These
    branch currents describe the extracted network, not foundry EM limits.
    """
    import numpy as np

    currents = np.zeros(len(index))
    for tap in taps:
        if tap != port:
            currents[index[tap]] += 1 / len(taps)
    drops = dict(zip(index, factor.solve(currents)))
    drops[port] = 0.0
    peak = max(abs(drops[n] - drops[other]) * g for n in index for other, g in graph[n])
    return dict(
        diffusion_terminals=len(taps),
        max_drop_mv_per_ma=round(float(max(drops.values())), 8),
        peak_branch_ma_per_ma=round(float(peak), 8),
    )


def _worst(port, graph, terminals, seen, *, resistances=None, mos=(), loads=None):
    """Ground the port. One amp at a terminal gives its Thevenin R in volts."""
    import numpy as np
    from scipy.sparse import csc_matrix
    from scipy.sparse.linalg import splu

    todo = [port]
    seen.add(port)
    while todo:
        for other, _ in graph[todo.pop()]:
            if other not in seen:
                todo.append(other)
                seen.add(other)
    taps = sorted((seen & terminals) - {port})
    if not taps:
        return None
    index = {node: i for i, node in enumerate(sorted(seen - {port}))}
    entries = []
    for node, i in index.items():
        for other, g in graph[node]:
            entries.append((i, i, g))
            if other != port:
                entries.append((i, index[other], -g))
    rows, cols, vals = zip(*entries)
    size = len(index)
    factor = splu(csc_matrix((vals, (rows, cols)), shape=(size, size)))
    if loads is not None:
        # Exclude shorted dummies and gates. Repeated shared sites carry
        # one share for each attached finger. Preserve a direct port tap.
        sites = [
            node
            for device in mos
            if not seen.issuperset(device)
            for node in (device[0], device[2])
            if node in seen
        ]
        if sites and any(n != port for n in sites):
            loads[port] = _distributed_load(port, graph, index, factor, sites)
    current = np.zeros(size)
    maximum = 0.0
    for node in taps:
        k = index[node]
        current[k] = 1.0
        resistance = float(factor.solve(current)[k])
        maximum = max(maximum, resistance)
        if resistances is not None:
            resistances[node] = resistance
        current[k] = 0.0
    return maximum


def extracted_rc(path, pairs=(), *, plate_nodes=()):
    """Sum discrete C once per element, including coupling. Ignore intrinsic
    model capacitance. Only report ports with resolved resistive device paths.
    """
    total = 0.0
    caps = []
    ports = []
    terminals = set(plate_nodes)
    mos = []
    graph = defaultdict(list)
    for line in Path(path).read_text().splitlines():
        fields = line.split()
        if not fields:
            continue
        tag = fields[0].lower()
        if tag == ".subckt":
            ports = fields[2:]
        elif tag.startswith("x"):
            # Model is the last positional argument of the IHP X instance.
            last = next((i for i, token in enumerate(fields) if "=" in token), len(fields))
            terminals.update(fields[1 : last - 1])
            # Four-terminal X MOSFETs in the adapter decks use D G S B.
            if last == 6 and re.search(r"(?:^|_)[np](?:fet|mos)(?:_|$)", fields[5], re.I):
                mos.append(fields[1:5])
        elif tag.startswith("c") and len(fields) == 4:
            cap = _number(fields[3])
            total += cap
            caps.append((fields[1], fields[2], cap))
        elif tag.startswith("r") and len(fields) == 4:
            a, b = fields[1:3]
            r = _number(fields[3])
            if not r:
                raise ValueError("Zero-ohm resistor requires node contraction")
            graph[a].append((b, 1 / r))
            graph[b].append((a, 1 / r))
    values, loads, diffusion, distributed = {}, {}, {}, {}
    for port in ports:
        seen = set()
        resistances = {port: 0.0}
        worst = _worst(port, graph, terminals, seen, resistances=resistances, mos=mos, loads=distributed)
        # Report the conducting path separately from substrate, gate and
        # passive terminals. Fully shorted dummy devices carry no load.
        paths = [
            resistances[node]
            for device in mos
            if not seen.issuperset(device)
            for node in (device[0], device[2])
            if node in resistances
        ]
        if paths:
            diffusion[port] = round(max(paths), 6)
        if worst is not None:
            values[port] = round(worst, 6)
        # Lump each external coupling once onto each incident port. Exclude
        # capacitors internal to a single resistively connected component.
        loads[port] = round(sum(c for a, b, c in caps if (a in seen) != (b in seen)) * 1e15, 6)
    balance = []
    for pair in pairs:
        p, n = pair["p"], pair["n"]
        if p in values and n in values and min(loads[p], loads[n]) > 0:
            balance.append(
                dict(
                    nets=[p, n],
                    r_relative=2 * abs(values[p] - values[n]) / (values[p] + values[n]),
                    c_relative=2 * abs(loads[p] - loads[n]) / (loads[p] + loads[n]),
                )
            )
    return dict(
        pair_balance=balance,
        equal_current_screen=distributed,
        discrete_capacitance_ff=round(total * 1e15, 6),
        max_port_to_diffusion_ohm=diffusion,
        max_port_to_terminal_ohm=values,
        port_capacitance_ff=loads,
        unresolved_ports=sorted(set(ports) - values.keys()),
    )

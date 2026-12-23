"""Associate unlabelled extracted MOS branches with schematic nets after LVS."""

from collections import Counter, defaultdict
from pathlib import Path
import re

from mg.ihp_rc import _number, _worst


def _read(path):
    graph, capacitors, devices = defaultdict(list), [], []
    ports = []
    for line in re.sub(r"\n\s*\+", " ", Path(path).read_text()).splitlines():
        fields = line.split()
        if not fields:
            continue
        name = fields[0].lower()
        if name == ".subckt":
            ports = fields[2:]
        elif name.startswith(("x", "m")) and len(fields) >= 6 and re.search(
            r"(?:^|_)[np](?:fet|mos)(?:_|$)", fields[5], re.I
        ):
            devices.append((fields[5].lower(), fields[1:5]))
        elif name.startswith("r") and len(fields) == 4:
            a, b = fields[1:3]
            resistance = _number(fields[3])
            if resistance <= 0:
                raise ValueError("Internal RC requires positive wire resistance")
            graph[a].append((b, 1 / resistance))
            graph[b].append((a, 1 / resistance))
        elif name.startswith("c") and len(fields) == 4:
            capacitors.append((fields[1], fields[2], _number(fields[3])))
    return ports, graph, devices, capacitors


def _topology(ports, devices, graph):
    """Contract wires for identification only. Retain every terminal for measurement."""
    roots, taps = {}, defaultdict(set)

    def find(pin):
        if pin not in roots:
            stack = [pin]
            roots[pin] = pin
            while stack:
                for other, _ in graph.get(stack.pop(), ()):
                    if other not in roots:
                        roots[other] = pin
                        stack.append(other)
        return roots[pin]

    labels = {find(p): p.casefold() for p in ports}
    if len(labels) != len(ports):
        raise ValueError("Multiple schematic ports on one extracted conductor")
    edges = set()
    for model, pins in devices:
        d, g, s, b = map(find, pins)
        if d == g == s == b:
            continue
        for pin in pins:
            taps[find(pin)].add(pin)
        edges.add((model, g, b, *sorted((d, s))))
    return {net: labels.get(net, "") for net in taps}, edges, taps


def _signatures(colors, edges):
    neighbors = defaultdict(list)
    for model, gate, bulk, a, b in edges:
        d, s = sorted((colors[a], colors[b]))
        neighbors[gate].append(("g", model, colors[bulk], d, s))
        neighbors[bulk].append(("b", model, colors[gate], d, s))
        for side, other in ((a, b), (b, a)):
            neighbors[side].append(("sd", model, colors[gate], colors[bulk], colors[other]))
    return {n: (value, tuple(sorted(neighbors[n]))) for n, value in colors.items()}


def _identify(source, layout):
    """Return only singleton matches after joint refinement. Never guess from order."""
    left, right = source[0], layout[0]
    for _ in range(len(left) + 1):
        palette = {}
        previous = len(set(left.values()))
        left, right = [
            {n: palette.setdefault(sig, len(palette)) for n, sig in _signatures(colors, edges).items()}
            for colors, edges in ((left, source[1]), (right, layout[1]))
        ]
        counts = Counter(left.values())
        if counts != Counter(right.values()):
            return {}
        if len(palette) == previous:
            break
    reverse = {color: n for n, color in right.items() if counts[color] == 1}
    return {n.casefold(): reverse[c] for n, c in left.items() if c in reverse}


def internal_balance(schematic, extracted, pairs):
    """Measure terminal resistance diameter and incident C, independently of port RC."""
    ports, _, models, _ = _read(schematic)
    external = {p.casefold() for p in ports}
    wanted = [(row["p"], row["n"]) for row in pairs
              if not {row["p"].casefold(), row["n"].casefold()} & external]
    if not wanted:
        return []
    pins, graph, devices, capacitors = _read(extracted)
    layout = _topology(pins, devices, graph)
    names = _identify(_topology(ports, models, {}), layout)
    results = []
    for pair in wanted:
        row = dict(nets=list(pair), branches=[], status="NOT AVAILABLE")
        results.append(row)
        for name in pair:
            taps = layout[2].get(names.get(name.casefold()), set())
            if len(taps) < 2:
                break
            seen = set()
            diameter = max(_worst(pin, graph, taps, seen) or 0 for pin in sorted(taps))
            cap = sum(c for a, b, c in capacitors if (a in seen) != (b in seen))
            if not (diameter > 0 and cap > 0):
                break
            row["branches"].append(dict(name=name, terminals=sorted(taps), r_ohm=diameter, c_ff=cap * 1e15))
        if len(row["branches"]) == 2:
            a, b = row["branches"]
            for key, metric in (("r_ohm", "r_relative"), ("c_ff", "c_relative")):
                row[metric] = 2 * abs(a[key] - b[key]) / (a[key] + b[key])
            row["status"] = "PASS" if max(row["r_relative"], row["c_relative"]) < 0.02 else "FAIL"
    return results

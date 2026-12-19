"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Check that the two halves of a circuit were wired alike.

A symmetric placement is half of a symmetric layout. If the wire to ``outp``
runs beside the clock and the wire to ``outn`` does not, the two outputs carry
different capacitance and different clock kickback, and a clocked comparator
turns that straight into input offset. Nothing in DRC or LVS sees it.

This reads the parasitic capacitors of an extracted netlist and compares the
two nets of every mirror pair the symmetry plan knows by name: the total on
each, and how differently a third net (a clock, a supply) couples to the two.
It measures what was extracted. It does not say what offset results — that
is :mod:`mg.matching.offset`.

Only nets that keep their name through extraction can be compared, which in
practice means the ports. Internal mirror nets come back as ``a_1234_5678#``
and are listed as not compared rather than guessed at.
"""

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

_SI = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
}
_NUM = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[tgkmunpfa])?", re.I)


def _value(text: str) -> Optional[float]:
    m = _NUM.match(text.strip())
    if not m:
        return None
    return float(m.group(1)) * _SI.get((m.group(2) or "").lower(), 1.0)


def parse_capacitors(netlist: str) -> List[Tuple[str, str, float]]:
    """``(net_a, net_b, farads)`` for every capacitor line of a netlist."""
    out = []
    for line in netlist.splitlines():
        tok = line.split()
        if len(tok) >= 4 and tok[0][:1].upper() == "C":
            v = _value(tok[3])
            if v is not None:
                out.append((tok[1], tok[2], v))
    return out


def _wire_roots(netlist: str) -> Dict[str, str]:
    """Collapse Magic distributed wire nodes only along proven wire paths.

    Do not merge device resistors, unrelated roots, or an unconnected node
    that merely looks like a wire suffix. This projection is for comparing
    charge on a net. Simulation still uses the original distributed deck.
    """
    graph = {}
    suffix = re.compile(r"\.[nt]\d+$")
    for line in netlist.splitlines():
        fields = line.lower().split()
        if len(fields) != 4 or not re.fullmatch(r"r\d+", fields[0]):
            continue
        a, b = fields[1:3]
        value = _value(fields[3])
        if value is None or not 0 <= value < float("inf"):
            continue
        if suffix.sub("", a) == suffix.sub("", b):
            graph.setdefault(a, []).append(b)
            graph.setdefault(b, []).append(a)
    roots = {}
    for root in graph:
        if suffix.search(root):
            continue
        todo = [root]
        while todo:
            node = todo.pop()
            if node not in roots:
                roots[node] = root
                todo.extend(graph[node])
    return roots


def capacitance_balance(
    netlist: str, net_image: Mapping[str, str], supplies=(), top: int = 3
) -> Dict[str, Any]:
    """Compare extracted capacitance across every mirror net pair.

    Args:
        netlist: an extracted SPICE netlist with parasitic capacitors.
        net_image: net -> its mirror image (``SymmetryPlan.net_image``); a
            net on the axis maps to itself.
        supplies: power and ground nets. Capacitance to a supply is part of
            a net's total but a supply is not an aggressor — it does not
            move — so it is left out of the unequal-coupling list.
        top: how many of the most unequal third-net couplings to list.

    Returns:
        ``pairs``: one entry per mirror pair found by name, with the total
        capacitance on each net, the difference, the difference relative to
        their mean, and the third nets that couple most unequally to the
        two; ``not_compared``: mirror pairs whose names did not survive
        extraction; ``worst_relative``: the largest relative difference.
    """
    wires = _wire_roots(netlist)
    caps = [
        (wires.get(a.lower(), a), wires.get(b.lower(), b), value) for a, b, value in parse_capacitors(netlist)
    ]
    caps = [(a, b, value) for a, b, value in caps if a.lower() != b.lower()]
    names = {}
    for a, b, _v in caps:
        names.setdefault(a.lower(), a)
        names.setdefault(b.lower(), b)
    total: Dict[str, float] = {}
    coupling: Dict[Tuple[str, str], float] = {}
    for a, b, v in caps:
        a, b = a.lower(), b.lower()
        total[a] = total.get(a, 0.0) + v
        total[b] = total.get(b, 0.0) + v
        key = (a, b) if a <= b else (b, a)
        coupling[key] = coupling.get(key, 0.0) + v

    def c(x: str, y: str) -> float:
        return coupling.get((x, y) if x <= y else (y, x), 0.0)

    image = {k.lower(): v.lower() for k, v in net_image.items()}
    quiet = {s.lower() for s in supplies} | {"0", "gnd"}
    pairs, missing, seen = [], [], set()
    for n, n2 in sorted(image.items()):
        if n == n2 or (n2, n) in seen:
            continue
        seen.add((n, n2))
        if n not in total or n2 not in total:
            missing.append([net_image_name(net_image, n), net_image_name(net_image, n2)])
            continue
        tn, tn2 = total[n], total[n2]
        mean = (tn + tn2) / 2.0
        aggressors = []
        for x in sorted(total):
            if x in (n, n2) or x in quiet:
                continue
            x2 = image.get(x, x)  # the aggressor's own mirror image
            d = c(n, x) - c(n2, x2)
            if abs(d) > 0:
                aggressors.append(
                    {"net": names.get(x, x), "to_first_f": c(n, x), "to_second_f": c(n2, x2), "delta_f": d}
                )
        aggressors.sort(key=lambda a: -abs(a["delta_f"]))
        pairs.append(
            {
                "nets": [names.get(n, n), names.get(n2, n2)],
                "mutual_f": c(n, n2),
                # Equal and opposite unit swings double the mutual contribution.
                "opposite_switching_f": [tn + c(n, n2), tn2 + c(n, n2)],
                "total_f": [tn, tn2],
                "delta_f": tn - tn2,
                "relative": (tn - tn2) / mean if mean else 0.0,
                "unequal_coupling": aggressors[:top],
            }
        )
    return {
        "pairs": pairs,
        "not_compared": missing,
        "worst_relative": max((abs(p["relative"]) for p in pairs), default=None),
        "worst_coupling_delta_f": max(
            (abs(a["delta_f"]) for p in pairs for a in p["unequal_coupling"]), default=None
        ),
    }


def net_image_name(net_image: Mapping[str, str], lowered: str) -> str:
    """The net name as the plan spells it, for a lower-cased name."""
    for k in net_image:
        if k.lower() == lowered:
            return k
    return lowered

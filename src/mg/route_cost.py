"""Geometry estimates used to compare legal alternatives before full extraction."""

from dataclasses import dataclass

import klayout.db as db


@dataclass(frozen=True)
class WireModel:
    """Nominal physical M2, M3 and V2 from the PDK's Magic extract deck.

    Each metal has milliohm/square, aF/µm² and aF/µm. The via term is
    milliohm/cut. The estimate excludes device, coupling and end effects.
    """

    m2: tuple[float, float, float]
    m3: tuple[float, float, float]
    via: float

    def estimate(self, path, neighbors):
        resistance = self.via * len(path.cuts)
        capacitance = 0.0
        exposed = 0
        bounds = db.Box()
        for level, x, y, u, v in path.wires:
            sheet, area, fringe = self.m2 if level == 2 else self.m3
            length = abs(x - u) + abs(y - v)
            resistance += sheet * length / 460
            capacitance += (area * 0.46 + 2 * fringe) * length / 1000
            box = db.Box(x, y, u, v).enlarged(230)
            bounds += box
            # A separate congestion proxy. Do not claim a coupling value
            # without extracting the neighboring nets in the routed layout.
            exposed += (db.Region(box) & neighbors[level]).area()
        for x, y in path.cuts:
            bounds += db.Box(x - 230, y - 230, x + 230, y + 230)
        return Estimate(resistance / 1000, capacitance / 1000, bounds.area() / 1e6, exposed / 1e6)


@dataclass(frozen=True)
class Estimate:
    r_ohm: float
    c_ff: float
    bbox_um2: float
    nearby_um2: float

    def cost(self, ref):
        """Dimensionless relative cost. Compare each alternative to its own routed net."""
        return (
            0.35 * self.r_ohm / max(ref.r_ohm, 0.001)
            + 0.35 * self.c_ff / max(ref.c_ff, 0.001)
            + 0.20 * self.bbox_um2 / max(ref.bbox_um2, 0.01)
            + 0.10 * self.nearby_um2 / max(ref.nearby_um2, 1.0)
        )

    def report(self):
        return {k: round(value, 6) for k, value in vars(self).items()}


def assign_channels(spans, columns, clearance=3000):
    """Compare legal parent buses with identical vias and horizontal lengths.

    A lane nearer the blocks shortens every attached vertical drop by
    one pitch. The final permutation uses fanout to minimize this cost
    without altering any interval, cell position, pad or RF access.
    """

    def pack(order):
        lanes = []
        for net in order:
            a, b = spans[net]
            for lane in lanes:
                if all(b + clearance <= spans[n][0] or spans[n][1] + clearance <= a for n in lane):
                    lane.append(net)
                    break
            else:
                lanes.append([net])
        return lanes

    def evaluate(lanes):
        assignment = {n: i for i, lane in enumerate(lanes) for n in lane}
        return len(lanes), sum(i * len(columns[n]) for n, i in assignment.items()), assignment

    def demand(lane):
        return sum(len(columns[n]) for n in lane)

    def width(n):
        return spans[n][1] - spans[n][0]

    original = pack(sorted(spans, key=lambda n: (len(columns[n]) > 2, width(n))))
    best = evaluate(original)
    for lanes in (
        original,
        pack(sorted(spans, key=spans.get)),
        pack(sorted(spans, key=lambda n: (-len(columns[n]), width(n)))),
    ):
        trial = evaluate(sorted(lanes, key=demand, reverse=True))
        # Do not save a lane at the cost of more total vertical wire.
        if trial[0] <= best[0] and trial[1] <= best[1] and trial[:2] < best[:2]:
            best = trial
    return best[0], best[2]

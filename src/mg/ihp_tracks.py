"""IHP row routing in integer nanometres. Keep power access on full-width M3."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Span:
    net: str
    left: int
    right: int
    power: bool
    pin_left: int | None
    drops: int


def _pack(spans, key):
    """First-fit interval colouring with a via and pin clearance allowance."""
    lanes = []
    for span in sorted(spans, key=key):
        for lane in lanes:
            if all(span.right + 650 <= other.left or other.right + 650 <= span.left for other in lane):
                lane.append(span)
                break
        else:
            lanes.append([span])
    # The heaviest lanes gain the most by sitting close to the devices.
    return sorted(lanes, key=lambda lane: -sum(s.drops for s in lane))


def _cost(lanes):
    # Extra M2 length in units of track pitch. Each populated lane also
    # displaces both power rails by one pitch.
    return sum(i * sum(s.drops for s in lane) for i, lane in enumerate(lanes))


def plan_tracks(escapes, trunks, exposed, supplies, width, compact):
    """Return ordered lanes, each with non-overlapping horizontal spans."""
    signals, power = [], []
    for net in sorted(escapes):
        xs = sorted(x for x, _ in escapes[net])
        if net in trunks:
            xs.append(trunks[net])
        rail = net.upper() in supplies
        left, right = min(xs) - 150, max(xs) + 250
        pin = None
        if net in exposed:
            if rail:
                left, right = min(300, left), width - 300
                pin = left
            elif compact:
                # Keep the 2.1 um LEF access window, sliding it onto the
                # existing route instead of running every port to the edge.
                pin = max(300, min(width - 2400, (min(xs) + max(xs)) // 10 * 5 - 1050))
                left, right = min(left, pin), max(right, pin + 2100)
            else:
                pin, right = width - 2400, width - 300
        span = Span(net, left, right, rail, pin, len(escapes[net]))
        (power if rail else signals).append(span)
    rails = [[p] for p in power]
    if not compact:
        return [[s] for s in signals] + rails
    keys = (lambda s: s.left, lambda s: -s.right, lambda s: -s.drops, lambda s: s.left - s.right)
    choices = [_pack(signals, key) + rails for key in keys]
    return min(choices, key=lambda lanes: (_cost(lanes), len(lanes)))


def direct_columns(sites, trunks, supplies, obstructions):
    """Pick a local M4 link between two row escapes, clear of PCell metal.

    A column inside the X span removes the round trip to the right edge.
    Leave blocked and multi-drop nets for the peripheral column planner.
    """
    selected = {}
    for net in sorted(trunks):
        if net.upper() in supplies or len(sites[net]) != 2:
            continue
        left, right = sorted(sites[net])
        for x in (left, right, (left + right) // 10 * 5):
            if any(a - 560 < x < b + 560 for a, b in obstructions):
                continue
            if any(abs(x - col) < 800 for col in selected.values()):
                continue
            selected[net] = x
            break
    return selected

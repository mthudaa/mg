"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Find the symmetry of a circuit, not just its matched pairs.

A layout engineer does not place "a differential pair and some other
devices". They find the axis of the circuit and lay the left half-circuit out
as the mirror image of the right one: every device of one half has a partner
in the other, and the devices both halves share sit on the axis.

The structural detectors in ``mg.spice_parser`` find the *seeds* of that
symmetry — differential pairs and cross-coupled pairs. A seed fixes a mapping
between nets (``inp <-> inn``, ``outp <-> outn``, ``tail <-> tail``).
Propagating the mapping finds the partners the detectors cannot see: the
precharge switches of a StrongArm latch share neither a tail nor a diode, but
they are images of each other under ``outp <-> outn``.

Nothing here touches geometry, and nothing is guessed: a device is paired only
when exactly one partner is consistent with the mapping established so far.
An ambiguous or inconsistent case is left unpaired and recorded in ``notes``.
"""

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

#: Lower sorts closer to the axis: the most matching-critical pair goes
#: innermost, where its two devices are adjacent across the axis.
PRIORITY = {
    "diff_pair": 0,
    "latch": 1,
    "generic": 1,
    "current_mirror": 2,
    "cascode": 2,
    "derived": 3,
    # a pair the agent declared in the placement hints: as critical as
    # a generic matched pair, so its two devices sit across the axis
    "declared": 1,
}

#: Terminals that carry signal. The bulk is a bias, not a signal: a
#: body-biased input device and its partner are still a symmetric pair.
_MOS_SIGNAL = ("drain", "gate", "source")
_MOS_CHANNEL = ("drain", "source")


@dataclass(frozen=True)
class SymPair:
    """Two devices that are mirror images of each other about the axis."""

    left: str
    right: str
    origin: str = "derived"  # which detector produced it; see PRIORITY

    @property
    def priority(self) -> int:
        return PRIORITY.get(self.origin, 3)

    def __iter__(self):
        return iter((self.left, self.right))


@dataclass
class SymmetryPlan:
    """The half-circuit symmetry of one design."""

    pairs: List[SymPair] = field(default_factory=list)
    on_axis: List[str] = field(default_factory=list)
    #: net -> its mirror image. A net on the axis maps to itself.
    net_image: Dict[str, str] = field(default_factory=dict)
    #: net -> "L" | "R" for nets that belong to one half-circuit
    net_side: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.pairs)

    def partner(self, dev: str) -> Optional[str]:
        for p in self.pairs:
            if p.left == dev:
                return p.right
            if p.right == dev:
                return p.left
        return None

    def side_of(self, dev: str) -> Optional[str]:
        """``"L"``, ``"R"``, ``"C"`` (on the axis) or ``None`` (free)."""
        for p in self.pairs:
            if p.left == dev:
                return "L"
            if p.right == dev:
                return "R"
        return "C" if dev in self.on_axis else None

    def paired_devices(self) -> Set[str]:
        return {d for p in self.pairs for d in p}

    def as_dict(self) -> dict:
        return {
            "pairs": [[p.left, p.right, p.origin] for p in self.pairs],
            "on_axis": list(self.on_axis),
            "net_pairs": sorted({tuple(sorted((a, b))) for a, b in self.net_image.items() if a != b}),
            "axis_nets": sorted(a for a, b in self.net_image.items() if a == b),
            "notes": list(self.notes),
        }


# ── helpers ────────────────────────────────────────────────────────────


def _is_mos(dev) -> bool:
    return getattr(dev, "kind", None) in ("nmos", "pmos")


def _signal_terminals(dev) -> Tuple[str, ...]:
    if _is_mos(dev):
        return tuple(t for t in _MOS_SIGNAL if t in dev.terminals)
    return tuple(sorted(dev.terminals))


def _channel_terminals(dev) -> Tuple[str, ...]:
    if _is_mos(dev):
        return tuple(t for t in _MOS_CHANNEL if t in dev.terminals)
    return tuple(sorted(dev.terminals))


def geom_key(dev) -> tuple:
    """Two devices can only be images of each other if they are the same
    device: kind, model, W, L, fingers and multiplier all equal."""
    return (dev.kind, (dev.model or "").lower(), dev.width, dev.length, dev.fingers, dev.multipliers)


class _Mapping:
    """An involution over nets, built up one consistent binding at a time."""

    def __init__(self, supplies: Iterable[str]):
        self.supplies = {s.lower() for s in supplies}
        self.image: Dict[str, str] = {}

    def is_supply(self, net: str) -> bool:
        return net.lower() in self.supplies

    def check(self, pairs: Sequence[Tuple[str, str]]) -> Optional[Dict[str, str]]:
        """The additions needed to map every ``(a, b)``, or None if any of
        them contradicts the mapping (or each other)."""
        add: Dict[str, str] = {}

        def current(n):
            return add.get(n, self.image.get(n))

        for a, b in pairs:
            if self.is_supply(a) or self.is_supply(b):
                if a != b:
                    return None  # a rail is its own image, always
                continue
            ia, ib = current(a), current(b)
            if ia is not None and ia != b:
                return None
            if ib is not None and ib != a:
                return None
            add[a] = b
            add[b] = a
        return add

    def commit(self, add: Dict[str, str]) -> None:
        self.image.update(add)


def _terminal_pairs(a, b) -> Optional[List[Tuple[str, str]]]:
    ta, tb = _signal_terminals(a), _signal_terminals(b)
    if ta != tb:
        return None
    return [(a.terminals[t], b.terminals[t]) for t in ta]


# ── extraction ─────────────────────────────────────────────────────────


def extract_symmetry(
    devices: Mapping[str, object],
    seeds: Sequence[Tuple[str, str, str]],
    supplies: Iterable[str],
    matched_pairs: Sequence[Tuple[str, str, str]] = (),
) -> SymmetryPlan:
    """Derive the half-circuit symmetry of a netlist.

    Args:
        devices: name -> device (``kind``, ``model``, ``width``, ``length``,
            ``fingers``, ``multipliers``, ``terminals``).
        seeds: ``(a, b, origin)`` pairs that *define* the symmetry —
            differential pairs and cross-coupled pairs, in netlist order.
        supplies: power and ground net names; each is its own mirror image.
        matched_pairs: ``(a, b, origin)`` two-device matched groups that are
            not symmetric in the netlist (a 1:1 mirror with its diode) but
            are still laid out as a pair about the axis.

    Returns:
        A :class:`SymmetryPlan`. Empty (falsy) when no seed could be bound.
    """
    plan = SymmetryPlan()
    m = _Mapping(supplies)
    bound: Dict[str, str] = {}  # device -> partner
    order: List[Tuple[str, str, str]] = []  # pairs in the order they were bound

    # 1. seeds define the mapping
    for a, b, origin in seeds:
        if a not in devices or b not in devices or a in bound or b in bound:
            continue
        tp = _terminal_pairs(devices[a], devices[b])
        add = m.check(tp) if tp is not None else None
        if add is None:
            plan.notes.append(f"seed {a}/{b} ({origin}) contradicts the symmetry found so far; left unpaired")
            continue
        m.commit(add)
        bound[a], bound[b] = b, a
        order.append((a, b, origin))

    if not order:
        return plan

    # 2. propagate: a device is the image of exactly one other device
    def images_of(name: str) -> Dict[str, Dict[str, str]]:
        """Every unbound device that could be ``name``'s mirror image under
        the mapping as it stands, with the net bindings each would add."""
        d = devices[name]
        out: Dict[str, Dict[str, str]] = {}
        for other in sorted(devices):
            if other == name or other in bound:
                continue
            o = devices[other]
            if geom_key(o) != geom_key(d):
                continue
            tp = _terminal_pairs(d, o)
            if tp is None:
                continue
            # Anchored: at least one terminal sits on a net pair the mapping
            # already knows to be left/right images. Without it two
            # identical, unrelated devices would pair up.
            if not any(x != y and m.image.get(x) == y for x, y in tp):
                continue
            add = m.check(tp)
            if add is not None:
                out[other] = add
        return out

    changed = True
    while changed:
        changed = False
        for name in sorted(devices):
            if name in bound:
                continue
            hits = images_of(name)
            if len(hits) == 1:
                other, add = next(iter(hits.items()))
                # Mutual: ``name`` must also be the only image of ``other``.
                # Otherwise the result would depend on which device happened
                # to be examined first.
                if list(images_of(other)) != [name]:
                    hits = {}
                else:
                    m.commit(add)
                    bound[name], bound[other] = other, name
                    order.append((name, other, "derived"))
                    changed = True
                    continue
            if len(hits) > 1:
                note = f"{name} has {len(hits)} possible mirror images ({', '.join(hits)}); left unpaired"
                if note not in plan.notes:
                    plan.notes.append(note)

    # 3. matched pairs that are not netlist-symmetric (mirror + diode)
    for a, b, origin in matched_pairs:
        if a not in devices or b not in devices or a in bound or b in bound:
            continue
        if geom_key(devices[a]) != geom_key(devices[b]):
            continue
        bound[a], bound[b] = b, a
        order.append((a, b, origin))

    # 4. which half does each device belong to?
    net_side: Dict[str, str] = {}

    def vote(dev) -> int:
        """> 0: the device's nets say left; < 0: right. Channel terminals
        count double — a cross-coupled gate points at the *other* half."""
        s = 0
        for t in _signal_terminals(dev):
            w = 2 if t in _channel_terminals(dev) and _is_mos(dev) else 1
            side = net_side.get(dev.terminals[t])
            s += w if side == "L" else -w if side == "R" else 0
        return s

    def claim(dev, side: str, terminals) -> None:
        for t in terminals:
            n = dev.terminals[t]
            if m.is_supply(n) or m.image.get(n) == n:
                continue  # on the axis: belongs to neither half
            net_side.setdefault(n, side)

    for a, b, origin in order:
        da, db = devices[a], devices[b]
        if vote(da) - vote(db) < 0:
            a, b, da, db = b, a, db, da
        # channel nets first, so a cross-coupled gate does not claim the
        # partner's output net for the wrong half
        claim(da, "L", _channel_terminals(da))
        claim(db, "R", _channel_terminals(db))
        claim(da, "L", _signal_terminals(da))
        claim(db, "R", _signal_terminals(db))
        plan.pairs.append(SymPair(a, b, origin))

    # 5. devices both halves share sit on the axis
    for name in sorted(devices):
        if name in bound:
            continue
        d = devices[name]
        nets = [d.terminals[t] for t in _signal_terminals(d)]
        if any(m.image.get(n) not in (None, n) for n in nets):
            continue  # touches one half only: not shared
        on_axis_net = any(
            not m.is_supply(d.terminals[t]) and m.image.get(d.terminals[t]) == d.terminals[t]
            for t in _channel_terminals(d)
        )
        if on_axis_net:
            plan.on_axis.append(name)

    plan.net_image = dict(m.image)
    plan.net_side = net_side
    return plan


def from_context(ctx) -> SymmetryPlan:
    """The symmetry plan of a :class:`mg.design_context.DesignContext`."""
    groups = ctx.matching_groups
    seeds, seeded = [], set()
    for sc in ctx.symmetry_constraints:
        if not sc.device_b:
            continue
        g = groups.get(sc.group)
        origin = "latch" if sc.group.startswith("latch") else (g.kind if g else "generic")
        seeds.append((sc.device_a, sc.device_b, origin))
        seeded.update((sc.device_a, sc.device_b))
    matched = []
    for g in groups.values():
        devs = [d for d in g.devices if d in ctx.devices]
        if len(devs) == 2 and g.symmetric and not seeded.intersection(devs):
            matched.append((devs[0], devs[1], g.kind))
    supplies = set(ctx.power_nets) | set(ctx.ground_nets)
    return extract_symmetry(ctx.devices, seeds, supplies, matched)


def merge_declared(
    plan: SymmetryPlan,
    devices: Mapping[str, object],
    pairs: Sequence[Tuple[str, str]],
    axis_devices: Sequence[str],
    supplies: Iterable[str] = (),
) -> SymmetryPlan:
    """The extracted plan with the agent's declared symmetry merged in.

    Declared wins wherever it conflicts: a device named in a declared pair or
    ``self`` list is taken out of any extracted pair (the whole extracted pair
    goes, its partner is not left half-paired) and off the extracted axis list.
    Extracted pairs for devices the agent did not mention are kept.
    """
    mentioned = {d for pr in pairs for d in pr} | set(axis_devices)
    kept, dropped = [], []
    for p in plan.pairs:
        (dropped if (p.left in mentioned or p.right in mentioned) else kept).append(p)
    out = SymmetryPlan(
        pairs=[SymPair(a, b, "declared") for a, b in pairs] + kept,
        on_axis=[d for d in plan.on_axis if d not in mentioned] + list(axis_devices),
        net_image=dict(plan.net_image),
        net_side=dict(plan.net_side),
        notes=list(plan.notes),
    )
    for p in dropped:
        out.notes.append(f"extracted pair {p.left}/{p.right} ({p.origin}) replaced by the declared symmetry")
    sup = set(supplies)
    for a, b in pairs:
        tp = _terminal_pairs(devices[a], devices[b])
        for na, nb in tp or ():
            if (
                na != nb
                and na not in sup
                and nb not in sup
                and na not in out.net_image
                and nb not in out.net_image
            ):
                out.net_image[na], out.net_image[nb] = nb, na
    return out

"""Repeated identical stages (ring-oscillator cells, delay lines, buffer chains).

A *stage* is a channel-connected component: devices joined through source /
drain (or passive) terminals on non-supply nets. Stages that are the same
circuit -- same devices, same local wiring -- form a repetition group, and
the placer lays every stage of a group out as the same tile at a uniform
pitch (see ``placement_engine._tile_stages``).

Pure netlist analysis; no geometry here.
"""

from __future__ import annotations

from typing import Dict, List, Mapping

from mg.matching.symmetry import _channel_terminals, _is_mos, geom_key


def _supply(net) -> bool:
    return bool(getattr(net, "is_power", False) or getattr(net, "is_ground", False))


def _components(devices: Mapping[str, object], nets: Mapping[str, object]) -> List[List[str]]:
    parent = {n: n for n in devices}

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    by_net: Dict[str, List[str]] = {}
    for name, dev in devices.items():
        for term in _channel_terminals(dev):
            net = dev.terminals[term]
            if net in nets and not _supply(nets[net]):
                by_net.setdefault(net, []).append(name)
    for members in by_net.values():
        for n in members[1:]:
            parent[root(n)] = root(members[0])
    out: Dict[str, List[str]] = {}
    for n in sorted(devices):
        out.setdefault(root(n), []).append(n)
    return list(out.values())


def _device_keys(stage: List[str], devices, nets) -> Dict[str, tuple]:
    """Per-device description that is independent of instance and net names."""
    inside = set(stage)
    labels: Dict[str, tuple] = {}
    for name in stage:
        for net in devices[name].terminals.values():
            if net in labels:
                continue
            obj = nets.get(net)
            if obj is not None and _supply(obj):
                labels[net] = ("supply", net.lower())
                continue
            attached = sorted(
                (repr(geom_key(devices[d])), t)
                for d in stage
                for t, n in devices[d].terminals.items()
                if n == net
            )
            external = obj is None or any(d not in inside for d, _ in obj.terminals)
            labels[net] = ("signal", external, tuple(attached))
    return {
        name: (
            repr(geom_key(devices[name])),
            tuple(sorted((t, labels[n]) for t, n in devices[name].terminals.items())),
        )
        for name in stage
    }


def _chain_order(stages: List[List[str]], devices) -> List[List[str]]:
    """Order stages along the signal path: output of one drives the next."""

    def outputs(stage):
        return {devices[d].terminals[t] for d in stage for t in _channel_terminals(devices[d])}

    def inputs(stage):
        return {
            n
            for d in stage
            if _is_mos(devices[d])
            for t, n in devices[d].terminals.items()
            if t not in _channel_terminals(devices[d])
        }

    nxt = {}
    for i, a in enumerate(stages):
        targets = [j for j, b in enumerate(stages) if j != i and outputs(a) & inputs(b) - inputs(a)]
        if len(targets) == 1:
            nxt[i] = targets[0]
    driven = set(nxt.values())
    starts = [i for i in range(len(stages)) if i not in driven] or [0]
    order, seen, i = [], set(), starts[0]
    while i is not None and i not in seen:
        order.append(i)
        seen.add(i)
        i = nxt.get(i)
    if len(order) != len(stages):  # not a single chain: keep name order
        return stages
    return [stages[i] for i in order]


def find_repeated_stages(
    devices: Mapping[str, object], nets: Mapping[str, object], min_devices: int = 2, min_stages: int = 2
) -> List[dict]:
    """Groups of identical stages.

    Returns ``[{"stages": [[dev, ...], ...]}]``; within a group, position
    ``i`` of every stage is the same device of the cell, and stages follow
    the signal chain when there is one.
    """
    buckets: Dict[tuple, List[List[str]]] = {}
    for stage in _components(devices, nets):
        if len(stage) < min_devices:
            continue
        keys = _device_keys(stage, devices, nets)
        ordered = sorted(stage, key=lambda n: (keys[n], n))
        buckets.setdefault(tuple(keys[n] for n in ordered), []).append(ordered)
    groups = []
    for _, stages in sorted(buckets.items(), key=lambda kv: kv[1][0][0]):
        if len(stages) >= min_stages:
            groups.append({"stages": _chain_order(sorted(stages), devices)})
    return groups


def from_context(ctx) -> List[dict]:
    return find_repeated_stages(ctx.devices, ctx.nets)

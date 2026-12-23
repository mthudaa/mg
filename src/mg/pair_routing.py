"""Balanced wiring for the net pairs of a symmetric circuit.

The router can copy one net of a pair as the mirror image of the other. That
helps only where pins and obstacles are mirror images too; elsewhere the second
net is left with a detour and the pair ends up less balanced than before. So the
default flow routes the design each way and keeps the best measured result.

``RouterConfig.auto_mirror`` selects the behaviour: ``None`` (default) compares,
``True`` always mirrors, ``False`` never does.
"""

from copy import copy

#: Wire length with about the capacitance of one via stack, in um.
VIA_EQUIVALENT_UM = 2.0
#: A more balanced result may use at most this much more wire in total.
MAX_EXTRA_WIRE = 1.10
#: Smallest reduction in total mismatch that justifies replacing the plain routes.
MIN_GAIN = 0.02


def signal_pairs(ctx):
    """Distinct mirror pairs of routable signal nets found by the placer."""
    used, pairs = set(), []
    for a, b in (ctx.metrics.get("symmetry_plan") or {}).get("net_pairs", []):
        if a == b or used & {a, b}:
            continue
        if any(n not in ctx.nets or ctx.is_power_or_ground(n) for n in (a, b)):
            continue
        used.update((a, b))
        pairs.append((a, b))
    return pairs


def _net_length(ctx, net, via_um=VIA_EQUIVALENT_UM):
    routed = ctx.routed_nets.get(net)
    if routed is None:
        return 0.0
    return sum(p.wire_length() + via_um * len(p.vias) for p in routed.plans)


def pair_mismatch(ctx, pairs):
    """Sum over pairs of the length difference relative to the pair's mean."""
    total = 0.0
    for a, b in pairs:
        x, y = _net_length(ctx, a), _net_length(ctx, b)
        if x + y:
            total += 2 * abs(x - y) / (x + y)
    return total


def route(ctx, cfg, router_class):
    """Route ``ctx`` and return the router's result, pairs balanced if possible."""
    pairs = signal_pairs(ctx)
    compare = cfg.balance_pairs and cfg.auto_mirror is None and not cfg.diff_pairs and pairs
    if not compare:
        return router_class(ctx, cfg).run()

    def attempt(mirror, swap=False):
        trial = copy(cfg)
        trial.auto_mirror, trial.swap_pair_seed = mirror, swap
        trial.diff_pairs = []
        for key in ("diff_pairs", "diff_pair_length_mismatch_um", "diff_pair_warnings"):
            ctx.metrics.pop(key, None)  # reported only by a mirrored attempt
        result = router_class(ctx, trial).run()
        return result, pair_mismatch(ctx, pairs), sum(s.length() for s in ctx.segments)

    options = [(False, False), (True, False), (True, True)]
    trials = [attempt(*option) for option in options]
    plain, plain_mismatch, plain_wire = trials[0]
    best = 0
    for i, (result, mismatch, wire) in enumerate(trials):
        if set(result["failed"]) - set(plain["failed"]) or wire > MAX_EXTRA_WIRE * plain_wire:
            continue
        if mismatch < trials[best][1] - (MIN_GAIN if best == 0 else 1e-9):
            best = i
    result = trials[best][0]
    if best != len(options) - 1:
        # The context holds the last attempt. Routing is deterministic, so
        # repeating the chosen one restores it.
        result = attempt(*options[best])[0]
    ctx.metrics["pair_routing"] = {
        "selected": ("independent", "mirrored", "mirrored from the second net")[best],
        "mismatch": round(trials[best][1], 4),
        "independent_mismatch": round(plain_mismatch, 4),
        "pairs": [
            {"nets": [a, b], "length_um": [round(_net_length(ctx, n, 0.0), 3) for n in (a, b)]}
            for a, b in pairs
        ],
    }
    return result

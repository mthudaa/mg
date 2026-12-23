"""Bounded post-extraction matching for locally escaped hybrid inputs."""

import json
from pathlib import Path

from mg.agent import runio
from mg.agent.handlers import load_obj, record

LIMIT = 0.02


def _step(value, limit=1800):
    return max(10, min(limit, round(value / 10) * 10))


def next_landings(base, trial=None, previous=None):
    """Probe the lower-C landing, then interpolate with the observed slope."""
    result = {}
    caps = base["port_capacitance_ff"]
    for pair in base["pair_balance"]:
        if pair["c_relative"] <= LIMIT:
            continue
        low, high = sorted(pair["nets"], key=caps.get)
        gap = caps[high] - caps[low]
        if trial is None:
            result[low] = max(100, _step(gap * 4000))
        else:
            measured = trial["port_capacitance_ff"]
            change = gap - (measured[high] - measured[low])
            # Compacting adjacent rows can change coupling on both inputs.
            # A flat or reversed first slope cannot be extrapolated. Probe
            # the legal endpoint once so the next step can bracket a root.
            result[low] = _step(previous[low] * gap / change) if change > 0 else 1800
    return result


def _bracketed_landings(base, probes, changes, *, target_fraction=0.0):
    """Refine a sign change between two physically valid PEX probes."""
    updated = dict(changes[-1])
    for pair in base["pair_balance"]:
        low, high = sorted(pair["nets"], key=base["port_capacitance_ff"].get)
        if low not in updated:
            continue
        a, b = (ports[high] * (1 - target_fraction) - ports[low] for ports in probes)
        if a * b < 0:
            x, y = (ext[low] for ext in changes)
            updated[low] = _step(x + (y - x) * a / (a - b), max(1800, x, y))
    return updated


def _extend_saturated(base, probes, changes):
    """Try a longer landing only when two valid probes show a closing gap."""
    updated = dict(changes[-1])
    for pair in base["pair_balance"]:
        low, high = sorted(pair["nets"], key=base["port_capacitance_ff"].get)
        if updated.get(low) != 1800 or low not in changes[0]:
            continue
        first, last = (ports[high] - ports[low] for ports in probes)
        span = updated[low] - changes[0][low]
        if first > last > 0 and span > 0:
            remaining = min(400, span * last / (first - last))
            updated[low] += _step(remaining)
    return updated


def _score(r):
    pairs = r.metrics.get("extracted_rc", {}).get("pair_balance", [])
    if not pairs or len(pairs) != len(r.metrics["diff_pairs"]):
        return float("inf")
    return max(max(p["r_relative"], p["c_relative"]) for p in pairs)


def _smaller_landing(candidates, changes):
    """Recover lost strip clearance when a legal pad overshoots the PEX target."""
    first, last = candidates[0], candidates[-1]
    saved = "post_route_compaction_nm"
    if first.metrics.get("floorplan", {}).get(saved, 0) <= last.metrics.get("floorplan", {}).get(saved, 0):
        return None
    base = first.metrics["extracted_rc"]
    current = changes[-1]
    for earlier, pads in reversed(list(zip(candidates[1:-1], changes[1:-1]))):
        if earlier.status != "PASS" and [e["code"] for e in earlier.errors] != ["PAIR_RC"]:
            continue
        if not current.keys() <= pads.keys():
            continue
        probes = [r.metrics["extracted_rc"]["port_capacitance_ff"] for r in (earlier, last)]
        # Aim just inside the smaller-pad side of the root. Reserve three
        # quarters of the mismatch budget for nonlinear coupling and rounding.
        trial = _bracketed_landings(base, probes, [pads, current], target_fraction=LIMIT / 4)
        if trial not in changes and all(trial[n] <= current[n] for n in current):
            return trial
    return None


def balance(args, ctx, baseline):
    """The trial is a full checked generation and never inherits a prior pass."""
    from mg.agent.handlers.flow import _call

    hints = load_obj(args.get("hints"), "hints") or {}
    # Explicit landings are frozen, including those sent to each nested call.
    if _score(baseline) <= LIMIT:
        return baseline
    if "input_landing_nm" in hints:
        baseline.issue(
            "PAIR_RC",
            "Input landing is fixed and mismatch exceeds 2%",
            hint="Omit input_landing_nm for automatic balancing",
        )
        return baseline.set("FAIL", "Hybrid input balance outside specification")
    base = baseline.metrics.get("extracted_rc", {})
    candidates = [baseline]
    changes = [{}]
    extension = next_landings(base) if base.get("pair_balance") else {}
    for i in range(4):
        if not extension or extension == changes[-1]:
            break
        new = dict(hints, input_landing_nm=extension)
        if not hints or set(hints) == {"isolation"}:
            new["routing_style"] = "hybrid"
        result = _call("layout.generate", dict(args, hints=new), ctx, f"balance_{i + 1}")
        candidates.append(result)
        changes.append(extension)
        only_mismatch = [e["code"] for e in result.errors] == ["PAIR_RC"]
        if i in (1, 2) and result.status == "PASS" and _score(result) <= LIMIT:
            # Keep the passing candidate while probing a smaller pad within
            # the original four-attempt budget. Every probe runs full checks.
            extension = _smaller_landing(candidates, changes)
            if extension:
                continue
        if (
            i == 2
            and only_mismatch
            and baseline.metrics.get("floorplan", {}).get("strategy") == "differential_bank"
        ):
            # A larger gate landing can couple into an initially balanced
            # output. Keep the calibrated inputs and probe the newly affected
            # pair once, with the same DRC, LVS and full-RC requirements.
            measured = result.metrics["extracted_rc"]
            affected = [
                pair
                for pair in measured["pair_balance"]
                if not set(pair["nets"]).intersection(extension) and pair["c_relative"] > LIMIT
            ]
            if affected:
                extra = next_landings(dict(measured, pair_balance=affected))
                extension = {**extension, **extra}
                continue
        if i in (1, 2) and only_mismatch and [e["code"] for e in candidates[-2].errors] == ["PAIR_RC"]:
            # A compacted gap can change the coupling slope once the landing
            # widens. Interpolate the latest two physically valid probes.
            probes = [r.metrics["extracted_rc"]["port_capacitance_ff"] for r in candidates[-2:]]
            extension = _bracketed_landings(base, probes, changes[-2:])
            if (
                i == 1
                and extension == changes[-1]
                and baseline.metrics.get("floorplan", {}).get("strategy") == "weighted_channels"
            ):
                extension = _extend_saturated(base, probes, changes[1:])
            continue
        if (
            i == 1
            and result.metrics.get("drc") is False
            and [e["code"] for e in candidates[1].errors] == ["PAIR_RC"]
        ):
            # A linear extrapolation can hit an unrelated track. Make
            # one checked attempt halfway back to the legal probe.
            extension = {net: _step((changes[1][net] + value) / 2) for net, value in extension.items()}
            continue
        if (result.status != "PASS" and not only_mismatch) or _score(result) <= LIMIT or i:
            break
        trial = result.metrics["extracted_rc"]
        extension = next_landings(base, trial, extension)
        if (
            only_mismatch
            and extension == changes[-1]
            and baseline.metrics.get("floorplan", {}).get("strategy") == "weighted_channels"
        ):
            # When the very first step hit the usual bound, use the
            # measured zero-length baseline as the first valid probe.
            probes = [r["port_capacitance_ff"] for r in (base, trial)]
            extension = _extend_saturated(base, probes, [dict.fromkeys(extension, 0), extension])

    selected = min(
        (i for i, r in enumerate(candidates) if r.status == "PASS"),
        key=lambda i: _score(candidates[i]),
        default=0,
    )
    best = candidates[selected]
    report = dict(
        selected=selected,
        max_relative=LIMIT,
        candidates=[
            dict(
                status=r.status,
                input_landing_nm=ext,
                extracted_rc=r.metrics.get("extracted_rc"),
                gds=r.artifacts.get("gds"),
                report=r.artifacts.get("report"),
            )
            for r, ext in zip(candidates, changes)
        ],
    )
    path = Path(ctx.run_dir) / "pair_search.json"
    path.write_text(json.dumps(report, indent=2))
    best.run_dir = runio.rel(ctx.run_dir)
    best.artifacts["pair_search"] = runio.rel(path)
    best.metrics["pair_search"] = dict(selected=selected, evaluated=len(candidates))
    if best.status != "PASS":
        return best
    if _score(best) > LIMIT:
        best.issue(
            "PAIR_RC",
            "Missing extraction or differential R/C mismatch above 2%",
            hint="Inspect pair_search and revise the input landing or pitch",
        )
        best.set("FAIL", "Hybrid input balance outside specification")
    # The last trial may have been rejected. Retain the selected evidence.
    design = args.get("design")
    if design:
        record(design, gds=best.artifacts["gds"])
        for stage, artifact in (("drc", "report"), ("lvs", "lvs_report"), ("pex", "pex")):
            record(design, stage=stage, status="PASS", artifact=best.artifacts.get(artifact))
    return best

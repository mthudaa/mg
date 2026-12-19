"""Bounded post-extraction matching for locally escaped hybrid inputs."""

import json
from pathlib import Path

from mg.agent import runio
from mg.agent.handlers import load_obj, record

LIMIT = 0.02


def _step(value):
    return max(10, min(1800, round(value / 10) * 10))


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


def _bracketed_landings(base, probes, changes):
    """Refine a sign change between two physically valid PEX probes."""
    updated = dict(changes[-1])
    for pair in base["pair_balance"]:
        low, high = sorted(pair["nets"], key=base["port_capacitance_ff"].get)
        if low not in updated:
            continue
        a, b = (ports[high] - ports[low] for ports in probes)
        if a * b < 0:
            x, y = (ext[low] for ext in changes)
            updated[low] = _step(x + (y - x) * a / (a - b))
    return updated


def _score(r):
    pairs = r.metrics.get("extracted_rc", {}).get("pair_balance", [])
    if not pairs or len(pairs) != len(r.metrics["diff_pairs"]):
        return float("inf")
    return max(max(p["r_relative"], p["c_relative"]) for p in pairs)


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
    for i in range(3):
        if not extension or extension == changes[-1]:
            break
        new = dict(hints, input_landing_nm=extension)
        if not hints or set(hints) == {"isolation"}:
            new["routing_style"] = "hybrid"
        result = _call("layout.generate", dict(args, hints=new), ctx, f"balance_{i + 1}")
        candidates.append(result)
        changes.append(extension)
        only_mismatch = [e["code"] for e in result.errors] == ["PAIR_RC"]
        if i == 1 and only_mismatch:
            probes = [r.metrics["extracted_rc"]["port_capacitance_ff"] for r in candidates[1:]]
            extension = _bracketed_landings(base, probes, changes[1:])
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
        extension = next_landings(base, result.metrics["extracted_rc"], extension)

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

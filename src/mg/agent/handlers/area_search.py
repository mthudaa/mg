"""Verified area comparison for automatic layouts with rigid passive groups."""

from __future__ import annotations

import json
import math

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import load_obj


def _area(result):
    m = result.metrics
    evidence = m.get("pex_evidence") or {}
    if not (
        result.status == "PASS" and m.get("all_pass")
        and m.get("drc") and m.get("drc_signoff") == "PASS"
        and m.get("internal") and m.get("lvs") and m.get("pex")
        and evidence.get("valid") and evidence.get("complete") and evidence.get("mode") == 3
        and result.artifacts.get("gds") and result.artifacts.get("pex")
    ):
        return None
    area = (m.get("final_outline") or {}).get("area_um2")
    if type(area) in (float, int) and math.isfinite(area) and area > 0:
        return area
    return None


def _matching(metrics):
    return {tuple(sorted(g["members"])) for g in metrics.get("centroid_groups", ())
            if g.get("status") == "PASS"}


def compare(reference, trial):
    """Keep the verified reference if a trial changes units or loses a match."""
    if _area(trial) is None:
        return "missing physical or full RC verification"
    if _area(reference) is None:
        return None
    base, test = reference.metrics, trial.metrics
    for key in ("pdk", "cell", "units", "dummy_count", "common_centroids"):
        if base.get(key) != test.get(key):
            return f"changed {key}"
    if not _matching(base).issubset(_matching(test)):
        return "lost matching group"
    return None


def run(args, ctx, max_trials=2):
    from mg.agent.handlers.flow import _call

    hints = load_obj(args.get("hints"), "hints") or {}
    forbidden = {"components", "fixed_geometry", "router", "placement", "config", "edits",
                 "macro_config", "rc_candidates", "resistor_alternative", "em_ports"}
    if (
        forbidden.intersection(args) or not args.get("verify", True)
        or args.get("pex_mode", 3) != 3 or args.get("physical_hierarchy")
        or hints.get("routing_style", "adaptive_hv") not in ("hybrid", "adaptive_hv")
        or set(hints).intersection({"fixed", "orient", "nets", "resistor_orientation"})
        or not hints.get("rotate_passives", True)
    ):
        return Result(tool="layout.generate").set(
            "FAIL", "Area search requires automatic hybrid placement, rotation and verified full RC"
        )
    trials, valid = [], []
    baseline = None
    orientations = ("auto", "prefer_R90", "R0")
    for index, orientation in enumerate(orientations[:max_trials + 1]):
        policy = {"routing_style": "adaptive_hv", **hints, "resistor_orientation": orientation}
        call = dict(args, hints=policy, pex_mode=3)
        candidate = _call("layout.generate", call, ctx, f"area_{orientation}")
        if baseline is None:
            baseline = candidate
        reason = compare(baseline, candidate)
        area = _area(candidate)
        trials.append(dict(
            orientation=orientation, area_um2=area, excluded=reason, status=candidate.status,
            summary=candidate.summary, artifacts=dict(candidate.artifacts),
            rotations=candidate.metrics.get("passive_rotations", {}),
        ))
        if reason is None:
            valid.append((area, index, candidate))
    if valid:
        area, index, selected = min(valid)
        winner = trials[index]["orientation"]
    else:
        selected = baseline
        winner = None
        area = None
        if selected.status == "PASS":
            selected.set("FAIL", "No area candidate with verified full RC and GDS bounds")
    report = dict(selected=winner, trials=trials, area_um2=area)
    if area and trials[0]["area_um2"]:
        report["saving_pct"] = 100 * (1 - area / trials[0]["area_um2"])
    path = ctx.run_dir / "area_search.json"
    path.write_text(json.dumps(report, indent=2))
    selected.artifacts["area_search"] = runio.rel(path)
    selected.metrics["area_search"] = {k: v for k, v in report.items() if k != "trials"}
    selected.run_dir = runio.rel(ctx.run_dir)
    return selected

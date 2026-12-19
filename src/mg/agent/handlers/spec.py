"""spec.check."""

from __future__ import annotations

from mg.agent.envelope import Result
from mg.agent.handlers import load_obj


def resolve_specs(spec):
    from mg.measure import SPEC_PRESETS, parse_spec

    if isinstance(spec, str) and spec in SPEC_PRESETS:
        return parse_spec(spec)
    return parse_spec(load_obj(spec, "spec"))


def check_spec_preset(spec, profile) -> None:
    """UsageError when ``spec`` is a preset written for another PDK family."""
    if profile is None:
        return
    from mg.agent.cli import UsageError
    from mg.measure import check_preset_pdk

    try:
        check_preset_pdk(spec, profile.family, profile.name)
    except ValueError as e:
        raise UsageError(str(e)) from e


def apply(r: Result, metrics, spec, source: str = "", profile=None) -> bool:
    """Evaluate ``spec`` on ``metrics`` into ``r``; return pass/fail.

    A preset calibrated for one PDK family is refused on another (UsageError);
    what was applied (preset name or explicit, and the PDK) is recorded under
    ``data.spec_applied`` either way.
    """
    from mg.specs import evaluate_specs
    from mg.measure import SPEC_PRESETS

    check_spec_preset(spec, profile)
    specs = resolve_specs(spec)
    r.data.setdefault("spec_applied", {})[source or "spec"] = {
        "origin": f"preset {spec}" if isinstance(spec, str) and spec in SPEC_PRESETS else "explicit",
        "pdk": getattr(profile, "name", None),
        "targets": [
            f"{s.name} {s.op} {s.target:g}{s.unit}" + (f" +-{s.tol:g}" if getattr(s, "tol", None) else "")
            for s in specs
        ],
    }
    rep = evaluate_specs(
        {k: v for k, v in metrics.items() if isinstance(v, (int, float)) and not isinstance(v, bool)},
        specs,
        source=source,
    )
    r.data.setdefault("spec", {})[source or "spec"] = rep.as_dict()
    for s in rep.results:
        if s.required and s.status != "PASS":
            val = "missing" if s.value is None else f"{s.value:.4g}"
            r.issue(
                "SPEC_" + s.status,
                f"{s.name} = {val}{s.unit} does not meet "
                f"{s.op} {s.target:g}{s.unit}" + (f" ({source})" if source else ""),
                metric=s.name,
                value=s.value,
                target=s.target,
            )
    return rep.passed


def corner_misses(per_corner, spec, metric: str = "vref_v"):
    """``{corner: value}`` for the corners whose ``metric`` misses ``spec``.

    The aggregate metrics carry the nominal corner's VREF, so a spec check on
    them cannot see a different corner leaving the window.
    """
    from mg.specs import evaluate_specs

    specs = [s for s in resolve_specs(spec) if s.name == metric]
    if not specs:
        return {}
    misses = {}
    for corner, values in per_corner.items():
        value = values.get(metric)
        if value is None:
            continue
        if not evaluate_specs({metric: value}, specs, source=corner).passed:
            misses[corner] = value
    return misses


def check(args, ctx) -> Result:
    r = Result(tool="spec.check")
    metrics = load_obj(args["metrics"], "metrics")
    if isinstance(metrics, dict) and "metrics" in metrics and isinstance(metrics["metrics"], dict):
        metrics = metrics["metrics"]  # accept a whole envelope / result.json
    cond = metrics.get("conditions") if isinstance(metrics, dict) else None
    prof = None
    if isinstance(cond, dict) and cond.get("pdk"):
        from mg import pdk_profile

        try:
            prof = pdk_profile.resolve(cond["pdk"])
        except Exception:  # unknown name: nothing to compare
            prof = None
    ok = apply(r, metrics, args["spec"], profile=prof)
    rep = r.data["spec"]["spec"]
    n = len(rep["metrics"])
    bad = [k for k, v in rep["metrics"].items() if v["status"] != "PASS"]
    if ok:
        r.set("PASS", f"all {n} specs met")
    else:
        r.set("FAIL", f"{len(bad)}/{n} specs not met: {', '.join(bad)}")
    return r

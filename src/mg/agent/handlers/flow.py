"""flow.run — netlist to sign-off in one call, built from the other tools.

The stages are exactly the individual tools (netlist.check, measure.<recipe>,
layout.generate), each writing into its own sub-directory of the flow's run
directory, so a failed flow can be resumed stage by stage with the ordinary
commands. Pre- and post-layout metrics are compared with
:func:`mg.specs.compare_degradation` — PEX is feedback, not a stamp.
"""

from __future__ import annotations

from mg.agent import registry, runio
from mg.agent.envelope import Result


def _sub(ctx, name):
    from mg.agent.cli import Ctx

    d = ctx.run_dir / name
    d.mkdir(parents=True, exist_ok=True)
    return Ctx(tool=ctx.tool, run_dir=d, design=None, log=ctx.log, in_job=ctx.in_job)


def _call(tool_id, args, ctx, sub):
    t = registry.get(tool_id)
    c = _sub(ctx, sub)
    c.tool = t
    ctx.stage(f"{sub}: {tool_id}")
    try:
        r = registry.load_handler(t)(args, c)
    except Exception as e:  # noqa: BLE001
        r = Result(tool=tool_id).fail_tool("EXCEPTION", f"{type(e).__name__}: {e}")
    r.run_dir = runio.rel(c.run_dir)
    return r


def run(args, ctx) -> Result:
    r = Result(tool="flow.run")
    from mg.agent.cli import UsageError

    base = {k: args[k] for k in ("netlist", "pdk", "pdk_path", "design") if args.get(k)}
    if "pdk_path" in (args.get("recipe_args") or {}):
        raise UsageError("recipe_args cannot set pdk_path; pass the overlay once at top level")
    recipe = args.get("recipe") or "none"
    if "rc_candidates" in args:
        from mg.agent.handlers.rc_search import validate

        validate(args)
    optimization = args.get("placement_optimization")
    if optimization is not None:
        if any(k in args for k in ("pex_mode", "layout_profile", "rc_candidates")):
            raise UsageError("placement optimization controls extraction and routing profiles")
        from mg.placement_opt.search import SearchConfig

        SearchConfig(**optimization)
        if recipe not in ('none', 'ota', 'vref'):
            raise ValueError('placement optimization supports recipes none, ota, vref only')
    rargs = dict(args.get("recipe_args") or {})
    if args.get("spec") is not None:
        rargs.setdefault("spec", args["spec"])
    if optimization is not None:
        from mg.agent.handlers.optimize import check_source

        for key in ('netlist', 'hints', 'macro_config', 'spec'):
            check_source(args.get(key))
        check_source(rargs.get('spec'))
        if (recipe == 'none') != (rargs.get('spec') is None) or (recipe != 'none' and not rargs.get('spec')):
            raise ValueError(
                'placement optimization requires both a measurement recipe and nonempty spec, or neither'
            )
        if {'netlist', 'design', 'pdk', 'pdk_path', 'post_layout'} & set(rargs):
            raise ValueError('recipe_args cannot replace source-bound fields during placement optimization')
    from mg.agent.handlers import resolve_router_config, _router_profile
    from mg.agent.handlers.spec import check_spec_preset

    router = resolve_router_config(args)
    from mg.agent.handlers.layout import resolve_fixed_geometry

    if resolve_fixed_geometry(args) is not None and optimization is not None:
        raise UsageError('fixed_geometry is not supported with placement optimization')
    # A preset calibrated for GF180 must not be applied to another PDK; stop
    # before any stage runs rather than after the layout.
    check_spec_preset(rargs.get("spec"), _router_profile(args))
    stages = {}

    chk = _call("netlist.check", dict(base), ctx, "1_netlist_check")
    stages["netlist_check"] = chk.status
    if chk.status == "FAIL" or not chk.ok:
        r.issues.extend(chk.issues)
        r.set("FAIL", f"stopped at netlist check: {chk.summary}")
        r.metrics["stages"] = stages
        return r

    pre = None
    if recipe != "none":
        pre = _call(f"measure.{recipe}", {**base, **rargs}, ctx, "2_pre_layout")
        stages["pre_layout"] = pre.status
        r.metrics["pre_layout"] = {k: v for k, v in pre.metrics.items() if k != "conditions"}
        r.issues.extend(dict(i, stage="pre_layout") for i in pre.issues)

    # Freeze the effective config; child handlers must not reload workspace
    # defaults after an explicit file has replaced them.
    lay_args = {**base, "router": router, "config": {}}
    if args.get("forbid_metal5") is not None:
        lay_args["forbid_metal5"] = args["forbid_metal5"]
    if args.get("drc_detail_limit") is not None:
        lay_args["drc_detail_limit"] = args["drc_detail_limit"]
    for key in ("fixed_geometry", "tt_power_pins"):
        if args.get(key) is not None:
            lay_args[key] = args[key]
    for key in ("pex_mode", "layout_profile", "rc_candidates"):
        if key in args:
            lay_args[key] = args[key]
    if args.get("hints") is not None:
        lay_args["hints"] = args["hints"]
    if args.get("macro_config") is not None:
        lay_args["macro_config"] = args["macro_config"]
    if args.get("isolation") is not None:
        lay_args["isolation"] = args["isolation"]
    if optimization is not None:
        lay_args.update(optimization)
        if recipe != 'none':
            lay_args.update(recipe=recipe, recipe_args=rargs)
            if args.get('spec') is not None:
                lay_args['spec'] = args['spec']
    lay = _call(
        "layout.optimize" if optimization is not None else "layout.generate", lay_args, ctx, "3_layout"
    )
    stages["layout"] = lay.status
    r.metrics["layout"] = lay.metrics
    for key in ("drc_violations", "drc_violation_count", "drc_violation_totals", "drc_violations_truncated"):
        if key in lay.metrics:
            r.metrics[key] = lay.metrics[key]
    r.artifacts.update({f"layout_{k}": v for k, v in lay.artifacts.items()})
    r.issues.extend(dict(i, stage="layout") for i in lay.issues)

    post = None
    pex = lay.artifacts.get("pex")
    if recipe != "none" and pex:
        post_args = {
            **{k: v for k, v in base.items() if k != "design"},
            **rargs,
            "netlist": pex,
            "post_layout": True,
        }
        post = _call(f"measure.{recipe}", post_args, ctx, "4_post_layout")
        stages["post_layout"] = post.status
        r.metrics["post_layout"] = {k: v for k, v in post.metrics.items() if k != "conditions"}
        r.issues.extend(dict(i, stage="post_layout") for i in post.issues)
        if pre is not None:
            deltas = {}
            for k, v in r.metrics["post_layout"].items():
                pv = r.metrics["pre_layout"].get(k)
                if isinstance(v, (int, float)) and isinstance(pv, (int, float)) and not isinstance(v, bool):
                    deltas[k] = {"pre": pv, "post": v, "delta": v - pv}
            # A recipe that reports worst samples (measure.ldo) gets them in the table.
            wp, wq = r.metrics["pre_layout"].get("worst"), r.metrics["post_layout"].get("worst")
            if isinstance(wp, dict) and isinstance(wq, dict):
                for k, d in deltas.items():
                    d["worst_pre"], d["worst_post"] = wp.get(k), wq.get(k)
            r.metrics["pre_vs_post"] = deltas
    elif recipe != "none":
        stages["post_layout"] = "NOT RUN"

    r.metrics["stages"] = stages
    # A completed optimizer can retain a verified baseline without an area
    # improvement (PARTIAL). Keep that distinction in the flow verdict.
    verified_fallback = (
        optimization is not None
        and lay.status == 'PARTIAL'
        and all(
            lay.metrics.get('gates', {}).get(k) == 'PASS'
            for k in ('internal', 'magic', 'klayout', 'lvs', 'pex')
        )
        and (
            lay.metrics.get('gates', {}).get('macro') == 'PASS'
            or (
                lay.metrics.get('macro_enabled') is False
                and lay.metrics.get('gates', {}).get('macro') == 'NOT RUN'
            )
        )
    )
    signed_off = lay.status == "PASS" or verified_fallback
    spec_ok = (post.status == "PASS") if post is not None else (recipe == "none")
    if signed_off and pre is not None and pre.status != "PASS":
        r.set("PARTIAL", f"pre-layout {pre.status}, post-layout {stages.get('post_layout')}")
    elif signed_off and spec_ok:
        r.set(
            "PARTIAL" if verified_fallback else "PASS",
            "layout signed off (DRC/LVS/PEX/internal) and post-layout metrics meet the spec"
            if recipe != "none"
            else "layout signed off; no measurement recipe requested",
        )
        if verified_fallback:
            r.summary += '; no qualifying area improvement'
    elif signed_off:
        r.set(
            "PARTIAL",
            f"layout signed off, post-layout {stages.get('post_layout')}: "
            f"{post.summary if post else 'not measured'}",
        )
    else:
        r.set("FAIL", f"layout {lay.status}: {lay.summary}")
    r.next = [f"mg layout view {lay.run_dir}"]
    return r

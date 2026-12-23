"""CLI/MCP adapter for local, checked placement optimization."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from mg.agent.envelope import Result
from mg.agent import runio
from mg.agent.handlers import read_netlist, profile_for, ensure_pdk, load_obj, pdk_kwargs, pdk_path_arg
from mg.agent.handlers.layout import load_macro_config


def check_source(value):
    """Reject secret and traversal aliases before any source file is read."""
    from mg.output_paths import _reject_secrets

    if not isinstance(value, str):
        return
    path = Path(value).expanduser()
    _reject_secrets(path)
    _reject_secrets(path.resolve())
    if '..' in path.parts:
        raise ValueError('parent traversal is not allowed in optimizer source paths')


def _ihp_optimize(args, ctx):
    """Evaluate context placement and routing variants, or explicit native options."""
    from mg.agent.handlers import rc_search

    keys = {"netlist", "pdk", "design", "hints", "pdk_path"}
    defaults = dict(
        objective="rc_first",
        workers=1,
        initial_pool_size=16,
        device_clustering=True,
        cluster_mode="soft",
        rotate_resistors=True,
        aspect_ratio_min=None,
        aspect_ratio_max=None,
        quality_weight=0,
        recipe="none",
    )
    extra = [
        k
        for k, v in args.items()
        if k not in keys | {"wait_s", "max_candidates"}
        and v is not None
        and v != defaults.get(k)
        and not (k in ("router", "config") and v == {})
    ]
    area = args.get("objective") == "area"
    if area:
        extra.remove("objective")
    if extra:
        raise ValueError("Native layout search cannot apply: " + ", ".join(sorted(extra)))
    options = {k: args[k] for k in keys if k in args}
    if area:
        from mg.agent.handlers import area_search

        result = area_search.run(options, ctx, max_trials=min(2, args.get("max_candidates", 2)))
        result.tool = "layout.optimize"
        result.metrics.update(objective="area", search_space="rigid passive rotations", electrical_specs="NOT RUN")
        if "area_search" in result.artifacts:
            result.artifacts["report_json"] = result.artifacts["area_search"]
            result.metrics["area_um2"] = result.metrics["area_search"]["area_um2"]
        return result
    options.update(
        layout_profile="professional", pex_mode=3, rc_candidates=min(4, 1 + args.get("max_candidates", 3))
    )
    result = rc_search.run(options, ctx)
    result.tool = "layout.optimize"
    search = (
        "context placement and routing"
        if result.metrics.get("engine") == "DesignContext"
        else "native routing and diffusion sharing"
    )
    result.metrics.update(objective="rc_first", search_space=search, electrical_specs="NOT RUN")
    result.artifacts["report_json"] = result.artifacts["rc_search"]
    return result


def run(args, ctx):
    from mg.agent.handlers import resolve_router_config

    args = {**args, 'router': resolve_router_config(args)}
    from mg.placement_opt.search import SearchConfig
    from mg.placement_opt.runtime import optimize, QUALIFIED_PDKS

    r = Result(tool='layout.optimize')
    cfg = SearchConfig(
        **{
            k: args[k]
            for k in (
                'max_candidates',
                'seed',
                'max_proposals',
                'objective',
                'initial_pool_size',
                'device_clustering',
                'cluster_mode',
                'workers',
                'rotate_resistors',
                'balance_limits',
                'resistance_limit_ohm',
                'capacitance_limit_f',
                'aspect_ratio_min',
                'aspect_ratio_max',
                'quality_weight',
            )
            if k in args
        }
    )
    for key in ('netlist', 'hints', 'macro_config', 'spec'):
        check_source(args.get(key))
    text, _ = read_netlist(args)
    profile = profile_for(args, text)
    from mg.unified_layout import requested

    if getattr(profile, "is_ihp", False) or requested(load_obj(args.get("hints"), "hints") or {}):
        return _ihp_optimize(args, ctx)
    if profile.name not in QUALIFIED_PDKS:
        return r.set(
            'NOT AVAILABLE', f'placement optimization is qualified only for {", ".join(QUALIFIED_PDKS)}'
        )
    if not ensure_pdk(profile, r, **pdk_kwargs(args)):
        return r
    from mg.netlist_check import check_netlist

    checked = check_netlist(text, profile)
    blocking = [i for i in checked['issues'] if i['severity'] == 'error' or i['code'] == 'LAYOUT_UNSUPPORTED']
    if blocking:
        r.issues.extend(blocking)
        return r.set('FAIL', 'netlist is not layout-ready; optimization did not run')
    recipe = args.get('recipe') or 'none'
    rargs = deepcopy(args.get('recipe_args') or {})
    spec = args.get('spec', rargs.get('spec'))
    if recipe not in ('none', 'ota', 'vref'):
        raise ValueError('placement optimization supports electrical recipes ota and vref only')
    if (recipe == 'none') != (spec is None):
        raise ValueError('supply both an ota/vref recipe and a specification, or neither')
    if recipe != 'none' and not spec:
        raise ValueError('electrical specification must not be empty')
    forbidden = {'netlist', 'design', 'pdk', 'pdk_path', 'post_layout'} & set(rargs)
    if forbidden:
        raise ValueError(f'recipe_args cannot replace source-bound fields: {sorted(forbidden)}')
    check_source(spec)
    # Freeze file-backed inputs once, so every candidate uses identical specs.
    if isinstance(spec, str) and Path(spec).is_file():
        spec = load_obj(spec, 'spec')
    measure = None
    pdk_overlay = {'pdk_path': pdk_path_arg(args)} if pdk_path_arg(args) is not None else {}
    if recipe != 'none':
        rargs['spec'] = spec
        from mg.agent import registry
        from mg.agent.cli import Ctx

        def measure(pex, workdir):
            workdir.mkdir(parents=True, exist_ok=False)
            tool = registry.get(f'measure.{recipe}')
            sub = Ctx(tool=tool, run_dir=workdir, design=None, log=ctx.log, in_job=ctx.in_job)
            result = registry.load_handler(tool)(
                {**rargs, 'netlist': pex, 'pdk': profile.name, 'post_layout': True, **pdk_overlay}, sub
            )
            record = result.to_dict()
            return {
                'status': record['status'],
                'metrics': record['metrics'],
                'artifacts': record['artifacts'],
                'issues': record['issues'],
                'spec': record.get('data', {}).get('spec'),
            }

    ctx.stage(f'baseline and area-first placement search; full RC, EDA workers={cfg.workers}')
    report = optimize(
        text,
        pdk=profile.name,
        outdir=ctx.run_dir / 'optimization',
        config=cfg,
        hints=load_obj(args.get('hints'), 'hints'),
        placement=args.get('placement'),
        router=args.get('router'),
        macro_config=load_macro_config(args.get('macro_config')),
        isolation=args.get('isolation'),
        measure=measure,
        **pdk_kwargs(args),
        measurement_config={'recipe': recipe, 'recipe_args': rargs, 'spec': spec} if measure else None,
    )
    r.set(report['status'], report.get('reason', 'placement search completed'))
    best = report.get('best')
    r.metrics = {
        'pdk': profile.name,
        'improved': report['improved'],
        'evaluations': report.get('evaluations', 0),
        'proposals': report.get('proposals', 0),
        'change_pct': report.get('change_pct', {}),
        'seed': cfg.seed,
    }
    if best:
        r.metrics.update({k: best[k] for k in ('area_um2', 'resistance_ohm', 'capacitance_f', 'gates')})
        r.metrics['routing_policy'] = best.get('routing_policy')
        r.metrics['selected_candidate'] = best['index']
        r.metrics['macro_enabled'] = best.get('macro_enabled', False)
        r.metrics['aspect_ratio'] = best.get('aspect_ratio')
        r.metrics['aspect_ratio_range'] = [cfg.aspect_ratio_min, cfg.aspect_ratio_max]
        base_ar = (report.get('baseline') or {}).get('aspect_ratio')
        r.metrics['baseline_aspect_ratio'] = base_ar
        if base_ar is not None and not (cfg.aspect_ratio_min or 0) <= base_ar <= (cfg.aspect_ratio_max or float('inf')):
            r.issue(
                'ASPECT_BASELINE_OUT_OF_RANGE',
                f'baseline floorplan width/height {base_ar:.2f} is outside '
                f'[{cfg.aspect_ratio_min}, {cfg.aspect_ratio_max}]; it is kept only as the fallback',
                severity='warning',
                hint='only candidates inside the range can be selected',
            )
        r.artifacts.update({k: runio.rel(v) for k, v in best['artifacts'].items()})
    if best:
        from mg.routing_policy import physical_policy

        r.metrics['routing_physical'] = physical_policy(profile, best.get('routing_policy') or {})
        from mg.agent.handlers.layout import apply_metal5_check, metal5_check_wanted

        gds = (best.get('artifacts') or {}).get('gds')
        if metal5_check_wanted(args) and gds and Path(gds).exists():
            preset = (args['router'] or {}).get('preset')
            apply_metal5_check(
                r,
                profile,
                gds,
                (profile.routing_presets.get(preset) or {}).get('min_rail_width_um') if preset else None,
            )
        elif metal5_check_wanted(args):
            r.issue(
                'NO_METAL5_NOT_RUN', 'no GDS was produced, so the Metal5 scan did not run', severity='warning'
            )
    for key in ('report_json', 'report_md', 'selected_hints'):
        if report.get(key):
            r.artifacts[key] = runio.rel(report[key])
    for message in (report.get('baseline') or {}).get('issues', []):
        r.issue(
            'OPTIMIZATION_BASELINE', message, hint='inspect the baseline candidate report before retrying'
        )
    if best and best['gates']['electrical_specs'] == 'NOT RUN':
        r.issue(
            'ELECTRICAL_NOT_RUN',
            'Physical area/RC optimization only; electrical specs were not supplied',
            severity='info',
            hint='supply --recipe ota|vref, --recipe-args and --spec for post-layout qualification',
        )
    return r
